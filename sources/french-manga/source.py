from animelab.services.network.http import source_http, VerificationRequired
import asyncio
from animelab.services.app.background import spawn
import json
import logging
import os
import re
import time
from typing import Any, List, Optional, Dict
from urllib.parse import urljoin, parse_qs, urlparse

import httpx
from bs4 import BeautifulSoup

from animelab.core.config import settings
from animelab.models.anime import AnimeResult, AnimeDetail, Episode
from animelab.services.network.proxy import proxy_service
from animelab.services.extractors.unpacking import try_unpack
from animelab.services.subtitles.service import normalize_subtitles
from animelab.security.policy import is_safe_url
from animelab.services.media.hls import (
    parse_hls_master,
    parse_hls_master_full,
    resolve_hls_uri,
    select_hls_variant,
    variants_to_quality_map,
)

LULU_DEFAULT_ACCEPT_LANGUAGE = "fr-FR,fr;q=0.9,en;q=0.7"
_LULU_HOST_HINTS = ("lulustream.", "luluvdo.", "luluvid.", "lulu.st", "lplaygo.", "luplaylu.")
_LULU_FILE_RE = re.compile(r"""file\s*:\s*["']([^"']+\.(?:m3u8|mp4)[^"']*)["']""", re.IGNORECASE)
_LULU_LANG_URLSET_RE = re.compile(r",lang/[a-z]{2,3}/[^/,]+,")


def is_lulu_url(url: str) -> bool:
    host = (urlparse(url or "").hostname or "").lower()
    return bool(host) and any(h in host + "." or h in host for h in _LULU_HOST_HINTS)


def effective_embed_headers(embed_url: str, final_url: str = "", accept_language: Optional[str] = None) -> Dict[str, str]:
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
        for m in _LULU_FILE_RE.finditer(text):
            u = m.group(1).replace("\\u0026", "&").replace("\\/", "/").replace("&amp;", "&")
            if u.startswith("//"):
                u = "https:" + u
            if u.startswith("http") and u not in urls:
                urls.append(u)
    urls.sort(key=lambda u: 0 if ".m3u8" in u.lower() else 1)
    return urls


def lulu_master_fallback_url(master_url: str) -> str:
    stripped = _LULU_LANG_URLSET_RE.sub(",", master_url or "", count=1)
    return stripped if stripped != master_url else ""


def parse_lulu_master_variants(
    text: str,
    master_url: str,
    preferred_quality: Optional[str] = None,
):
    variants, subtitles = parse_hls_master(text, master_url)
    if not variants:
        return master_url, preferred_quality or "HD", {}, subtitles
    chosen = select_hls_variant(variants, preferred_quality=preferred_quality)
    qualities_map = variants_to_quality_map(variants)
    assert chosen is not None
    return chosen.url, chosen.label, qualities_map, subtitles

logger = logging.getLogger("animelab.scraping")

NEWSID_PATTERN = re.compile(r"newsid=(\d+)")
JS_ARRAY_PATTERN = re.compile(r"var\s+(defined_\w+)\s*=\s*\[([^\]]+)\]", re.IGNORECASE)
VIDZY_URL_PATTERN = re.compile(r"(https?://(?:vidzy\.[a-z0-9]+|luluvdo\.[a-z0-9]+|lulustream\.[a-z0-9]+|lplaygo\.[a-z0-9]+|luplaylu\.[a-z0-9]+)[^\"'\s]+)", re.IGNORECASE)
CLEAN_TITLE_PATTERN = re.compile(r"(?i)\s*\((VF|VOSTFR|VF\+VOSTFR|VF\s*/\s*VOSTFR|VOST|UNCUT)\)")

