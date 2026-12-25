"""Full YouTube video extractor plugin for AnimeLab (SDK v1).

Supports regular watch URLs, `youtu.be` short links, Shorts, live streams
(HLS/m3u8), embedded players (`youtube-nocookie.com`), and YouTube Music.
Extracts multi-quality video streams (progressive MP4 and adaptive DASH with
separate best-matching audio tracks for FFmpeg muxing) plus manual and
automatic subtitles.

Routes HTTP requests through AnimeLab's `source_http` session when available
so cookies obtained via AnimeLab's in-app WebView verification are reused,
auto-detects local JS runtimes (`deno`/`node`/`bun`/`quickjs`) for `yt-dlp`,
never swallows errors via `ignoreerrors=True`, and raises `VerificationRequired`
cleanly (handling curly apostrophes) when YouTube requires sign-in.
"""
from __future__ import annotations

import asyncio
import http.cookiejar
import io
import logging
import re
import shutil
from typing import Any
from urllib.parse import parse_qs, urlparse

from animelab.sdk import ExtractorPlugin, ExtractorResult

try:
    from animelab.services.network.http import VerificationRequired, source_http
except Exception:  # pragma: no cover - standalone test safety
    source_http = None  # type: ignore[assignment]

    class VerificationRequired(Exception):  # type: ignore[no-redef]
        pass


logger = logging.getLogger(__name__)

MANIFEST = {
    "id": "youtube-extractor",
    "name": "YouTube Extractor",
    "version": "1.2.0",
    "apiVersion": 1,
    "kind": "extractor",
    "format": "python",
    "lang": "all",
    "domains": [
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "music.youtube.com",
        "youtu.be",
        "youtube-nocookie.com",
        "www.youtube-nocookie.com",
    ],
    "description": (
        "Full YouTube video, Shorts, live stream, and Music extractor "
        "(multi-quality, DASH audio/video, subtitles, auto-captions) powered by "
        "yt-dlp with AnimeLab session cookies & JS runtime detection."
    ),
    "author": "AnimeLab",
    "homepage": "https://www.youtube.com",
    "entry": "extractor.py",
}

_STANDARD_HEIGHTS = (2160, 1440, 1080, 720, 480, 360, 240, 144)
_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_HEIGHT_RE = re.compile(r"(\d{3,4})\s*p?", re.IGNORECASE)
_YOUTUBE_AUTH_COOKIE_NAMES = frozenset({
    "SAPISID",
    "__Secure-3PAPISID",
    "__Secure-1PAPISID",
    "SID",
    "HSID",
    "SSID",
    "LOGIN_INFO",
})


class _QuietLogger:
    def debug(self, msg: str) -> None:
        pass

    def warning(self, msg: str) -> None:
        pass

    def error(self, msg: str) -> None:
        pass


def _is_no_formats_error(msg: str) -> bool:
    norm = (msg or "").lower()
    return "no video formats found" in norm or "requested format is not available" in norm


def _is_bot_check_error(msg: str) -> bool:
    norm = (msg or "").replace("\u2019", "'").replace("\u2018", "'").lower()
    return (
        "sign in to confirm" in norm
        or "confirm you're not a bot" in norm
        or "not a bot" in norm
        or "login_required" in norm
    )


def _has_youtube_auth_cookies(jar: http.cookiejar.CookieJar | None) -> bool:
    if jar is None:
        return False
    return any(cookie.name in _YOUTUBE_AUTH_COOKIE_NAMES for cookie in jar)


def _has_playable_video(info: dict[str, Any] | None) -> bool:
    if not isinstance(info, dict):
        return False
    if info.get("url"):
        return True
    if any(
        isinstance(f, dict) and f.get("url") and f.get("vcodec") != "none"
        for f in (info.get("requested_formats") or [])
    ):
        return True
    return any(
        isinstance(f, dict)
        and f.get("url")
        and f.get("vcodec") != "none"
        and "mhtml" not in str(f.get("protocol") or "").lower()
        for f in (info.get("formats") or [])
    )


def _detect_js_runtimes() -> dict[str, dict[str, str]]:
    for rt in ("deno", "node", "bun", "quickjs"):
        if shutil.which(rt):
            return {rt: {}}
    return {}


_EMBEDDED_JCP_REGISTERED = False


