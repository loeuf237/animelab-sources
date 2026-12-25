"""Full YouTube source plugin for AnimeLab (SDK v1).

Uses direct YouTube InnerTube HTTP endpoints (`/search`, `/next`, `/browse`,
`/navigation/resolve_url`, and `/oembed`) for fast, resilient metadata that
does NOT call `/player` (avoiding LOGIN_REQUIRED failures just to search or
open a video detail page), with a clean `yt-dlp` flat fallback.

Supports:
- Fast keyword search (videos, Shorts, playlists, channels)
- Direct URL paste in search (videos, `youtu.be`, Shorts, live, embeds,
  playlists, `@handles`, `/channel/...`, `/c/...`, `/user/...`)
- Discovery feeds (`get_latest_releases` sorted by upload date,
  `get_popular_anime` sorted by view count)
- Detail view for single videos (1 episode) and playlists / channels
  (up to 200 episodes, supporting both legacy renderers and 2026
  `lockupViewModel` items with continuation paging)
"""
from __future__ import annotations

import asyncio
import logging
import re
import shutil
from datetime import datetime
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx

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
    "version": "1.2.0",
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
        "Full YouTube source (InnerTube + yt-dlp fallback): fast search, direct links "
        "(videos, Shorts, live, playlists, @handles), discovery feeds, and "
        "multi-quality streaming/download with subtitles."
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
_CHANNEL_ID_RE = re.compile(r"^UC[A-Za-z0-9_-]{22}$")
_MAX_PLAYLIST_ITEMS = 200
_MAX_CONTINUATIONS = 4
_SEARCH_COUNT = 20
_INNERTUBE_BASE = "https://www.youtube.com/youtubei/v1"
_INNERTUBE_CONTEXT: dict[str, Any] = {
    "client": {
        "clientName": "WEB",
        "clientVersion": "2.20260101.00.00",
        "hl": "en",
        "gl": "US",
    }
}
_DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Content-Type": "application/json",
    "Origin": "https://www.youtube.com",
    "Referer": "https://www.youtube.com/",
}
_CHANNEL_VIDEOS_PARAMS = "EgZ2aWRlb3PyBgQKAjoA"
_SORT_UPLOAD_DATE_PARAMS = "CAI%3D"
_SORT_VIEW_COUNT_PARAMS = "CAM%3D"
_HTTP_TIMEOUT = 15.0


class _QuietLogger:
    def debug(self, msg: str) -> None:
        pass

    def warning(self, msg: str) -> None:
        pass

    def error(self, msg: str) -> None:
        pass


def _is_bot_check_error(msg: str) -> bool:
    norm = (msg or "").replace("\u2019", "'").replace("\u2018", "'").lower()
    return (
        "sign in to confirm" in norm
        or "confirm you're not a bot" in norm
        or "not a bot" in norm
    )


def _detect_js_runtimes() -> dict[str, dict[str, str]]:
    for rt in ("deno", "node", "bun", "quickjs"):
        if shutil.which(rt):
            return {rt: {}}
    return {}


def _is_youtube_url(text: str) -> bool:
    raw = (text or "").strip()
    if not raw.startswith(("http://", "https://")):
        return False
    try:
        host = (urlparse(raw).hostname or "").lower()
    except Exception:
        return False
    return any(host == d or host.endswith("." + d) for d in _YOUTUBE_DOMAINS)


def _extract_video_id(url: str) -> str | None:
    raw = (url or "").split("#", 1)[0].strip()
    if not raw:
        return None
    if _VIDEO_ID_RE.match(raw):
        return raw
    try:
        parsed = urlparse(raw)
        host = (parsed.hostname or "").lower()
        path = parsed.path or ""
        if host == "youtu.be":
            vid = path.strip("/").split("/", 1)[0]
            if _VIDEO_ID_RE.match(vid):
                return vid
        if "youtube.com" in host or "youtube-nocookie.com" in host:
            if path.startswith(("/shorts/", "/live/", "/embed/", "/v/")):
                parts = [p for p in path.split("/") if p]
                if len(parts) >= 2 and _VIDEO_ID_RE.match(parts[1]):
                    return parts[1]
            if path == "/watch":
                vid = (parse_qs(parsed.query).get("v") or [""])[0]
                if _VIDEO_ID_RE.match(vid):
                    return vid
    except Exception:
        pass
    return None


