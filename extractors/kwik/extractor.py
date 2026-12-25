from animelab.services.network.http import VerificationRequired
import logging
from typing import Dict, Optional
from urllib.parse import urlparse

from animelab.sdk import ExtractorPlugin, ExtractorResult

logger = logging.getLogger(__name__)


def _animepahe_plugin():
    try:
        from animelab.services.sources.plugins import native_plugin_manager

        return native_plugin_manager.get_source_by_id("animepahe")
    except Exception:
        return None


def _default_kwik_headers(url: str) -> Dict[str, str]:
    plugin = _animepahe_plugin()
    if plugin is not None and hasattr(plugin, "kwik_headers_for_url"):
        return dict(plugin.kwik_headers_for_url(url))
    parsed = urlparse(url or "")
    origin = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else "https://kwik.cx"
    return {"Referer": origin + "/", "Origin": origin}


class KwikExtractor(ExtractorPlugin):
    name = "Kwik"
    domains = [
        "kwik.cx",
        "kwik.si",
        "kwik.sh",
        "kwik.link",
        "kwik.top",
        "pahe.win",
        "owocdn.top",
        "uwucdn.top",
        "nextcdn.org",
        "kwikcdn.com",
    ]

    def get_default_referer(self, url: str) -> Optional[str]:
        return _default_kwik_headers(url).get("Referer")

    def get_headers(self, url: str):
        headers = super().get_headers(url)
        headers.update(_default_kwik_headers(url))
        return headers

    def get_stream_headers(self, url: str) -> Dict[str, str]:
        return _default_kwik_headers(url)

    def is_cdn_url(self, url: str) -> bool:
        host = (urlparse(url or "").hostname or "").lower()
        return bool(host) and any(host == d or host.endswith("." + d) for d in self.domains)

    async def extract(
        self,
        url: str,
        referer: Optional[str] = None,
        preferred_quality: Optional[str] = None,
    ) -> Optional[ExtractorResult]:
        try:
            plugin = _animepahe_plugin()
            if plugin is None or not hasattr(plugin, "extract_kwik_stream"):
                return None
            direct_stream = await plugin.extract_kwik_stream(url)
            if not direct_stream:
                return None

            return ExtractorResult(
                video_url=direct_stream,
                server_name="Kwik",
                quality=preferred_quality or "HD",
                qualities={"HD": direct_stream},
                headers=_default_kwik_headers(url),
            )
        except VerificationRequired:
            raise
        except Exception as e:
            logger.debug("Erreur extraction Kwik pour %s: %s", url, e)
            return None


Plugin = KwikExtractor


def create_plugin(ctx=None):
    return KwikExtractor(ctx=ctx)
