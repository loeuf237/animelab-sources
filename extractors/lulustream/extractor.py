import logging
import re
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlparse

from animelab.errors.base import MediaUnavailableError
from animelab.sdk import ExtractorPlugin, ExtractorResult
from animelab.services.media.hls import parse_hls_master, select_hls_variant, variants_to_quality_map
from animelab.services.network.http import source_http
from animelab.services.extractors.unpacking import try_unpack

logger = logging.getLogger(__name__)

LULU_DEFAULT_ACCEPT_LANGUAGE = "fr-FR,fr;q=0.9,en;q=0.7"
LULU_HOST_HINTS = ("lulustream.", "luluvdo.", "luluvid.", "lulu.st", "lplaygo.", "luplaylu.")
LULU_DOMAINS = [
    "lulustream.com",
    "luluvdo.com",
    "lplaygo.com",
    "luplaylu.com",
    "lulu.st",
    "tnmr.org",
    "cdn-tnmr.org",
]
_LULU_CDN_SUFFIXES = ("tnmr.org", "cdn-tnmr.org")
_FILE_RE = re.compile(r"""file\s*:\s*["']([^"']+\.(?:m3u8|mp4)[^"']*)["']""", re.IGNORECASE)
_UNAVAILABLE_RE = re.compile(
    r"(?:file\s+is\s+no\s+longer\s+available|expired\s+or\s+has\s+been\s+deleted|file\s+was\s+deleted|file\s+not\s+found|video\s+has\s+been\s+removed|removed\s+due\s+to\s+copyright)",
    re.IGNORECASE,
)
_LANG_URLSET_RE = re.compile(r",lang/[a-z]{2,3}/[^/,]+,")


def is_lulu_unavailable_page(html: str) -> bool:
    return bool(html) and bool(_UNAVAILABLE_RE.search(html))


def is_lulu_url(url: str) -> bool:
    host = (urlparse(url or "").hostname or "").lower()
    return bool(host) and any(h in host + "." or h in host for h in LULU_HOST_HINTS)


def is_lulu_cdn_url(url: str) -> bool:
    host = (urlparse(url or "").hostname or "").lower()
    return bool(host) and any(host == s or host.endswith("." + s) for s in _LULU_CDN_SUFFIXES)


def effective_embed_headers(
    embed_url: str,
    final_url: str = "",
    accept_language: Optional[str] = None,
) -> Dict[str, str]:
    target = final_url or embed_url
    parsed = urlparse(target or "")
    origin = f"{parsed.scheme}://{parsed.netloc}/" if parsed.scheme and parsed.netloc else "https://lulustream.com/"
    ua = source_http.default_user_agent
    try:
        if target:
            state = source_http.state(target)
            ua = source_http._effective_user_agent(state) or source_http.default_user_agent
    except Exception:
        pass
    headers = {"Referer": origin, "User-Agent": ua}
    lang = accept_language if accept_language is not None else LULU_DEFAULT_ACCEPT_LANGUAGE
    if lang:
        headers["Accept-Language"] = lang
    return headers


def parse_lulu_sources(html: str) -> List[str]:
    source = try_unpack(html or "")
    urls: List[str] = []
    for text in (source, html or ""):
        for m in _FILE_RE.finditer(text):
            u = m.group(1).replace("\\u0026", "&").replace("\\/", "/").replace("&amp;", "&")
            if u.startswith("//"):
                u = "https:" + u
            if u.startswith("http") and u not in urls:
                urls.append(u)
    urls.sort(key=lambda u: 0 if ".m3u8" in u.lower() else 1)
    return urls


def lulu_master_fallback_url(master_url: str) -> str:
    stripped = _LANG_URLSET_RE.sub(",", master_url or "", count=1)
    return stripped if stripped != master_url else ""


def parse_lulu_master_variants(
    text: str,
    master_url: str,
    preferred_quality: Optional[str] = None,
) -> Tuple[str, str, Dict[str, str], List[Dict[str, str]]]:
    variants, subtitles = parse_hls_master(text, master_url)
    if not variants:
        return master_url, preferred_quality or "HD", {}, subtitles
    chosen = select_hls_variant(variants, preferred_quality=preferred_quality)
    qualities_map = variants_to_quality_map(variants)
    assert chosen is not None
    return chosen.url, chosen.label, qualities_map, subtitles


class LulustreamExtractor(ExtractorPlugin):
    id = "lulustream"
    name = "Lulustream"
    version = "1.1.0"
    domains = LULU_DOMAINS

    def matches(self, url: str) -> bool:
        return is_lulu_url(url)

    async def extract(
        self,
        url: str,
        referer: Optional[str] = None,
        preferred_quality: Optional[str] = None,
    ) -> Optional[ExtractorResult]:
        try:
            headers = self.get_headers(url)
            headers.setdefault("Accept-Language", LULU_DEFAULT_ACCEPT_LANGUAGE)
            async with self.create_async_client(headers=headers, timeout=15.0) as client:
                resp = await client.get(url)
                if resp.status_code in (404, 410):
                    raise MediaUnavailableError(hoster="Lulustream", url=url)
                if resp.status_code != 200:
                    return None
                urls = parse_lulu_sources(resp.text)
                if not urls:
                    if is_lulu_unavailable_page(resp.text):
                        raise MediaUnavailableError(hoster="Lulustream", url=url)
                    return None
                final_url = str(getattr(resp, "url", "") or "")
                cdn_headers = effective_embed_headers(
                    url,
                    final_url,
                    accept_language=headers.get("Accept-Language"),
                )
                video_url, chosen_quality, qualities_map, subtitles = urls[0], preferred_quality or "HD", {}, []
                if ".m3u8" in video_url.lower():
                    master = await client.get(video_url, headers=cdn_headers)
                    fallback = lulu_master_fallback_url(video_url) if master.status_code == 404 else ""
                    if fallback:
                        retry = await client.get(fallback, headers=cdn_headers)
                        if retry.status_code == 200:
                            master, video_url = retry, fallback
                    if master.status_code != 200:
                        logger.warning("Lulustream master HTTP %s for %s", master.status_code, url)
                        return None
                    video_url, chosen_quality, qualities_map, subtitles = parse_lulu_master_variants(
                        master.text, video_url, preferred_quality=preferred_quality
                    )
                    for track in subtitles:
                        track["headers"] = dict(cdn_headers)
            return ExtractorResult(
                video_url=video_url,
                server_name="Lulustream",
                quality=chosen_quality,
                qualities=qualities_map or {chosen_quality: video_url},
                headers=cdn_headers,
                subtitles=subtitles,
            )
        except Exception as e:
            if isinstance(e, MediaUnavailableError) or e.__class__.__name__ == "VerificationRequired":
                raise
            logger.debug("Lulustream extraction failed for %s: %s", url, e)
            return None

    def is_cdn_url(self, url: str) -> bool:
        return is_lulu_cdn_url(url)

    def get_stream_headers(self, url: str) -> Dict[str, str]:
        if is_lulu_cdn_url(url) or is_lulu_url(url):
            return {
                "Referer": "https://lulustream.com/",
                "Origin": "https://lulustream.com",
                "Accept-Language": LULU_DEFAULT_ACCEPT_LANGUAGE,
            }
        return {}


Plugin = LulustreamExtractor


def create_plugin(ctx=None):
    return LulustreamExtractor(ctx=ctx)
