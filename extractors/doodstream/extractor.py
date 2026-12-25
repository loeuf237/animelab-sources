from animelab.services.network.http import VerificationRequired
import logging
import random
import re
import string
import time
from typing import Optional
from urllib.parse import urlparse

from animelab.sdk import ExtractorPlugin, ExtractorResult

logger = logging.getLogger(__name__)


class DoodstreamExtractor(ExtractorPlugin):
    id = "doodstream"
    name = "Doodstream"
    version = "1.1.0"
    domains = [
        "doodstream.com",
        "dood.to",
        "dood.so",
        "dood.cx",
        "dood.la",
        "dood.watch",
        "dood.ws",
        "dood.re",
        "dood.pm",
        "dood.li",
        "dood.wf",
        "dood.yt",
        "dood.sh",
        "d000d.com",
        "d0000d.com",
        "ds2play",
        "ds2video.com",
        "doods.pro",
        "playmogo.com",
        "trakx.lol",
    ]

    def matches(self, url: str) -> bool:
        if not url:
            return False
        low = url.lower()
        if "trakx.lol" in low:
            return "/dood" in low or "/doood" in low
        return super().matches(url)

    def get_default_referer(self, url: str) -> Optional[str]:
        try:
            parsed = urlparse(url)
            if parsed.scheme and parsed.netloc:
                return f"{parsed.scheme}://{parsed.netloc}/"
        except VerificationRequired:
            raise
        except Exception:
            pass
        return "https://dood.to/"

    async def extract(
        self,
        url: str,
        referer: Optional[str] = None,
        preferred_quality: Optional[str] = None,
    ) -> Optional[ExtractorResult]:
        try:
            ref = referer or self.get_default_referer(url)
            headers = self.get_headers(url)
            if ref:
                headers["Referer"] = ref

            parsed = urlparse(url)
            host = parsed.netloc or "dood.to"

            async with self.create_async_client(headers=headers, timeout=12.0) as client:
                resp = await client.get(url)
                if resp.status_code != 200:
                    return None

                final_url = str(getattr(resp, "url", "") or url)
                active_host = urlparse(final_url).netloc or host

                html = resp.text
                md5_match = re.search(r"/(pass_md5/[^\"'/\s]+)", html)
                if not md5_match:
                    return None

                pass_md5_path = md5_match.group(1)
                pass_md5_url = f"https://{active_host}/{pass_md5_path}"

                md5_headers = {"Referer": final_url, "User-Agent": headers.get("User-Agent", "")}
                md5_resp = await client.get(pass_md5_url, headers=md5_headers)
                if md5_resp.status_code != 200 or not md5_resp.text:
                    return None

                base_video_url = md5_resp.text.strip()
                rand_str = "".join(random.choices(string.ascii_letters + string.digits, k=10))
                now_ts = int(time.time() * 1000)

                direct_video_url = f"{base_video_url}{rand_str}?token={pass_md5_path.split('/')[-1]}&expiry={now_ts}"

                return ExtractorResult(
                    video_url=direct_video_url,
                    server_name="Doodstream",
                    quality="HD",
                    qualities={"HD": direct_video_url},
                    headers={"Referer": f"https://{active_host}/"},
                )
        except VerificationRequired:
            raise
        except Exception as e:
            logger.debug("Erreur extraction Doodstream pour %s: %s", url, e)
            return None


Plugin = DoodstreamExtractor


def create_plugin(ctx=None):
    return DoodstreamExtractor(ctx=ctx)
