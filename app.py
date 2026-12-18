from __future__ import annotations

import base64
import functools
import hmac
import ipaddress
import json
import mimetypes
import os
import queue
import re
import secrets
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlparse, urlunparse

import requests
import yt_dlp
import yt_dlp.cookies as ytdlp_cookies
from yt_dlp.extractor.instagram import InstagramIE
from yt_dlp.extractor.twitter import TwitterIE
from yt_dlp.utils import ExtractorError
from flask import Flask, Response, g, jsonify, redirect, render_template, request, send_file, stream_with_context
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from werkzeug.utils import secure_filename


BASE_DIR = Path(__file__).resolve().parent
IS_VERCEL = bool(os.environ.get("VERCEL"))
WORK_DIR = Path(os.environ.get("DOWNLOAD_DIR", "/tmp/linkdrop" if IS_VERCEL else BASE_DIR / "downloads"))
DEFAULT_MAX_MEDIA_BYTES = (220 if IS_VERCEL else 2048) * 1024 * 1024
MAX_MEDIA_BYTES = int(os.environ.get("MAX_MEDIA_BYTES", DEFAULT_MAX_MEDIA_BYTES))
TOKEN_MAX_AGE = int(os.environ.get("DOWNLOAD_TOKEN_MAX_AGE", 15 * 60))
HTTP_TIMEOUT = int(os.environ.get("HTTP_TIMEOUT", 30))
CHUNK_SIZE = 1024 * 1024
PROGRESS_MIME = "application/vnd.linkdrop.progress"
PROGRESS_HEARTBEAT_SECONDS = 15
MAX_BATCH_ITEMS = 30
BATCH_WARNING_ITEMS = 10
BATCH_DISK_FACTOR = 2.5
MAX_GALLERY_ITEMS = 20
GALLERY_CONCURRENCY = max(1, int(os.environ.get("GALLERY_CONCURRENCY", 4)))
BATCH_CONCURRENCY = max(1, int(os.environ.get("BATCH_CONCURRENCY", 2)))
FFMPEG_TIMEOUT = int(os.environ.get("FFMPEG_TIMEOUT", 60 * 60))
# Seconds one request may spend converting video to H.264. Vercel stops a
# function after 300 seconds on the Hobby plan, so its default leaves room for
# downloading the source and sending the result. 0 turns the check off.
TRANSCODE_TIME_LIMIT = max(0, int(os.environ.get("TRANSCODE_TIME_LIMIT", 240 if IS_VERCEL else 0)))
# Pixels per second that x264 (-preset fast -crf 18) encodes. A 1 vCPU Vercel
# container converted 2560x1440 at 25 fps at about 0.18x real time, roughly 16
# million pixels per second; the default stays slightly below that.
TRANSCODE_PIXEL_RATE = max(1, int(os.environ.get("TRANSCODE_PIXEL_RATE", 15_000_000)))
SUBTITLE_LANGUAGES = ("id", "en")
SUBTITLE_SUFFIXES = {".json3", ".srt", ".vtt", ".ass", ".ssa", ".srv1", ".srv2", ".srv3", ".ttml"}
BURNABLE_SUBTITLE_SUFFIXES = {".srt", ".vtt", ".ass", ".ssa"}
SUBTITLE_STREAM_CODECS = {".mp4": "mov_text", ".m4v": "mov_text", ".mov": "mov_text"}
SUBTITLE_LANGUAGE_TAGS = {"id": ("ind", "Indonesia"), "en": ("eng", "English")}
# White text on a translucent black box, close to YouTube's default captions.
SUBTITLE_STYLE = (
    "Fontname=DejaVu Sans,Fontsize=16,PrimaryColour=&H00FFFFFF,"
    "OutlineColour=&H80000000,BorderStyle=3,Outline=1,Shadow=0,MarginV=18"
)
ACCESS_USERNAME = os.environ.get("ACCESS_USERNAME", "linkdrop").strip() or "linkdrop"
ACCESS_PASSWORD = os.environ.get("ACCESS_PASSWORD", "").strip()
TRUSTED_PROXY_HEADER = os.environ.get("TRUSTED_PROXY_HEADER", "").strip()
FAILED_LOGIN_LIMIT = (10, 10 * 60)
# Days a browser stays signed in after entering ACCESS_PASSWORD once.
ACCESS_SESSION_DAYS = max(1, int(os.environ.get("ACCESS_SESSION_DAYS", 30)))
SESSION_COOKIE = "linkdrop_session"

WORK_DIR.mkdir(parents=True, exist_ok=True)

app = Flask(__name__)
app.config["JSON_SORT_KEYS"] = False

def _token_secret_for_runtime(configured_secret: str, is_vercel: bool) -> str:
    if is_vercel and not configured_secret:
        raise RuntimeError("DOWNLOAD_TOKEN_SECRET wajib diatur pada deployment Vercel.")
    return configured_secret or secrets.token_urlsafe(32)


_configured_token_secret = os.environ.get("DOWNLOAD_TOKEN_SECRET", "").strip()
_token_secret = _token_secret_for_runtime(_configured_token_secret, IS_VERCEL)
_signer = URLSafeTimedSerializer(_token_secret, salt="linkdrop-download-v1")
_session_signer = URLSafeTimedSerializer(_token_secret, salt="linkdrop-session-v1")


def _parse_rate_limit(value: str) -> tuple[int, int] | None:
    """Parse ``requests/seconds``; ``0`` or ``off`` disables the limit."""

    raw = value.strip().lower()
    if raw in {"", "0", "off"}:
        return None
    count, _, window = raw.partition("/")
    try:
        limit = (int(count), int(window or 60))
    except ValueError as exc:
        raise RuntimeError(f"Format rate limit tidak valid: {value!r}. Gunakan jumlah/detik, misalnya 30/60.") from exc
    if limit[0] < 1 or limit[1] < 1:
        raise RuntimeError(f"Format rate limit tidak valid: {value!r}. Gunakan jumlah/detik, misalnya 30/60.")
    return limit


RATE_LIMITS = {
    "info": _parse_rate_limit(os.environ.get("RATE_LIMIT_INFO", "30/60")),
    "download": _parse_rate_limit(os.environ.get("RATE_LIMIT_DOWNLOAD", "20/600")),
}
RATE_LIMITED_ENDPOINTS = {"media_info": "info", "download": "download", "batch_download": "download"}


def _register_arc_cookie_support() -> None:
    """Teach yt-dlp's Chromium cookie loader where Arc stores its profile.

    Arc uses Chromium's cookie schema but is not listed by older yt-dlp
    releases. The adapter keeps all decryption inside yt-dlp and macOS
    Keychain; no cookie values are logged or copied by this application.
    """

    if "arc" in ytdlp_cookies.SUPPORTED_BROWSERS:
        return

    original_settings = ytdlp_cookies._get_chromium_based_browser_settings

    def settings(browser_name):
        if browser_name == "arc":
            if os.sys.platform != "darwin":
                raise ValueError("Arc cookie extraction is currently supported only on macOS")
            return {
                "browser_dir": os.path.expanduser(
                    "~/Library/Application Support/Arc/User Data"
                ),
                "keyring_name": "Arc",
                "supports_profiles": True,
            }
        return original_settings(browser_name)

    ytdlp_cookies.CHROMIUM_BASED_BROWSERS.add("arc")
    ytdlp_cookies.SUPPORTED_BROWSERS.add("arc")
    ytdlp_cookies._get_chromium_based_browser_settings = settings


_register_arc_cookie_support()


def _register_instagram_image_support() -> None:
    """Expose Instagram carousel photos as downloadable image formats.

    yt-dlp's Instagram extractor currently returns carousel photos without
    formats even though the API response includes their original image URLs.
    That makes mixed and image-only posts fail with "No video formats found".
    Keep yt-dlp's normal video handling and only fill the missing image case.
    """

    current_extractor = InstagramIE._extract_product_media
    if getattr(current_extractor, "_linkdrop_image_support", False):
        return

    def extract_product_media(extractor, product_media):
        result = current_extractor(extractor, product_media)
        # Instagram's video_versions are progressive MP4 files with H.264
        # video and AAC audio, but some yt-dlp releases leave both codec fields
        # empty. Without this metadata yt-dlp prefers a VP9 DASH stream instead.
        progressive_urls = {
            item.get("url")
            for item in product_media.get("video_versions") or []
            if item.get("url")
        }
        if result and progressive_urls:
            for media_format in result.get("formats") or []:
                if media_format.get("url") not in progressive_urls:
                    continue
                media_format["vcodec"] = media_format.get("vcodec") or "h264"
                media_format["acodec"] = media_format.get("acodec") or "aac"
                media_format["_linkdrop_progressive"] = True
            return result

        # Newer yt-dlp versions return thumbnail metadata for photos, but still
        # no downloadable formats. Continue into Linkdrop's image adapter.
        if result and result.get("formats"):
            return result

        candidates = (product_media.get("image_versions2") or {}).get("candidates") or []
        formats = []
        thumbnails = []
        for index, candidate in enumerate(candidates):
            image_url = candidate.get("url")
            if not image_url:
                continue
            extension = Path(urlparse(image_url).path).suffix.lstrip(".").lower()
            if extension not in {"jpg", "jpeg", "png", "webp", "avif"}:
                extension = "jpg"
            image = {
                "format_id": str(candidate.get("type") or index),
                "url": image_url,
                "ext": extension,
                "width": candidate.get("width"),
                "height": candidate.get("height"),
                # yt-dlp's default selector rejects formats with neither an
                # audio nor video codec. Mark this as a synthetic image codec;
                # Linkdrop still downloads the URL directly as an image.
                "vcodec": "image",
                "acodec": "none",
            }
            formats.append(image)
            thumbnails.append({
                "url": image_url,
                "width": candidate.get("width"),
                "height": candidate.get("height"),
            })

        if not formats:
            return result
        return {
            **(result or {}),
            "id": str(product_media.get("code") or product_media.get("pk") or "image"),
            "ext": formats[0]["ext"],
            "_linkdrop_media_type": "image",
            "formats": formats,
            "thumbnails": thumbnails,
        }

    extract_product_media._linkdrop_image_support = True
    InstagramIE._extract_product_media = extract_product_media


_register_instagram_image_support()

INSTAGRAM_STALE_COOKIES_MESSAGE = (
    "Sesi cookies Instagram di server sudah kedaluwarsa atau dinonaktifkan oleh Instagram. "
    "Login ulang di browser, ekspor cookies.txt baru, lalu perbarui pengaturan cookies di server."
)


def _register_instagram_stale_cookie_recovery() -> None:
    """Recover when Instagram answers an expired session cookie with HTML.

    yt-dlp's Instagram extractor only invalidates a stale ``sessionid`` cookie
    when ``/api/v1/media/<id>/info/`` raises an HTTP error on a login redirect.
    In practice Instagram often redirects that endpoint to ``/`` with HTTP 200
    HTML, making ``_download_json`` fail with a ``JSONDecodeError`` and break
    even public posts. Clear the stale session cookie, retry logged-out so
    public posts succeed, and report a clear stale-cookie error if the post
    actually needed login.
    """

    current_real_extract = InstagramIE._real_extract
    if getattr(current_real_extract, "_linkdrop_stale_cookie_recovery", False):
        return

    def real_extract(extractor, url):
        was_logged_in = bool(extractor._is_logged_in)
        try:
            return current_real_extract(extractor, url)
        except ExtractorError as exc:
            lowered = str(exc).lower()
            is_html_json_error = (
                isinstance(exc.cause, json.JSONDecodeError)
                or ("failed to parse json" in lowered and "<!doctype" in lowered)
            )
            if was_logged_in and is_html_json_error:
                extractor.report_warning(
                    "The provided Instagram account cookies are no longer valid"
                )
                for domain in extractor._COOKIE_DOMAINS:
                    extractor.cookiejar.clear(
                        domain=domain, path="/", name=extractor._AUTH_COOKIE_NAME
                    )
                extractor._real_initialize()
                try:
                    return current_real_extract(extractor, url)
                except ExtractorError as fallback_exc:
                    fallback_lowered = str(fallback_exc).lower()
                    if (
                        "empty media response" in fallback_lowered
                        or "login" in fallback_lowered
                        or "rate-limit" in fallback_lowered
                    ):
                        raise ExtractorError(
                            INSTAGRAM_STALE_COOKIES_MESSAGE, expected=True
                        ) from fallback_exc
                    raise
            if (
                was_logged_in
                and not extractor._is_logged_in
                and ("empty media response" in lowered or "login" in lowered)
            ):
                raise ExtractorError(
                    INSTAGRAM_STALE_COOKIES_MESSAGE, expected=True
                ) from exc
            raise

    real_extract._linkdrop_stale_cookie_recovery = True
    InstagramIE._real_extract = real_extract