def _ensure_embedded_js_provider() -> bool:
    """Register an embedded V8/WebView EJS challenge provider for yt-dlp when no CLI JS runtime exists."""
    global _EMBEDDED_JCP_REGISTERED
    try:
        from animelab.services.extensions.seanime.runtime import (
            eval_js_script,
            is_embedded_js_available,
        )
    except Exception:
        return False
    if not is_embedded_js_available():
        return False
    if _EMBEDDED_JCP_REGISTERED:
        return True
    try:
        from yt_dlp.extractor.youtube.jsc._builtin.ejs import EJSBaseJCP
        from yt_dlp.extractor.youtube.jsc.provider import (
            JsChallengeProvider,
            JsChallengeProviderError,
            JsChallengeRequest,
            register_preference,
            register_provider,
        )

        @register_provider
        class _AnimelabEmbeddedJsJCP(EJSBaseJCP):
            PROVIDER_NAME = "animelab_embedded_js"
            JS_RUNTIME_NAME = "animelab_embedded_js"

            def is_available(self, /) -> bool:
                return self._available and is_embedded_js_available()

            def _run_js_runtime(self, stdin: str, /) -> str:
                try:
                    return eval_js_script(stdin, timeout_ms=45_000)
                except Exception as exc:
                    raise JsChallengeProviderError(f"Embedded JS solver failed: {exc}") from exc

        @register_preference(_AnimelabEmbeddedJsJCP)
        def _embedded_js_pref(provider: JsChallengeProvider, requests: list[JsChallengeRequest]) -> int:
            return 900

        _EMBEDDED_JCP_REGISTERED = True
        return True
    except Exception as exc:
        logger.debug("[youtube-extractor] Embedded JS challenge provider unavailable: %s", exc)
        return False


def _canonical_youtube_url(url: str) -> str:
    raw = (url or "").split("#", 1)[0].strip()
    if not raw:
        return raw
    try:
        parsed = urlparse(raw)
        host = (parsed.hostname or "").lower()
        path = parsed.path or ""
        if host == "youtu.be":
            vid = path.strip("/").split("/", 1)[0]
            if _VIDEO_ID_RE.match(vid):
                return f"https://www.youtube.com/watch?v={vid}"
        if "youtube.com" in host or "youtube-nocookie.com" in host:
            if path.startswith(("/shorts/", "/live/", "/embed/", "/v/")):
                parts = [p for p in path.split("/") if p]
                if len(parts) >= 2 and _VIDEO_ID_RE.match(parts[1]):
                    return f"https://www.youtube.com/watch?v={parts[1]}"
            if path == "/watch":
                vid = (parse_qs(parsed.query).get("v") or [""])[0]
                if _VIDEO_ID_RE.match(vid):
                    return f"https://www.youtube.com/watch?v={vid}"
    except Exception:
        pass
    return raw


def _parse_preferred_height(preferred_quality: str | None) -> int | None:
    if not preferred_quality:
        return None
    q = preferred_quality.strip().lower()
    mapping = {
        "4k": 2160, "uhd": 2160, "2160": 2160, "2160p": 2160,
        "2k": 1440, "qhd": 1440, "1440": 1440, "1440p": 1440,
        "fhd": 1080, "fullhd": 1080, "full hd": 1080, "1080": 1080, "1080p": 1080,
        "hd": 720, "720": 720, "720p": 720,
        "sd": 480, "480": 480, "480p": 480,
        "360": 360, "360p": 360,
        "240": 240, "240p": 240,
        "144": 144, "144p": 144,
    }
    if q in mapping:
        return mapping[q]
    m = _HEIGHT_RE.search(q)
    if m:
        try:
            return int(m.group(1))
        except ValueError:
            return None
    return None


def _is_audio_only_preference(preferred_quality: str | None) -> bool:
    if not preferred_quality:
        return False
    return preferred_quality.strip().lower() in ("audio", "audio only", "mp3", "m4a", "opus", "bestaudio")


def _format_size_label(size_bytes: int) -> str:
    if size_bytes <= 0:
        return ""
    if size_bytes >= 1024 * 1024 * 1024:
        return f"{size_bytes / (1024 ** 3):.2f} Go"
    return f"{size_bytes / (1024 ** 2):.1f} Mo"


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


def _export_session_cookies(target_url: str) -> http.cookiejar.CookieJar | None:
    if source_http is None:
        return None
    try:
        jar = http.cookiejar.CookieJar()
        seen: set[tuple[str, str, str]] = set()
        for url in (target_url, "https://www.youtube.com/", "https://m.youtube.com/", "https://youtube.com/"):
            state = source_http.state(url)
            with state.condition:
                for c in state.cookies:
                    key = (c.domain or "", c.path or "/", c.name or "")
                    if key in seen:
                        continue
                    seen.add(key)
                    jar.set_cookie(c)
        return jar if len(jar) > 0 else None
    except Exception:
        return None