def _extract_playlist_id(url: str) -> str | None:
    try:
        parsed = urlparse((url or "").strip())
        qs = parse_qs(parsed.query)
        plist = (qs.get("list") or [""])[0].strip()
        if plist and (parsed.path == "/playlist" or not qs.get("v")):
            return plist
    except Exception:
        pass
    return None


def _is_collection_url(url: str) -> bool:
    try:
        parsed = urlparse((url or "").strip())
        path = (parsed.path or "").lower()
        qs = parse_qs(parsed.query)
        if path == "/playlist" or (qs.get("list") and not qs.get("v")):
            return True
        if path.startswith(("/@", "/channel/", "/c/", "/user/")):
            return True
    except Exception:
        pass
    return False


def _is_channel_url(url: str) -> bool:
    try:
        path = (urlparse((url or "").strip()).path or "").lower()
        return path.startswith(("/@", "/channel/", "/c/", "/user/"))
    except Exception:
        return False


def _canonical_video_url(video_id: str) -> str:
    return f"https://www.youtube.com/watch?v={video_id}"


def _normalize_video_url(entry: dict[str, Any]) -> str:
    raw = str(entry.get("webpage_url") or entry.get("url") or "").strip()
    vid = str(entry.get("id") or "").strip()
    if raw.startswith(("http://", "https://")):
        return raw
    if _VIDEO_ID_RE.match(vid):
        return _canonical_video_url(vid)
    return raw


def _text_of(node: Any) -> str:
    if isinstance(node, str):
        return node.strip()
    if not isinstance(node, dict):
        return ""
    for key in ("simpleText", "content"):
        val = node.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    runs = node.get("runs")
    if isinstance(runs, list):
        joined = "".join(str(r.get("text") or "") for r in runs if isinstance(r, dict)).strip()
        if joined:
            return joined
    return ""


def _pick_thumbnail_from_list(thumbs: Any, fallback_video_id: str = "") -> str:
    best_url = ""
    best_width = -1
    if isinstance(thumbs, list):
        for t in thumbs:
            if not isinstance(t, dict):
                continue
            url = str(t.get("url") or "").strip()
            if url.startswith("//"):
                url = "https:" + url
            if not url.startswith("http"):
                continue
            width = int(t.get("width") or 0)
            if width >= best_width:
                best_width = width
                best_url = url
    if best_url:
        return best_url
    if fallback_video_id and _VIDEO_ID_RE.match(fallback_video_id):
        return f"https://i.ytimg.com/vi/{fallback_video_id}/hqdefault.jpg"
    return ""


def _pick_thumbnail(entry: dict[str, Any]) -> str:
    direct = str(entry.get("thumbnail") or "").strip()
    if direct.startswith("http"):
        return direct
    vid = str(entry.get("id") or "").strip()
    return _pick_thumbnail_from_list(entry.get("thumbnails"), fallback_video_id=vid)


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


def _parse_duration_seconds(label: str) -> int | None:
    clean = (label or "").strip()
    if not clean or not re.match(r"^\d+(?::\d{2}){1,2}$", clean):
        return None
    parts = [int(p) for p in clean.split(":")]
    if len(parts) == 2:
        return parts[0] * 60 + parts[1]
    if len(parts) == 3:
        return parts[0] * 3600 + parts[1] * 60 + parts[2]
    return None