_register_instagram_stale_cookie_recovery()


def _twitter_photo_result(extractor, status: dict | None, tweet_id: str) -> dict | None:
    """Build an image result for photo-only X/Twitter posts."""

    if not isinstance(status, dict):
        return None

    description = status.get("full_text") or status.get("text") or ""
    user = status.get("user") or {}
    uploader = user.get("name")
    username = user.get("screen_name")
    title = f"{uploader} - {description}" if uploader else description
    title = title.strip() or f"Post {tweet_id}"
    base_info = {
        "title": title[:180],
        "description": description,
        "uploader": uploader,
        "channel": username,
        "uploader_id": username,
        "http_headers": {"Referer": "https://x.com/"},
    }

    media_items = []
    for tweet in (status, status.get("quoted_status") or {}):
        media_items.extend(((tweet.get("extended_entities") or {}).get("media") or []))

    entries = []
    for index, media in enumerate(media_items, start=1):
        if media.get("type") != "photo":
            continue
        image_url = media.get("media_url_https") or media.get("media_url")
        if not image_url:
            continue

        parsed = urlparse(image_url)
        query = dict(parse_qsl(parsed.query, keep_blank_values=True))
        extension = Path(parsed.path).suffix.lstrip(".").lower() or query.get("format", "jpg").lower()
        if extension not in {"jpg", "jpeg", "png", "webp", "avif"}:
            extension = "jpg"
        query["name"] = "orig"
        if not Path(parsed.path).suffix:
            query["format"] = extension
        original_url = urlunparse(parsed._replace(query=urlencode(query)))

        dimensions = media.get("original_info") or (media.get("sizes") or {}).get("large") or {}
        image_format = {
            "format_id": "original",
            "url": original_url,
            "ext": extension,
            "width": dimensions.get("width") or dimensions.get("w"),
            "height": dimensions.get("height") or dimensions.get("h"),
            "vcodec": "image",
            "acodec": "none",
        }
        entries.append({
            **base_info,
            "id": str(media.get("id_str") or media.get("id") or f"{tweet_id}-{index}"),
            "title": f"{title[:160]} #{index}" if len(media_items) > 1 else title[:180],
            "ext": extension,
            "_linkdrop_media_type": "image",
            "formats": [image_format],
            "thumbnails": [{
                "url": original_url,
                "width": image_format["width"],
                "height": image_format["height"],
            }],
        })

    if not entries:
        return None
    if len(entries) == 1:
        return entries[0]
    return extractor.playlist_result(entries, tweet_id, title[:180], description)


def _register_twitter_image_support() -> None:
    """Fallback to original photos when yt-dlp finds no video in a tweet."""

    current_real_extract = TwitterIE._real_extract
    if getattr(current_real_extract, "_linkdrop_image_support", False):
        return
    current_extract_status = TwitterIE._extract_status

    def extract_status(extractor, tweet_id):
        status = current_extract_status(extractor, tweet_id)
        extractor._linkdrop_last_status = status
        return status

    def real_extract(extractor, url):
        try:
            return current_real_extract(extractor, url)
        except ExtractorError as exc:
            if "no video could be found in this tweet" not in str(exc).lower():
                raise
            tweet_id = extractor._match_valid_url(url).group("id")
            result = _twitter_photo_result(
                extractor,
                getattr(extractor, "_linkdrop_last_status", {}),
                tweet_id,
            )
            if result:
                return result
            raise

    real_extract._linkdrop_image_support = True
    TwitterIE._extract_status = extract_status
    TwitterIE._real_extract = real_extract


_register_twitter_image_support()


class UserFacingError(Exception):
    """An expected error that is safe to show to the user."""


class PrivateNetworkError(UserFacingError):
    """A media request tried to reach a private or local network address."""


class BlockedAddressError(socket.gaierror):
    """Resolver error used so HTTP clients treat a blocked host as unreachable."""


PRIVATE_NETWORK_MESSAGE = "Alamat jaringan privat atau lokal tidak diizinkan."
_egress_state = threading.local()
_system_getaddrinfo = socket.getaddrinfo


def _is_public_address(address: str) -> bool:
    try:
        return ipaddress.ip_address(address).is_global
    except ValueError:
        return False


def _proxy_hosts() -> set[str]:
    hosts = set()
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        value = os.environ.get(name, "").strip()
        if value:
            host = urlparse(value if "://" in value else f"http://{value}").hostname
            if host:
                hosts.add(host.lower())
    return hosts


def _public_only_getaddrinfo(host, *args, **kwargs):
    """Resolve hosts, dropping private addresses while a media request runs.

    yt-dlp follows redirects and fetches manifests and fragments on its own,
    so validating only the submitted URL is not enough. Checking every lookup
    made by the request thread also covers DNS answers that change between
    validation and connection. A configured outbound proxy stays reachable.
    """

    results = _system_getaddrinfo(host, *args, **kwargs)
    if not getattr(_egress_state, "public_only", False):
        return results
    name = host.decode("ascii", "ignore") if isinstance(host, bytes) else str(host or "")
    if name.lower().rstrip(".") in _proxy_hosts():
        return results
    public = [item for item in results if _is_public_address(item[4][0])]
    if not public:
        raise BlockedAddressError(socket.EAI_NONAME, PRIVATE_NETWORK_MESSAGE)
    return public


socket.getaddrinfo = _public_only_getaddrinfo


@contextmanager
def _public_network_only():
    previous = getattr(_egress_state, "public_only", False)
    _egress_state.public_only = True
    try:
        yield
    finally:
        _egress_state.public_only = previous


CURL_MAX_REDIRECTS = 5


def _curl_resolve_entries(url: str) -> list[str]:
    """Return CURLOPT_RESOLVE entries that pin a URL's host to public addresses.

    The lookup goes through ``socket.getaddrinfo`` and therefore through the
    public-only filter above, which raises when only private answers remain.
    """

    parsed = urlparse(url)
    host = parsed.hostname or ""
    if parsed.scheme.lower() not in {"http", "https"} or not host:
        raise BlockedAddressError(socket.EAI_NONAME, PRIVATE_NETWORK_MESSAGE)
    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        if not _is_public_address(host):
            raise BlockedAddressError(socket.EAI_NONAME, PRIVATE_NETWORK_MESSAGE)
        return []
    addresses = []
    for item in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
        address = item[4][0]
        address = f"[{address}]" if ":" in address else address
        if address not in addresses:
            addresses.append(address)
    if not addresses:
        raise BlockedAddressError(socket.EAI_NONAME, PRIVATE_NETWORK_MESSAGE)
    return [f"{host}:{port}:{','.join(addresses)}"]


def _register_curl_public_only_guard() -> None:
    """Keep browser-impersonating requests inside the public-network rule.

    yt-dlp needs curl_cffi to impersonate a browser; Instagram, for one, only
    answers its post query to such requests. libcurl resolves hostnames on its
    own, so the ``socket.getaddrinfo`` filter above never sees those lookups.
    While a media request runs, every curl request is pinned to addresses that
    passed the filter, and redirects are followed here one hop at a time so each
    new host is checked as well. A configured proxy resolves hosts itself and
    must enforce the same rule, as with the other HTTP clients.
    """

    try:
        from curl_cffi.const import CurlOpt
        from yt_dlp.networking import _curlcffi
        from yt_dlp.networking._helper import get_redirect_method
        from yt_dlp.networking.exceptions import HTTPError, TransportError
        from yt_dlp.utils.networking import select_proxy
    except ImportError:
        return

    handler_class = getattr(_curlcffi, "CurlCFFIRH", None)
    if handler_class is None or getattr(handler_class._send, "_linkdrop_public_only", False):
        return

    original_get_instance = handler_class._get_instance
    original_send = handler_class._send
    curl_state = threading.local()

    def get_instance(handler, *args, **kwargs):
        session = original_get_instance(handler, *args, **kwargs)
        if not hasattr(session, "_linkdrop_curl_options"):
            session._linkdrop_curl_options = dict(session.curl_options or {})
        options = dict(session._linkdrop_curl_options)
        resolve = getattr(curl_state, "resolve", None)
        if resolve is not None:
            options[CurlOpt.FOLLOWLOCATION] = 0
            if resolve:
                options[CurlOpt.RESOLVE] = resolve
        session.curl_options = options
        return session

    def redirected_request(request, status: int, location: str):
        redirected = request.copy()
        redirected.url = urljoin(request.url, location)
        method = get_redirect_method(request.method, status)
        if method != request.method:
            redirected.data = None
            redirected.method = method
            for header in ("Content-Type", "Content-Length"):
                redirected.headers.pop(header, None)
        if urlparse(redirected.url).netloc != urlparse(request.url).netloc:
            for header in ("Authorization", "Cookie"):
                redirected.headers.pop(header, None)
        return redirected

    def send(handler, request):
        if not getattr(_egress_state, "public_only", False):
            curl_state.resolve = None
            return original_send(handler, request)

        current = request
        for hop in range(CURL_MAX_REDIRECTS + 1):
            if select_proxy(current.url, handler._get_proxies(current)):
                curl_state.resolve = None
                return original_send(handler, current)
            try:
                curl_state.resolve = _curl_resolve_entries(current.url)
            except BlockedAddressError as exc:
                raise TransportError(PRIVATE_NETWORK_MESSAGE, cause=exc) from exc
            except (OSError, ValueError) as exc:
                raise TransportError(cause=exc) from exc
            try:
                return original_send(handler, current)
            except HTTPError as exc:
                location = exc.response.headers.get("Location")
                if exc.status not in {301, 302, 303, 307, 308} or not location:
                    raise
                if hop == CURL_MAX_REDIRECTS:
                    raise HTTPError(exc.response, redirect_loop=True) from exc
                exc.close()
                current = redirected_request(current, exc.status, location)
            finally:
                curl_state.resolve = None
        raise TransportError("Terlalu banyak redirect dari sumber media.")

    send._linkdrop_public_only = True
    handler_class._get_instance = get_instance
    handler_class._send = send


_register_curl_public_only_guard()


@functools.lru_cache(maxsize=1)
def _impersonation_available() -> bool:
    try:
        from yt_dlp.networking.impersonate import ImpersonateTarget

        with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True}) as ydl:
            return bool(ydl._impersonate_target_available(ImpersonateTarget()))
    except Exception:
        return False


def _json_body():
    return request.get_json(silent=True) or {}


def _friendly_error(exc: Exception) -> str:
    message = str(exc).replace("ERROR: ", "").strip()
    lowered = message.lower()

    if isinstance(exc, UserFacingError):
        return message
    if PRIVATE_NETWORK_MESSAGE.lower() in lowered:
        return PRIVATE_NETWORK_MESSAGE
    if INSTAGRAM_STALE_COOKIES_MESSAGE.lower() in lowered:
        return INSTAGRAM_STALE_COOKIES_MESSAGE
    if "[instagram]" in lowered and "failed to parse json" in lowered and "<!doctype" in lowered:
        return INSTAGRAM_STALE_COOKIES_MESSAGE
    if "unable to download video subtitles" in lowered:
        return "Subtitle gagal diambil dari platform. Coba lagi nanti atau unduh tanpa subtitle."
    if "unsupported url" in lowered and "tiktok.com" in lowered and "/photo/" in lowered:
        return "Postingan foto TikTok belum didukung oleh extractor saat ini. Coba link TikTok video."
    if "unsupported url" in lowered:
        return "Link ini belum didukung. Pastikan link publik dan berasal dari platform yang didukung yt-dlp."
    if "rate-limit reached or login required" in lowered:
        return (
            "Instagram membatasi request server atau meminta sesi login. "
            "Coba lagi nanti, atau konfigurasi cookies Instagram pada server."
        )
    if "instagram sent an empty media response" in lowered:
        if not _impersonation_available():
            return (
                "Server belum dapat meniru browser (paket curl_cffi tidak terpasang), "
                "sehingga Instagram tidak mengirim data postingan. Perbarui dependensi server "
                "dengan pip install -r requirements.txt atau build ulang image Docker."
            )
        return (
            "Instagram tidak mengirim data postingan ini ke server. Postingan mungkin privat, "
            "dibatasi usia atau wilayah, atau Instagram sedang membatasi IP server. "
            "Coba lagi nanti, atau konfigurasi cookies Instagram pada server."
        )
    if "could not find" in lowered and "cookies database" in lowered:
        return (
            "Database cookies browser tidak ditemukan. "
            "Pastikan browser memiliki profil dan sudah login ke platform tersebut."
        )
    if "private video" in lowered or "login required" in lowered:
        return "Konten ini privat atau memerlukan login. Hanya konten publik yang dapat diproses."
    if "sign in to confirm" in lowered or "not a bot" in lowered:
        return "YouTube meminta verifikasi anti-bot. Coba lagi nanti atau konfigurasi cookie/PO Token pada server."
    if "page needs to be reloaded" in lowered:
        return "YouTube meminta sesi baru. Tunggu sebentar lalu analisis ulang link tersebut."
    if "403" in lowered or "po token" in lowered or "sabr" in lowered:
        return "Platform menolak akses media (403/anti-bot). Coba lagi, pilih kualitas lain, atau konfigurasi autentikasi server."
    if "ffmpeg" in lowered and ("not found" in lowered or "not installed" in lowered):
        return "FFmpeg tidak tersedia di server. Gunakan Dockerfile.vercel yang disertakan saat deployment."
    if "larger than max-filesize" in lowered or "max-filesize" in lowered:
        return f"Ukuran media melebihi batas server ({MAX_MEDIA_BYTES // (1024 * 1024)} MB)."
    if "timed out" in lowered or "timeout" in lowered:
        return "Platform sumber terlalu lama merespons. Silakan coba lagi."
    return message or "Terjadi kesalahan saat memproses media."


