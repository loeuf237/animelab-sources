"""Video extractor plugin for Vidara (`vidara.to`, `vidara.so`, `ogbnequ.store`)."""
from __future__ import annotations

import logging
import re
from typing import Dict, List, Optional
from urllib.parse import parse_qs, urlparse

from animelab.errors.base import MediaUnavailableError
from animelab.sdk import ExtractorPlugin, ExtractorResult
from animelab.services.media.hls import parse_hls_master, select_hls_variant, variants_to_quality_map
from animelab.services.network.http import VerificationRequired

logger = logging.getLogger(__name__)

VIDARA_DOMAINS = [
    "vidara.to",
    "vidara.so",
    "ogbnequ.store",
    "97bf1.com",
]
_VIDARA_EMBED_HOSTS = ("vidara.to", "vidara.so", "ogbnequ.store")
_FILECODE_RE = re.compile(r"/(?:e|v|d|embed-)/?([A-Za-z0-9_-]{6,32})", re.IGNORECASE)


def is_vidara_url(url: str) -> bool:
    host = (urlparse(url or "").hostname or "").lower()
    return bool(host) and any(host == d or host.endswith("." + d) for d in _VIDARA_EMBED_HOSTS)


def extract_vidara_filecode(url: str) -> str:
    if not url:
        return ""
    parsed = urlparse(url)
    qs = parse_qs(parsed.query)
    if qs.get("filecode"):
        return str(qs["filecode"][0]).strip()
    m = _FILECODE_RE.search(parsed.path or "")
    if m:
        return m.group(1).strip()
    return ""


class VidaraExtractor(ExtractorPlugin):
    id = "vidara"
    name = "Vidara"
    version = "1.0.0"
    domains = list(VIDARA_DOMAINS)

    def matches(self, url: str) -> bool:
        return is_vidara_url(url)

    def get_default_referer(self, url: str) -> Optional[str]:
        try:
            parsed = urlparse(url)
            if parsed.scheme and parsed.netloc and any(
                (parsed.hostname or "").lower().endswith(h) for h in _VIDARA_EMBED_HOSTS
            ):
                return f"{parsed.scheme}://{parsed.netloc}/"
        except Exception:
            pass
        return "https://vidara.to/"

    async def extract(
        self,
        url: str,
        referer: Optional[str] = None,
        preferred_quality: Optional[str] = None,
    ) -> Optional[ExtractorResult]:
        filecode = extract_vidara_filecode(url)
        if not filecode:
            return None

        parsed = urlparse(url)
        host = parsed.netloc or "vidara.to"
        scheme = parsed.scheme or "https"
        origin = f"{scheme}://{host}"
        api_url = f"{origin}/api/stream"
        headers = self.get_headers(url)
        api_headers = {
            **headers,
            "Referer": f"{origin}/e/{filecode}",
            "Origin": origin,
            "Accept": "application/json, text/plain, */*",
        }

        try:
            async with self.create_async_client(headers=api_headers, timeout=15.0) as client:
                resp = await client.post(api_url, json={"filecode": filecode})
                if resp.status_code in (404, 410):
                    raise MediaUnavailableError(hoster="Vidara", url=url)
                if resp.status_code != 200:
                    return None
                payload = resp.json()
                if not isinstance(payload, dict):
                    return None
                stream_url = str(payload.get("streaming_url") or payload.get("url") or "").strip()
                if not stream_url.startswith("http"):
                    return None

                cdn_headers: Dict[str, str] = {
                    "User-Agent": headers.get("User-Agent", ""),
                    "Referer": f"{origin}/",
                    "Origin": origin,
                }
                subtitles: List[Dict[str, str]] = []
                raw_subs = payload.get("subtitles")
                if isinstance(raw_subs, list):
                    for track in raw_subs:
                        if isinstance(track, dict) and track.get("url"):
                            subtitles.append(
                                {
                                    "url": str(track["url"]),
                                    "label": str(track.get("label") or track.get("lang") or "Sous-titres"),
                                    "lang": str(track.get("lang") or track.get("srclang") or "und"),
                                }
                            )

                video_url = stream_url
                selected_quality = preferred_quality or "HD"
                qualities_map: Dict[str, str] = {}

                if ".m3u8" in stream_url.lower():
                    try:
                        master = await client.get(stream_url, headers=cdn_headers)
                        if master.status_code == 200 and "#EXTM3U" in master.text:
                            variants, master_subs = parse_hls_master(master.text, str(master.url or stream_url))
                            if variants:
                                chosen = select_hls_variant(variants, preferred_quality=preferred_quality)
                                qualities_map = variants_to_quality_map(variants)
                                if chosen is not None:
                                    video_url = chosen.url
                                    selected_quality = chosen.label
                            for ms in master_subs:
                                if ms.get("url") and not any(s.get("url") == ms["url"] for s in subtitles):
                                    subtitles.append({**ms, "headers": dict(cdn_headers)})
                    except VerificationRequired:
                        raise
                    except Exception as exc:
                        logger.debug("[vidara] Master playlist inspection fallback for %s: %s", url, exc)

                return ExtractorResult(
                    video_url=video_url,
                    server_name="Vidara",
                    quality=selected_quality,
                    qualities=qualities_map or {selected_quality: video_url},
                    headers=cdn_headers,
                    subtitles=subtitles,
                )
        except (VerificationRequired, MediaUnavailableError):
            raise
        except Exception as exc:
            logger.debug("[vidara] Extraction failed for %s: %s", url, exc)
            return None


Plugin = VidaraExtractor


def create_plugin(ctx=None):
    return VidaraExtractor(ctx=ctx)