def _format_score(fmt: dict[str, Any]) -> tuple[int, int, int, float]:
    proto = str(fmt.get("protocol") or "").lower()
    is_direct_http = 1 if proto in ("http", "https") else 0
    ext = str(fmt.get("ext") or "").lower()
    vcodec = str(fmt.get("vcodec") or "").lower()
    codec_rank = 3 if vcodec.startswith("avc1") else (2 if ext == "mp4" else (1 if vcodec.startswith("vp9") else 0))
    tbr = float(fmt.get("tbr") or fmt.get("vbr") or 0.0)
    return (is_direct_http, 1 if ext == "mp4" else 0, codec_rank, tbr)


def _best_audio_format(formats: list[dict[str, Any]], video_ext: str = "mp4") -> dict[str, Any] | None:
    audio_candidates = [
        f for f in formats
        if f.get("url") and f.get("vcodec") == "none" and f.get("acodec") not in (None, "none")
    ]
    if not audio_candidates:
        return None

    def _audio_score(f: dict[str, Any]) -> tuple[int, int, float]:
        ext = str(f.get("ext") or "").lower()
        acodec = str(f.get("acodec") or "").lower()
        if video_ext == "mp4":
            container_match = 2 if ext == "m4a" or acodec.startswith("mp4a") else (1 if ext == "webm" else 0)
        else:
            container_match = 2 if ext == "webm" or acodec.startswith("opus") else (1 if ext == "m4a" else 0)
        lang_pref = int(f.get("language_preference") or 0)
        abr = float(f.get("abr") or f.get("tbr") or 0.0)
        return (lang_pref, container_match, abr)

    return max(audio_candidates, key=_audio_score)


def _extract_subtitles(info: dict[str, Any], base_headers: dict[str, str]) -> list[dict[str, Any]]:
    subtitles: list[dict[str, Any]] = []
    seen: set[tuple[str, bool, str]] = set()
    ext_priority = {"vtt": 3, "srt": 2, "ass": 1, "ttml": 0}
    for key, automatic in (("subtitles", False), ("automatic_captions", True)):
        raw_map = info.get(key) or {}
        if not isinstance(raw_map, dict):
            continue
        for lang, tracks in raw_map.items():
            if not isinstance(tracks, list) or not tracks:
                continue
            usable = [
                t for t in tracks
                if isinstance(t, dict) and t.get("url") and str(t.get("ext") or "").lower() in ext_priority
            ]
            if not usable:
                continue
            chosen = max(usable, key=lambda t: ext_priority.get(str(t.get("ext") or "").lower(), -1))
            ext = str(chosen.get("ext") or "vtt").lower()
            dedup_key = (str(lang).lower(), automatic, ext)
            if dedup_key in seen:
                continue
            seen.add(dedup_key)
            label = str(chosen.get("name") or lang)
            if automatic and "auto" not in label.lower():
                label = f"{label} (auto)"
            subtitles.append(
                {
                    "url": str(chosen["url"]),
                    "lang": str(lang),
                    "label": label,
                    "format": ext,
                    "automatic": automatic,
                    "provenance": "youtube",
                    "headers": {**base_headers, **(chosen.get("http_headers") or {})},
                }
            )
    return subtitles


def _build_quality_map(
    formats: list[dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], dict[str, str], dict[str, str]]:
    by_label: dict[str, dict[str, Any]] = {}
    for fmt in formats:
        if not fmt.get("url") or fmt.get("vcodec") == "none":
            continue
        proto = str(fmt.get("protocol") or "").lower()
        if "mhtml" in proto or str(fmt.get("ext") or "").lower() == "mhtml":
            continue
        height = fmt.get("height")
        if not isinstance(height, int) or height <= 0:
            continue
        snapped = next((h for h in _STANDARD_HEIGHTS if abs(height - h) <= 16), height)
        label = f"{snapped}p"
        prev = by_label.get(label)
        if prev is None or _format_score(fmt) > _format_score(prev):
            by_label[label] = fmt

    ordered = sorted(
        by_label.items(),
        key=lambda item: int(re.sub(r"\D", "", item[0]) or 0),
        reverse=True,
    )
    ordered_map = dict(ordered)
    qualities = {label: str(fmt["url"]) for label, fmt in ordered}
    sizes = {
        label: _format_size_label(int(fmt.get("filesize") or fmt.get("filesize_approx") or 0))
        for label, fmt in ordered
        if int(fmt.get("filesize") or fmt.get("filesize_approx") or 0) > 0
    }
    return ordered_map, qualities, sizes


