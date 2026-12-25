from animelab.services.network.http import source_http, VerificationRequired
import asyncio
from animelab.services.app.background import spawn
import json
import logging
import os
import re
import time
from typing import List, Dict, Any, Optional
from urllib.parse import quote_plus, urljoin, urlparse

from bs4 import BeautifulSoup
import httpx

from animelab.core.config import settings
from animelab.models.anime import AnimeResult, AnimeDetail, Episode
from animelab.security.policy import is_safe_url
from animelab.services.extractors.unpacking import try_unpack, unpack_all

logger = logging.getLogger("animelab.animepahe")


class AnimepaheService:
    def __init__(self, *, lazy: bool = False):
        self.base_url = os.getenv("ANIMAN_ANIMEPAHE_URL", "https://animepahe.pw").rstrip("/")
        self.backup_urls = ["https://animepahe.pw", "https://animepahe.com", "https://animepahe.org"]
        self.cookie = os.getenv("ANIMAN_ANIMEPAHE_COOKIE", "")
        self.latest_cache: List[AnimeResult] = []
        self.last_cache_time: float = 0.0
        self.is_refreshing: bool = False
        self._cookies_cache: Optional[Dict[str, str]] = None
        self._cookies_cache_time: float = 0.0
        self._cache_loaded: bool = False
        if not lazy:
            self._load_persistent_cache()

    def _ensure_persistent_cache_loaded(self):
        if getattr(self, "_cache_loaded", True):
            return
        self._load_persistent_cache()

    def _load_persistent_cache(self):
        self._cache_loaded = True
        try:
            cache_file = settings.CACHE_DIR / "latest_animepahe.json"
            if cache_file.exists():
                with open(cache_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    self.latest_cache = [AnimeResult(**item) for item in data.get("items", [])]
                    self.last_cache_time = float(data.get("timestamp", 0))
                    logger.info("[animepahe] Disk cache loaded (%d animes)", len(self.latest_cache))
        except VerificationRequired:
            raise
        except Exception as e:
            logger.warning("[animepahe] Error loading disk cache: %s", e)

    def _save_persistent_cache(self):
        try:
            settings.CACHE_DIR.mkdir(parents=True, exist_ok=True)
            cache_file = settings.CACHE_DIR / "latest_animepahe.json"
            tmp_file = cache_file.with_suffix(".tmp")
            data = {
                "timestamp": self.last_cache_time,
                "items": [item.model_dump() for item in self.latest_cache]
            }
            with open(tmp_file, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            tmp_file.replace(cache_file)
        except VerificationRequired:
            raise
        except Exception as e:
            logger.warning("[animepahe] Error saving disk cache: %s", e)

    def _extract_browser_cookies(self, domain: str = "animepahe") -> Dict[str, str]:
        """Retourne uniquement les cookies explicitement configurés dans ANIMAN_ANIMEPAHE_COOKIE."""
        if not self.cookie:
            return {}
        parsed: Dict[str, str] = {}
        for item in self.cookie.split(";"):
            if "=" in item:
                k, v = item.strip().split("=", 1)
                if k.strip():
                    parsed[k.strip()] = v.strip()
        return parsed

    def _get_cookies(self) -> Dict[str, str]:
        if not self.cookie:
            return {}
        now = time.time()
        if self._cookies_cache is None or (now - self._cookies_cache_time > 600):
            self._cookies_cache = self._extract_browser_cookies()
            self._cookies_cache_time = now
        return self._cookies_cache or {}

    def _get_candidate_bases(self) -> List[str]:
        candidates = [self.base_url]
        for b in self.backup_urls:
            if b not in candidates:
                candidates.append(b)
        try:
            order = {base: idx for idx, base in enumerate(candidates)}

            def _score(base: str) -> tuple[int, int]:
                state = source_http.state(base)
                with state.condition:
                    has_cookies = any(True for _ in state.cookies)
                    blocked = bool(state.blocked_url)
                # Prefer a mirror that already holds verified session cookies and isn't blocked.
                if has_cookies and not blocked:
                    return (0, order[base])
                if not blocked:
                    return (1, order[base])
                return (2, order[base])

            candidates.sort(key=_score)
        except Exception:
            pass
        return candidates

    def _get_async_client(self, base: Optional[str] = None, timeout: float = 10.0):
        options: Dict[str, Any] = {
            "headers": {"Referer": (base or self.base_url) + "/", "Accept": "application/json,text/html,*/*"},
            "timeout": timeout,
        }
        explicit_cookies = self._get_cookies()
        if explicit_cookies:
            options["cookies"] = explicit_cookies
        return source_http.async_client(**options)

    def _rewrite_mirror_url(self, raw_url: str, base: Optional[str] = None) -> str:
        target = (raw_url or "").strip()
        if not target:
            return target
        active_base = (base or self.base_url).rstrip("/")
        parsed = urlparse(target)
        host = (parsed.hostname or "").lower()
        if not host:
            return urljoin(active_base + "/", target)
        if host in ("animepahe.com", "animepahe.org", "animepahe.pw", "animepahe.ru", "animepahe.si", "animepahe.su"):
            suffix = parsed.path or ""
            if parsed.query:
                suffix += f"?{parsed.query}"
            return f"{active_base}{suffix}"
        return target

    @staticmethod
    def _normalize_challenge_state(base: str) -> str:
        landing = f"{base.rstrip('/')}/"
        state = source_http.state(landing)
        with state.condition:
            state.blocked_url = landing
            state.blocked_scope = "domain"
            state.last_error = "challenge"
        return landing

    async def fetch_media_bytes(self, url: str, referer: Optional[str] = None) -> Optional[tuple[bytes, str]]:
        try:
            req_referer = referer or f"{self.base_url}/"
            async with self._get_async_client() as client:
                resp = await client.get(url, headers={"Referer": req_referer})
                resp.raise_for_status()
                return resp.content, resp.headers.get("content-type", "application/octet-stream")
        except VerificationRequired:
            raise
        except Exception as exc:
            logger.debug("[animepahe] fetch_media_bytes: %s", exc)
            return None

    async def _fetch_api(self, path: str, timeout: float = 12.0) -> Optional[Dict[str, Any]]:
        """Interroge l'API AnimePahe avec rotation automatique des miroirs en cas de 403 / panne."""
        last_error = None
        for base in self._get_candidate_bases():
            url = f"{base}{path}"
            try:
                async with self._get_async_client(base=base, timeout=timeout) as client:
                    resp = await client.get(url)
                    resp.raise_for_status()
                    if resp.status_code == 200:
                        content_type = resp.headers.get("content-type", "")
                        if "application/json" in content_type or resp.text.strip().startswith(("{", "[")):
                            data = resp.json()
                            if base != self.base_url:
                                logger.info("[animepahe] Active mirror switched to: %s", base)
                                self.base_url = base
                            return data
                    raise ValueError(f"Réponse API invalide pour {urlparse(base).hostname}")
            except VerificationRequired:
                landing = self._normalize_challenge_state(base)
                raise VerificationRequired(landing)
            except Exception as e:
                last_error = e
                logger.debug("[animepahe] Error on mirror %s for %s: %s", base, path, e)
        raise last_error or ValueError("Aucun miroir AnimePahe disponible")

    # -------------------------------------------------------------------------
    # Dernières sorties (Airing)
    # -------------------------------------------------------------------------

    async def get_latest_releases(self) -> List[AnimeResult]:
        self._ensure_persistent_cache_loaded()
        state = source_http.state(self.base_url)
        if state.blocked_url:
            blocked = state.blocked_url
            if "/api" in urlparse(blocked).path:
                blocked = self._normalize_challenge_state(self.base_url)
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
                logger.warning("Serving cached releases after transient failure (animepahe): %s", exc)
        return list(self.latest_cache)

    async def _safe_refresh_cache(self):
        self.is_refreshing = True
        try:
            await self.refresh_cache()
        finally:
            self.is_refreshing = False

    async def refresh_cache(self):
        try:
            logger.info("[animepahe] Loading latest releases from %s", self.base_url)
            data = await self._fetch_api("/api?m=airing&page=1", timeout=25.0)
            if data and "data" in data:
                results: List[AnimeResult] = []
                for item in data.get("data", []):
                    anime_session = item.get("anime_session", "")
                    anime_title = item.get("anime_title", "").strip()
                    ep_num = item.get("episode", 1)
                    snapshot = item.get("snapshot", "")
                    anime_id = str(item.get("anime_id", item.get("id", "")))

                    if not anime_title or not anime_session:
                        continue

                    results.append(
                        AnimeResult(
                            id=anime_id,
                            title=anime_title,
                            imageUrl=snapshot,
                            url=f"{self.base_url}/anime/{anime_session}",
                            version="VOST / Sub",
                            type="Anime",
                            episodeInfo=f"Épisode {ep_num}",
                            source="animepahe",
                        )
                    )

                if results:
                    self.latest_cache = results
                    self.last_cache_time = time.time()
                    self._save_persistent_cache()
                    logger.info("[animepahe] Cache updated (%d animes)", len(results))
        except VerificationRequired:
            raise
        except Exception as e:
            logger.warning("[animepahe] Cache refresh error: %s", e)
            raise

    # -------------------------------------------------------------------------
    # Recherche
    # -------------------------------------------------------------------------

    async def search_anime(self, query: str) -> List[AnimeResult]:
        clean_q = query.strip()
        if not clean_q:
            return []

        logger.info("[animepahe] Search: '%s'", clean_q)
        results: List[AnimeResult] = []

        try:
            data = await self._fetch_api(f"/api?m=search&q={quote_plus(clean_q)}", timeout=8.0)
            if data and "data" in data:
                for item in data.get("data", []):
                    title = item.get("title", "").strip()
                    session = item.get("session", "")
                    if not title or not session:
                        continue

                    anime_id = str(item.get("id", session))
                    poster = item.get("poster", "")
                    anime_type = item.get("type", "Anime")
                    episodes_count = item.get("episodes")
                    status = item.get("status", "")
                    season = item.get("season", "")
                    year = item.get("year", "")

                    meta_parts = []
                    if season or year:
                        meta_parts.append(f"{season} {year}".strip())
                    if episodes_count:
                        meta_parts.append(f"{episodes_count} ép.")

                    results.append(
                        AnimeResult(
                            id=anime_id,
                            title=title,
                            imageUrl=poster,
                            url=f"{self.base_url}/anime/{session}",
                            version=status or "Sub (VO)",
                            type=anime_type,
                            episodeInfo=" • ".join(meta_parts),
                            source="animepahe",
                        )
                    )
        except VerificationRequired:
            raise
        except Exception as e:
            logger.error("[animepahe] Error searching '%s': %s", clean_q, e)
            raise

        logger.info("[animepahe] Found %d result(s) for '%s'", len(results), clean_q)
        return results

    # -------------------------------------------------------------------------
    # Détail d'un animé & Épisodes
    # -------------------------------------------------------------------------

    async def get_anime_detail(self, anime_url: str) -> Optional[AnimeDetail]:
        if not is_safe_url(anime_url):
            logger.warning("[animepahe] SSRF blocked for URL: %s", anime_url)
            return None

        logger.info("[animepahe] Loading anime details: %s", anime_url)
        try:
            # Récupération de la page HTML
            html = ""
            for base in self._get_candidate_bases():
                parsed = urlparse(anime_url)
                target_url = f"{base}{parsed.path}"
                try:
                    async with self._get_async_client(base=base, timeout=8.0) as client:
                        resp = await client.get(target_url)
                        if resp.status_code == 200 and len(resp.text) > 500 and any(k in resp.text.lower() for k in ["animepahe", "title-wrapper", "anime-title", "og:url"]):
                            html = resp.text
                            if base != self.base_url:
                                logger.info("[animepahe] Switched base url to %s", base)
                                self.base_url = base
                            break
                except VerificationRequired:
                    raise
                except Exception as e:
                    logger.debug("[animepahe] Échec chargement détail sur %s: %s", base, e)

            if not html:
                logger.warning("[animepahe] Impossible de charger la page détail: %s", anime_url)
                return None

            soup = BeautifulSoup(html, "html.parser")

            # Titre
            title_el = soup.select_one(".title-wrapper h1, h1.anime-title, h1")
            title = title_el.get_text().strip() if title_el else ""
            if not title and soup.title:
                title = soup.title.string.split("::")[0].strip()

            # Affiche
            poster_el = soup.select_one(".anime-poster a img, .poster img, .anime-poster img")
            image_url = ""
            if poster_el:
                image_url = poster_el.get("src") or poster_el.get("data-src", "")
            if not image_url:
                poster_link = soup.select_one(".anime-poster a[href], .poster a[href]")
                if poster_link and poster_link.get("href"):
                    image_url = poster_link["href"]

            # Synopsis
            syn_el = soup.select_one(".anime-summary, .anime-synopsis")
            synopsis = syn_el.get_text().strip() if syn_el else ""

            # Métadonnées (Studio, Statut, Saison, Genres)
            studio = None
            for p in soup.select(".anime-info p, .col-sm-4.anime-info p"):
                txt = p.get_text()
                if "Studios:" in txt or "Studio:" in txt:
                    studio = txt.split(":")[-1].strip()
                    break

            genres = list(dict.fromkeys(g.get_text().strip() for g in soup.select(".anime-genre ul li, .anime-genre a") if g.get_text().strip()))

            # Extraction de l'identifiant interne pour l'API releases
            temp_id = ""
            meta_url = soup.find("meta", {"property": "og:url"})
            if meta_url and meta_url.get("content"):
                temp_id = meta_url["content"].rstrip("/").split("/")[-1]

            if not temp_id:
                m = re.search(r"/anime/([a-zA-Z0-9\-]+)", anime_url)
                if m:
                    temp_id = m.group(1)

            # Pagination des épisodes via l'API release
            episodes: List[Episode] = []
            if temp_id:
                episodes = await self._fetch_all_episodes(temp_id, anime_session=temp_id)

            anime_id = temp_id or str(hash(anime_url))[:8]

            return AnimeDetail(
                id=anime_id,
                title=title or "AnimePahe",
                imageUrl=image_url,
                synopsis=synopsis,
                genres=genres,
                episodes=episodes,
                source="animepahe",
                studio=studio,
                url=anime_url,
                version="VOSTFR / Sub",
            )
        except VerificationRequired:
            raise
        except Exception as e:
            logger.error("[animepahe] Erreur get_anime_detail: %s", e)
            return None

    async def _fetch_all_episodes(self, temp_id: str, anime_session: str) -> List[Episode]:
        """Récupère l'ensemble des épisodes disponibles via pagination API."""
        first_page = await self._fetch_api(f"/api?m=release&id={temp_id}&sort=episode_asc&page=1", timeout=12.0)
        if not first_page or "data" not in first_page:
            return []

        all_ep_data = list(first_page.get("data", []))
        last_page = min(first_page.get("last_page", 1), 15)  # Sécurité max 15 pages (450 épisodes)

        if last_page > 1:
            sem = asyncio.Semaphore(3)

            async def fetch_p(page_num: int):
                async with sem:
                    return await self._fetch_api(
                        f"/api?m=release&id={temp_id}&sort=episode_asc&page={page_num}",
                        timeout=12.0,
                    )

            tasks = [fetch_p(p) for p in range(2, last_page + 1)]
            pages = await asyncio.gather(*tasks, return_exceptions=True)
            for p in pages:
                if isinstance(p, dict) and "data" in p:
                    all_ep_data.extend(p["data"])

        episodes: List[Episode] = []
        for e in all_ep_data:
            try:
                ep_num = int(float(e.get("episode", 1)))
            except (ValueError, TypeError):
                ep_num = 1

            ep_session = e.get("session", "")
            snapshot = e.get("snapshot", "")
            ep_title = e.get("title") or f"Épisode {ep_num}"
            play_url = f"{self.base_url}/play/{anime_session}/{ep_session}" if ep_session else ""

            episodes.append(
                Episode(
                    number=ep_num,
                    title=ep_title,
                    url=play_url,
                    version="Sub",
                    downloadPageUrl=play_url,
                    playerUrl=play_url,
                    thumbnailUrl=snapshot,
                    animeId=temp_id,
                )
            )

        episodes.sort(key=lambda x: x.number)
        return episodes

    # -------------------------------------------------------------------------
    # Résolution des sources et des flux Kwik
    # -------------------------------------------------------------------------

    @staticmethod
    def kwik_headers_for_url(url: str) -> Dict[str, str]:
        parsed = urlparse(url or "")
        host = (parsed.hostname or "").lower()
        if any(host == d or host.endswith("." + d) for d in ("kwik.cx", "kwik.si", "kwik.sh", "kwik.link", "pahe.win")):
            origin = f"{parsed.scheme or 'https'}://{parsed.netloc}"
            return {"Referer": f"{origin}/", "Origin": origin}
        return {"Referer": "https://kwik.cx/", "Origin": "https://kwik.cx"}

    async def get_episode_sources(self, play_url: str) -> List[Dict[str, Any]]:
        """Extrait les lecteurs et qualités disponibles depuis la page de lecture."""
        if not is_safe_url(play_url):
            return []

        sources: List[Dict[str, Any]] = []
        parsed_play = urlparse(play_url)
        play_path = parsed_play.path or ""
        if parsed_play.query:
            play_path += f"?{parsed_play.query}"

        candidate_urls: List[str] = []
        for base in self._get_candidate_bases():
            candidate = f"{base.rstrip('/')}{play_path}" if play_path else play_url
            if candidate not in candidate_urls:
                candidate_urls.append(candidate)
        if play_url not in candidate_urls and parsed_play.hostname not in (
            "animepahe.com",
            "animepahe.org",
            "animepahe.pw",
            "animepahe.ru",
            "animepahe.si",
            "animepahe.su",
        ):
            candidate_urls.insert(0, play_url)

        try:
            html = ""
            active_base = self.base_url
            for candidate_url in candidate_urls:
                base_candidate = f"{urlparse(candidate_url).scheme}://{urlparse(candidate_url).netloc}"
                try:
                    async with self._get_async_client(base=base_candidate, timeout=20.0) as client:
                        resp = await client.get(candidate_url)
                        if resp.status_code == 200 and resp.text:
                            html = resp.text
                            active_base = base_candidate
                            if base_candidate != self.base_url and urlparse(base_candidate).hostname in (
                                "animepahe.pw",
                                "animepahe.com",
                                "animepahe.org",
                                "animepahe.si",
                                "animepahe.ru",
                                "animepahe.su",
                            ):
                                self.base_url = base_candidate
                            break
                except VerificationRequired:
                    raise
                except Exception as exc:
                    logger.debug("[animepahe] get_episode_sources error on %s: %s", candidate_url, exc)

            if not html:
                return []

            soup = BeautifulSoup(html, "html.parser")
            seen_urls: set[str] = set()
            for btn in soup.select("#resolutionMenu button[data-src], button[data-src]"):
                src = (btn.get("data-src") or "").strip()
                if not src or src in seen_urls:
                    continue
                seen_urls.add(src)
                res = (btn.get("data-resolution") or "HD").strip()
                audio = (btn.get("data-audio") or "jpn").strip()
                fansub = (btn.get("data-fansub") or "").strip()
                av1 = (btn.get("data-av1") or "").strip()
                audio_label = "Dub" if "eng" in audio.lower() else "VO (Sub)"
                quality_str = res if res.lower().endswith("p") or res.upper() == "HD" else f"{res}p"
                suffix_parts = [audio_label]
                if fansub:
                    suffix_parts.append(fansub)
                if av1 == "1":
                    suffix_parts.append("AV1")
                sources.append({
                    "name": f"Kwik {quality_str} ({' • '.join(suffix_parts)})",
                    "server": "kwik",
                    "quality": quality_str,
                    "url": src,
                    "audio": audio,
                    "headers": self.kwik_headers_for_url(src),
                })

            if not sources:
                dl_anchors = soup.select("#pickDownload a[href], a[href]")
                for anchor in dl_anchors:
                    href = (anchor.get("href") or "").strip()
                    if not href.startswith(("http://", "https://")):
                        href = urljoin(active_base + "/", href)
                    if not any(k in href.lower() for k in ("kwik.", "pahe.win", "pahe.")):
                        continue
                    if href in seen_urls:
                        continue
                    seen_urls.add(href)
                    label = anchor.get_text(" ", strip=True) or "Download"
                    res_match = re.search(r"(\d{3,4}p)", label, re.IGNORECASE)
                    quality_str = res_match.group(1) if res_match else "HD"
                    sources.append({
                        "name": f"Kwik - {label}",
                        "server": "kwik",
                        "quality": quality_str,
                        "url": href,
                        "audio": "eng" if "eng" in label.lower() or "dub" in label.lower() else "jpn",
                        "headers": self.kwik_headers_for_url(href),
                    })

        except VerificationRequired:
            raise
        except Exception as e:
            logger.warning("[animepahe] Erreur extraction sources depuis %s: %s", play_url, e)

        return sources

    async def extract_kwik_stream(self, kwik_url: str) -> Optional[str]:
        """
        Résout les pages pahe.win / kwik (/e/ embed et /f/ download) et dépaquette les scripts
        Dean Edwards ou Hunter (h,u,n,t,e,r) pour obtenir l'URL directe .mp4 / .m3u8.
        """
        if not kwik_url or not is_safe_url(kwik_url):
            return None

        logger.info("[animepahe] Resolving Kwik stream: %s", kwik_url)
        try:
            current_url = kwik_url
            referer = f"{self.base_url}/"
            html = ""

            for _ in range(3):
                async with source_http.async_client(headers={"Referer": referer}, timeout=15.0) as client:
                    resp = await client.get(current_url)
                    resp.raise_for_status()
                    html = resp.text
                    current_url = str(getattr(resp, "url", "") or current_url)

                parsed_cur = urlparse(current_url)
                host_cur = (parsed_cur.hostname or "").lower()
                if "pahe.win" in host_cur or host_cur.endswith("pahe.win"):
                    soup_pahe = BeautifulSoup(html, "html.parser")
                    redirect_link = soup_pahe.select_one("a.redirect[href], a[href*='kwik.']")
                    next_target = (redirect_link.get("href") or "").strip() if redirect_link else ""
                    if not next_target:
                        m_kwik = re.search(
                            r"https?://(?:www\.)?(?:kwik\.(?:cx|si|sh|link)|kwikcdn\.com)/[ef]/[A-Za-z0-9_-]+",
                            html,
                        )
                        next_target = m_kwik.group(0) if m_kwik else ""
                    if next_target and is_safe_url(next_target) and next_target != current_url:
                        referer = current_url
                        current_url = next_target
                        continue
                break

            direct_match = re.search(r"https?://[^'\"\s<>]+\.(?:m3u8|mp4)[^'\"\s<>]*", html)
            if direct_match:
                return direct_match.group(0).rstrip("\\'\"")

            unpacked_list = unpack_all(html)
            if not unpacked_list:
                unpacked_list = [try_unpack(html)]
            if html not in unpacked_list:
                unpacked_list.append(html)

            for unpacked in unpacked_list:
                stream_match = re.search(r"https?://[^'\"\s<>]+\.(?:m3u8|mp4)[^'\"\s<>]*", unpacked)
                if stream_match:
                    return stream_match.group(0).rstrip("\\'\"")

                soup_form = BeautifulSoup(unpacked, "html.parser")
                form = soup_form.find("form")
                token_input = soup_form.find("input", attrs={"name": "_token"}) if form else None
                form_action = (form.get("action") or "").strip() if form else ""
                form_method = (form.get("method") or "GET").strip().upper() if form else ""
                token = (token_input.get("value") or "").strip() if token_input else ""
                if form_action and token and form_method == "POST":
                    post_url = urljoin(current_url, form_action)
                    if not is_safe_url(post_url):
                        continue
                    parsed_cur = urlparse(current_url)
                    post_headers = {
                        "Referer": current_url,
                        "Origin": f"{parsed_cur.scheme}://{parsed_cur.netloc}",
                    }
                    try:
                        async with source_http.async_client(timeout=15.0) as session:
                            post_resp = await session.post(
                                post_url,
                                data={"_token": token},
                                headers=post_headers,
                                follow_redirects=False,
                            )
                            location = post_resp.headers.get("location")
                            if location:
                                return urljoin(post_url, location.rstrip("\\'\""))
                    except VerificationRequired:
                        raise
                    except Exception as exc:
                        logger.debug("[animepahe] Kwik form POST error on %s: %s", post_url, exc)

        except VerificationRequired:
            raise
        except Exception as e:
            logger.warning("[animepahe] Failed resolving Kwik stream (%s): %s", kwik_url, e)

        return None


animepahe_service = AnimepaheService(lazy=True)

from animelab.sdk import PluginCapabilities, SourcePlugin


class Plugin(SourcePlugin):
    capabilities = PluginCapabilities(
        search=True,
        detail=True,
        latest=True,
        popular=False,
        catalogue=True,
        featured=False,
        multi_tags=False,
    )

    def __init__(self, ctx=None, manifest=None) -> None:
        self._impl = AnimepaheService(lazy=True)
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
        pref_srv = preferred_server if (preferred_server and preferred_server != "auto") else None
        pref_q = preferred_quality if (preferred_quality and preferred_quality != "auto") else None
        kwik_source_url = url
        qualities_dict: Dict[str, str] = {}
        selected_quality = pref_q or "HD"
        video_url = ""

        if ("kwik." in url or "pahe." in url) and (
            "/e/" in url or "/f/" in url or "/d/" in url or "pahe.win" in url
        ):
            video_url = await self._impl.extract_kwik_stream(url) or ""
        elif pref_srv and ("kwik." in pref_srv or "pahe." in pref_srv):
            kwik_source_url = pref_srv
            video_url = await self._impl.extract_kwik_stream(pref_srv) or ""
        else:
            sources = await self._impl.get_episode_sources(url)
            target_src = None
            for s in sources:
                q_label = s.get("name") or f"{s.get('quality', 'HD')} ({s.get('audio', 'sub')})"
                kwik_link = s.get("url", "")
                if kwik_link:
                    qualities_dict[q_label] = kwik_link
                if pref_q and (pref_q.lower() in q_label.lower() or pref_q.lower() in str(s.get("quality", "")).lower()):
                    if not target_src:
                        target_src = s
            if not target_src and sources:
                target_src = sources[0]
            if target_src and target_src.get("url"):
                selected_quality = target_src.get("name") or target_src.get("quality", "HD")
                kwik_source_url = target_src["url"]
                video_url = await self._impl.extract_kwik_stream(kwik_source_url) or ""

        if not video_url:
            return {}
        return {
            "videoUrl": video_url,
            "serverType": "kwik",
            "selectedQuality": selected_quality,
            "videoQualities": json.dumps(qualities_dict),
            "headers": self._impl.kwik_headers_for_url(kwik_source_url),
        }

    def get_stream_headers(self, url: str) -> Dict[str, str]:
        return dict(self._impl.kwik_headers_for_url(url))

    def get_allowed_domains(self) -> set[str]:
        return {
            "animepahe.pw", "animepahe.com", "animepahe.org", "animepahe.ru", "animepahe.si", "animepahe.su",
            "i.animepahe.ru", "i.animepahe.com", "i.animepahe.pw", "i.animepahe.org", "i.animepahe.si",
            "kwik.cx", "kwik.si", "kwik.link", "kwik.top", "pahe.win", "owocdn.top", "uwucdn.top",
            "nextcdn.org", "kwikcdn.com",
        }

    def __getattr__(self, name: str):
        return getattr(self._impl, name)


def create_plugin(ctx=None):
    return Plugin(ctx=ctx)
