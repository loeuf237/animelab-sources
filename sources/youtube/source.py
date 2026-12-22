"""Full YouTube source plugin for AnimeLab (SDK v1).

Supports:
- Keyword search across YouTube (`ytsearch20:...`)
- Direct URL paste in search (videos, `youtu.be`, Shorts, live, embeds,
  playlists, `@handles`, `/channel/...`, `/c/...`, `/user/...`)
- Discovery feeds (`get_latest_releases`, `get_popular_anime`)
- Complete detail view for both single videos (1 episode) and playlists /
  channels (up to 200 episodes)
- Direct delegation to the `youtube` extractor plugin (or AnimeLab's built-in
  `yt-dlp` fallback) with multi-quality, DASH audio muxing, and subtitles
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Any
from urllib.parse import parse_qs, urlparse

from animelab.sdk import (
    AnimeDetail,
    AnimeResult,
    Episode,
    PluginCapabilities,
    SourcePlugin,
)

try:
    from animelab.services.network.http import VerificationRequired
except Exception:  # pragma: no cover - standalone test safety
    class VerificationRequired(Exception):  # type: ignore[no-redef]
        pass


logger = logging.getLogger(__name__)

MANIFEST = {
    "id": "youtube",
    "name": "YouTube",
    "version": "1.0.0",
    "apiVersion": 1,
    "kind": "source",
    "format": "python",
    "lang": "all",
    "baseUrl": "https://www.youtube.com",
    "domains": [
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "music.youtube.com",
        "youtu.be",
        "youtube-nocookie.com",
    ],
    "description": (
        "Full YouTube source: search videos/playlists/channels, paste direct links "
        "(videos, Shorts, live, playlists, @handles), browse discovery feeds, "
        "and stream/download with multi-quality & subtitles."
    ),
    "author": "AnimeLab",
    "homepage": "https://www.youtube.com",
    "entry": "source.py",
    "capabilities": {
        "search": True,
        "detail": True,
        "latest": True,
        "popular": True,
        "catalogue": False,
        "featured": False,
        "multi_tags": False,
    },
}

_YOUTUBE_DOMAINS = (
    "youtube.com",
    "youtu.be",
    "youtube-nocookie.com",
)
_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_MAX_PLAYLIST_ITEMS = 200
_SEARCH_COUNT = 20


class _QuietLogger:
    def debug(self, msg: str) -> None:
        pass

    def warning(self, msg: str) -> None:
        pass

    def error(self, msg: str) -> None:
        pass


def _is_youtube_url(text: str) -> bool:
    raw = (text or "").strip()
    if not raw.startswith(("http://", "https://")):
        return False
    try:
        host = (urlparse(raw).hostname or "").lower()
    except Exception:
        return False
    return any(host == d or host.endswith("." + d) for d in _YOUTUBE_DOMAINS)


def _is_collection_url(url: str) -> bool:
    """Return True if *url* refers to a playlist or channel rather than a single video."""
    try:
        parsed = urlparse(url)
        path = (parsed.path or "").lower()
        qs = parse_qs(parsed.query)
        if path == "/playlist" or (qs.get("list") and not qs.get("v")):
            return True
        if (
            path.startswith("/@")
            or path.startswith("/channel/")
            or path.startswith("/c/")
            or path.startswith("/user/")
        ):
            return True
    except Exception:
        pass
    return False


def _normalize_video_url(entry: dict[str, Any]) -> str:
    raw = str(entry.get("webpage_url") or entry.get("url") or "").strip()
    vid = str(entry.get("id") or "").strip()
    if raw.startswith("http://") or raw.startswith("https://"):
        return raw
    if _VIDEO_ID_RE.match(vid):
        return f"https://www.youtube.com/watch?v={vid}"
    return raw


def _pick_thumbnail(entry: dict[str, Any]) -> str:
    direct = str(entry.get("thumbnail") or "").strip()
    if direct.startswith("http"):
        return direct
    thumbs = entry.get("thumbnails") or []
    best_url = ""
    best_width = -1
    for t in thumbs:
        if not isinstance(t, dict):
            continue
        url = str(t.get("url") or "").strip()
        if not url.startswith("http"):
            continue
        width = int(t.get("width") or 0)
        if width >= best_width:
            best_width = width
            best_url = url
    if best_url:
        return best_url
    vid = str(entry.get("id") or "").strip()
    if _VIDEO_ID_RE.match(vid):
        return f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
    return ""


def _format_duration(seconds: Any) -> str:
    try:
        total = int(float(seconds))
    except (TypeError, ValueError):
        return ""
    if total <= 0:
        return ""
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def _format_upload_date(raw: Any) -> str | None:
    text = str(raw or "").strip()
    if len(text) == 8 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:8]}"
    return None


def _active_proxy_url() -> str | None:
    try:
        from animelab.services.network.proxy import proxy_service

        if hasattr(proxy_service, "get_active_proxy_url"):
            val = proxy_service.get_active_proxy_url()
            if val:
                return str(val)
        cfg = getattr(proxy_service, "get_proxy_config", None)
        if callable(cfg):
            info = cfg() or {}
            if info.get("enabled") and info.get("url"):
                return str(info["url"])
    except Exception:
        pass
    return None


def _entry_to_result(entry: dict[str, Any], source_id: str) -> AnimeResult | None:
    url = _normalize_video_url(entry)
    title = str(entry.get("title") or "").strip()
    if not url or not title:
        return None
    if title.lower() in ("[deleted video]", "[private video]"):
        return None

    is_collection = _is_collection_url(url) or entry.get("_type") in ("playlist", "channel")
    is_live = bool(entry.get("is_live")) or str(entry.get("live_status") or "") == "is_live"
    duration = _format_duration(entry.get("duration"))
    channel = str(entry.get("channel") or entry.get("uploader") or "").strip()

    if is_live:
        info = "LIVE"
        item_type = "Live"
    elif is_collection:
        count = entry.get("playlist_count")
        info = f"{count} videos" if isinstance(count, int) and count > 0 else "Playlist"
        item_type = "Playlist"
    else:
        info = duration or "Video"
        item_type = "Video"

    genres = [channel] if channel else []
    vid = str(entry.get("id") or url).strip()
    return AnimeResult(
        id=vid,
        title=title,
        imageUrl=_pick_thumbnail(entry),
        url=url,
        version="VO",
        type=item_type,
        episodeInfo=info,
        source=source_id,
        genres=genres,
    )


class Plugin(SourcePlugin):
    """Full YouTube source plugin using yt-dlp."""

    id = "youtube"
    name = "YouTube"
    lang = "all"
    base_url = "https://www.youtube.com"
    version = "1.0.0"
    runtime = "sdk-python"
    domains = tuple(MANIFEST["domains"])
    capabilities = PluginCapabilities(
        search=True,
        detail=True,
        latest=True,
        popular=True,
        catalogue=False,
        featured=False,
        multi_tags=False,
    )

    async def _run_ytdlp(
        self,
        target: str,
        *,
        flat: bool = True,
        playlist_end: int | None = None,
        playlist_start: int | None = None,
    ) -> dict[str, Any] | None:
        try:
            import yt_dlp
        except ImportError:
            logger.warning("[youtube] yt-dlp is not installed in this environment")
            return None

        proxy_url = _active_proxy_url()

        def _sync() -> dict[str, Any] | None:
            opts: dict[str, Any] = {
                "quiet": True,
                "no_warnings": True,
                "skip_download": True,
                "ignoreerrors": True,
                "logger": _QuietLogger(),
                "http_headers": {
                    "Referer": "https://www.youtube.com/",
                },
            }
            if flat:
                opts["extract_flat"] = "in_playlist"
            if playlist_start is not None:
                opts["playliststart"] = playlist_start
            if playlist_end is not None:
                opts["playlistend"] = playlist_end
            if proxy_url:
                opts["proxy"] = proxy_url
            with yt_dlp.YoutubeDL(opts) as ydl:
                return ydl.extract_info(target, download=False)

        try:
            return await asyncio.to_thread(_sync)
        except VerificationRequired:
            raise
        except Exception as exc:
            msg = str(exc)
            if "Sign in to confirm" in msg or "confirm you're not a bot" in msg.lower():
                raise VerificationRequired(target) from exc
            logger.debug("[youtube] yt-dlp failed for %s: %s", target, exc)
            return None

    async def search_anime(self, query: str) -> list[AnimeResult]:
        clean = (query or "").strip()
        if not clean:
            return []

        # Direct YouTube URL pasted into Search (video, Short, live, playlist, @handle, channel).
        if _is_youtube_url(clean):
            info = await self._run_ytdlp(clean, flat=True, playlist_end=1 if _is_collection_url(clean) else None)
            if isinstance(info, dict):
                result = _entry_to_result(info, self.id)
                if result is not None:
                    return [result]
            return [
                AnimeResult(
                    id=clean,
                    title=clean,
                    imageUrl="",
                    url=clean,
                    version="VO",
                    type="Playlist" if _is_collection_url(clean) else "Video",
                    episodeInfo="Direct URL",
                    source=self.id,
                )
            ]

        info = await self._run_ytdlp(f"ytsearch{_SEARCH_COUNT}:{clean}", flat=True)
        if not isinstance(info, dict):
            return []

        results: list[AnimeResult] = []
        seen_urls: set[str] = set()
        for entry in info.get("entries") or []:
            if not isinstance(entry, dict):
                continue
            item = _entry_to_result(entry, self.id)
            if item is None or item.url in seen_urls:
                continue
            seen_urls.add(item.url)
            results.append(item)
        return results

    async def get_latest_releases(self) -> list[AnimeResult]:
        return await self.search_anime("anime latest trailer episode")

    async def get_popular_anime(self, page: int = 1) -> list[AnimeResult]:
        page_num = max(1, int(page or 1))
        start = (page_num - 1) * _SEARCH_COUNT + 1
        end = start + _SEARCH_COUNT - 1
        info = await self._run_ytdlp(
            f"ytsearch{end}:anime popular",
            flat=True,
            playlist_start=start,
            playlist_end=end,
        )
        if not isinstance(info, dict):
            return []
        results: list[AnimeResult] = []
        for entry in info.get("entries") or []:
            if not isinstance(entry, dict):
                continue
            item = _entry_to_result(entry, self.id)
            if item is not None:
                results.append(item)
        return results

    async def get_anime_detail(self, url: str) -> AnimeDetail | None:
        clean_url = (url or "").strip()
        if not clean_url:
            return None

        is_collection = _is_collection_url(clean_url)
        info = await self._run_ytdlp(
            clean_url,
            flat=is_collection,
            playlist_end=_MAX_PLAYLIST_ITEMS if is_collection else None,
        )
        if not isinstance(info, dict):
            return None

        entries = info.get("entries")
        if isinstance(entries, list) and entries:
            episodes: list[Episode] = []
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                ep_url = _normalize_video_url(entry)
                ep_title = str(entry.get("title") or "").strip()
                if not ep_url or not ep_title:
                    continue
                if ep_title.lower() in ("[deleted video]", "[private video]"):
                    continue
                ep_num = len(episodes) + 1
                duration = _format_duration(entry.get("duration"))
                episodes.append(
                    Episode(
                        number=ep_num,
                        title=ep_title,
                        playerUrl=ep_url,
                        downloadPageUrl=ep_url,
                        thumbnailUrl=_pick_thumbnail(entry) or None,
                        version="VO",
                        nativeMetadata={
                            "duration": duration,
                            "durationSeconds": entry.get("duration"),
                            "uploader": entry.get("channel") or entry.get("uploader") or "",
                        },
                    )
                )

            channel_name = str(info.get("channel") or info.get("uploader") or "").strip() or None
            thumb = _pick_thumbnail(info)
            if not thumb and episodes:
                thumb = episodes[0].thumbnailUrl or ""
            return AnimeDetail(
                title=str(info.get("title") or clean_url).strip(),
                synopsis=str(info.get("description") or "").strip() or None,
                imageUrl=thumb,
                bannerUrl=thumb or None,
                version="VO",
                studio=channel_name,
                url=clean_url,
                genres=[g for g in (info.get("tags") or [])[:8] if isinstance(g, str)] or ["YouTube"],
                episodes=episodes,
                source=self.id,
                releaseDate=_format_upload_date(info.get("upload_date")),
                nativeMetadata={"type": "playlist", "count": len(episodes)},
            )

        # Single video / Short / Live / Embed
        video_url = _normalize_video_url(info) or clean_url
        title = str(info.get("title") or video_url).strip()
        thumb = _pick_thumbnail(info)
        channel_name = str(info.get("channel") or info.get("uploader") or "").strip() or None
        duration = _format_duration(info.get("duration"))
        episode = Episode(
            number=1,
            title=title,
            playerUrl=video_url,
            downloadPageUrl=video_url,
            thumbnailUrl=thumb or None,
            version="VO",
            synopsis=str(info.get("description") or "").strip() or None,
            nativeMetadata={
                "duration": duration,
                "durationSeconds": info.get("duration"),
                "isLive": bool(info.get("is_live")),
                "viewCount": info.get("view_count"),
            },
        )
        return AnimeDetail(
            title=title,
            synopsis=str(info.get("description") or "").strip() or None,
            imageUrl=thumb,
            bannerUrl=thumb or None,
            version="VO",
            studio=channel_name,
            url=video_url,
            genres=[g for g in (info.get("tags") or [])[:8] if isinstance(g, str)] or ["YouTube"],
            episodes=[episode],
            source=self.id,
            releaseDate=_format_upload_date(info.get("upload_date")),
            nativeMetadata={
                "type": "video",
                "duration": duration,
                "isLive": bool(info.get("is_live")),
            },
        )

    async def get_episode_sources(self, url: str) -> list[dict[str, Any]]:
        clean = (url or "").split("#", 1)[0].strip()
        if not clean:
            return []
        return [
            {
                "url": clean,
                "server": "YouTube",
                "quality": "auto",
                "headers": {"Referer": "https://www.youtube.com/"},
            }
        ]

    async def resolve_stream(
        self,
        url: str,
        *,
        referer: str | None = None,
        preferred_quality: str | None = None,
    ):
        return await self.ctx.extractors.resolve(
            url,
            referer=referer or self.base_url,
            preferred_quality=preferred_quality,
        )


YouTubeSource = Plugin

__all__ = ["MANIFEST", "Plugin", "YouTubeSource"]