class Plugin(ExtractorPlugin):
    """YouTube video extractor plugin using yt-dlp + AnimeLab session cookies."""

    id = "youtube-extractor"
    name = "YouTube Extractor"
    version = "1.2.0"
    domains = list(MANIFEST["domains"])

    def get_default_referer(self, url: str) -> str:
        return "https://www.youtube.com/"

    def matches(self, url: str) -> bool:
        if not url:
            return False
        try:
            host = (urlparse(url).hostname or "").lower()
        except Exception:
            return False
        return bool(host) and any(host == d or host.endswith("." + d) for d in self.domains)

    async def extract(
        self,
        url: str,
        referer: str | None = None,
        preferred_quality: str | None = None,
    ) -> ExtractorResult | None:
        if not url or not self.matches(url):
            return None

        target_url = _canonical_youtube_url(url)
        ref = referer or self.get_default_referer(target_url)

        try:
            import yt_dlp
        except ImportError:
            logger.warning("[youtube-extractor] yt-dlp is not installed in this environment")
            return None

        proxy_url = _active_proxy_url()
        js_runtimes = _detect_js_runtimes()
        embedded_js_ok = False if js_runtimes else _ensure_embedded_js_provider()
        has_any_js = bool(js_runtimes) or embedded_js_ok
        session_cookies = _export_session_cookies(target_url)
        has_yt_auth = _has_youtube_auth_cookies(session_cookies)

        def _run_ydl(
            *,
            use_cookies: bool,
            player_clients: list[str] | None = None,
        ) -> dict[str, Any] | None:
            ydl_opts: dict[str, Any] = {
                "quiet": True,
                "no_warnings": True,
                "skip_download": True,
                "noplaylist": True,
                "ignoreerrors": False,
                "extract_flat": False,
                "socket_timeout": 15,
                "logger": _QuietLogger(),
                "http_headers": {"Referer": ref},
            }
            if js_runtimes:
                ydl_opts["js_runtimes"] = js_runtimes
            if has_any_js:
                ydl_opts["remote_components"] = {"ejs:github"}
            if proxy_url:
                ydl_opts["proxy"] = proxy_url
            if player_clients:
                ydl_opts["extractor_args"] = {"youtube": {"player_client": player_clients}}
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                if use_cookies and session_cookies is not None:
                    for cookie in session_cookies:
                        try:
                            ydl.cookiejar.set_cookie(cookie)
                        except Exception:
                            pass
                return ydl.extract_info(target_url, download=False)

        def _extract_sync() -> dict[str, Any] | None:
            # Prefer authenticated extraction first whenever both auth cookies and a JS
            # challenge solver (CLI runtime or Android/Desktop embedded V8) are available.
            attempts: list[tuple[bool, list[str] | None]] = []
            if has_any_js and has_yt_auth:
                attempts.append((True, None))
                attempts.append((False, None))
                attempts.append((False, ["android_sdkless"]))
                attempts.append((False, ["android_vr"]))
            else:
                attempts.append((False, None))
                attempts.append((False, ["android_sdkless"]))
                attempts.append((False, ["android_vr"]))
                if has_yt_auth:
                    attempts.append((True, None))

            saw_bot_check = False
            saw_no_formats = False
            last_exc: Exception | None = None
            for use_cookies, clients in attempts:
                try:
                    candidate = _run_ydl(use_cookies=use_cookies, player_clients=clients)
                    if _has_playable_video(candidate):
                        return candidate
                    saw_no_formats = True
                except VerificationRequired:
                    raise
                except Exception as exc:
                    last_exc = exc
                    msg = str(exc)
                    if _is_bot_check_error(msg):
                        saw_bot_check = True
                    elif _is_no_formats_error(msg):
                        saw_no_formats = True

            if saw_bot_check or (not has_yt_auth and saw_no_formats):
                raise VerificationRequired(target_url) from last_exc
            if last_exc is not None:
                raise last_exc
            return None

        try:
            info = await asyncio.to_thread(_extract_sync)
        except VerificationRequired:
            raise
        except Exception as exc:
            if _is_bot_check_error(str(exc)):
                logger.warning("[youtube-extractor] Sign-in / verification required for %s", target_url)
                raise VerificationRequired(target_url) from exc
            logger.debug("[youtube-extractor] Extraction failed for %s: %s", target_url, exc)
            return None

        if not isinstance(info, dict):
            return None

        formats: list[dict[str, Any]] = [
            f for f in (info.get("formats") or []) if isinstance(f, dict) and f.get("url")
        ]
        headers = self.get_headers(target_url)
        if ref:
            headers["Referer"] = ref
        headers.update(info.get("http_headers") or {})

        if _is_audio_only_preference(preferred_quality):
            best_audio = _best_audio_format(formats, video_ext="mp4")
            if best_audio and best_audio.get("url"):
                a_size = int(best_audio.get("filesize") or best_audio.get("filesize_approx") or -1)
                return ExtractorResult(
                    video_url=str(best_audio["url"]),
                    server_name="YouTube Audio",
                    quality="Audio",
                    qualities={"Audio": str(best_audio["url"])},
                    qualities_sizes={"Audio": _format_size_label(a_size)} if a_size > 0 else {},
                    headers={**headers, **(best_audio.get("http_headers") or {})},
                    size=a_size if a_size > 0 else -1,
                    subtitles=_extract_subtitles(info, headers),
                )

        if info.get("is_live"):
            hls_fmts = [
                f for f in formats
                if "m3u8" in str(f.get("protocol") or "").lower() or ".m3u8" in str(f.get("url") or "").lower()
            ]
            if hls_fmts:
                ordered_map, qualities, sizes = _build_quality_map(hls_fmts)
                selected_label, selected_fmt = (
                    next(iter(ordered_map.items())) if ordered_map else ("Live", hls_fmts[-1])
                )
                return ExtractorResult(
                    video_url=str(selected_fmt["url"]),
                    server_name="YouTube Live",
                    quality=selected_label,
                    qualities=qualities or {"Live": str(selected_fmt["url"])},
                    qualities_sizes=sizes,
                    headers={**headers, **(selected_fmt.get("http_headers") or {})},
                    size=-1,
                )

        ordered_map, qualities, sizes = _build_quality_map(formats)
        if not ordered_map:
            direct = info.get("url")
            if not direct:
                return None
            return ExtractorResult(
                video_url=str(direct),
                server_name="YouTube",
                quality="HD",
                qualities={"HD": str(direct)},
                headers=headers,
                size=int(info.get("filesize") or info.get("filesize_approx") or -1),
                subtitles=_extract_subtitles(info, headers),
            )

        target_height = _parse_preferred_height(preferred_quality)
        if target_height is not None:
            exact = f"{target_height}p"
            if exact in ordered_map:
                selected_label = exact
            else:
                candidates = [(int(re.sub(r"\D", "", lbl) or 0), lbl) for lbl in ordered_map]
                below = [c for c in candidates if c[0] <= target_height]
                selected_label = max(below)[1] if below else min(candidates)[1]
        elif (preferred_quality or "").strip().lower() == "worst":
            selected_label = list(ordered_map.keys())[-1]
        else:
            selected_label = "1080p" if "1080p" in ordered_map else next(iter(ordered_map.keys()))

        selected_fmt = ordered_map[selected_label]
        selected_url = str(selected_fmt["url"])
        selected_ext = str(selected_fmt.get("ext") or "mp4").lower()
        selected_headers = {**headers, **(selected_fmt.get("http_headers") or {})}
        video_size = int(selected_fmt.get("filesize") or selected_fmt.get("filesize_approx") or 0)

        audio_tracks: list[dict[str, Any]] = []
        requirements: list[str] = []
        total_size = video_size

        if selected_fmt.get("acodec") in (None, "none"):
            best_audio = _best_audio_format(formats, video_ext=selected_ext)
            if best_audio and best_audio.get("url"):
                audio_size = int(best_audio.get("filesize") or best_audio.get("filesize_approx") or 0)
                if video_size > 0 and audio_size > 0:
                    total_size = video_size + audio_size
                audio_tracks.append(
                    {
                        "url": str(best_audio["url"]),
                        "lang": str(best_audio.get("language") or "und"),
                        "label": str(best_audio.get("format_note") or best_audio.get("format_id") or "Audio"),
                        "format": str(best_audio.get("ext") or "m4a"),
                        "required": True,
                        "provenance": "youtube",
                        "headers": {**headers, **(best_audio.get("http_headers") or {})},
                    }
                )
                requirements.append("separate_audio")

        return ExtractorResult(
            video_url=selected_url,
            server_name="YouTube",
            quality=selected_label,
            qualities=qualities,
            qualities_sizes=sizes,
            headers=selected_headers,
            size=total_size if total_size > 0 else -1,
            subtitles=_extract_subtitles(info, headers),
            audio_tracks=audio_tracks,
            requirements=requirements,
        )


YouTubeExtractor = Plugin

__all__ = ["MANIFEST", "Plugin", "YouTubeExtractor"]