class ScrapingService:
    def __init__(self, *, lazy: bool = False):
        self.base_url = os.getenv("ANIMAN_BASE_URL", "https://w16.french-manga.net")
        self.latest_cache: List[AnimeResult] = []
        self.last_cache_time: float = 0.0
        self.is_refreshing: bool = False
        self._cache_loaded: bool = False
        self._episode_players: Dict[str, List[str]] = {}
        if not lazy:
            self._load_persistent_cache()

    def _ensure_persistent_cache_loaded(self):
        if getattr(self, "_cache_loaded", True):
            return
        self._load_persistent_cache()

    def _load_persistent_cache(self):
        self._cache_loaded = True
        try:
            cache_file = settings.CACHE_DIR / "latest_french_manga.json"
            if cache_file.exists():
                with open(cache_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    self.latest_cache = [AnimeResult(**item) for item in data.get("items", [])]
                    self.last_cache_time = float(data.get("timestamp", 0))
                    logger.info("Disk cache loaded (french-manga: %d animes)", len(self.latest_cache))
        except Exception as e:
            logger.warning("Error loading disk cache french-manga: %s", e)

    def _save_persistent_cache(self):
        try:
            settings.CACHE_DIR.mkdir(parents=True, exist_ok=True)
            cache_file = settings.CACHE_DIR / "latest_french_manga.json"
            tmp_file = cache_file.with_suffix(".tmp")
            data = {
                "timestamp": self.last_cache_time,
                "items": [item.model_dump() for item in self.latest_cache]
            }
            with open(tmp_file, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            tmp_file.replace(cache_file)
        except Exception as e:
            logger.warning("Error saving disk cache french-manga: %s", e)

    def _get_client(self, follow_redirects: bool = True, timeout: Optional[float] = None) -> httpx.Client:
        return source_http.client(
            headers={"Referer": self.base_url + "/", "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                     "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.7"},
            timeout=timeout or settings.READ_TIMEOUT, follow_redirects=follow_redirects,
        )

    def _get_async_client(self, follow_redirects: bool = True, timeout: Optional[float] = None) -> httpx.AsyncClient:
        return source_http.async_client(
            headers={"Referer": self.base_url + "/", "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                     "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.7"},
            timeout=timeout or settings.READ_TIMEOUT, follow_redirects=follow_redirects,
        )

    # -------------------------------------------------------------------------
    # Dernières sorties & Cache
    # -------------------------------------------------------------------------

    async def get_latest_releases(self) -> List[AnimeResult]:
        self._ensure_persistent_cache_loaded()
        state = source_http.state(self.base_url)
        if state.blocked_url:
            blocked = state.blocked_url
            self.last_cache_time = 0
            raise VerificationRequired(blocked)
        if not self.latest_cache or time.time() - self.last_cache_time > 15 * 60:
            task = getattr(self, "_refresh_task", None)
            if task is None or task.done():
                self._refresh_task = task = spawn(self._safe_refresh_cache(), name="refresh-cache")
            # Keep the refresh alive if a caller times out, and share it with other callers.
            try:
                await asyncio.shield(task)
            except VerificationRequired:
                raise
            except Exception as exc:
                if not self.latest_cache:
                    raise
                logger.warning("Serving cached releases after transient failure (french-manga): %s", exc)
        return list(self.latest_cache)

    async def _safe_refresh_cache(self):
        self.is_refreshing = True
        try:
            await self.refresh_cache()
        finally:
            self.is_refreshing = False

    async def refresh_cache(self):
        try:
            logger.info("Loading latest releases from %s", self.base_url)
            async with self._get_async_client() as client:
                resp = await client.get(self.base_url)
                resp.raise_for_status()
                if resp.status_code == 200:
                    results = self.parse_search_results(resp.text)
                    if results:
                        self.latest_cache = results
                        self.last_cache_time = time.time()
                        self._save_persistent_cache()
                        logger.info("Cache updated (french-manga: %d animes)", len(self.latest_cache))
        except VerificationRequired:
            raise
        except Exception as e:
            logger.error("Error updating french-manga cache: %s", e)
            raise

    # -------------------------------------------------------------------------
    # Recherche
    # -------------------------------------------------------------------------

    async def search_anime(self, query: str) -> List[AnimeResult]:
        logger.info("Searching anime: '%s'", query)
        results: List[AnimeResult] = []

        try:
            search_url = f"{self.base_url}/engine/ajax/search.php"
            async with self._get_async_client() as client:
                resp = await client.post(
                    search_url,
                    data={"query": query, "page": "1"},
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                    retry_safe=True,  # Read-only search; replaying it does not change website state.
                )
                if resp.status_code == 200:
                    results = self.parse_search_results(resp.text)

            if not results:
                results = await self.search_via_listing(query)
        except VerificationRequired:
            raise
        except Exception as e:
            logger.error("Error searching french-manga: %s", e)
            results = await self.search_via_listing(query)

        logger.info("Found %d result(s) for '%s'", len(results), query)
        return results

    async def search_via_listing(self, query: str) -> List[AnimeResult]:
        results: List[AnimeResult] = []
        lower_q = query.lower()

        try:
            async with self._get_async_client() as client:
                for page in range(1, 6):
                    url = (
                        f"{self.base_url}/manga-streaming-1/"
                        if page == 1
                        else f"{self.base_url}/index.php?cstart={page}&do=cat&category=manga-streaming-1"
                    )
                    resp = await client.get(url)
                    if resp.status_code == 200:
                        page_results = self.parse_search_results(resp.text)
                        for r in page_results:
                            if lower_q in r.title.lower():
                                results.append(r)
                    if len(results) >= 20:
                        break
        except VerificationRequired:
            raise
        except Exception as e:
            logger.error("Error in fallback listing: %s", e)

        return results

    def parse_search_results(self, html: str) -> List[AnimeResult]:
        soup = BeautifulSoup(html, "html.parser")
        results: List[AnimeResult] = []

        articles = soup.select(".short, .mov, .shortstory, .short-story, article, .anime-card, .movie-item, .story-item, .search-item")
        if not articles:
            links = soup.select("a[href*=newsid]")
            articles = []
            for l in links:
                p = l.parent
                if p and p.parent:
                    articles.append(p.parent)

        seen_urls = set()
        for article in articles:
            try:
                res = self.parse_anime_card(article)
                if res and res.title and res.url and res.url not in seen_urls:
                    seen_urls.add(res.url)
                    results.append(res)
            except Exception as e:
                logger.debug("Error parsing anime card: %s", e)

        return self.unify_animes(results)

    def unify_animes(self, results: List[AnimeResult]) -> List[AnimeResult]:
        """
        Regroupe et unifie les résultats de French-Manga qui partagent le même titre
        (ex: fiches VF et VOSTFR séparées) en une seule entrée avec identifiants fusionnés.
        """
        if not results:
            return []

        groups: Dict[str, List[AnimeResult]] = {}
        for item in results:
            clean_key = CLEAN_TITLE_PATTERN.sub("", item.title).strip().lower()
            if not clean_key:
                clean_key = item.title.strip().lower()
            groups.setdefault(clean_key, []).append(item)

        unified: List[AnimeResult] = []
        for clean_key, items in groups.items():
            if len(items) == 1:
                unified.append(items[0])
                continue

            primary = items[0]
            base_title = CLEAN_TITLE_PATTERN.sub("", primary.title).strip()

            all_versions: List[str] = []
            for it in items:
                v_match = CLEAN_TITLE_PATTERN.search(it.title)
                if v_match:
                    v_text = v_match.group(1).upper()
                    for part in re.split(r"[+/]", v_text):
                        p = part.strip()
                        if p and p not in all_versions:
                            all_versions.append(p)
                elif it.version:
                    v_text = it.version.upper()
                    for part in re.split(r"[+/]", v_text):
                        p = part.strip()
                        if p and p not in all_versions:
                            all_versions.append(p)

            all_ids: List[str] = []
            for it in items:
                if it.id and it.id not in all_ids:
                    all_ids.append(it.id)

            merged_version = "+".join(all_versions) if all_versions else primary.version
            display_title = f"{base_title} ({merged_version})" if merged_version else base_title

            merged_url = primary.url
            if len(all_ids) > 1:
                sep = "&" if "?" in merged_url else "?"
                merged_url = f"{merged_url}{sep}merged_ids={','.join(all_ids)}"

            unified.append(
                AnimeResult(
                    id=",".join(all_ids) if all_ids else primary.id,
                    title=display_title,
                    imageUrl=primary.imageUrl,
                    url=merged_url,
                    version=merged_version,
                    type=primary.type,
                    episodeInfo=primary.episodeInfo,
                    source=primary.source,
                )
            )

        return unified

    def parse_anime_card(self, card) -> Optional[AnimeResult]:
        url, title, image_url, version, anime_type, episode_info, anime_id = "", "", "", "", "Anime", "", ""

        classes = card.get("class", [])
        if "search-item" in classes or card.get("onclick"):
            onclick = card.get("onclick", "")
            m = re.search(r"location\.href\s*=\s*['\"]([^'\"]+)['\"]", onclick)
            if m:
                url = m.group(1)
                if url.startswith("/"):
                    url = urljoin(self.base_url, url)
            else:
                return None

            title_el = card.select_one(".search-title")
            if title_el:
                title = title_el.get_text().strip()

            img = card.select_one(".search-poster img")
            if img:
                image_url = img.get("src", "")
                if not image_url.startswith("http"):
                    image_url = urljoin(self.base_url, image_url)
        else:
            link = card.select_one("a[href*=newsid]")
            if not link:
                link = card.select_one("a[href$='.html']:not([href*=xfsearch]):not([href*=do=search])")
            if not link:
                return None

            url = link.get("href", "")
            if not url or "xfsearch" in url or "do=search" in url:
                return None
            if not url.startswith("http"):
                url = urljoin(self.base_url, url)

            title_el = card.select_one("h2, h3, h4, .title, .movie-title, .short-title")
            if title_el:
                title = title_el.get_text().strip()
            else:
                title = link.get("title", "").strip() or link.get_text().strip()

            img = card.select_one("img[src]")
            if img:
                image_url = img.get("src", "") or img.get("data-src", "")
                if image_url and not image_url.startswith("http"):
                    image_url = urljoin(self.base_url, image_url)

            ver_el = card.select_one("a[href*=version-serie], .version, .quality")
            if ver_el:
                version = ver_el.get_text().strip()

            type_el = card.select_one("a[href*='xf=Film'], a[href*='xf=Anime']")
            if type_el:
                anime_type = type_el.get_text().strip()

        if not title or len(title) < 2:
            return None

        m_newsid = NEWSID_PATTERN.search(url)
        if m_newsid:
            anime_id = m_newsid.group(1)
        else:
            m_id = re.search(r"/(\d+)-", url)
            anime_id = m_id.group(1) if m_id else str(hash(url))[:8]

        return AnimeResult(
            id=anime_id,
            title=title,
            imageUrl=image_url,
            url=url,
            version=version,
            type=anime_type,
            episodeInfo=episode_info,
            source="french-manga",
        )

    # -------------------------------------------------------------------------
    # Détail d'un animé
    # -------------------------------------------------------------------------

    async def get_anime_detail(self, anime_url: str) -> Optional[AnimeDetail]:
        if not is_safe_url(anime_url):
            logger.warning("[french-manga] SSRF blocked for URL: %s", anime_url)
            return None
        logger.info("Loading anime details: %s", anime_url)
        try:
            async with self._get_async_client() as client:
                resp = await client.get(anime_url)
                if resp.status_code != 200:
                    return None

                soup = BeautifulSoup(resp.text, "html.parser")
                title_el = soup.select_one("h1, .full-title, .movie-title, #news-title")
                title = title_el.get_text().strip() if title_el else (soup.title.string.split("|")[0].strip() if soup.title else "")

                poster_img = soup.select_one(
                    ".dvd-thumbnail, .fposter img, #dvdPosterImage, .fstory img, .full-story img, "
                    ".movie-poster img, .poster img, .short-img img, img[src*='uploads/posts']"
                )
                image_url = ""
                if poster_img:
                    image_url = poster_img.get("src", "") or poster_img.get("data-src", "")
                    if image_url and not image_url.startswith("http"):
                        image_url = urljoin(self.base_url, image_url)

                synopsis = ""
                syn_el = soup.select_one(".full-story .full-text, .fstory .ftext, .movie-description, .story-text, .fdesc")
                if syn_el:
                    synopsis = syn_el.get_text().strip()
                else:
                    paras = soup.select(".full-story p, .fstory p, #dle-content p")
                    parts = [p.get_text().strip() for p in paras if len(p.get_text().strip()) > 50 and "Genre" not in p.text and "Studio" not in p.text]
                    synopsis = " ".join(parts).strip()

                original_title = None
                studio = None
                all_text = soup.select(".full-story li, .fstory li, .movie-info li, .finfo li, .full-story span, .fstory span")
                for el in all_text:
                    t = el.get_text()
                    if "Titre Original" in t:
                        original_title = t.split(":")[-1].strip()
                    if "Studio" in t:
                        studio = t.split(":")[-1].strip()

                genres = list(dict.fromkeys(g.get_text().strip() for g in soup.select("a[href*=manga_genre]") if g.get_text().strip()))
                directors = list(dict.fromkeys(d.get_text().strip() for d in soup.select("a[href*=director]") if d.get_text().strip()))
                actors = list(dict.fromkeys(a.get_text().strip() for a in soup.select("a[href*=actors]") if a.get_text().strip()))

                version_el = soup.select_one("a[href*=version-serie]")
                version = version_el.get_text().strip() if version_el else ""

                # Récupération des identifiants (simple ou fusionnés via merged_ids)
                news_ids: List[str] = []
                try:
                    parsed_u = urlparse(anime_url)
                    q_params = parse_qs(parsed_u.query)
                    if "merged_ids" in q_params and q_params["merged_ids"]:
                        raw_ids = q_params["merged_ids"][0]
                        news_ids = [nid.strip() for nid in raw_ids.split(",") if nid.strip()]
                except VerificationRequired:
                    raise
                except Exception as e:
                    logger.debug("Error parsing merged_ids from URL: %s", e)

                if not news_ids:
                    nid = self.extract_news_id(anime_url, soup)
                    if nid:
                        news_ids = [nid]

                episodes: List[Episode] = []

                if news_ids:
                    async def fetch_episodes_for_id(nid: str) -> List[Episode]:
                        try:
                            api_url = f"{self.base_url}/engine/ajax/manga_episodes_api.php?id={nid}"
                            api_resp = await client.get(api_url, headers={"Referer": anime_url})
                            if api_resp.status_code == 200:
                                return self.parse_episodes_from_json(api_resp.text)
                        except VerificationRequired:
                            raise
                        except Exception as e:
                            logger.warning("Episodes API failed for newsid=%s: %s", nid, e)
                        return []

                    api_results = await asyncio.gather(*[fetch_episodes_for_id(nid) for nid in news_ids])
                    seen_ep_keys = set()
                    for ep_list in api_results:
                        for ep in ep_list:
                            key = (ep.number, ep.version.upper())
                            if key not in seen_ep_keys:
                                seen_ep_keys.add(key)
                                episodes.append(ep)

                if not episodes:
                    episodes = self.parse_episodes_from_dom(soup)

                # Tri des épisodes (par numéro croissant puis VOSTFR/VF)
                episodes.sort(key=lambda x: (x.number, 0 if "VOSTFR" in x.version.upper() else 1))

                # Détermination intelligente de la version globale
                has_vf = any("VF" in ep.version.upper() for ep in episodes)
                has_vostfr = any("VOSTFR" in ep.version.upper() for ep in episodes)
                if has_vf and has_vostfr:
                    version = "VF + VOSTFR"
                elif has_vf:
                    version = "VF"
                elif has_vostfr:
                    version = "VOSTFR"

                return AnimeDetail(
                    title=title,
                    originalTitle=original_title,
                    synopsis=synopsis,
                    imageUrl=image_url,
                    version=version,
                    studio=studio,
                    url=anime_url,
                    genres=genres,
                    directors=directors,
                    actors=actors,
                    episodes=episodes,
                    source="french-manga",
                )
        except VerificationRequired:
            raise
        except Exception as e:
            logger.error("Error loading french-manga anime: %s", e)
            return None

    def extract_news_id(self, url: str, soup: BeautifulSoup) -> str:
        m = NEWSID_PATTERN.search(url)
        if m:
            return m.group(1)
        m2 = re.search(r"/(\d+)-", url)
        if m2:
            return m2.group(1)

        canon = soup.select_one("link[rel=canonical]")
        if canon and canon.get("href"):
            c_url = canon["href"]
            mc = NEWSID_PATTERN.search(c_url)
            if mc:
                return mc.group(1)
            mc2 = re.search(r"/(\d+)-", c_url)
            if mc2:
                return mc2.group(1)
        return ""

    def parse_episodes_from_json(self, json_str: str) -> List[Episode]:
        episodes: List[Episode] = []
        try:
            data = json.loads(json_str)
            for v_key in ["vf", "vostfr"]:
                v_node = data.get(v_key)
                if not isinstance(v_node, dict):
                    continue

                display_version = v_key.upper()
                for ep_str, players in v_node.items():
                    if not isinstance(players, dict):
                        continue
                    try:
                        ep_num = int(ep_str)
                    except ValueError:
                        continue

                    ordered_players = self._order_player_urls(players)
                    player_url = ordered_players[0] if ordered_players else ""
                    download_page_url = player_url
                    if player_url:
                        if len(ordered_players) > 1:
                            self._episode_players[player_url] = ordered_players
                        if "vidzy" in player_url:
                            download_page_url = (
                                player_url.replace("/embed-", "/d/")
                                .replace(".html", "")
                                .replace("/e/", "/d/")
                            )
                            if not download_page_url.endswith("_n"):
                                download_page_url += "_n"
                            if len(ordered_players) > 1:
                                self._episode_players[download_page_url] = ordered_players

                        ep_title = f"Épisode {ep_num}"
                        info_node = data.get("info", {})
                        if isinstance(info_node, dict) and ep_str in info_node:
                            ep_info = info_node[ep_str]
                            if isinstance(ep_info, dict) and ep_info.get("title"):
                                ep_title = ep_info["title"]

                        clean_players = {
                            str(k).lower(): str(v).strip()
                            for k, v in players.items()
                            if isinstance(v, str) and v.strip().startswith("http")
                        }
                        episodes.append(
                            Episode(
                                number=ep_num,
                                title=ep_title,
                                playerUrl=player_url,
                                downloadPageUrl=download_page_url,
                                version=display_version,
                                nativeMetadata={"players": clean_players} if clean_players else {},
                            )
                        )
        except Exception as e:
            logger.error("Error parsing episodes JSON: %s", e)

        episodes.sort(key=lambda x: (x.version, x.number))
        return episodes

    @staticmethod
    def _order_player_urls(players: Dict[str, str]) -> List[str]:
        """Order candidate hosters by reliability: Lulustream > Vidara > Vidzy > others."""
        urls = list(dict.fromkeys(u.strip() for u in players.values() if isinstance(u, str) and u.strip().startswith("http")))
        def _rank(u: str) -> int:
            low = u.lower()
            if is_lulu_url(u):
                return 0
            if "vidara." in low or "ogbnequ." in low:
                return 1
            if "vidzy" in low:
                return 2
            return 3
        return sorted(urls, key=_rank)

    @staticmethod
    def _pick_player_url(players: Dict[str, str]) -> str:
        """Choose the best hoster. The site mislabels keys, so classify by URL.

        Lulustream and Vidara embeds expose clean HLS masters and are preferred;
        Vidzy is the fallback, then whatever other hoster is listed.
        """
        ordered = ScrapingService._order_player_urls(players)
        return ordered[0] if ordered else ""

    def parse_episodes_from_dom(self, soup: BeautifulSoup) -> List[Episode]:
        episodes: List[Episode] = []
        global_version = ""
        ver_el = soup.select_one("a[href*=version-serie]")
        if ver_el:
            global_version = ver_el.get_text().strip()

        version_urls: Dict[str, List[str]] = {}
        for script in soup.select("script"):
            data = script.string or ""
            if not data:
                continue

            for m in JS_ARRAY_PATTERN.finditer(data):
                var_name = m.group(1).lower()
                arr_content = m.group(2)
                ver = "VF" if "vf" in var_name and "vostfr" not in var_name else "VOSTFR"
                urls = self._extract_urls_from_js_array(arr_content)
                if urls:
                    version_urls[ver] = urls

            if not version_urls:
                vidzy_urls = list(dict.fromkeys(VIDZY_URL_PATTERN.findall(data)))
                if vidzy_urls:
                    version_urls[global_version or "VOSTFR"] = vidzy_urls

        if version_urls:
            for ver, urls in version_urls.items():
                for idx, url in enumerate(urls):
                    dl_page = (
                        url
                        if "/d/" in url
                        else url.replace("/e/", "/d/")
                        if ("/e/" in url and ("vidzy." in url or "luluvdo." in url))
                        else url if ("vidzy." in url or "luluvdo." in url)
                        else ""
                    )
                    episodes.append(
                        Episode(
                            number=idx + 1,
                            title=f"Épisode {idx + 1}",
                            playerUrl=url,
                            downloadPageUrl=dl_page,
                            version=ver,
                        )
                    )

        if not episodes:
            seen = set()
            ep_links = soup.select("a[href*=vidzy], a[href*=luluvdo], .ep-title a[href], a.btn-download[href], a[href*='/d/']")
            ep_num = 1
            for link in ep_links:
                href = link.get("href", "")
                if not href or href in seen or "xfsearch" in href or "manga_genre" in href:
                    continue
                seen.add(href)
                text = link.get_text().strip()
                m = re.search(r"(?:Episode|Ep|EP|Épisode)\s*(\d+)", text, re.IGNORECASE)
                num = int(m.group(1)) if m else ep_num
                episodes.append(
                    Episode(
                        number=num,
                        title=text or f"Épisode {num}",
                        playerUrl=href,
                        downloadPageUrl=href if "vidzy" in href else "",
                        version=global_version or "VOSTFR",
                    )
                )
                ep_num = num + 1

        episodes.sort(key=lambda x: (x.version, x.number))
        return episodes

    def _extract_urls_from_js_array(self, content: str) -> List[str]:
        urls = []
        for m in re.finditer(r"['\"]([^'\"]+)['\"]", content):
            u = m.group(1).strip()
            if u.startswith("//"):
                u = "https:" + u
            if u.startswith("http"):
                urls.append(u)
        return urls

    # -------------------------------------------------------------------------
    # Extraction du lien de téléchargement Vidzy
    # -------------------------------------------------------------------------

    def extract_download_info(
        self, vidzy_url: str, preferred_quality: Optional[str] = None
    ) -> Dict[str, Any]:
        logger.info("Extracting direct link from: %s", vidzy_url)
        result = {
            "videoUrl": "",
            "subtitleUrl": "",
            "subtitles": "[]",
        }

        if is_lulu_url(vidzy_url):
            return self._extract_lulu_info(vidzy_url, preferred_quality=preferred_quality)

        domain = "https://vidzy.live"
        m_domain = re.search(r"(https?://[^/]+)", vidzy_url)
        if m_domain:
            domain = m_domain.group(1)

        video_id = self._extract_vidzy_id(vidzy_url)
        if not video_id:
            raise ValueError(f"Impossible d'extraire le video_id depuis {vidzy_url}")

        download_url = f"{domain}/d/{video_id}_n"
        embed_url = f"{domain}/embed-{video_id}.html"

        # 0. Lecteur Video.js HLS moderne de Vidzy (vidzy.org / vidzy.live):
        #    var TOK="...", EXP="...", SRC="https:\/\/u14.vidzy.org\/hls\/...\/master.m3u8?s=...&e=..."
        #    ou var SRC="https:\/\/u14.vidzy.org\/px\/...\/master.m3u8", ST="...\/stat"
        embed_html = ""
        try:
            with self._get_client(follow_redirects=True, timeout=12.0) as embed_client:
                embed_resp = embed_client.get(embed_url, headers={"Referer": f"{domain}/"})
                if embed_resp.status_code == 200:
                    embed_html = embed_resp.text
                    vidzy_hls = self._extract_vidzy_modern_hls(
                        embed_html,
                        domain=domain,
                        embed_client=embed_client,
                        preferred_quality=preferred_quality,
                    )
                    if vidzy_hls and vidzy_hls.get("videoUrl"):
                        return vidzy_hls
        except VerificationRequired:
            raise
        except Exception as e:
            logger.debug("Vidzy modern HLS extraction failed on %s: %s", embed_url, e)

        # 1. Extraction vidéo directe depuis la page de téléchargement (format historique Vidzy)
        try:
            with self._get_client(follow_redirects=True) as client:
                dl_page_resp = client.get(download_url, headers={"Referer": f"{domain}/"})
                dl_html = dl_page_resp.text

                op, req_id, mode, h_val = "download_orig", video_id, "n", ""
                soup = BeautifulSoup(dl_html, "html.parser")
                form = soup.select_one("form#F1, form[action]")
                if form:
                    op_el = form.select_one("input[name=op]")
                    if op_el:
                        op = op_el.get("value", op)
                    id_el = form.select_one("input[name=id]")
                    if id_el:
                        req_id = id_el.get("value", req_id)
                    mode_el = form.select_one("input[name=mode]")
                    if mode_el:
                        mode = mode_el.get("value", mode)
                    h_el = form.select_one("input[name=hash]")
                    if h_el:
                        h_val = h_el.get("value", "")
                else:
                    m_hash = re.search(r"name=['\"]hash['\"]\s+value=['\"]([^'\"]+)['\"]", dl_html)
                    if m_hash:
                        h_val = m_hash.group(1)

                if h_val:
                    logger.info("Hash found: '%s'. Sending POST...", h_val)
                    # Use client without automatic redirect to catch 302 location
                    with self._get_client(follow_redirects=False) as no_redir_client:
                        post_resp = no_redir_client.post(
                            download_url,
                            data={"op": op, "id": req_id, "mode": mode, "hash": h_val},
                            headers={"Referer": download_url},
                        )
                        if post_resp.status_code in [301, 302]:
                            loc = post_resp.headers.get("Location")
                            if loc and not loc.startswith(f"{domain}/d/"):
                                logger.info("Resolved MP4 link (302): %s", loc)
                                result["videoUrl"] = loc
                        elif post_resp.status_code == 200:
                            direct_url = self._extract_video_from_html(post_resp.text)
                            if direct_url and not direct_url.startswith(f"{domain}/d/"):
                                logger.info("Extracted MP4 link (200): %s", direct_url)
                                result["videoUrl"] = direct_url
        except VerificationRequired:
            raise
        except Exception as e:
            logger.error("Error extracting video from %s: %s", download_url, e)

        # 2. Extraction des sous-titres (optionnelle, isolée avec timeout court)
        try:
            if not embed_html:
                with self._get_client(follow_redirects=True, timeout=5.0) as sub_client:
                    embed_resp = sub_client.get(embed_url)
                    if embed_resp.status_code == 200:
                        embed_html = embed_resp.text
            if embed_html:
                search_source = try_unpack(embed_html)
                subtitles_list = self._extract_all_subtitles(search_source, embed_html, embed_url)
                result["subtitles"] = json.dumps(subtitles_list)
                if subtitles_list:
                    result["subtitleUrl"] = subtitles_list[0].get("url", "")
        except VerificationRequired:
            raise
        except Exception as e:
            logger.debug("Subtitles unavailable or timed out on %s: %s", embed_url, e)

        # 2b. Lecteur Vidzy intermédiaire : RU = "...m3u8"
        if not result.get("videoUrl") and embed_html:
            m_hls = re.search(r"""RU\s*=\s*["']([^"']+\.m3u8[^"']*)["']""", embed_html)
            if m_hls:
                result["videoUrl"] = m_hls.group(1).replace("\\/", "/")
                result["headers"] = {"Referer": f"{domain}/"}

        # 3. Vérification stricte : refuser si aucune URL vidéo valide n'est extraite
        if not result.get("videoUrl"):
            raise ValueError(f"Impossible d'extraire le lien direct vidéo depuis {vidzy_url} (résolution échouée)")

        return result

    def _extract_vidzy_modern_hls(
        self,
        embed_html: str,
        *,
        domain: str,
        embed_client: httpx.Client,
        preferred_quality: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Parse modern Video.js Vidzy embed (`var TOK, EXP, SRC` / `var ST, SRC`)."""
        m_src = re.search(r"""\bSRC\s*=\s*["']([^"']+\.m3u8[^"']*)["']""", embed_html)
        if not m_src:
            return None
        master_url = m_src.group(1).replace("\\/", "/").replace("\\u0026", "&").strip()
        if not master_url.startswith("http"):
            return None

        hls_headers = {"Referer": f"{domain}/", "Origin": domain}
        m_st = re.search(r"""\bST\s*=\s*["']([^"']+)["']""", embed_html)
        if m_st:
            stat_url = m_st.group(1).replace("\\/", "/").strip()
            if stat_url.startswith("http"):
                try:
                    st_resp = embed_client.get(stat_url, headers=hls_headers, timeout=6.0)
                    if st_resp.status_code == 200:
                        st_json = st_resp.json()
                        if isinstance(st_json, dict) and st_json.get("s") == "dead":
                            logger.info("Vidzy stream reported dead by stat endpoint: %s", stat_url)
                            return None
                except VerificationRequired:
                    raise
                except Exception:
                    pass

        master_resp = embed_client.get(master_url, headers=hls_headers, timeout=12.0)
        if master_resp.status_code != 200 or "#EXTM3U" not in master_resp.text:
            return None

        resolved_master_url = str(getattr(master_resp, "url", "") or master_url)
        variants, subtitles, audio_tracks = parse_hls_master_full(master_resp.text, resolved_master_url)
        for track in subtitles:
            track["headers"] = dict(hls_headers)

        video_url = resolved_master_url
        selected_quality = preferred_quality or "HD"
        qualities_map: Dict[str, str] = {}
        chosen_audio_group = ""
        if variants:
            chosen = select_hls_variant(variants, preferred_quality=preferred_quality)
            qualities_map = variants_to_quality_map(variants)
            if chosen is not None:
                video_url = chosen.url
                selected_quality = chosen.label
                chosen_audio_group = chosen.audio_group

        out_audio: List[Dict[str, Any]] = []
        requirements: List[str] = []
        if audio_tracks:
            matching_audio = [
                a for a in audio_tracks if not chosen_audio_group or a.group_id == chosen_audio_group
            ] or audio_tracks
            matching_audio.sort(key=lambda a: (0 if a.default else 1, 0 if a.autoselect else 1))
            for idx, tr in enumerate(matching_audio):
                out_audio.append(
                    {
                        "url": resolve_hls_uri(resolved_master_url, tr.url),
                        "lang": tr.lang or "und",
                        "label": tr.label or "Audio",
                        "format": "m3u8",
                        "default": tr.default or idx == 0,
                        "required": idx == 0,
                        "headers": dict(hls_headers),
                        "provenance": "vidzy",
                    }
                )
            requirements.append("separate_audio")

        return {
            "videoUrl": video_url,
            "masterUrl": resolved_master_url,
            "selectedQuality": selected_quality,
            "videoQualities": json.dumps(qualities_map or {selected_quality: video_url}),
            "subtitleUrl": subtitles[0]["url"] if subtitles else "",
            "subtitles": json.dumps(subtitles),
            "audioTracks": out_audio,
            "requirements": requirements,
            "headers": hls_headers,
            "serverType": "vidzy",
        }

    def get_alternate_players(self, url: str) -> List[str]:
        """Return ordered candidate player URLs for *url* (including alternates discovered on detail)."""
        candidates = list(self._episode_players.get(url) or [])
        if url and url not in candidates:
            candidates.insert(0, url)
        return candidates

    @staticmethod
    def _matches_preferred_server(cand_url: str, preferred_server: Optional[str]) -> bool:
        pref = (preferred_server or "").strip().lower()
        if not pref or pref == "auto":
            return False
        low = (cand_url or "").lower()
        if pref in ("lulustream", "lulu", "luluvdo"):
            return is_lulu_url(cand_url)
        if pref == "vidara":
            return "vidara." in low or "ogbnequ." in low
        if pref == "vidzy":
            return "vidzy" in low
        return pref in low

    async def resolve_episode_stream(
        self,
        url: str,
        preferred_server: Optional[str] = None,
        preferred_quality: Optional[str] = None,
        *,
        for_playback: bool = False,
    ) -> Dict[str, Any]:
        """Resolve a French-Manga episode URL honoring preferred_server & preferred_quality."""
        from animelab.services.extractors import extractor_registry

        candidates = self.get_alternate_players(url)
        if preferred_server and preferred_server.lower() != "auto":
            preferred = [c for c in candidates if self._matches_preferred_server(c, preferred_server)]
            others = [c for c in candidates if c not in preferred]
            candidates = preferred + others

        last_error: Optional[Exception] = None
        pending_verification: Optional[VerificationRequired] = None
        for cand_url in candidates:
            try:
                if is_lulu_url(cand_url) or "vidzy" in cand_url.lower():
                    info = await asyncio.to_thread(
                        self.extract_download_info,
                        cand_url,
                        preferred_quality=preferred_quality,
                    )
                    if info and info.get("videoUrl"):
                        out = dict(info)
                        out.setdefault("serverType", "Lulustream" if is_lulu_url(cand_url) else "Vidzy")
                        if for_playback and out.get("masterUrl") and out.get("audioTracks"):
                            out["playbackUrl"] = out["masterUrl"]
                        return out
                else:
                    extracted = await extractor_registry.extract(
                        cand_url,
                        referer=self.base_url + "/",
                        preferred_quality=preferred_quality,
                    )
                    if extracted and extracted.video_url:
                        return {
                            "videoUrl": extracted.video_url,
                            "serverType": extracted.server_name or "imported",
                            "selectedQuality": extracted.quality or preferred_quality or "HD",
                            "videoQualities": json.dumps(extracted.qualities) if extracted.qualities else "{}",
                            "subtitles": json.dumps(extracted.subtitles) if extracted.subtitles else "[]",
                            "subtitleUrl": extracted.subtitles[0]["url"] if extracted.subtitles else "",
                            "audioTracks": list(extracted.audio_tracks or []),
                            "requirements": list(extracted.requirements or []),
                            "headers": extracted.headers or {},
                            "size": extracted.size,
                        }
            except VerificationRequired as vexc:
                if pending_verification is None:
                    pending_verification = vexc
                continue
            except Exception as exc:
                last_error = exc
                logger.debug("[french-manga] Candidate hoster failed (%s): %s", cand_url, exc)
                continue
        if pending_verification is not None:
            raise pending_verification
        if last_error is not None:
            raise last_error
        return {}

    def _extract_lulu_info(
        self, embed_url: str, preferred_quality: Optional[str] = None
    ) -> Dict[str, Any]:
        """Resolve a Lulustream embed (packed JWPlayer config) to its HLS master."""
        with self._get_client(follow_redirects=True, timeout=15.0) as client:
            resp = client.get(embed_url, headers={"Referer": self.base_url + "/"})
            resp.raise_for_status()
            html = resp.text
        urls = parse_lulu_sources(html)
        if not urls:
            raise ValueError(f"Impossible d'extraire le lien direct vidéo depuis {embed_url} (résolution échouée)")
        cdn_headers = effective_embed_headers(
            embed_url,
            str(getattr(resp, "url", "") or ""),
            accept_language=LULU_DEFAULT_ACCEPT_LANGUAGE,
        )
        video_url, chosen_quality, qualities_map, subtitles = urls[0], preferred_quality or "HD", {}, []
        if ".m3u8" in video_url.lower():
            with self._get_client(follow_redirects=True, timeout=15.0) as client:
                master = client.get(video_url, headers=cdn_headers)
                fallback = lulu_master_fallback_url(video_url) if master.status_code == 404 else ""
                if fallback:
                    retry = client.get(fallback, headers=cdn_headers)
                    if retry.status_code == 200:
                        master, video_url = retry, fallback
            if master.status_code != 200:
                raise ValueError(f"HTTP {master.status_code} on Lulustream master for {embed_url}")
            video_url, chosen_quality, qualities_map, subtitles = parse_lulu_master_variants(
                master.text, video_url, preferred_quality=preferred_quality
            )
            for track in subtitles:
                track["headers"] = dict(cdn_headers)
        elif video_url:
            qualities_map = {chosen_quality: video_url}
        return {
            "videoUrl": video_url,
            "selectedQuality": chosen_quality,
            "videoQualities": json.dumps(qualities_map or {chosen_quality: video_url}),
            "subtitleUrl": subtitles[0]["url"] if subtitles else "",
            "subtitles": json.dumps(subtitles),
            "headers": cdn_headers,
        }

    def _extract_vidzy_id(self, url: str) -> str:
        if "embed-" in url:
            start = url.find("embed-") + 6
            end = url.find(".html", start)
            return url[start:end] if end != -1 else url[start:]
        last_slash = url.rfind("/")
        if last_slash != -1:
            return url[last_slash + 1:].replace("_n", "").replace("_o", "").replace(".html", "")
        return ""

    def _extract_all_subtitles(self, source: str, html: str, base_url: str = "") -> List[Dict[str, str]]:
        subs = []
        seen = set()

        def balanced_end(start, opening, closing):
            depth, quote, escaped = 0, None, False
            for index in range(start, len(source)):
                char = source[index]
                if quote:
                    if escaped:
                        escaped = False
                    elif char == "\\":
                        escaped = True
                    elif char == quote:
                        quote = None
                elif char in "\"'":
                    quote = char
                elif char == opening:
                    depth += 1
                elif char == closing:
                    depth -= 1
                    if depth == 0:
                        return index
            return len(source)

        for match in re.finditer(r"[\"']?tracks[\"']?\s*[=:]\s*\[", source, re.IGNORECASE):
            start = match.end() - 1
            end = balanced_end(start, "[", "]")
            cursor = start + 1
            while cursor < end:
                obj_start = source.find("{", cursor, end)
                if obj_start < 0:
                    break
                obj_end = balanced_end(obj_start, "{", "}")
                block = source[obj_start:obj_end + 1]
                cursor = obj_end + 1
                fields = {}
                for key in ("file", "src", "url", "label", "kind", "lang", "srclang"):
                    field = re.search(r"(?:^|[{,])\s*[\"']?" + key + r"[\"']?\s*:\s*([\"'])((?:\\.|(?!\1).)*)\1", block, re.DOTALL)
                    if field:
                        fields[key] = field.group(2).replace("\\/", "/")
                url = fields.get("file") or fields.get("src") or fields.get("url")
                kind = fields.get("kind", "").lower()
                if url and (kind in ("subtitles", "captions") or (not kind and re.search(r"\.(vtt|srt|ass)(?:\?.*)?$", url, re.IGNORECASE))):
                    subs.append({**fields, "url": url})
                    seen.add(url)

        for vm in re.finditer(r"(https?://[^'\"\s]+\.(?:vtt|srt|ass)(?:[^'\"\s]*)?)", source, re.IGNORECASE):
            url = vm.group(1)
            if url not in seen:
                seen.add(url)
                subs.append({"url": url, "label": f"Sous-titres {len(subs) + 1}"})

        soup = BeautifulSoup(html, "html.parser")
        for track in soup.select("track[src]"):
            kind = track.get("kind", "").lower()
            if not kind or "subtitle" in kind or "caption" in kind:
                src = track.get("src", "")
                if src and src not in seen:
                    seen.add(src)
                    label = track.get("label", "") or track.get("srclang", "Sous-titres")
                    subs.append({"url": src, "label": label, "lang": track.get("srclang", "und")})

        return normalize_subtitles(subs, base_url)

    def _extract_video_from_html(self, html: str) -> str:
        soup = BeautifulSoup(html, "html.parser")
        link = soup.select_one("a[href*='.mp4'], a[href*='.mkv'], a[href*='.avi']")
        if link and link.get("href"):
            return link["href"]
        m = re.search(r"href=['\"]([^'\"]+\.(?:mp4|mkv|avi)[^'\"]*)['\"]", html, re.IGNORECASE)
        return m.group(1) if m else ""

from animelab.sdk import PluginCapabilities, SourcePlugin


class Plugin(SourcePlugin):
    capabilities = PluginCapabilities(
        search=True,
        detail=True,
        latest=True,
        popular=True,
        catalogue=True,
        featured=True,
        multi_tags=False,
    )

    def __init__(self, ctx=None, manifest=None) -> None:
        self._impl = ScrapingService(lazy=True)
        super().__init__(ctx=ctx, manifest=manifest)

    @property
    def base_url(self) -> str:
        return getattr(self._impl, "base_url", "")

    @base_url.setter
    def base_url(self, value: str) -> None:
        if hasattr(self, "_impl") and value:
            self._impl.base_url = value

    async def search_anime(self, query: str):
        return await self._impl.search_anime(query)

    async def get_anime_detail(self, url: str):
        return await self._impl.get_anime_detail(url)

    async def get_latest_releases(self):
        return await self._impl.get_latest_releases()

    async def get_popular_anime(self, page: int = 1):
        fn = getattr(self._impl, "get_popular_anime", None)
        if fn is not None:
            return await fn(page)
        return []

    async def get_episode_sources(self, url: str):
        fn = getattr(self._impl, "get_episode_sources", None)
        if fn is not None:
            return await fn(url)
        return []

    async def resolve_episode_stream(
        self,
        url: str,
        preferred_server: Optional[str] = None,
        preferred_quality: Optional[str] = None,
        for_playback: bool = False,
        **kwargs,
    ) -> Dict[str, Any]:
        fm_settings: Dict[str, Any] = {}
        try:
            from animelab.services.sources.settings import source_settings_service
            fm_settings = source_settings_service.get_source_settings("french-manga") or {}
        except Exception:
            fm_settings = {}

        pref_srv = preferred_server if (preferred_server and str(preferred_server).lower() != "auto") else None
        if not pref_srv:
            saved_srv = str(fm_settings.get("default_server") or "").strip()
            if saved_srv and saved_srv.lower() != "auto":
                pref_srv = saved_srv

        pref_q = preferred_quality if (preferred_quality and str(preferred_quality).lower() != "auto") else None
        if not pref_q:
            saved_q = str(fm_settings.get("preferred_quality") or "").strip()
            if saved_q and saved_q.lower() != "auto":
                pref_q = saved_q
            elif str(fm_settings.get("quality_strategy") or "").lower() in ("lowest", "faible", "min"):
                pref_q = "lowest"

        fn = getattr(self._impl, "resolve_episode_stream", None)
        if fn is not None:
            return await fn(
                url,
                preferred_server=pref_srv,
                preferred_quality=pref_q,
                for_playback=for_playback,
            )
        return await asyncio.to_thread(self._impl.extract_download_info, url, preferred_quality=pref_q)

    def get_stream_headers(self, url: str) -> Dict[str, str]:
        low = (url or "").lower()
        if "vidzy." in low:
            return {"Referer": "https://vidzy.org/", "Origin": "https://vidzy.org"}
        return {}

    def get_allowed_domains(self) -> set[str]:
        host = (urlparse(self.base_url).hostname or "").lower()
        domains = {"french-manga.net", "w16.french-manga.net", "vidzy.org", "vidzy.live"}
        if host:
            domains.add(host)
        return domains

    def __getattr__(self, name: str):
        return getattr(self._impl, name)


def create_plugin(ctx=None):
    return Plugin(ctx=ctx)