def _validate_public_url(raw_url: str) -> str:
    url = (raw_url or "").strip()
    if len(url) > 2048:
        raise UserFacingError("Link terlalu panjang.")

    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise UserFacingError("Masukkan link HTTP/HTTPS yang valid.")
    if parsed.username or parsed.password:
        raise UserFacingError("Link dengan username atau password tidak diizinkan.")
    try:
        port = parsed.port
    except ValueError as exc:
        raise UserFacingError("Port pada link tidak valid.") from exc
    if port and port not in {80, 443}:
        raise UserFacingError("Port pada link tidak diizinkan.")

    hostname = parsed.hostname.lower().rstrip(".")
    if hostname == "localhost" or hostname.endswith(".local"):
        raise UserFacingError("Alamat lokal tidak diizinkan.")

    try:
        addresses = {item[4][0] for item in socket.getaddrinfo(hostname, None)}
    except BlockedAddressError as exc:
        raise PrivateNetworkError(PRIVATE_NETWORK_MESSAGE) from exc
    except socket.gaierror as exc:
        raise UserFacingError("Domain pada link tidak dapat ditemukan.") from exc

    for address in addresses:
        ip = ipaddress.ip_address(address)
        if not ip.is_global:
            raise PrivateNetworkError(PRIVATE_NETWORK_MESSAGE)

    return url


@contextmanager
def _authentication_options():
    """Yield optional yt-dlp authentication settings.

    Browser-cookie extraction is useful locally. For a server deployment, a
    base64-encoded Netscape cookies.txt can be supplied through an environment
    variable and is materialized only for the duration of the request.
    """

    cookie_file = os.environ.get("YTDLP_COOKIES_FILE", "").strip()
    browser = os.environ.get("YTDLP_COOKIES_FROM_BROWSER", "").strip()
    encoded_cookies = os.environ.get("YTDLP_COOKIES_B64", "").strip()
    temporary_path = None

    try:
        if encoded_cookies:
            compact_cookies = "".join(encoded_cookies.split())
            temporary = tempfile.NamedTemporaryFile(mode="wb", suffix=".txt", dir=WORK_DIR, delete=False)
            temporary.write(base64.b64decode(compact_cookies, validate=True))
            temporary.close()
            temporary_path = temporary.name
            yield {"cookiefile": temporary_path}
        elif cookie_file:
            yield {"cookiefile": cookie_file}
        elif browser and not IS_VERCEL:
            browser_name, _, profile = browser.partition(":")
            yield {"cookiesfrombrowser": (browser_name, profile or None, None, None)}
        else:
            yield {}
    finally:
        if temporary_path:
            try:
                os.unlink(temporary_path)
            except OSError:
                pass


def _base_ydl_options() -> dict:
    options = {
        "quiet": True,
        "noprogress": True,
        "no_warnings": True,
        "socket_timeout": HTTP_TIMEOUT,
        "retries": 3,
        "fragment_retries": 3,
        "extractor_retries": 2,
        "playlistend": 20,
        "noplaylist": True,
    }
    configured_runtime = os.environ.get("YTDLP_JS_RUNTIME", "").strip()
    if configured_runtime:
        runtime_name, _, configured_path = configured_runtime.partition(":")
        runtime_path = configured_path or shutil.which(runtime_name)
        if runtime_name and runtime_path:
            options["js_runtimes"] = {runtime_name: {"path": runtime_path}}
    else:
        for runtime_name, executable in (("deno", "deno"), ("node", "node"), ("quickjs", "qjs")):
            if runtime_path := shutil.which(executable):
                options["js_runtimes"] = {runtime_name: {"path": runtime_path}}
                break
    ffmpeg_location = os.environ.get("FFMPEG_LOCATION", "").strip()
    if ffmpeg_location:
        options["ffmpeg_location"] = ffmpeg_location
    return options


def _extract_info(url: str) -> dict:
    with _authentication_options() as auth:
        options = {**_base_ydl_options(), **auth, "skip_download": True}
        with _public_network_only(), yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(url, download=False)
    if not isinstance(info, dict):
        raise UserFacingError("Media publik pada link ini tidak dapat dibaca oleh platform sumber.")
    return info


def _entries(info: dict) -> list[dict]:
    entries = [item for item in (info.get("entries") or []) if item]
    return entries or [info]


def _is_image(entry: dict) -> bool:
    image_extensions = {"jpg", "jpeg", "png", "webp", "avif"}
    if entry.get("_linkdrop_media_type") == "image":
        return True
    if str(entry.get("ext", "")).lower() in image_extensions:
        return True

    formats = [fmt for fmt in entry.get("formats") or [] if isinstance(fmt, dict)]
    has_video = any(fmt.get("vcodec") not in (None, "none") for fmt in formats)
    has_image = any(str(fmt.get("ext", "")).lower() in image_extensions for fmt in formats)
    return has_image and not has_video


def _format_size(fmt: dict | None, duration: float | None = None) -> int | None:
    if not isinstance(fmt, dict):
        return None
    value = fmt.get("filesize") or fmt.get("filesize_approx")
    if value:
        return int(value)
    bitrate = fmt.get("tbr") or fmt.get("abr")
    return int(float(bitrate) * 1000 * duration / 8) if bitrate and duration else None


def _pretty_bytes(value: int | None) -> str | None:
    if not value:
        return None
    units = ["B", "KB", "MB", "GB"]
    size = float(value)
    for unit in units:
        if size < 1024 or unit == units[-1]:
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return None


def _estimated_video_size(formats: list[dict], height: int, duration: float | None = None) -> int | None:
    formats = [fmt for fmt in formats if isinstance(fmt, dict)]
    video = [
        fmt for fmt in formats
        if fmt.get("vcodec") not in (None, "none") and (fmt.get("height") or 0) <= height
    ]
    audio = [fmt for fmt in formats if fmt.get("acodec") not in (None, "none")]
    exact_video = [fmt for fmt in video if fmt.get("height") == height]
    best_video = max(
        exact_video or video,
        key=lambda fmt: (
            str(fmt.get("vcodec") or "").lower().startswith(("h264", "avc")),
            fmt.get("ext") == "mp4",
            fmt.get("height") or 0,
            fmt.get("tbr") or 0,
        ),
        default=None,
    )
    best_audio = max(
        audio,
        key=lambda fmt: (fmt.get("ext") == "m4a", fmt.get("abr") or fmt.get("tbr") or 0),
        default=None,
    )
    video_size = _format_size(best_video, duration) if best_video else None
    if not video_size:
        return None
    if best_video.get("acodec") not in (None, "none"):
        return video_size
    return video_size + (_format_size(best_audio, duration) or 0) if best_audio else video_size


def _estimated_transcode_seconds(formats: list[dict], height: int, duration: float | None) -> float | None:
    """Estimate how long converting the video at this height to H.264 takes."""

    if not duration:
        return None
    candidates = [
        fmt for fmt in formats
        if fmt.get("vcodec") not in (None, "none") and fmt.get("height") == height
    ]
    source = max(candidates, key=lambda fmt: (fmt.get("width") or 0, fmt.get("fps") or 0), default={})
    width = source.get("width") or round(height * 16 / 9)
    fps = source.get("fps") or 30
    return width * height * fps * duration / TRANSCODE_PIXEL_RATE


def _hidden_reason(estimated_bytes: int | None, transcode_seconds: float | None = None) -> str | None:
    """Return why a choice cannot finish on this server, or None when it can."""

    if estimated_bytes and estimated_bytes > MAX_MEDIA_BYTES:
        return "too_large"
    if TRANSCODE_TIME_LIMIT and transcode_seconds and transcode_seconds > TRANSCODE_TIME_LIMIT:
        return "too_slow"
    return None


def _best_audio_format(formats: list[dict]) -> dict | None:
    return max(
        (
            fmt for fmt in formats
            if isinstance(fmt, dict) and fmt.get("vcodec") == "none" and fmt.get("acodec") not in (None, "none")
        ),
        key=lambda fmt: fmt.get("abr") or fmt.get("tbr") or 0,
        default=None,
    )


def _video_format_selector(height: int) -> str:
    """Prefer the requested resolution, then compatibility within that tier."""

    return (
        f"b[height={height}][ext=mp4][vcodec^=h264]/"
        f"b[height={height}][ext=mp4][vcodec^=avc]/"
        f"bv*[height={height}][ext=mp4][vcodec^=h264]+ba[ext=m4a]/"
        f"bv*[height={height}][ext=mp4][vcodec^=avc]+ba[ext=m4a]/"
        f"bv*[height={height}][ext=mp4]+ba[ext=m4a]/"
        f"bv*[height={height}]+ba/"
        f"b[height<={height}][ext=mp4][vcodec^=h264]/"
        f"b[height<={height}][ext=mp4][vcodec^=avc]/"
        f"bv*[height<={height}][ext=mp4][vcodec^=h264]+ba[ext=m4a]/"
        f"bv*[height<={height}][ext=mp4][vcodec^=avc]+ba[ext=m4a]/"
        f"bv*[height<={height}][ext=mp4]+ba[ext=m4a]/"
        f"b[height<={height}][ext=mp4]/"
        f"bv*[height<={height}]+ba/b[height<={height}]"
    )


def _is_h264(fmt: dict) -> bool:
    return str(fmt.get("vcodec") or "").lower().startswith(("h264", "avc"))


# Original audio is only offered in containers that every device plays;
# WebM/Opus sources are available as MP3 instead.
ORIGINAL_AUDIO_FORMATS = {"m4a": "M4A (AAC)", "mp3": "MP3"}
ORIGINAL_AUDIO_SELECTOR = "bestaudio[ext=m4a]/bestaudio[ext=mp3]"


def _make_token(url: str, kind: str, **options) -> str:
    return _signer.dumps({"url": url, "kind": kind, **options})


def _choice(url: str, kind: str, label: str, detail: str, choice_id: str | None = None, **options) -> dict:
    token = _make_token(url, kind, **options)
    return {
        "id": choice_id or f"{kind}:{options.get('height') or options.get('codec') or options.get('bitrate') or 'original'}",
        "label": label,
        "detail": detail,
        "estimated_bytes": options.get("estimated_bytes"),
        "token": token,
        "download_url": f"/api/download/{token}",
    }


