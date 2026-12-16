from animelab.services.network.http import VerificationRequired
import logging
import re
from typing import Optional

import urllib.parse

from animelab.sdk import ExtractorPlugin, ExtractorResult

logger = logging.getLogger(__name__)

class UqloadExtractor(ExtractorPlugin):
    name = "Uqload"
    domains = ["uqload.is", "uqload.to", "uqload.com", "uqload.co", "uqload.ws", "uqload.net", "uqload.vc", "uqload.bz", "uqload.cx"]

    def get_default_referer(self, url: str) -> Optional[str]:
        parsed = urllib.parse.urlparse(url or "")
        if parsed.scheme in ("http", "https") and parsed.netloc and "uqload" in parsed.netloc.lower():
            return f"{parsed.scheme}://{parsed.netloc}/"
        return "https://uqload.is/"

    async def extract(
        self,
        url: str,
        referer: Optional[str] = None,
        preferred_quality: Optional[str] = None,
    ) -> Optional[ExtractorResult]:
        try:
            default_ref = self.get_default_referer(url) or "https://uqload.is/"
            ref = referer or default_ref
            headers = self.get_headers(url)
            if ref:
                headers["Referer"] = ref

            async with self.create_async_client(headers=headers, timeout=10.0) as client:
                resp = await client.get(url)
                if resp.status_code != 200:
                    return None

                text = resp.text
                m = re.search(r'sources:\s*\[\s*["\']([^"\']+)["\']', text) or re.search(
                    r'<source[^>]*src=["\']([^"\']+)["\']', text
                )
                if not m:
                    return None

                direct_mp4 = m.group(1)
                if direct_mp4.startswith("//"):
                    direct_mp4 = "https:" + direct_mp4

                file_size = -1
                try:
                    head_resp = await client.head(direct_mp4, headers={"Referer": default_ref}, timeout=5.0)
                    cl = head_resp.headers.get("Content-Length")
                    if cl and cl.isdigit():
                        file_size = int(cl)
                except VerificationRequired:
                    raise
                except Exception:
                    pass

                return ExtractorResult(
                    video_url=direct_mp4,
                    server_name="Uqload",
                    quality="HD",
                    qualities={"HD": direct_mp4},
                    headers={"Referer": default_ref},
                    size=file_size,
                )
        except VerificationRequired:
            raise
        except Exception as e:
            logger.debug("Erreur extraction Uqload pour %s: %s", url, e)
            return None


Plugin = UqloadExtractor


def create_plugin(ctx=None):
    return UqloadExtractor(ctx=ctx)