def _parse_display_date(raw: str) -> str | None:
    text = (raw or "").strip()
    if not text:
        return None
    if len(text) == 8 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:8]}"
    # Strip prefixes like "Premiered " / "Streamed live on "
    cleaned = re.sub(r"^(?:premiered|streamed live on|published on)\s+", "", text, flags=re.IGNORECASE).strip()
    for fmt in ("%b %d, %Y", "%B %d, %Y", "%d %b %Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(cleaned, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def _mark_verification_required(target_url: str) -> None:
    if not target_url:
        return
    try:
        from animelab.services.network.http import source_http

        state = source_http.state(target_url)
        if not state.blocked_url:
            state.blocked_url = target_url
    except Exception:
        pass


def _active_proxy_url() -> str | None:
    try:
        from animelab.services.network.proxy import proxy_service

        if hasattr(proxy_service, "get_active_proxy"):
            val = proxy_service.get_active_proxy()
            if val:
                return str(val)
        cfg = getattr(proxy_service, "get_proxy_settings", None)
        if callable(cfg):
            info = cfg() or {}
            if info.get("enabled") and info.get("customUrl"):
                return str(info["customUrl"])
    except Exception:
        pass
    return None


def _walk_find(obj: Any, target_keys: set[str], out: list[tuple[str, Any]], max_items: int = 250, depth: int = 0) -> None:
    if depth > 18 or len(out) >= max_items:
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in target_keys and isinstance(v, dict):
                out.append((k, v))
                if len(out) >= max_items:
                    return
                continue
            _walk_find(v, target_keys, out, max_items, depth + 1)
    elif isinstance(obj, list):
        for item in obj:
            _walk_find(item, target_keys, out, max_items, depth + 1)


def _find_continuations(obj: Any) -> list[str]:
    found: list[tuple[str, Any]] = []
    _walk_find(obj, {"continuationCommand"}, found, max_items=10)
    tokens: list[str] = []
    for _, cmd in found:
        tok = cmd.get("token")
        if isinstance(tok, str) and tok and tok not in tokens:
            tokens.append(tok)
    return tokens


def _parse_video_renderer(vr: dict[str, Any], source_id: str) -> AnimeResult | None:
    vid = str(vr.get("videoId") or "").strip()
    if not _VIDEO_ID_RE.match(vid):
        return None
    title = _text_of(vr.get("title"))
    if not title or title.lower() in ("[deleted video]", "[private video]"):
        return None
    thumb = _pick_thumbnail_from_list(
        (vr.get("thumbnail") or {}).get("thumbnails"),
        fallback_video_id=vid,
    )
    channel = _text_of(vr.get("ownerText")) or _text_of(vr.get("shortBylineText")) or _text_of(vr.get("longBylineText"))
    duration = _text_of(vr.get("lengthText"))
    is_live = False
    for badge in vr.get("badges") or []:
        label = str(((badge.get("metadataBadgeRenderer") or {}).get("label") or "")).upper()
        if label == "LIVE":
            is_live = True
            break
    if not duration:
        for ov in vr.get("thumbnailOverlays") or []:
            st = ((ov.get("thumbnailOverlayTimeStatusRenderer") or {}).get("style") or "").upper()
            txt = _text_of((ov.get("thumbnailOverlayTimeStatusRenderer") or {}).get("text"))
            if st == "LIVE" or txt.upper() == "LIVE":
                is_live = True
                break
            if txt:
                duration = txt
                break
    return AnimeResult(
        id=vid,
        title=title,
        imageUrl=thumb,
        url=_canonical_video_url(vid),
        version="VO",
        type="Live" if is_live else "Video",
        episodeInfo="LIVE" if is_live else (duration or "Video"),
        source=source_id,
        genres=[channel] if channel else [],
    )


def _parse_playlist_renderer(pr: dict[str, Any], source_id: str) -> AnimeResult | None:
    pid = str(pr.get("playlistId") or "").strip()
    title = _text_of(pr.get("title"))
    if not pid or not title:
        return None
    thumbs: list[dict[str, Any]] = []
    for t in pr.get("thumbnails") or []:
        if isinstance(t, dict) and isinstance(t.get("thumbnails"), list):
            thumbs.extend(t["thumbnails"])
        elif isinstance(t, dict) and t.get("url"):
            thumbs.append(t)
    count = str(pr.get("videoCount") or "").strip()
    channel = _text_of(pr.get("shortBylineText")) or _text_of(pr.get("longBylineText"))
    return AnimeResult(
        id=pid,
        title=title,
        imageUrl=_pick_thumbnail_from_list(thumbs),
        url=f"https://www.youtube.com/playlist?list={pid}",
        version="VO",
        type="Playlist",
        episodeInfo=f"{count} videos" if count else "Playlist",
        source=source_id,
        genres=[channel] if channel else [],
    )


def _parse_channel_renderer(cr: dict[str, Any], source_id: str) -> AnimeResult | None:
    cid = str(cr.get("channelId") or "").strip()
    title = _text_of(cr.get("title"))
    if not cid or not title:
        return None
    canonical = ""
    nav_url = str(
        (((cr.get("navigationEndpoint") or {}).get("commandMetadata") or {}).get("webCommandMetadata") or {}).get("url")
        or ""
    ).strip()
    if nav_url.startswith("/"):
        canonical = f"https://www.youtube.com{nav_url}"
    else:
        canonical = f"https://www.youtube.com/channel/{cid}"
    return AnimeResult(
        id=cid,
        title=title,
        imageUrl=_pick_thumbnail_from_list((cr.get("thumbnail") or {}).get("thumbnails")),
        url=canonical,
        version="VO",
        type="Playlist",
        episodeInfo="Channel",
        source=source_id,
        genres=[title],
    )


def _parse_lockup_view_model(lvm: dict[str, Any], source_id: str) -> AnimeResult | None:
    content_id = str(lvm.get("contentId") or "").strip()
    ctype = str(lvm.get("contentType") or "").upper()
    meta_vm = (lvm.get("metadata") or {}).get("lockupMetadataViewModel") or {}
    title = _text_of(meta_vm.get("title"))
    if not content_id or not title or title.lower() in ("[deleted video]", "[private video]"):
        return None

    thumbs = (
        (((lvm.get("contentImage") or {}).get("thumbnailViewModel") or {}).get("image") or {}).get("sources")
        or []
    )
    if not thumbs:
        thumbs = (
            (
                (
                    ((lvm.get("contentImage") or {}).get("collectionThumbnailViewModel") or {}).get(
                        "primaryThumbnail"
                    )
                    or {}
                ).get("thumbnailViewModel")
                or {}
            )
            .get("image", {})
            .get("sources")
            or []
        )

    duration = ""
    is_live = False
    overlays = (((lvm.get("contentImage") or {}).get("thumbnailViewModel") or {}).get("overlays")) or []
    for ov in overlays:
        for badge in ((ov.get("thumbnailBottomOverlayViewModel") or {}).get("badges")) or []:
            txt = _text_of((badge.get("thumbnailBadgeViewModel") or {}).get("text"))
            if txt.upper() == "LIVE":
                is_live = True
            elif txt and not duration:
                duration = txt

    channel = ""
    rows = (((meta_vm.get("metadata") or {}).get("contentMetadataViewModel") or {}).get("metadataRows")) or []
    if rows and isinstance(rows[0], dict):
        parts = rows[0].get("metadataParts") or []
        if parts and isinstance(parts[0], dict):
            channel = _text_of(parts[0].get("text"))

    if "PLAYLIST" in ctype or (not _VIDEO_ID_RE.match(content_id) and content_id.startswith(("PL", "OL", "RD", "UU"))):
        return AnimeResult(
            id=content_id,
            title=title,
            imageUrl=_pick_thumbnail_from_list(thumbs),
            url=f"https://www.youtube.com/playlist?list={content_id}",
            version="VO",
            type="Playlist",
            episodeInfo=duration or "Playlist",
            source=source_id,
            genres=[channel] if channel else [],
        )
    if not _VIDEO_ID_RE.match(content_id):
        return None
    return AnimeResult(
        id=content_id,
        title=title,
        imageUrl=_pick_thumbnail_from_list(thumbs, fallback_video_id=content_id),
        url=_canonical_video_url(content_id),
        version="VO",
        type="Live" if is_live else "Video",
        episodeInfo="LIVE" if is_live else (duration or "Video"),
        source=source_id,
        genres=[channel] if channel else [],
    )


def _parse_shorts_lockup(sl: dict[str, Any], source_id: str) -> AnimeResult | None:
    vid = str(
        ((((sl.get("onTap") or {}).get("innertubeCommand") or {}).get("reelWatchEndpoint") or {}).get("videoId"))
        or ""
    ).strip()
    if not _VIDEO_ID_RE.match(vid):
        return None
    title = _text_of(((sl.get("overlayMetadata") or {}).get("primaryText")))
    if not title:
        return None
    thumbs = ((sl.get("thumbnail") or {}).get("sources")) or []
    return AnimeResult(
        id=vid,
        title=title,
        imageUrl=_pick_thumbnail_from_list(thumbs, fallback_video_id=vid),
        url=_canonical_video_url(vid),
        version="VO",
        type="Video",
        episodeInfo="Short",
        source=source_id,
    )


def _entry_to_result(entry: dict[str, Any], source_id: str) -> AnimeResult | None:
    url = _normalize_video_url(entry)
    title = str(entry.get("title") or "").strip()
    if not url or not title or title.lower() in ("[deleted video]", "[private video]"):
        return None
    is_collection = _is_collection_url(url) or entry.get("_type") in ("playlist", "channel")
    is_live = bool(entry.get("is_live")) or str(entry.get("live_status") or "") == "is_live"
    duration = _format_duration(entry.get("duration"))
    channel = str(entry.get("channel") or entry.get("uploader") or "").strip()
    if is_live:
        info, item_type = "LIVE", "Live"
    elif is_collection:
        count = entry.get("playlist_count")
        info = f"{count} videos" if isinstance(count, int) and count > 0 else "Playlist"
        item_type = "Playlist"
    else:
        info, item_type = (duration or "Video"), "Video"
    return AnimeResult(
        id=str(entry.get("id") or url).strip(),
        title=title,
        imageUrl=_pick_thumbnail(entry),
        url=url,
        version="VO",
        type=item_type,
        episodeInfo=info,
        source=source_id,
        genres=[channel] if channel else [],
    )


def _parse_innertube_search_items(data: dict[str, Any], source_id: str, limit: int = _SEARCH_COUNT) -> list[AnimeResult]:
    found: list[tuple[str, Any]] = []
    targets = {"videoRenderer", "playlistRenderer", "channelRenderer", "lockupViewModel", "shortsLockupViewModel"}
    _walk_find(data, targets, found, max_items=max(limit * 6, 80))
    results: list[AnimeResult] = []
    seen_urls: set[str] = set()
    for kind, node in found:
        item: AnimeResult | None = None
        if kind == "videoRenderer":
            item = _parse_video_renderer(node, source_id)
        elif kind == "playlistRenderer":
            item = _parse_playlist_renderer(node, source_id)
        elif kind == "channelRenderer":
            item = _parse_channel_renderer(node, source_id)
        elif kind == "lockupViewModel":
            item = _parse_lockup_view_model(node, source_id)
        elif kind == "shortsLockupViewModel":
            item = _parse_shorts_lockup(node, source_id)
        if item is None or item.url in seen_urls:
            continue
        seen_urls.add(item.url)
        results.append(item)
        if len(results) >= limit:
            break
    return results


def _parse_innertube_collection_episodes(data: dict[str, Any], source_id: str, seen_urls: set[str]) -> list[Episode]:
    found: list[tuple[str, Any]] = []
    _walk_find(data, {"playlistVideoRenderer", "videoRenderer", "lockupViewModel"}, found, max_items=_MAX_PLAYLIST_ITEMS)
    episodes: list[Episode] = []
    for kind, node in found:
        item: AnimeResult | None = None
        if kind == "playlistVideoRenderer":
            item = _parse_video_renderer(node, source_id)
        elif kind == "videoRenderer":
            item = _parse_video_renderer(node, source_id)
        elif kind == "lockupViewModel":
            parsed = _parse_lockup_view_model(node, source_id)
            if parsed and parsed.type in ("Video", "Live"):
                item = parsed
        if item is None or item.url in seen_urls:
            continue
        seen_urls.add(item.url)
        duration_label = "" if item.episodeInfo in ("Video", "LIVE") else item.episodeInfo
        episodes.append(
            Episode(
                number=len(episodes) + 1,
                title=item.title,
                playerUrl=item.url,
                downloadPageUrl=item.url,
                thumbnailUrl=item.imageUrl or None,
                version="VO",
                nativeMetadata={
                    "duration": duration_label,
                    "durationSeconds": _parse_duration_seconds(duration_label),
                    "uploader": item.genres[0] if item.genres else "",
                    "isLive": item.type == "Live",
                },
            )
        )
    return episodes


class Plugin(SourcePlugin):
    """Full YouTube source plugin (InnerTube HTTP + yt-dlp fallback)."""

    id = "youtube"
    name = "YouTube"
    lang = "all"
    base_url = "https://www.youtube.com"
    version = "1.2.0"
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

    def _make_client(self) -> httpx.AsyncClient:
        proxy = _active_proxy_url()
        return httpx.AsyncClient(
            headers=_DEFAULT_HEADERS,
            proxy=proxy if proxy else None,
            timeout=_HTTP_TIMEOUT,
            follow_redirects=True,
            http2=False,
        )

    async def _innertube_post(self, endpoint: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        body = {"context": _INNERTUBE_CONTEXT, **payload}
        url = f"{_INNERTUBE_BASE}/{endpoint}?prettyPrint=false"
        try:
            async with self._make_client() as client:
                resp = await client.post(url, json=body)
                if resp.status_code != 200:
                    logger.debug("[youtube] InnerTube %s HTTP %s", endpoint, resp.status_code)
                    return None
                data = resp.json()
                return data if isinstance(data, dict) else None
        except Exception as exc:
            logger.debug("[youtube] InnerTube %s error: %s", endpoint, exc)
            return None

    async def _fetch_oembed(self, video_url: str) -> dict[str, Any] | None:
        try:
            async with self._make_client() as client:
                resp = await client.get(
                    "https://www.youtube.com/oembed",
                    params={"url": video_url, "format": "json"},
                )
                if resp.status_code == 200:
                    data = resp.json()
                    return data if isinstance(data, dict) else None
        except Exception as exc:
            logger.debug("[youtube] oembed failed for %s: %s", video_url, exc)
        return None

    async def _run_ytdlp_flat(
        self,
        target: str,
        *,
        playlist_end: int | None = None,
        playlist_start: int | None = None,
    ) -> dict[str, Any] | None:
        try:
            import yt_dlp
        except ImportError:
            logger.warning("[youtube] yt-dlp is not installed in this environment")
            return None

        proxy_url = _active_proxy_url()
        js_runtimes = _detect_js_runtimes()

        def _sync() -> dict[str, Any] | None:
            opts: dict[str, Any] = {
                "quiet": True,
                "no_warnings": True,
                "skip_download": True,
                "ignoreerrors": False,
                "extract_flat": True,
                "socket_timeout": 12,
                "logger": _QuietLogger(),
                "http_headers": {"Referer": "https://www.youtube.com/"},
            }
            if js_runtimes:
                opts["js_runtimes"] = js_runtimes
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
            if _is_bot_check_error(str(exc)):
                _mark_verification_required(target)
                raise VerificationRequired(target) from exc
            logger.debug("[youtube] yt-dlp flat failed for %s: %s", target, exc)
            return None

    async def _search_innertube(
        self,
        query: str,
        *,
        params: str | None = None,
        page: int = 1,
        limit: int = _SEARCH_COUNT,
    ) -> list[AnimeResult]:
        payload: dict[str, Any] = {"query": query}
        if params:
            payload["params"] = params
        data = await self._innertube_post("search", payload)
        if not data:
            return []
        if page > 1:
            current = data
            for _ in range(page - 1):
                tokens = _find_continuations(current)
                if not tokens:
                    break
                nxt = await self._innertube_post("search", {"continuation": tokens[0]})
                if not nxt:
                    break
                current = nxt
            data = current
        return _parse_innertube_search_items(data, self.id, limit=limit)

    async def search_anime(self, query: str) -> list[AnimeResult]:
        clean = (query or "").strip()
        if not clean:
            return []

        if _is_youtube_url(clean):
            detail = await self.get_anime_detail(clean)
            if detail is not None:
                is_col = _is_collection_url(clean)
                return [
                    AnimeResult(
                        id=_extract_video_id(clean) or _extract_playlist_id(clean) or clean,
                        title=detail.title,
                        imageUrl=detail.imageUrl,
                        url=detail.url,
                        version="VO",
                        type="Playlist" if is_col else "Video",
                        episodeInfo=(
                            f"{len(detail.episodes)} videos" if is_col else "Video"
                        ),
                        source=self.id,
                        genres=[detail.studio] if detail.studio else [],
                    )
                ]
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

        results = await self._search_innertube(clean, limit=_SEARCH_COUNT)
        if results:
            return results

        # Fallback to yt-dlp flat search only if InnerTube returned nothing.
        info = await self._run_ytdlp_flat(f"ytsearch{_SEARCH_COUNT}:{clean}")
        if not isinstance(info, dict):
            return []
        out: list[AnimeResult] = []
        seen_urls: set[str] = set()
        for entry in info.get("entries") or []:
            if not isinstance(entry, dict):
                continue
            item = _entry_to_result(entry, self.id)
            if item is None or item.url in seen_urls:
                continue
            seen_urls.add(item.url)
            out.append(item)
        return out

    async def get_latest_releases(self) -> list[AnimeResult]:
        results = await self._search_innertube(
            "anime latest trailer episode",
            params=_SORT_UPLOAD_DATE_PARAMS,
            limit=_SEARCH_COUNT,
        )
        if results:
            return results
        return await self.search_anime("anime latest trailer episode")

    async def get_popular_anime(self, page: int = 1) -> list[AnimeResult]:
        page_num = max(1, int(page or 1))
        results = await self._search_innertube(
            "anime popular",
            params=_SORT_VIEW_COUNT_PARAMS,
            page=page_num,
            limit=_SEARCH_COUNT,
        )
        if results:
            return results
        start = (page_num - 1) * _SEARCH_COUNT + 1
        end = start + _SEARCH_COUNT - 1
        info = await self._run_ytdlp_flat(
            f"ytsearch{end}:anime popular",
            playlist_start=start,
            playlist_end=end,
        )
        if not isinstance(info, dict):
            return []
        out: list[AnimeResult] = []
        for entry in info.get("entries") or []:
            if isinstance(entry, dict):
                item = _entry_to_result(entry, self.id)
                if item is not None:
                    out.append(item)
        return out

    async def _detail_single_video(self, clean_url: str) -> AnimeDetail | None:
        vid = _extract_video_id(clean_url)
        canonical_url = _canonical_video_url(vid) if vid else clean_url
        title = ""
        channel_name: str | None = None
        description: str | None = None
        release_date: str | None = None
        view_count_text = ""
        is_live = False
        thumb = f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg" if vid else ""

        if vid:
            # InnerTube /next returns rich metadata without hitting /player bot checks.
            nxt = await self._innertube_post("next", {"videoId": vid})
            if nxt:
                contents = (
                    (((nxt.get("contents") or {}).get("twoColumnWatchNextResults") or {}).get("results") or {})
                    .get("results") or {}
                ).get("contents") or []
                for block in contents:
                    if not isinstance(block, dict):
                        continue
                    if "videoPrimaryInfoRenderer" in block:
                        p = block["videoPrimaryInfoRenderer"]
                        if not title:
                            title = _text_of(p.get("title"))
                        if not release_date:
                            release_date = _parse_display_date(_text_of(p.get("dateText")))
                        vc_node = (p.get("viewCount") or {}).get("videoViewCountRenderer") or {}
                        if not view_count_text:
                            view_count_text = _text_of(vc_node.get("viewCount"))
                        if vc_node.get("isLive"):
                            is_live = True
                    elif "videoSecondaryInfoRenderer" in block:
                        s = block["videoSecondaryInfoRenderer"]
                        owner = ((s.get("owner") or {}).get("videoOwnerRenderer") or {})
                        if not channel_name:
                            channel_name = _text_of(owner.get("title")) or None
                        if not description:
                            desc = _text_of(s.get("attributedDescription")) or _text_of(s.get("description"))
                            description = desc or None

        if not title or not channel_name or not thumb:
            oe = await self._fetch_oembed(canonical_url)
            if oe:
                title = title or str(oe.get("title") or "").strip()
                channel_name = channel_name or str(oe.get("author_name") or "").strip() or None
                oe_thumb = str(oe.get("thumbnail_url") or "").strip()
                if oe_thumb.startswith("http"):
                    thumb = oe_thumb

        if not title:
            # Final fallback to yt-dlp flat metadata (never raises silently).
            info = await self._run_ytdlp_flat(canonical_url)
            if isinstance(info, dict):
                title = str(info.get("title") or "").strip()
                channel_name = channel_name or str(info.get("channel") or info.get("uploader") or "").strip() or None
                description = description or str(info.get("description") or "").strip() or None
                thumb = _pick_thumbnail(info) or thumb
                release_date = release_date or _parse_display_date(str(info.get("upload_date") or ""))

        if not title:
            return None

        episode = Episode(
            number=1,
            title=title,
            playerUrl=canonical_url,
            downloadPageUrl=canonical_url,
            thumbnailUrl=thumb or None,
            version="VO",
            synopsis=description,
            nativeMetadata={
                "isLive": is_live,
                "viewCountText": view_count_text,
            },
        )
        return AnimeDetail(
            title=title,
            synopsis=description,
            imageUrl=thumb,
            bannerUrl=thumb or None,
            version="VO",
            studio=channel_name,
            url=canonical_url,
            genres=[channel_name] if channel_name else ["YouTube"],
            episodes=[episode],
            source=self.id,
            releaseDate=release_date,
            nativeMetadata={
                "type": "video",
                "isLive": is_live,
                "viewCountText": view_count_text,
            },
        )

    async def _detail_collection(self, clean_url: str) -> AnimeDetail | None:
        browse_id: str | None = None
        params: str | None = None
        playlist_id = _extract_playlist_id(clean_url)
        if playlist_id:
            browse_id = f"VL{playlist_id}" if not playlist_id.startswith("VL") else playlist_id
        elif _is_channel_url(clean_url):
            m = re.search(r"/channel/(UC[A-Za-z0-9_-]{22})", clean_url)
            if m and _CHANNEL_ID_RE.match(m.group(1)):
                browse_id = m.group(1)
            else:
                resolved = await self._innertube_post("navigation/resolve_url", {"url": clean_url})
                if resolved:
                    bid = ((resolved.get("endpoint") or {}).get("browseEndpoint") or {}).get("browseId")
                    if isinstance(bid, str) and bid:
                        browse_id = bid
            params = _CHANNEL_VIDEOS_PARAMS

        if browse_id:
            payload: dict[str, Any] = {"browseId": browse_id}
            if params:
                payload["params"] = params
            data = await self._innertube_post("browse", payload)
            if data:
                seen_urls: set[str] = set()
                episodes = _parse_innertube_collection_episodes(data, self.id, seen_urls)
                page_data = data
                for _ in range(_MAX_CONTINUATIONS):
                    if len(episodes) >= _MAX_PLAYLIST_ITEMS:
                        break
                    tokens = _find_continuations(page_data)
                    if not tokens:
                        break
                    nxt = await self._innertube_post("browse", {"continuation": tokens[-1]})
                    if not nxt:
                        break
                    extra = _parse_innertube_collection_episodes(nxt, self.id, seen_urls)
                    if not extra:
                        break
                    for ep in extra:
                        ep.number = len(episodes) + 1
                        episodes.append(ep)
                        if len(episodes) >= _MAX_PLAYLIST_ITEMS:
                            break
                    page_data = nxt

                if episodes:
                    meta = data.get("metadata") or {}
                    title = (
                        _text_of(((meta.get("playlistMetadataRenderer") or {}).get("title")))
                        or _text_of(((meta.get("channelMetadataRenderer") or {}).get("title")))
                        or _text_of(((data.get("header") or {}).get("pageHeaderRenderer") or {}).get("pageTitle"))
                        or clean_url
                    )
                    description = (
                        _text_of(((meta.get("channelMetadataRenderer") or {}).get("description"))) or None
                    )
                    thumb = episodes[0].thumbnailUrl or ""
                    channel_name = (
                        _text_of(((meta.get("channelMetadataRenderer") or {}).get("title")))
                        or (episodes[0].nativeMetadata.get("uploader") if isinstance(episodes[0].nativeMetadata, dict) else None)
                        or None
                    )
                    return AnimeDetail(
                        title=title,
                        synopsis=description,
                        imageUrl=thumb,
                        bannerUrl=thumb or None,
                        version="VO",
                        studio=channel_name,
                        url=clean_url,
                        genres=["YouTube"],
                        episodes=episodes,
                        source=self.id,
                        nativeMetadata={"type": "playlist", "count": len(episodes)},
                    )

        # Fallback to yt-dlp flat extraction.
        info = await self._run_ytdlp_flat(clean_url, playlist_end=_MAX_PLAYLIST_ITEMS)
        if not isinstance(info, dict):
            return None
        entries = info.get("entries")
        if not isinstance(entries, list) or not entries:
            return None
        episodes = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            ep_url = _normalize_video_url(entry)
            ep_title = str(entry.get("title") or "").strip()
            if not ep_url or not ep_title or ep_title.lower() in ("[deleted video]", "[private video]"):
                continue
            episodes.append(
                Episode(
                    number=len(episodes) + 1,
                    title=ep_title,
                    playerUrl=ep_url,
                    downloadPageUrl=ep_url,
                    thumbnailUrl=_pick_thumbnail(entry) or None,
                    version="VO",
                    nativeMetadata={
                        "duration": _format_duration(entry.get("duration")),
                        "durationSeconds": entry.get("duration"),
                        "uploader": entry.get("channel") or entry.get("uploader") or "",
                    },
                )
            )
        if not episodes:
            return None
        thumb = _pick_thumbnail(info) or (episodes[0].thumbnailUrl or "")
        return AnimeDetail(
            title=str(info.get("title") or clean_url).strip(),
            synopsis=str(info.get("description") or "").strip() or None,
            imageUrl=thumb,
            bannerUrl=thumb or None,
            version="VO",
            studio=str(info.get("channel") or info.get("uploader") or "").strip() or None,
            url=clean_url,
            genres=["YouTube"],
            episodes=episodes,
            source=self.id,
            nativeMetadata={"type": "playlist", "count": len(episodes)},
        )

    async def get_anime_detail(self, url: str) -> AnimeDetail | None:
        clean_url = (url or "").strip()
        if not clean_url:
            return None
        if _is_collection_url(clean_url):
            return await self._detail_collection(clean_url)
        return await self._detail_single_video(clean_url)

    async def get_episode_sources(self, url: str) -> list[dict[str, Any]]:
        clean = (url or "").split("#", 1)[0].strip()
        if not clean:
            return []
        vid = _extract_video_id(clean)
        canonical = _canonical_video_url(vid) if vid else clean
        return [
            {
                "url": canonical,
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