def _build_choices(url: str, info: dict, hidden: dict | None = None) -> dict:
    """Build the signed download choices for a media item.

    Choices that cannot finish on this server, because they exceed the size
    limit or need a conversion longer than TRANSCODE_TIME_LIMIT, are left out.
    When ``hidden`` is a dict, it receives their labels and reasons by kind.
    """

    if hidden is None:
        hidden = {}

    def skip(kind: str, label: str, reason: str | None) -> bool:
        if reason:
            hidden.setdefault(kind, []).append({"label": label, "reason": reason})
        return bool(reason)

    entries = _entries(info)
    image_count = sum(1 for entry in entries if _is_image(entry))
    is_gallery = len(entries) > 1 or image_count > 0

    if is_gallery:
        count = len(entries)
        detail = "File asli" if count == 1 else f"{count} item · ZIP"
        return {
            "video": [],
            "audio": [],
            "photo": [_choice(url, "gallery", "Unduh media asli", detail)],
        }

    formats = [fmt for fmt in info.get("formats") or [] if isinstance(fmt, dict)]
    heights = sorted({
        int(fmt["height"])
        for fmt in formats
        if fmt.get("vcodec") not in (None, "none") and fmt.get("height")
    })

    video_choices = []
    for height in heights:
        estimated_bytes = _estimated_video_size(formats, height, info.get("duration"))
        size = _pretty_bytes(estimated_bytes)
        size_text = f" · sekitar {size}" if size else " · ukuran dihitung saat mengunduh"
        transcode_seconds = None
        if any(_is_h264(fmt) and fmt.get("height") == height for fmt in formats):
            # The source already offers H.264 here, so the MP4 is the original stream.
            detail = "MP4 · kualitas asli" + size_text
        else:
            # Only VP9/AV1 exists at this resolution (common above 1080p), so the
            # video is converted to H.264 to deliver an MP4.
            detail = "MP4 · dikonversi ulang · lebih lama" + size_text
            transcode_seconds = _estimated_transcode_seconds(formats, height, info.get("duration"))
        if skip("video", f"{height}p", _hidden_reason(estimated_bytes, transcode_seconds)):
            continue
        video_choices.append(_choice(
            url, "video", f"{height}p", detail,
            choice_id=f"video:{height}", height=height, estimated_bytes=estimated_bytes,
        ))

    duration = info.get("duration")
    audio_choices = []
    source_audio = _best_audio_format(formats)
    if source_audio:
        original_audio = max(
            (fmt for fmt in formats if fmt.get("vcodec") == "none" and fmt.get("acodec") not in (None, "none")
             and str(fmt.get("ext") or "").lower() in ORIGINAL_AUDIO_FORMATS),
            key=lambda fmt: fmt.get("abr") or fmt.get("tbr") or 0,
            default=None,
        )
        if original_audio:
            bitrate = original_audio.get("abr") or original_audio.get("tbr")
            estimated_bytes = _format_size(original_audio, duration)
            size = _pretty_bytes(estimated_bytes)
            detail = " · ".join(filter(None, [
                ORIGINAL_AUDIO_FORMATS[str(original_audio["ext"]).lower()],
                f"{round(bitrate)} kbps" if bitrate else None,
                "tanpa konversi",
                f"sekitar {size}" if size else None,
            ]))
            if not skip("audio", "Audio asli", _hidden_reason(estimated_bytes)):
                audio_choices.append(_choice(
                    url, "audio", "Audio asli", detail,
                    choice_id="audio:source", codec="source",
                    format_id=str(original_audio.get("format_id") or ""), estimated_bytes=estimated_bytes,
                ))

        for bitrate in (128, 192, 320):
            estimated_bytes = int(bitrate * 1000 * duration / 8) if duration else None
            size = _pretty_bytes(estimated_bytes)
            if skip("audio", f"MP3 {bitrate} kbps", _hidden_reason(estimated_bytes)):
                continue
            audio_choices.append(_choice(
                url, "audio", f"MP3 {bitrate} kbps",
                f"MP3 · {bitrate} kbps · dikonversi" + (f" · sekitar {size}" if size else ""),
                choice_id=f"audio:mp3:{bitrate}", codec="mp3", bitrate=bitrate, estimated_bytes=estimated_bytes,
            ))

    return {"video": video_choices, "audio": audio_choices, "photo": []}


def _subtitle_track_key(tracks: dict, language: str, automatic: bool) -> str | None:
    """Return the track key for a language, or None when it is unavailable.

    Automatic captions only count in the video's original spoken language
    (yt-dlp marks it ``<lang>-orig``); YouTube's machine translations into
    other languages are not offered.
    """

    if automatic:
        key = f"{language}-orig"
        return key if tracks.get(key) else None
    if tracks.get(language):
        return language
    for key in sorted(tracks):
        if key.split("-")[0].lower() == language and tracks[key]:
            return key
    return None


def _subtitle_choices(url: str, info: dict) -> list[dict]:
    manual = info.get("subtitles") or {}
    automatic = info.get("automatic_captions") or {}
    choices = []
    for language in SUBTITLE_LANGUAGES:
        is_automatic = False
        key = _subtitle_track_key(manual, language, automatic=False)
        if not key:
            key = _subtitle_track_key(automatic, language, automatic=True)
            is_automatic = bool(key)
        if key:
            choices.append({
                "id": f"subtitle:{language}",
                "language": language,
                "automatic": is_automatic,
                "token": _make_token(url, "subtitle", lang=key, automatic=is_automatic),
            })
    return choices


def _decode_subtitle_token(token: str, video_payload: dict) -> dict:
    subtitle = _signer.loads(token, max_age=TOKEN_MAX_AGE)
    if subtitle.get("kind") != "subtitle" or video_payload.get("kind") != "video":
        raise UserFacingError("Pilihan subtitle tidak valid.")
    if subtitle.get("url") != video_payload.get("url"):
        raise UserFacingError("Pilihan subtitle tidak cocok dengan video ini.")
    language = str(subtitle.get("lang") or "")
    if not re.fullmatch(r"[A-Za-z0-9-]{1,32}", language):
        raise UserFacingError("Pilihan subtitle tidak valid.")
    return {"lang": language, "automatic": bool(subtitle.get("automatic"))}


def _media_payload(url: str, info: dict) -> dict:
    entries = _entries(info)
    thumbnail = info.get("thumbnail")
    if not thumbnail and entries:
        thumbnail = entries[0].get("thumbnail")
    hidden_choices = {}
    choices = _build_choices(url, info, hidden_choices)

    return {
        "title": info.get("title") or info.get("description") or "Media tanpa judul",
        "uploader": info.get("uploader") or info.get("channel") or info.get("creator"),
        "duration": info.get("duration"),
        "thumbnail": thumbnail,
        "platform": info.get("extractor_key") or info.get("extractor") or "Unknown",
        "item_count": len(entries),
        "choices": choices,
        "hidden_choices": hidden_choices,
        "subtitles": _subtitle_choices(url, info) if choices["video"] else [],
        "subtitle_burn": _subtitle_burn_supported(),
        "limits": {
            "max_file_mb": MAX_MEDIA_BYTES // (1024 * 1024),
            "token_minutes": TOKEN_MAX_AGE // 60,
        },
    }


def _find_downloaded_file(folder: Path) -> Path:
    ignored_suffixes = {".part", ".ytdl", ".temp", *SUBTITLE_SUFFIXES}
    candidates = [path for path in folder.iterdir() if path.is_file() and path.suffix.lower() not in ignored_suffixes]
    if not candidates:
        raise UserFacingError("File hasil unduhan tidak ditemukan.")
    return max(candidates, key=lambda path: path.stat().st_mtime)


def _mp4_streams_are_compatible(streams: list[dict]) -> bool:
    """Return whether MP4 streams play in common browsers and phone players."""

    video_streams = [stream for stream in streams if stream.get("codec_type") == "video"]
    audio_streams = [stream for stream in streams if stream.get("codec_type") == "audio"]
    if not video_streams:
        return False

    video = video_streams[0]
    video_compatible = (
        video.get("codec_name") == "h264"
        and video.get("pix_fmt") in {None, "yuv420p", "yuvj420p"}
    )
    audio_compatible = not audio_streams or audio_streams[0].get("codec_name") == "aac"
    return video_compatible and audio_compatible


@functools.lru_cache(maxsize=4)
def _ffmpeg_filters(ffmpeg: str) -> frozenset[str]:
    result = subprocess.run([ffmpeg, "-hide_banner", "-filters"], capture_output=True, text=True, timeout=30)
    names = set()
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 3 and "->" in parts[2]:
            names.add(parts[1])
    return frozenset(names)


def _subtitle_burn_supported() -> bool:
    """Whether FFmpeg can draw subtitles into video (needs libass).

    Some builds, such as Homebrew's default ffmpeg formula, leave libass out;
    on those only the selectable subtitle track is offered.
    """

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return False
    try:
        return "subtitles" in _ffmpeg_filters(ffmpeg)
    except (OSError, subprocess.SubprocessError):
        return False


SUBTITLE_BURN_UNAVAILABLE = (
    "Pilihan \u201cSelalu tampil\u201d tidak tersedia di server ini karena FFmpeg-nya dibuat tanpa libass. "
    "Pilih \u201cBisa dimatikan\u201d."
)


def _ffmpeg_error_tail(exc: subprocess.CalledProcessError) -> str:
    stderr = exc.stderr or b""
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", "replace")
    return " | ".join(line.strip() for line in stderr.strip().splitlines()[-5:])


def _read_ffmpeg_progress(stream, on_progress) -> None:
    for raw_line in stream:
        key, _, value = raw_line.decode("utf-8", "ignore").strip().partition("=")
        if key == "out_time_us" and value.isdigit():
            try:
                on_progress(int(value) / 1_000_000)
            except Exception:
                # Cancellation is enforced by the waiting loop, not this reader.
                pass


