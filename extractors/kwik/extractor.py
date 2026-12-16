from animelab.services.network.http import VerificationRequired
import logging
from typing import Optional

from animelab.sdk import ExtractorPlugin, ExtractorResult
from animelab.services.sources.animepahe import animepahe_service

logger = logging.getLogger(__name__)

class KwikExtractor(ExtractorPlugin):
    name = "Kwik"
    domains = [
        "kwik.cx",
        "kwik.si",
        "kwik.sh",
        "kwik.link",
        "pahe.win",
        "owocdn.top",
        "uwucdn.top",
        "nextcdn.org",
    ]

    def get_default_referer(self, url: str) -> Optional[str]:
        return animepahe_service.kwik_headers_for_url(url)["Referer"]

    def get_headers(self, url: str):
        headers = super().get_headers(url)
        headers.update(animepahe_service.kwik_headers_for_url(url))
        return headers

    async def extract(
        self,
        url: str,
        referer: Optional[str] = None,
        preferred_quality: Optional[str] = None,
    ) -> Optional[ExtractorResult]:
        try:
            direct_stream = await animepahe_service.extract_kwik_stream(url)
            if not direct_stream:
                return None

            return ExtractorResult(
                video_url=direct_stream,
                server_name="Kwik",
                quality=preferred_quality or "HD",
                qualities={"HD": direct_stream},
                headers=animepahe_service.kwik_headers_for_url(url),
            )
        except VerificationRequired:
            raise
        except Exception as e:
            logger.debug("Erreur extraction Kwik pour %s: %s", url, e)
            return None


Plugin = KwikExtractor


def create_plugin(ctx=None):
    return KwikExtractor(ctx=ctx)
