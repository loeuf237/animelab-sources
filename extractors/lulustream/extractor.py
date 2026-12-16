import logging
import re
from typing import Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

from animelab.sdk import ExtractorPlugin, ExtractorResult
from animelab.services.network.http import source_http
from animelab.services.extractors.unpacking import try_unpack

logger = logging.getLogger(__name__)

LULU_HOST_HINTS = ("lulustream.", "luluvdo.", "luluvid.", "lulu.st", "lplaygo.", "luplaylu.")
# Embed hosts plus the CDNs serving the HLS segments (allow-listed for proxying).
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


def is_lulu_url(url: str) -> bool:
    host = (urlparse(url or "").hostname or "").lower()
    return bool(host) and any(h in host + "." or h in host for h in LULU_HOST_HINTS)


def is_lulu_cdn_url(url: str) -> bool:
    host = (urlparse(url or "").hostname or "").lower()
    return bool(host) and any(host == s or host.endswith("." + s) for s in _LULU_CDN_SUFFIXES)


def effective_embed_headers(embed_url: str, final_url: str = "") -> Dict[str, str]:
    """Return Referer + exact User-Agent used when fetching the embed page.

    Lulustream binds the CDN token ``t=`` to the User-Agent that requested the
    embed page. If ``lplaygo.com`` redirects to ``luplaylu.com`` which carries a
    WebView-captured User-Agent, CDN requests to ``*.tnmr.org`` must send that
    same User-Agent or nginx replies HTTP 403.
    """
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
    return {"Referer": origin, "User-Agent": ua}


def lulu_cdn_headers(referer: str = "") -> Dict[str, str]:
    """Best-effort headers for proxying Lulustream CDN URLs in playback routes."""
    for host in ("luplaylu.com", "lplaygo.com", "lulustream.com", "luluvdo.com"):
        try:
            state = source_http.state(f"https://{host}/")
            ua = source_http._effective_user_agent(state)
            if ua:
                return {"Referer": referer or f"https://{host}/", "User-Agent": ua}
        except Exception:
            continue
    return {"Referer": referer or "https://lplaygo.com/"}


def parse_lulu_sources(html: str) -> List[str]:
    """Return stream URLs found in a Lulustream embed page (packed JWPlayer setup)."""
    source = try_unpack(html or "")
    urls: List[str] = []
    for text in (source, html or ""):
        for m in _FILE_RE.finditer(text):
            u = m.group(1).replace("\\u0026", "&").replace("\\/", "/").replace("&amp;", "&")
            if u.startswith("//"):
                u = "https:" + u
            if u.startswith("http") and u not in urls:
                urls.append(u)
    # Prefer HLS masters over plain files
    urls.sort(key=lambda u: 0 if ".m3u8" in u.lower() else 1)
    return urls


_ATTR_RE = re.compile(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)')


def _attrs(line: str) -> Dict[str, str]:
    return {k: v.strip('"') for k, v in _ATTR_RE.findall(line.split(":", 1)[1])}


def parse_lulu_master(text: str, master_url: str) -> Tuple[str, List[Dict[str, str]]]:
    """Split a Lulustream HLS master into (muxed video variant URL, subtitle tracks).

    The master lists French subtitles as a separate rendition, which the native
    downloader and the in-app player cannot consume as part of the video. The
    variant itself already carries video + audio, so play/download that and hand
    the subtitle rendition over as a regular subtitle track instead.
    """
    variants: List[Tuple[int, str]] = []
    subtitles: List[Dict[str, str]] = []
    lines = [l.strip() for l in (text or "").splitlines()]
    for index, line in enumerate(lines):
        if line.startswith("#EXT-X-MEDIA:"):
            attrs = _attrs(line)
            if attrs.get("TYPE") == "SUBTITLES" and attrs.get("URI"):
                subtitles.append({
                    "url": urljoin(master_url, attrs["URI"]),
                    "label": attrs.get("NAME") or "Sous-titres",
                    "lang": attrs.get("LANGUAGE") or "und",
                    "default": attrs.get("DEFAULT") == "YES",
                })
        elif line.startswith("#EXT-X-STREAM-INF:"):
            attrs = _attrs(line)
            uri = next((l for l in lines[index + 1:] if l and not l.startswith("#")), "")
            if uri:
                variants.append((int(attrs.get("BANDWIDTH") or 0), urljoin(master_url, uri)))
    if not variants:
        return master_url, subtitles  # already a media playlist
    return max(variants, key=lambda v: v[0])[1], subtitles


class LulustreamExtractor(ExtractorPlugin):
    name = "Lulustream"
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
            async with self.create_async_client(headers=headers, timeout=15.0) as client:
                resp = await client.get(url)
                if resp.status_code != 200:
                    return None
                urls = parse_lulu_sources(resp.text)
                if not urls:
                    return None
                cdn_headers = effective_embed_headers(url, str(getattr(resp, "url", "") or ""))
                video_url, subtitles = urls[0], []
                if ".m3u8" in video_url.lower():
                    master = await client.get(video_url, headers=cdn_headers)
                    if master.status_code != 200:
                        logger.warning("Lulustream master HTTP %s for %s", master.status_code, url)
                        return None
                    video_url, subtitles = parse_lulu_master(master.text, video_url)
                    for track in subtitles:
                        track["headers"] = dict(cdn_headers)
            return ExtractorResult(
                video_url=video_url,
                server_name="Lulustream",
                quality=preferred_quality or "HD",
                qualities={"HD": video_url},
                headers=cdn_headers,
                subtitles=subtitles,
            )
        except Exception as e:
            if e.__class__.__name__ == "VerificationRequired":
                raise
            logger.debug("Lulustream extraction failed for %s: %s", url, e)
            return None


Plugin = LulustreamExtractor


def create_plugin(ctx=None):
    return LulustreamExtractor(ctx=ctx)