def _run_media_command(
    command: list[str],
    cancelled: threading.Event | None = None,
    cwd: Path | None = None,
    on_progress=None,
) -> None:
    """Run FFmpeg so that cancellation and FFMPEG_TIMEOUT stop it early.

    With ``on_progress``, the command must include ``-progress pipe:1``; the
    callback receives the number of output seconds written so far.
    """

    process = subprocess.Popen(
        command,
        cwd=cwd,
        stdout=subprocess.PIPE if on_progress else subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    stderr_chunks = []
    readers = [threading.Thread(target=lambda: stderr_chunks.append(process.stderr.read()), daemon=True)]
    if on_progress:
        readers.append(threading.Thread(target=_read_ffmpeg_progress, args=(process.stdout, on_progress), daemon=True))
    for reader in readers:
        reader.start()
    deadline = time.monotonic() + FFMPEG_TIMEOUT
    try:
        while True:
            try:
                process.wait(timeout=0.5)
                break
            except subprocess.TimeoutExpired:
                if cancelled and cancelled.is_set():
                    raise UserFacingError("Unduhan dibatalkan.")
                if time.monotonic() > deadline:
                    raise UserFacingError("Konversi video melebihi batas waktu server.")
    except BaseException:
        process.kill()
        process.wait()
        raise
    finally:
        for reader in readers:
            reader.join(timeout=5)
        for stream in (process.stdout, process.stderr):
            if stream:
                stream.close()
    if process.returncode:
        raise subprocess.CalledProcessError(process.returncode, command, stderr=b"".join(stderr_chunks))


def _json3_cues(data: dict, automatic: bool) -> list[tuple[int, int, str]]:
    """Read YouTube's json3 caption events as (start ms, end ms, text) cues."""

    cues = []
    for event in data.get("events") or []:
        segments = event.get("segs") if isinstance(event, dict) else None
        if not segments or "tStartMs" not in event:
            continue
        text = "".join(str(segment.get("utf8") or "") for segment in segments if isinstance(segment, dict))
        text = "\n".join(line.strip() for line in text.splitlines() if line.strip())
        if not text:
            continue
        start = int(event["tStartMs"])
        cues.append([start, start + int(event.get("dDurationMs") or 0), text])
    cues.sort(key=lambda cue: cue[0])
    if automatic:
        # Automatic captions roll: each line stays until well after the next
        # one appears. Ending each line when the next starts shows one clean
        # line at a time instead of stacked duplicates.
        for current, following in zip(cues, cues[1:]):
            current[1] = min(current[1], following[0])
    return [(start, end, text) for start, end, text in cues if end > start]


def _srt_timestamp(milliseconds: int) -> str:
    hours, remainder = divmod(milliseconds, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    seconds, millis = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def _srt_from_cues(cues: list[tuple[int, int, str]]) -> str:
    blocks = [
        f"{index}\n{_srt_timestamp(start)} --> {_srt_timestamp(end)}\n{text}\n"
        for index, (start, end, text) in enumerate(cues, start=1)
    ]
    return "\n".join(blocks)


def _prepare_subtitle(folder: Path, subtitle: dict) -> Path:
    """Turn the downloaded subtitle into a file FFmpeg can burn into video."""

    candidates = sorted(
        path for path in folder.iterdir()
        if path.is_file() and path.suffix.lower() in SUBTITLE_SUFFIXES
    )
    if not candidates:
        raise UserFacingError("Subtitle yang dipilih tidak tersedia untuk video ini.")
    source = candidates[0]
    suffix = source.suffix.lower()

    if suffix == ".json3":
        try:
            data = json.loads(source.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise UserFacingError("File subtitle dari platform tidak dapat dibaca.") from exc
        cues = _json3_cues(data, subtitle.get("automatic", False))
        if not cues:
            raise UserFacingError("Subtitle yang dipilih kosong.")
        target = folder / "linkdrop-subtitle.srt"
        target.write_text(_srt_from_cues(cues), encoding="utf-8")
        source.unlink()
        return target
    if suffix in BURNABLE_SUBTITLE_SUFFIXES:
        target = folder / f"linkdrop-subtitle{suffix}"
        source.replace(target)
        return target
    raise UserFacingError("Format subtitle dari platform ini belum didukung.")


def _embed_subtitle_track(
    path: Path,
    subtitle: Path,
    language: str,
    progress=None,
    cancelled: threading.Event | None = None,
) -> Path:
    """Add the subtitle as a selectable track without re-encoding audio or video."""

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise UserFacingError("FFmpeg tidak tersedia untuk menambahkan subtitle.")
    suffix = path.suffix.lower()
    if suffix not in SUBTITLE_STREAM_CODECS:
        suffix = ".mp4"
    codec = SUBTITLE_STREAM_CODECS[suffix]
    tag, title = SUBTITLE_LANGUAGE_TAGS.get(language.split("-")[0].lower(), ("und", "Subtitle"))
    if progress:
        progress({
            "percent": 92,
            "phase": "Menambahkan subtitle",
            "detail": "Menyisipkan track subtitle tanpa mengubah video…",
        })

    output = path.with_name(f"{path.stem}.linkdrop{suffix}")
    command = [
        ffmpeg, "-y",
        "-i", f"./{path.name}",
        "-i", f"./{subtitle.name}",
        "-map", "0:v", "-map", "0:a?", "-map", "1:0",
        "-c", "copy", "-c:s", codec,
        "-metadata:s:s:0", f"language={tag}",
        "-metadata:s:s:0", f"title={title}",
        "-disposition:s:0", "default",
    ]
    if codec == "mov_text":
        command += ["-movflags", "+faststart"]
    command.append(f"./{output.name}")
    try:
        _run_media_command(command, cancelled, cwd=path.parent)
    except subprocess.CalledProcessError as exc:
        output.unlink(missing_ok=True)
        app.logger.warning("FFmpeg failed to add the subtitle track: %s", _ffmpeg_error_tail(exc))
        raise UserFacingError("Subtitle gagal ditambahkan ke video.") from exc
    except BaseException:
        output.unlink(missing_ok=True)
        raise

    path.unlink()
    final = path.with_suffix(suffix)
    output.replace(final)
    return final


def _ensure_compatible_mp4(
    path: Path,
    progress=None,
    cancelled: threading.Event | None = None,
    subtitle: Path | None = None,
) -> Path:
    """Deliver an MP4 that common devices play, keeping the selected resolution.

    Compatible H.264/AAC streams in another container (WebM, MKV) are moved
    into MP4 without re-encoding; other codecs are transcoded. With
    ``subtitle``, the captions are always burned into the picture, so the
    video is re-encoded even when its codecs are already compatible.
    """

    needs_mp4_container = path.suffix.lower() != ".mp4"

    ffprobe = shutil.which("ffprobe")
    ffmpeg = shutil.which("ffmpeg")
    if not ffprobe or not ffmpeg:
        raise UserFacingError("FFmpeg/ffprobe tidak tersedia untuk membuat MP4 yang kompatibel.")

    try:
        probe = subprocess.run(
            [
                ffprobe,
                "-v", "error",
                "-show_entries", "stream=codec_type,codec_name,pix_fmt:format=duration",
                "-of", "json",
                str(path),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        probe_data = json.loads(probe.stdout)
        streams = probe_data.get("streams") or []
    except (subprocess.CalledProcessError, json.JSONDecodeError) as exc:
        raise UserFacingError("File video hasil unduhan tidak dapat divalidasi.") from exc

    remux_only = not subtitle and _mp4_streams_are_compatible(streams)
    if remux_only and not needs_mp4_container:
        return path

    if remux_only:
        phase = "Menyiapkan MP4"
        detail = "Memindahkan video ke MP4 tanpa konversi…"
    elif subtitle:
        phase = "Menempelkan subtitle ke video"
        detail = "Menggabungkan teks subtitle ke gambar video…"
    else:
        phase = "Menyesuaikan kompatibilitas video"
        detail = "Mengonversi video ke H.264 dan audio ke AAC…"
    if progress:
        progress({"percent": 92, "phase": phase, "detail": detail})

    try:
        duration = float((probe_data.get("format") or {}).get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0
    last_reported = {"percent": -1}

    def report_conversion(seconds: float) -> None:
        if not progress or duration <= 0:
            return
        percent = min(int(seconds / duration * 100), 99)
        if percent > last_reported["percent"]:
            last_reported["percent"] = percent
            progress({"percent": 92, "phase": phase, "detail": f"{detail} {percent}%"})

    converted = path.with_name(f"{path.stem}.linkdrop.mp4")
    command = [ffmpeg, "-y", "-nostats", "-progress", "pipe:1", "-i", f"./{path.name}", "-map", "0:v:0", "-map", "0:a?"]
    if subtitle:
        command += ["-vf", f"subtitles={subtitle.name}:force_style='{SUBTITLE_STYLE}'"]
    if remux_only:
        command += ["-c", "copy"]
    else:
        command += [
            "-c:v", "libx264",
            "-preset", "fast",
            "-crf", "18",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac",
            "-b:a", "192k",
        ]
    command += ["-movflags", "+faststart", f"./{converted.name}"]
    try:
        _run_media_command(command, cancelled, cwd=path.parent, on_progress=report_conversion)
    except subprocess.CalledProcessError as exc:
        converted.unlink(missing_ok=True)
        app.logger.warning("FFmpeg conversion failed: %s", _ffmpeg_error_tail(exc))
        if subtitle:
            if not _subtitle_burn_supported():
                raise UserFacingError(SUBTITLE_BURN_UNAVAILABLE) from exc
            raise UserFacingError("Subtitle gagal ditempelkan ke video.") from exc
        raise UserFacingError("Video gagal dikonversi ke format MP4 yang kompatibel.") from exc
    except BaseException:
        converted.unlink(missing_ok=True)
        raise

    path.unlink()
    final = path.with_suffix(".mp4")
    converted.replace(final)
    return final


def _download_video_or_audio(
    payload: dict,
    folder: Path,
    progress=None,
    cancelled: threading.Event | None = None,
) -> Path:
    kind = payload["kind"]
    url = payload["url"]
    output_template = str(folder / "%(title).120s [%(id)s].%(ext)s")

    options = {
        **_base_ydl_options(),
        "outtmpl": output_template,
        "max_filesize": MAX_MEDIA_BYTES,
        "overwrites": True,
        "continuedl": True,
        "noplaylist": True,
    }

    if progress:
        stream_slots = 2 if kind == "video" else 1
        stream_indexes = {}
        last_update = {"percent": -1.0, "time": 0.0}

        def emit(percent, phase, detail="", force=False):
            if cancelled and cancelled.is_set():
                raise UserFacingError("Unduhan dibatalkan.")
            now = time.monotonic()
            percent = max(last_update["percent"], min(float(percent), 92.0))
            if not force and percent - last_update["percent"] < 0.4 and now - last_update["time"] < 1:
                return
            last_update.update(percent=percent, time=now)
            progress({
                "percent": round(percent, 1),
                "phase": phase,
                "detail": detail,
            })

        def download_hook(status):
            state = status.get("status")
            if Path(str(status.get("filename") or "")).suffix.lower() in SUBTITLE_SUFFIXES:
                return
            if state == "downloading":
                stream_key = status.get("filename") or str(
                    (status.get("info_dict") or {}).get("format_id") or "media"
                )
                if stream_key not in stream_indexes:
                    stream_indexes[stream_key] = len(stream_indexes)
                stream_index = min(stream_indexes[stream_key], stream_slots - 1)
                downloaded = status.get("downloaded_bytes") or 0
                total = status.get("total_bytes") or status.get("total_bytes_estimate") or 0
                fraction = min(downloaded / total, 1) if total else 0
                percent = ((stream_index + fraction) / stream_slots) * 84
                details = []
                if speed := status.get("speed"):
                    details.append(f"{speed / (1024 * 1024):.1f} MB/s")
                if status.get("eta") is not None:
                    details.append(f"sisa {int(status['eta'])} dtk")
                emit(percent, "Mengunduh media", " · ".join(details))
            elif state == "finished":
                stream_key = status.get("filename") or str(
                    (status.get("info_dict") or {}).get("format_id") or "media"
                )
                stream_index = min(stream_indexes.get(stream_key, 0), stream_slots - 1)
                percent = ((stream_index + 1) / stream_slots) * 84
                emit(percent, "Bagian media selesai", "Menyiapkan bagian berikutnya…", force=True)

        def postprocessor_hook(status):
            state = status.get("status")
            if state == "started":
                emit(87, "Memproses media", "Menggabungkan video dan audio…", force=True)
            elif state == "processing":
                emit(90, "Memproses media", "FFmpeg sedang bekerja…")
            elif state == "finished":
                emit(92, "Pemrosesan selesai", "Menyiapkan file untuk browser…", force=True)

        options["progress_hooks"] = [download_hook]
        options["postprocessor_hooks"] = [postprocessor_hook]

    if kind == "video":
        height = int(payload.get("height", 0))
        if height < 1 or height > 4320:
            raise UserFacingError("Pilihan kualitas video tidak valid.")
        options.update({
            "format": _video_format_selector(height),
            "merge_output_format": "mp4",
            "postprocessor_args": {"Merger": ["-movflags", "+faststart"]},
        })
        if subtitle := payload.get("subtitle"):
            options.update({
                "writesubtitles": not subtitle["automatic"],
                "writeautomaticsub": subtitle["automatic"],
                "subtitleslangs": [re.escape(subtitle["lang"])],
                "subtitlesformat": "json3/srt/vtt/best",
            })
    elif kind == "audio":
        codec = payload.get("codec")
        options["format"] = "bestaudio/best"
        if codec == "source":
            # Never fall back to a WebM/Opus stream for "original" audio.
            format_id = str(payload.get("format_id") or "")
            options["format"] = ORIGINAL_AUDIO_SELECTOR
            if re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", format_id):
                options["format"] = f"{format_id}/{ORIGINAL_AUDIO_SELECTOR}"
        if codec == "mp3":
            bitrate = int(payload.get("bitrate", 0))
            if bitrate not in {128, 192, 320}:
                raise UserFacingError("Pilihan bitrate audio tidak valid.")
            options["postprocessors"] = [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": str(bitrate),
            }]
        elif codec != "source":
            raise UserFacingError("Pilihan format audio tidak valid.")
    else:
        raise UserFacingError("Jenis unduhan tidak valid.")

    with _authentication_options() as auth:
        with _public_network_only(), yt_dlp.YoutubeDL({**options, **auth}) as ydl:
            ydl.download([url])

    result = _find_downloaded_file(folder)
    if kind == "video":
        subtitle = payload.get("subtitle")
        subtitle_file = _prepare_subtitle(folder, subtitle) if subtitle else None
        if subtitle_file and subtitle.get("burn"):
            result = _ensure_compatible_mp4(result, progress, cancelled, subtitle_file)
        else:
            result = _ensure_compatible_mp4(result, progress, cancelled)
            if subtitle_file:
                result = _embed_subtitle_track(result, subtitle_file, subtitle["lang"], progress, cancelled)
    if result.stat().st_size > MAX_MEDIA_BYTES:
        raise UserFacingError(f"Ukuran hasil melebihi batas {MAX_MEDIA_BYTES // (1024 * 1024)} MB.")
    if progress:
        progress({
            "percent": 92,
            "phase": "File siap",
            "detail": "Mengirim file ke browser…",
        })
    return result


def _best_image_source(entry: dict) -> tuple[str, dict, str] | None:
    image_extensions = {"jpg", "jpeg", "png", "webp", "avif"}
    candidates = []
    for fmt in entry.get("formats") or []:
        if not isinstance(fmt, dict):
            continue
        if str(fmt.get("ext", "")).lower() in image_extensions and fmt.get("url"):
            candidates.append(fmt)

    if candidates:
        selected = max(candidates, key=lambda fmt: (fmt.get("width") or 0) * (fmt.get("height") or 0))
        return selected["url"], selected.get("http_headers") or {}, selected.get("ext") or "jpg"

    if str(entry.get("ext", "")).lower() in image_extensions and entry.get("url"):
        return entry["url"], entry.get("http_headers") or {}, entry.get("ext") or "jpg"

    thumbnails = [item for item in entry.get("thumbnails") or [] if isinstance(item, dict) and item.get("url")]
    if thumbnails:
        selected = max(thumbnails, key=lambda item: (item.get("width") or 0) * (item.get("height") or 0))
        extension = Path(urlparse(selected["url"]).path).suffix.lstrip(".").lower()
        return selected["url"], entry.get("http_headers") or {}, extension if extension in image_extensions else "jpg"
    return None


def _best_progressive_video_source(entry: dict) -> tuple[str, dict, str] | None:
    formats = [
        fmt for fmt in entry.get("formats") or []
        if isinstance(fmt, dict) and fmt.get("url") and fmt.get("vcodec") not in (None, "none") and fmt.get("acodec") not in (None, "none")
    ]
    if not formats:
        # Instagram's progressive video_versions are playable MP4 files, but
        # older extractor metadata may omit acodec entirely.
        formats = [
            fmt for fmt in entry.get("formats") or []
            if isinstance(fmt, dict) and fmt.get("url")
            and fmt.get("vcodec") not in (None, "none")
            and fmt.get("protocol") not in {"m3u8", "m3u8_native", "http_dash_segments"}
        ]
    if not formats:
        return None
    selected = max(formats, key=lambda fmt: (
        str(fmt.get("ext") or "mp4").lower() == "mp4",
        fmt.get("height") or 0,
        fmt.get("tbr") or 0,
    ))
    return selected["url"], selected.get("http_headers") or {}, selected.get("ext") or "mp4"


class _ByteBudget:
    """Byte allowance shared by downloads that run at the same time."""

    def __init__(self, limit: int):
        self.limit = limit
        self.used = 0
        self._lock = threading.Lock()

    def remaining(self) -> int:
        with self._lock:
            return self.limit - self.used

    def take(self, size: int) -> None:
        with self._lock:
            if self.used + size > self.limit:
                raise UserFacingError("Ukuran media melebihi batas server.")
            self.used += size


class _AnyEvent:
    """Read-only view that is set when any of the given events is set."""

    def __init__(self, *events):
        self._events = [event for event in events if event is not None]

    def is_set(self) -> bool:
        return any(event.is_set() for event in self._events)


def _download_remote(
    source: tuple[str, dict, str],
    destination: Path,
    budget: int | _ByteBudget,
    progress=None,
    cancelled: threading.Event | None = None,
) -> int:
    with _public_network_only():
        try:
            return _fetch_remote(source, destination, budget, progress, cancelled)
        except requests.RequestException as exc:
            if PRIVATE_NETWORK_MESSAGE in str(exc):
                raise PrivateNetworkError(PRIVATE_NETWORK_MESSAGE) from exc
            raise


def _fetch_remote(
    source: tuple[str, dict, str],
    destination: Path,
    budget: int | _ByteBudget,
    progress=None,
    cancelled: threading.Event | None = None,
) -> int:
    if not isinstance(budget, _ByteBudget):
        budget = _ByteBudget(budget)
    source_url, headers, _ = source
    _validate_public_url(source_url)
    downloaded = 0
    current_url = source_url
    response = None
    for _ in range(6):
        _validate_public_url(current_url)
        response = requests.get(
            current_url,
            headers=headers,
            stream=True,
            timeout=HTTP_TIMEOUT,
            allow_redirects=False,
        )
        if response.is_redirect or response.is_permanent_redirect:
            location = response.headers.get("location")
            response.close()
            if not location:
                raise UserFacingError("Redirect sumber media tidak valid.")
            current_url = urljoin(current_url, location)
            continue
        break
    else:
        raise UserFacingError("Terlalu banyak redirect dari sumber media.")

    with response:
        response.raise_for_status()
        content_length = int(response.headers.get("content-length") or 0)
        if content_length and content_length > budget.remaining():
            raise UserFacingError("Ukuran media melebihi batas server.")
        with destination.open("wb") as output:
            for chunk in response.iter_content(CHUNK_SIZE):
                if cancelled and cancelled.is_set():
                    raise UserFacingError("Unduhan dibatalkan.")
                if not chunk:
                    continue
                budget.take(len(chunk))
                downloaded += len(chunk)
                output.write(chunk)
                if progress:
                    progress(min(downloaded / content_length, 1) if content_length else 0)
    return downloaded


def _download_gallery_items(
    payload: dict,
    folder: Path,
    budget: int = MAX_MEDIA_BYTES,
    progress=None,
    cancelled: threading.Event | None = None,
) -> tuple[str, list[Path]]:
    if progress:
        progress({"percent": 2, "phase": "Membaca media", "detail": "Memuat daftar foto dan video…"})
    info = _extract_info(payload["url"])
    entries = _entries(info)[:MAX_GALLERY_ITEMS]
    if not entries:
        raise UserFacingError("Tidak ada media yang dapat diunduh.")

    items = []
    for index, entry in enumerate(entries, start=1):
        source = _best_image_source(entry) if _is_image(entry) else _best_progressive_video_source(entry)
        if not source:
            raise UserFacingError(f"Format item ke-{index} tidak dapat diunduh.")
        extension = secure_filename(source[2].lower()) or ("jpg" if _is_image(entry) else "mp4")
        items.append((index, source, folder / f"{index:02d}.{extension}"))

    # Files are copied as-is, so the time goes into waiting on the network.
    # Several items are fetched at once; they share one byte budget.
    shared_budget = _ByteBudget(budget)
    stop = threading.Event()
    should_stop = _AnyEvent(cancelled, stop)
    fractions = {index: 0.0 for index, _, _ in items}
    state_lock = threading.Lock()
    finished = {"count": 0}

    def report(index: int, fraction: float) -> None:
        if not progress:
            return
        with state_lock:
            fractions[index] = fraction
            overall = sum(fractions.values()) / len(items)
            completed = finished["count"]
        progress({
            "percent": round(5 + overall * 82, 1),
            "phase": f"Mengunduh {len(items)} item",
            "detail": f"{completed} dari {len(items)} selesai · mengambil media asli…",
        })

    def fetch(index: int, source: tuple[str, dict, str], destination: Path) -> None:
        if should_stop.is_set():
            raise UserFacingError("Unduhan dibatalkan.")
        _download_remote(
            source,
            destination,
            shared_budget,
            progress=lambda fraction: report(index, fraction),
            cancelled=should_stop,
        )
        with state_lock:
            finished["count"] += 1
        report(index, 1.0)

    with ThreadPoolExecutor(max_workers=min(GALLERY_CONCURRENCY, len(items)), thread_name_prefix="linkdrop-gallery") as pool:
        futures = [pool.submit(fetch, *item) for item in items]
        try:
            for future in as_completed(futures):
                future.result()
        except BaseException:
            stop.set()
            for future in futures:
                future.cancel()
            raise

    return info.get("title") or info.get("id") or "media", [destination for _, _, destination in items]


def _download_gallery(
    payload: dict,
    folder: Path,
    progress=None,
    cancelled: threading.Event | None = None,
) -> Path:
    _, item_paths = _download_gallery_items(payload, folder, MAX_MEDIA_BYTES, progress, cancelled)

    if len(item_paths) == 1:
        return item_paths[0]

    archive = folder / "media-asli.zip"
    if progress:
        progress({"percent": 90, "phase": "Membuat arsip", "detail": "Mengemas seluruh media ke ZIP…"})
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as bundle:
        for path in item_paths:
            bundle.write(path, arcname=path.name)
    if archive.stat().st_size > MAX_MEDIA_BYTES:
        raise UserFacingError("Ukuran arsip melebihi batas server.")
    return archive


def _download_payload(
    payload: dict,
    folder: Path,
    progress=None,
    cancelled: threading.Event | None = None,
) -> Path:
    if payload["kind"] == "gallery":
        return _download_gallery(payload, folder, progress, cancelled)
    return _download_video_or_audio(payload, folder, progress, cancelled)


def _should_retry_media_error(payload: dict, exc: Exception) -> bool:
    hostname = (urlparse(payload.get("url", "")).hostname or "").lower()
    message = str(exc).lower()
    is_youtube = hostname == "youtu.be" or hostname == "youtube.com" or hostname.endswith(".youtube.com")
    return is_youtube and (
        "403" in message or "forbidden" in message
    )


def _download_with_retry(
    payload: dict,
    folder: Path,
    progress=None,
    cancelled: threading.Event | None = None,
) -> Path:
    for attempt in range(2):
        if cancelled and cancelled.is_set():
            raise UserFacingError("Unduhan dibatalkan.")
        attempt_folder = folder / f"attempt-{attempt + 1}"
        attempt_folder.mkdir(exist_ok=True)
        try:
            return _download_payload(payload, attempt_folder, progress, cancelled)
        except Exception as exc:
            if attempt or not _should_retry_media_error(payload, exc):
                raise
            if progress:
                progress({
                    "percent": 1,
                    "phase": "Mencoba ulang unduhan",
                    "detail": "YouTube menolak URL media sementara. Menyiapkan sesi baru…",
                })

    raise UserFacingError("Unduhan tidak dapat diproses.")


def _batch_storage_limit() -> int:
    free_bytes = shutil.disk_usage(WORK_DIR).free
    return min(MAX_MEDIA_BYTES, int(free_bytes / BATCH_DISK_FACTOR))


def _unique_archive_name(filename: str, used_names: set[str]) -> str:
    safe_name = secure_filename(filename) or "media"
    candidate = safe_name
    stem = Path(safe_name).stem
    suffix = Path(safe_name).suffix
    counter = 2
    while candidate.lower() in used_names:
        candidate = f"{stem}-{counter}{suffix}"
        counter += 1
    used_names.add(candidate.lower())
    return candidate


def _unique_archive_folder(name: str, used_names: set[str]) -> str:
    safe_name = secure_filename(name) or "media"
    candidate = safe_name
    counter = 2
    while f"{candidate.lower()}/" in used_names:
        candidate = f"{safe_name}-{counter}"
        counter += 1
    used_names.add(f"{candidate.lower()}/")
    return candidate


def _download_batch(
    payloads: list[dict],
    folder: Path,
    package_number: int,
    progress=None,
    cancelled: threading.Event | None = None,
) -> Path:
    if not payloads or len(payloads) > MAX_BATCH_ITEMS:
        raise UserFacingError(f"Satu paket harus berisi 1–{MAX_BATCH_ITEMS} media.")

    storage_limit = _batch_storage_limit()
    if storage_limit < 32 * 1024 * 1024:
        raise UserFacingError("Ruang penyimpanan sementara tidak mencukupi untuk membuat paket.")

    estimated_total = sum(int(item.get("estimated_bytes") or 0) for item in payloads)
    if estimated_total > storage_limit:
        raise UserFacingError("Perkiraan ukuran paket melewati batas penyimpanan. Bagi pilihan menjadi paket yang lebih kecil.")

    archive = folder / f"linkdrop-{time.strftime('%Y-%m-%d')}-part-{package_number}.zip"
    used_names = set()
    failures = {}
    state = {"completed": 0, "archived_bytes": 0}
    item_percents = {index: 0.0 for index in range(1, len(payloads) + 1)}
    archive_lock = threading.Lock()
    progress_lock = threading.Lock()
    stop = threading.Event()
    should_stop = _AnyEvent(cancelled, stop)

    def process(index: int, payload: dict, bundle: zipfile.ZipFile) -> None:
        if should_stop.is_set():
            raise UserFacingError("Unduhan dibatalkan.")
        item_folder = folder / f"item-{index:02d}"
        item_folder.mkdir()

        def item_progress(event):
            if not progress:
                return
            item_percent = max(0, min(float(event.get("percent") or 0), 100))
            with progress_lock:
                item_percents[index] = item_percent
                overall = sum(item_percents.values()) / 100 / len(payloads) * 88
            progress({
                "percent": round(overall, 1),
                "item_index": index,
                "item_count": len(payloads),
                "item_percent": round(item_percent, 1),
                "phase": f"{event.get('phase') or 'Memproses media'} · {index}/{len(payloads)}",
                "detail": event.get("detail") or "",
            })

        try:
            if payload["kind"] == "gallery":
                with archive_lock:
                    remaining = storage_limit - state["archived_bytes"]
                title, results = _download_gallery_items(payload, item_folder, remaining, item_progress, should_stop)
            else:
                results = [_download_with_retry(payload, item_folder, item_progress, should_stop)]
                title = None
            result_size = sum(result.stat().st_size for result in results)
            with archive_lock:
                if state["archived_bytes"] + result_size > storage_limit:
                    raise UserFacingError("Ukuran aktual media melewati sisa kapasitas paket.")
                if len(results) == 1:
                    bundle.write(results[0], arcname=_unique_archive_name(results[0].name, used_names))
                else:
                    archive_folder = _unique_archive_folder(title, used_names)
                    for result in results:
                        bundle.write(result, arcname=f"{archive_folder}/{result.name}")
                state["archived_bytes"] += result_size
                state["completed"] += 1
        except requests.RequestException as exc:
            failures[index] = f"Media {index}: {_friendly_error(exc)}"
        except OSError:
            raise
        except Exception as exc:
            if should_stop.is_set():
                raise
            failures[index] = f"Media {index}: {_friendly_error(exc)}"
        finally:
            shutil.rmtree(item_folder, ignore_errors=True)
            with progress_lock:
                item_percents[index] = 100.0

    # Items run a few at a time: downloads mostly wait on the network, while
    # the limit keeps CPU and temporary disk use bounded during conversions.
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as bundle:
        with ThreadPoolExecutor(
            max_workers=min(BATCH_CONCURRENCY, len(payloads)),
            thread_name_prefix="linkdrop-batch",
        ) as pool:
            futures = [pool.submit(process, index, payload, bundle) for index, payload in enumerate(payloads, start=1)]
            try:
                for future in as_completed(futures):
                    future.result()
            except BaseException:
                stop.set()
                for future in futures:
                    future.cancel()
                raise

        if failures:
            bundle.writestr(
                "linkdrop-report.txt",
                "Beberapa media tidak dapat diproses:\n\n" + "\n".join(failures[index] for index in sorted(failures)),
            )

    completed = state["completed"]
    if not completed:
        archive.unlink(missing_ok=True)
        raise UserFacingError("Tidak ada media yang berhasil diproses dalam paket ini.")
    if archive.stat().st_size > storage_limit:
        archive.unlink(missing_ok=True)
        raise UserFacingError("Ukuran aktual paket melewati batas penyimpanan.")
    if progress:
        progress({
            "percent": 92,
            "phase": "Paket ZIP siap",
            "detail": f"{completed} media berhasil" + (f" · {len(failures)} gagal" if failures else ""),
        })
    return archive


def _remove_after_thread(thread: threading.Thread, folder: Path) -> None:
    thread.join()
    shutil.rmtree(folder, ignore_errors=True)


def _progress_frame(kind: bytes, payload=b"") -> bytes:
    if isinstance(payload, dict):
        payload = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    elif isinstance(payload, str):
        payload = payload.encode("utf-8")
    return struct.pack(">cI", kind, len(payload)) + payload


def _stream_progress_download(
    payload: dict | None = None,
    batch_payloads: list[dict] | None = None,
    package_number: int = 1,
) -> Response:
    """Keep one request open while streaming progress events and the final file."""

    cleanup_folder = Path(tempfile.mkdtemp(prefix="linkdrop-", dir=WORK_DIR))
    events = queue.Queue()
    cancelled = threading.Event()

    def report(event):
        if cancelled.is_set():
            raise UserFacingError("Unduhan dibatalkan.")
        events.put(("progress", event))

    def worker():
        try:
            report({"percent": 0, "phase": "Memulai unduhan", "detail": "Menghubungi platform sumber…"})
            if batch_payloads is not None:
                result = _download_batch(batch_payloads, cleanup_folder, package_number, report, cancelled)
            else:
                result = _download_with_retry(payload, cleanup_folder, report, cancelled)
            events.put(("file", result))
        except Exception as exc:
            app.logger.warning("Media progress download failed: %s", exc)
            events.put(("error", _friendly_error(exc)))
            shutil.rmtree(cleanup_folder, ignore_errors=True)

    download_thread = threading.Thread(target=worker, name="linkdrop-download")
    download_thread.start()

    @stream_with_context
    def generate():
        completed = False
        last_progress = {"percent": 0, "phase": "Memulai unduhan", "detail": ""}
        try:
            while True:
                try:
                    event_type, value = events.get(timeout=PROGRESS_HEARTBEAT_SECONDS)
                except queue.Empty:
                    # Repeat the last status so proxies such as Cloudflare do not
                    # close a stream that is quiet during a long conversion.
                    yield _progress_frame(b"P", last_progress)
                    continue
                if event_type == "progress":
                    last_progress = value
                    yield _progress_frame(b"P", value)
                    continue
                if event_type == "error":
                    yield _progress_frame(b"E", {"error": value})
                    break

                path = value
                filename = secure_filename(path.name) or "download"
                file_size = path.stat().st_size
                content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
                yield _progress_frame(b"M", {
                    "filename": filename,
                    "content_type": content_type,
                    "size": file_size,
                })
                with path.open("rb") as media:
                    while chunk := media.read(CHUNK_SIZE):
                        if cancelled.is_set():
                            return
                        yield _progress_frame(b"D", chunk)
                yield _progress_frame(b"C", {"ok": True})
                completed = True
                break
        finally:
            cancelled.set()
            if completed or not download_thread.is_alive():
                shutil.rmtree(cleanup_folder, ignore_errors=True)
            else:
                # The client left while the worker was still running. The worker
                # may still finish and hand over a file nobody will read, so
                # remove the folder once it stops instead of leaking it.
                threading.Thread(
                    target=_remove_after_thread,
                    args=(download_thread, cleanup_folder),
                    name="linkdrop-cleanup",
                    daemon=True,
                ).start()

    response = Response(generate(), mimetype=PROGRESS_MIME)
    response.headers["Cache-Control"] = "private, no-store, max-age=0"
    response.headers["X-Accel-Buffering"] = "no"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


# Background jobs keep working while the phone sleeps or the tab is in the
# background: the browser only polls for status and then fetches the finished
# file with a plain download that the browser's download manager can resume.
# Jobs live in this process, so they need one long-lived server process
# (gunicorn --workers 1); serverless deployments keep the streaming flow.
BACKGROUND_JOBS = not IS_VERCEL
JOB_RESULT_TTL = int(os.environ.get("JOB_RESULT_TTL", 60 * 60))
MAX_ACTIVE_JOBS = max(1, int(os.environ.get("MAX_ACTIVE_JOBS", 4)))
JOB_FOLDER_PREFIX = "linkdrop-job-"
JOB_NOT_FOUND = (
    "Proses unduhan tidak ditemukan. Mungkin sudah kedaluwarsa atau server baru dimulai ulang. "
    "Silakan unduh lagi."
)


class _DownloadJob:
    def __init__(self):
        self.id = secrets.token_urlsafe(18)
        self.folder = Path(tempfile.mkdtemp(prefix=JOB_FOLDER_PREFIX, dir=WORK_DIR))
        self.cancelled = threading.Event()
        self.state = "running"
        self.progress = {"percent": 0, "phase": "Memulai unduhan", "detail": "Menghubungi platform sumber…"}
        self.error: str | None = None
        self.path: Path | None = None
        self.finished_at: float | None = None
        self.thread: threading.Thread | None = None

    @property
    def filename(self) -> str:
        return secure_filename(self.path.name) or "download"

    def status(self) -> dict:
        status = {"state": self.state, **self.progress}
        if self.state == "ready":
            status.update({
                "percent": 100,
                "filename": self.filename,
                "size": self.path.stat().st_size,
                "file_url": f"/api/jobs/{self.id}/file",
            })
        elif self.state == "error":
            status["error"] = self.error
        return status


_jobs: dict[str, _DownloadJob] = {}
_jobs_lock = threading.Lock()


def _discard_job(job: _DownloadJob) -> None:
    job.cancelled.set()
    with _jobs_lock:
        _jobs.pop(job.id, None)
    if job.thread and job.thread.is_alive():
        threading.Thread(
            target=_remove_after_thread, args=(job.thread, job.folder), name="linkdrop-cleanup", daemon=True,
        ).start()
    else:
        shutil.rmtree(job.folder, ignore_errors=True)


def _expire_jobs() -> None:
    deadline = time.monotonic() - JOB_RESULT_TTL
    with _jobs_lock:
        expired = [job for job in _jobs.values() if job.finished_at is not None and job.finished_at < deadline]
    for job in expired:
        _discard_job(job)


def _get_job(job_id: str) -> _DownloadJob | None:
    _expire_jobs()
    with _jobs_lock:
        return _jobs.get(job_id)


def _start_job(
    payload: dict | None = None,
    batch_payloads: list[dict] | None = None,
    package_number: int = 1,
) -> _DownloadJob:
    _expire_jobs()
    with _jobs_lock:
        if sum(job.state == "running" for job in _jobs.values()) >= MAX_ACTIVE_JOBS:
            raise UserFacingError("Server sedang memproses banyak unduhan. Coba lagi sebentar lagi.")
        job = _DownloadJob()
        _jobs[job.id] = job

    def report(event):
        if job.cancelled.is_set():
            raise UserFacingError("Unduhan dibatalkan.")
        job.progress = event

    def worker():
        try:
            if batch_payloads is not None:
                result = _download_batch(batch_payloads, job.folder, package_number, report, job.cancelled)
            else:
                result = _download_with_retry(payload, job.folder, report, job.cancelled)
            job.path = result
            job.finished_at = time.monotonic()
            job.state = "ready"
        except Exception as exc:
            if not job.cancelled.is_set():
                app.logger.warning("Background download failed: %s", exc)
            shutil.rmtree(job.folder, ignore_errors=True)
            job.error = _friendly_error(exc)
            job.finished_at = time.monotonic()
            job.state = "error"

    job.thread = threading.Thread(target=worker, name="linkdrop-job", daemon=True)
    job.thread.start()
    return job


def _job_started_response(job: _DownloadJob):
    response = jsonify({"job": job.id, **job.status()})
    response.status_code = 202
    response.headers["Cache-Control"] = "private, no-store, max-age=0"
    return response


def _download_name(requested: str | None, fallback: str) -> str:
    """Keep the name the user typed, but never let it change the file type."""

    name = re.sub(r'[\x00-\x1f\x7f/\\:*?"<>|]', "-", (requested or "").strip())[:200].strip(" .")
    if not name:
        return fallback
    suffix = Path(fallback).suffix
    if suffix and not name.lower().endswith(suffix.lower()):
        name += suffix
    return name


def _remove_stale_job_folders() -> None:
    # Jobs do not survive a restart, so their files are orphaned.
    for folder in WORK_DIR.glob(f"{JOB_FOLDER_PREFIX}*"):
        shutil.rmtree(folder, ignore_errors=True)


if BACKGROUND_JOBS:
    _remove_stale_job_folders()


def _stream_file(path: Path, cleanup_folder: Path) -> Response:
    filename = secure_filename(path.name) or "download"
    content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    file_size = path.stat().st_size

    @stream_with_context
    def generate():
        try:
            with path.open("rb") as media:
                while chunk := media.read(CHUNK_SIZE):
                    yield chunk
        finally:
            shutil.rmtree(cleanup_folder, ignore_errors=True)

    response = Response(generate(), mimetype=content_type, direct_passthrough=True)
    response.headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(filename)}"
    response.headers["Content-Length"] = str(file_size)
    response.headers["Cache-Control"] = "private, no-store, max-age=0"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


def _decode_download_token(token: str) -> dict:
    payload = _signer.loads(token, max_age=TOKEN_MAX_AGE)
    payload["url"] = _validate_public_url(payload.get("url", ""))
    if payload.get("kind") not in {"video", "audio", "gallery"}:
        raise UserFacingError("Jenis unduhan tidak valid.")
    return payload


class _RateLimiter:
    """In-memory sliding window, enough for the single-worker deployment."""

    def __init__(self):
        self._hits: dict[tuple, list[float]] = {}
        self._lock = threading.Lock()

    def _recent(self, key: tuple, window: int, now: float) -> list[float]:
        return [moment for moment in self._hits.get(key, ()) if now - moment < window]

    def retry_after(self, key: tuple, limit: int, window: int, record: bool = True) -> int:
        """Return seconds to wait when the limit is reached, otherwise 0."""

        now = time.monotonic()
        with self._lock:
            hits = self._recent(key, window, now)
            if len(hits) >= limit:
                self._hits[key] = hits
                return max(1, int(window - (now - hits[0])) + 1)
            if record:
                hits.append(now)
            self._hits[key] = hits
            if len(self._hits) > 10_000:
                self._hits = {
                    item: moments for item, moments in self._hits.items()
                    if moments and now - moments[-1] < 3600
                }
            return 0

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


_rate_limiter = _RateLimiter()


def _client_address() -> str:
    """Identify the client, trusting only the header named by the operator.

    Behind Cloudflare Tunnel every request arrives from cloudflared on
    localhost, so the real address comes from ``CF-Connecting-IP``. For a
    comma-separated header such as ``X-Forwarded-For`` the last entry is the
    one appended by the trusted proxy; earlier entries can be forged.
    """

    if TRUSTED_PROXY_HEADER:
        value = request.headers.get(TRUSTED_PROXY_HEADER, "")
        candidate = value.split(",")[-1].strip()
        if candidate:
            return candidate
    return request.remote_addr or "unknown"


def _error_response(message: str, status: int, retry_after: int | None = None):
    response = jsonify({"error": message})
    response.status_code = status
    if retry_after:
        response.headers["Retry-After"] = str(retry_after)
    return response


def _password_matches(password: str) -> bool:
    return hmac.compare_digest(password.encode("utf-8"), ACCESS_PASSWORD.encode("utf-8"))


def _has_valid_credentials() -> bool:
    """Accept HTTP Basic credentials, which scripts and older clients still send."""

    auth = request.authorization
    if not auth or auth.type != "basic":
        return False
    username_ok = hmac.compare_digest((auth.username or "").encode("utf-8"), ACCESS_USERNAME.encode("utf-8"))
    return username_ok and _password_matches(auth.password or "")


def _session_fingerprint() -> str:
    """Tie sign-in cookies to the current password, so changing it signs everyone out.

    The password itself never goes into the cookie, only a keyed hash of it.
    """

    material = f"{ACCESS_USERNAME}\0{ACCESS_PASSWORD}".encode("utf-8")
    return hmac.new(_token_secret.encode("utf-8"), material, "sha256").hexdigest()[:32]


def _has_valid_session() -> bool:
    value = request.cookies.get(SESSION_COOKIE)
    if not value:
        return False
    try:
        data, issued_at = _session_signer.loads(value, max_age=ACCESS_SESSION_DAYS * 86400, return_timestamp=True)
    except (BadSignature, SignatureExpired):
        return False
    if not isinstance(data, dict) or not hmac.compare_digest(str(data.get("v", "")), _session_fingerprint()):
        return False
    # Renew at most once a day, so the sign-in only lapses after
    # ACCESS_SESSION_DAYS without any visit.
    g.renew_session = time.time() - issued_at.timestamp() > 86400
    return True


def _set_session_cookie(response):
    response.set_cookie(
        SESSION_COOKIE,
        _session_signer.dumps({"v": _session_fingerprint()}),
        max_age=ACCESS_SESSION_DAYS * 86400,
        httponly=True,
        secure=_is_https_request(),
        samesite="Lax",
        path="/",
    )
    return response


def _is_https_request() -> bool:
    # Vercel, Tailscale Serve, and Cloudflare Tunnel end HTTPS in front of the
    # app. The header only decides the cookie's Secure flag, so a forged value
    # cannot grant access.
    return request.is_secure or request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip() == "https"


def _safe_next_path(value: str | None) -> str:
    """Return a same-site path to continue to after signing in."""

    if not value or not value.startswith("/") or value.startswith("//") or "\\" in value:
        return "/"
    return value


def _wants_page() -> bool:
    return request.method == "GET" and not request.path.startswith("/api/")


@app.before_request
def _access_control():
    if request.endpoint in {"health", "static", "login"}:
        return None
    client = _client_address()

    if ACCESS_PASSWORD:
        login_key = ("failed-login", client)
        limit, window = FAILED_LOGIN_LIMIT
        retry_after = _rate_limiter.retry_after(login_key, limit, window, record=False)
        if retry_after:
            return _error_response("Terlalu banyak percobaan masuk. Coba lagi nanti.", 429, retry_after)
        if not (_has_valid_session() or _has_valid_credentials()):
            if request.authorization:
                _rate_limiter.retry_after(login_key, limit, window)
            if _wants_page():
                return redirect(f"/login?{urlencode({'next': request.full_path.rstrip('?')})}")
            # No WWW-Authenticate header: it would make the browser show its own
            # sign-in dialog instead of the Linkdrop sign-in page.
            return _error_response("Sesi masuk berakhir. Muat ulang halaman untuk masuk lagi.", 401)

    bucket = RATE_LIMITED_ENDPOINTS.get(request.endpoint)
    rate_limit = RATE_LIMITS.get(bucket) if bucket else None
    if rate_limit:
        retry_after = _rate_limiter.retry_after((bucket, client), *rate_limit)
        if retry_after:
            return _error_response(
                f"Terlalu banyak permintaan. Coba lagi dalam {retry_after} detik.",
                429,
                retry_after,
            )
    return None


@app.after_request
def _renew_session(response):
    if g.get("renew_session"):
        _set_session_cookie(response)
    return response


@app.after_request
def _security_headers(response):
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; img-src 'self' https: data:; "
        "style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
        "connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'",
    )
    return response


@app.get("/")
def index():
    return render_template(
        "index.html",
        max_file_mb=MAX_MEDIA_BYTES // (1024 * 1024),
        batch_limit_bytes=_batch_storage_limit(),
        batch_warning_items=BATCH_WARNING_ITEMS,
        max_batch_items=MAX_BATCH_ITEMS,
        background_jobs=BACKGROUND_JOBS,
    )


@app.route("/login", methods=["GET", "POST"])
def login():
    next_path = _safe_next_path(request.values.get("next"))
    if not ACCESS_PASSWORD or _has_valid_session():
        return redirect(next_path, code=303)

    error = None
    status = 200
    if request.method == "POST":
        login_key = ("failed-login", _client_address())
        limit, window = FAILED_LOGIN_LIMIT
        retry_after = _rate_limiter.retry_after(login_key, limit, window, record=False)
        if retry_after:
            error = f"Terlalu banyak percobaan. Coba lagi dalam {max(1, round(retry_after / 60))} menit."
            status = 429
        elif _password_matches(request.form.get("password", "")):
            return _set_session_cookie(redirect(next_path, code=303))
        else:
            _rate_limiter.retry_after(login_key, limit, window)
            error = "Kata sandi salah."
            status = 401

    response = Response(
        render_template(
            "login.html",
            error=error,
            next_path=next_path,
            username=ACCESS_USERNAME,
            session_days=ACCESS_SESSION_DAYS,
        ),
        status=status,
        mimetype="text/html",
    )
    response.headers["Cache-Control"] = "no-store"
    if status == 429:
        response.headers["Retry-After"] = str(retry_after)
    return response


@app.get("/api/health")
def health():
    js_runtimes = _base_ydl_options().get("js_runtimes") or {}
    return jsonify({
        "ok": True,
        "version": os.environ.get("LINKDROP_VERSION", "dev"),
        "runtime": "vercel" if IS_VERCEL else "local",
        "ffmpeg": bool(shutil.which("ffmpeg")),
        "js_runtime": next(iter(js_runtimes), None),
        "impersonation": _impersonation_available(),
        "subtitle_burn": _subtitle_burn_supported(),
        "max_file_mb": MAX_MEDIA_BYTES // (1024 * 1024),
        "batch_limit_mb": _batch_storage_limit() // (1024 * 1024),
        "max_batch_items": MAX_BATCH_ITEMS,
    })


@app.post("/api/info")
def media_info():
    try:
        url = _validate_public_url(_json_body().get("url", ""))
        info = _extract_info(url)
        return jsonify(_media_payload(url, info))
    except Exception as exc:
        app.logger.warning("Media extraction failed: %s", exc)
        return jsonify({"error": _friendly_error(exc)}), 422


@app.route("/api/download/<token>", methods=["GET", "POST"])
def download(token: str):
    try:
        payload = _decode_download_token(token)
        if subtitle_token := request.args.get("subtitle"):
            payload["subtitle"] = _decode_subtitle_token(subtitle_token, payload)
            payload["subtitle"]["burn"] = request.args.get("subtitle_mode") == "burn"
            # Fail before downloading anything rather than at the last step.
            if payload["subtitle"]["burn"] and not _subtitle_burn_supported():
                raise UserFacingError(SUBTITLE_BURN_UNAVAILABLE)
    except SignatureExpired:
        return jsonify({"error": "Link unduhan kedaluwarsa. Analisis link kembali."}), 410
    except BadSignature:
        return jsonify({"error": "Link unduhan tidak valid."}), 400
    except Exception as exc:
        return jsonify({"error": _friendly_error(exc)}), 422

    if request.method == "POST":
        if not BACKGROUND_JOBS:
            return _error_response("Unduhan di latar belakang tidak tersedia di server ini.", 404)
        try:
            return _job_started_response(_start_job(payload))
        except Exception as exc:
            return _error_response(_friendly_error(exc), 503)
    if request.args.get("progress") == "1":
        return _stream_progress_download(payload)

    cleanup_folder = Path(tempfile.mkdtemp(prefix="linkdrop-", dir=WORK_DIR))
    try:
        if payload["kind"] == "gallery":
            result = _download_gallery(payload, cleanup_folder)
        else:
            result = _download_with_retry(payload, cleanup_folder)
        return _stream_file(result, cleanup_folder)
    except Exception as exc:
        shutil.rmtree(cleanup_folder, ignore_errors=True)
        app.logger.warning("Media download failed: %s", exc)
        return jsonify({"error": _friendly_error(exc)}), 422


@app.post("/api/batch/download")
def batch_download():
    try:
        body = _json_body()
        tokens = body.get("tokens")
        if not isinstance(tokens, list) or not tokens:
            raise UserFacingError("Pilih setidaknya satu media untuk diunduh.")
        if len(tokens) > MAX_BATCH_ITEMS:
            raise UserFacingError(f"Satu paket maksimal berisi {MAX_BATCH_ITEMS} media.")
        if any(not isinstance(token, str) or len(token) > 8192 for token in tokens):
            raise UserFacingError("Pilihan media tidak valid.")
        try:
            package_number = int(body.get("package") or 1)
        except (TypeError, ValueError):
            raise UserFacingError("Nomor paket tidak valid.") from None
        if package_number < 1 or package_number > 999:
            raise UserFacingError("Nomor paket tidak valid.")
        payloads = [_decode_download_token(token) for token in tokens]
    except SignatureExpired:
        return jsonify({"error": "Pilihan unduhan kedaluwarsa. Analisis link kembali."}), 410
    except BadSignature:
        return jsonify({"error": "Pilihan unduhan tidak valid."}), 400
    except Exception as exc:
        return jsonify({"error": _friendly_error(exc)}), 422

    if request.args.get("job") == "1":
        if not BACKGROUND_JOBS:
            return _error_response("Unduhan di latar belakang tidak tersedia di server ini.", 404)
        try:
            return _job_started_response(_start_job(batch_payloads=payloads, package_number=package_number))
        except Exception as exc:
            return _error_response(_friendly_error(exc), 503)
    return _stream_progress_download(batch_payloads=payloads, package_number=package_number)


@app.get("/api/jobs/<job_id>")
def job_status(job_id: str):
    job = _get_job(job_id)
    if not job:
        return _error_response(JOB_NOT_FOUND, 404)
    response = jsonify(job.status())
    response.headers["Cache-Control"] = "private, no-store, max-age=0"
    return response


@app.get("/api/jobs/<job_id>/file")
def job_file(job_id: str):
    job = _get_job(job_id)
    if not job or job.state != "ready":
        return _error_response(JOB_NOT_FOUND, 404)
    filename = job.filename
    # conditional=True answers Range requests, so an interrupted download
    # (screen off, network switch) resumes instead of starting over.
    response = send_file(
        job.path,
        mimetype=mimetypes.guess_type(filename)[0] or "application/octet-stream",
        as_attachment=True,
        download_name=_download_name(request.args.get("name"), filename),
        conditional=True,
        max_age=0,
    )
    response.headers["Cache-Control"] = "private, no-cache"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.delete("/api/jobs/<job_id>")
def cancel_job(job_id: str):
    job = _get_job(job_id)
    if job:
        _discard_job(job)
    return "", 204


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, debug=os.environ.get("FLASK_DEBUG") == "1")
