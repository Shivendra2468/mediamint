"""Media downloader service for MediaMint powered by yt-dlp and ffmpeg.

Download modes:
- **Direct stream (``direct_stream``)**: when a requested MP4 video quality has
  a progressive muxed HTTP/HTTPS stream (no ffmpeg merge/transcode needed),
  ``run_download_job()`` resolves the signed upstream URL and headers without
  buffering the file to disk. ``GET /api/file/{job_id}`` then streams it
  directly to the browser with ``Content-Disposition: attachment``,
  ``Content-Type``, and ``Content-Length`` (when known) so the browser's
  Downloads manager shows live progress immediately.
- **Prepared file (``file``)**: when merging separate video+audio streams into
  MP4 or extracting MP3 audio via ffmpeg, the job writes into an isolated
  subdirectory ``backend/downloads/<job_id>/`` and ``GET /api/file/{job_id}``
  serves the finished file via ``FileResponse`` (with byte-range and
  ``Content-Length`` headers).

Structured error codes:
- ``INVALID_URL``, ``INVALID_OPTION``, ``FORMAT_UNAVAILABLE``, ``MERGE_FAILED``,
  ``BOT_CHECK``, ``FFMPEG_MISSING``, ``VIDEO_UNAVAILABLE``, ``NETWORK_TIMEOUT``,
  ``STREAM_FAILED``, ``EXTRACTION_FAILED``, ``JOB_NOT_FOUND``.

Safe temp-file cleanup strategy:
- Failed jobs delete their ``backend/downloads/<job_id>/`` directory immediately.
- Completed jobs expire after ``DOWNLOAD_TTL_SECONDS`` (default: 1 hour).
- ``cleanup_expired_downloads()`` runs on server startup, before new jobs, and
  periodically via a daemon background sweeper (``CLEANUP_INTERVAL_SECONDS``,
  default: 5 minutes). Only expired UUID-named subdirectories strictly inside
  ``DOWNLOAD_DIR`` are deleted; active jobs and non-UUID files are never touched.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

import yt_dlp
from yt_dlp.utils import DownloadError

logger = logging.getLogger(__name__)


def _env_positive_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if not raw:
        return default
    try:
        value = int(raw)
        return value if value > 0 else default
    except ValueError:
        return default


DOWNLOAD_DIR = (Path(__file__).resolve().parent / "downloads").resolve()
DOWNLOAD_TTL_SECONDS = _env_positive_int("MEDIAMINT_DOWNLOAD_TTL_SECONDS", 3600)
CLEANUP_INTERVAL_SECONDS = _env_positive_int("MEDIAMINT_CLEANUP_INTERVAL_SECONDS", 300)

_cleanup_lock = threading.Lock()
_cleanup_stop_event = threading.Event()
_cleanup_thread: threading.Thread | None = None

VIDEO_QUALITIES: tuple[int, ...] = (1080, 720, 480, 360)
AUDIO_BITRATES: tuple[int, ...] = (320, 128)
QUALITY_TOLERANCE_PX = 16

_YOUTUBE_HOSTS = frozenset(
    {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "music.youtube.com",
        "youtu.be",
        "www.youtu.be",
    }
)
_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,20}$")
_UUID_HEX_RE = re.compile(r"^[0-9a-f]{32}$")
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_INVALID_FILENAME_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)
_DIRECT_PROTOCOLS = frozenset({"http", "https"})
_SAFE_STREAM_HEADERS = frozenset(
    {"User-Agent", "Accept", "Accept-Language", "Sec-Fetch-Mode", "Referer", "Origin"}
)


class MediaMintError(RuntimeError):
    """Base error carrying a structured ``error_code`` and optional hint."""

    def __init__(
        self,
        message: str,
        error_code: str = "EXTRACTION_FAILED",
        suggested_quality: str | None = None,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.suggested_quality = suggested_quality


class InvalidURLError(ValueError):
    """Raised when a supplied URL is not a valid YouTube video or Shorts URL."""

    error_code = "INVALID_URL"


class InvalidOptionError(ValueError):
    """Raised when an unsupported media type or quality is requested."""

    error_code = "INVALID_OPTION"


class FFmpegMissingError(MediaMintError):
    """Raised when ffmpeg is required but not installed on PATH."""

    def __init__(self, message: str, suggested_quality: str | None = None) -> None:
        super().__init__(message, error_code="FFMPEG_MISSING", suggested_quality=suggested_quality)


class MediaExtractionError(MediaMintError):
    """Raised when yt-dlp fails to inspect or download media."""


class JobNotFoundError(KeyError):
    """Raised when a download job ID does not exist or has expired."""

    error_code = "JOB_NOT_FOUND"


@dataclass
class CompletedJobTarget:
    """Resolved download target returned to ``GET /api/file/{job_id}``."""

    mode: str  # "file" | "direct_stream"
    filename: str
    media_mime: str
    filepath: Path | None = None
    stream_url: str | None = None
    stream_headers: dict[str, str] = field(default_factory=dict)
    content_length: int | None = None


@dataclass
class DownloadJob:
    """In-memory state record for a single download job."""

    job_id: str
    url: str
    media_type: str
    quality: str
    status: str = "queued"
    mode: str | None = None  # "file" | "direct_stream"
    percentage: float = 0.0
    speed: str | None = None
    speed_bps: float | None = None
    eta: int | None = None
    downloaded_bytes: int | None = None
    total_bytes: int | None = None
    filename: str | None = None
    filepath: Path | None = None
    stream_url: str | None = None
    stream_headers: dict[str, str] = field(default_factory=dict)
    media_mime: str | None = None
    error: str | None = None
    error_code: str | None = None
    suggested_quality: str | None = None
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    finished_at: float | None = None

    def to_progress_dict(self) -> dict[str, Any]:
        """Serialize job progress fields for GET /api/progress/{job_id}."""
        is_completed = self.status == "completed" and (
            self.filepath is not None or self.stream_url is not None
        )
        return {
            "job_id": self.job_id,
            "status": self.status,
            "mode": self.mode,
            "percentage": round(self.percentage, 1),
            "speed": self.speed,
            "speed_bps": self.speed_bps,
            "eta": self.eta,
            "downloaded_bytes": self.downloaded_bytes,
            "total_bytes": self.total_bytes,
            "content_length": self.total_bytes if is_completed else None,
            "filename": self.filename if is_completed else None,
            "download_url": f"/api/file/{self.job_id}" if is_completed else None,
            "error": self.error,
            "error_code": self.error_code,
            "suggested_quality": self.suggested_quality,
        }


class JobStore:
    """Thread-safe in-memory store for download job metadata."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[str, DownloadJob] = {}

    def create(self, url: str, media_type: str, quality: str) -> DownloadJob:
        job_id = uuid.uuid4().hex
        job = DownloadJob(
            job_id=job_id,
            url=url,
            media_type=media_type,
            quality=quality,
        )
        with self._lock:
            self._jobs[job_id] = job
        return job

    def get(self, job_id: str) -> DownloadJob | None:
        with self._lock:
            return self._jobs.get(job_id)

    def update(self, job_id: str, **fields: Any) -> DownloadJob | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            for key, value in fields.items():
                setattr(job, key, value)
            job.updated_at = time.time()
            return job

    def active_job_ids(self) -> set[str]:
        with self._lock:
            return {
                job_id
                for job_id, job in self._jobs.items()
                if job.status in {"queued", "preparing", "downloading", "processing"}
            }

    def prune_expired(self, ttl_seconds: int = DOWNLOAD_TTL_SECONDS) -> list[str]:
        cutoff = time.time() - ttl_seconds
        removed: list[str] = []
        with self._lock:
            for job_id, job in list(self._jobs.items()):
                if (
                    job.status in {"completed", "failed"}
                    and (job.finished_at or job.updated_at) < cutoff
                ):
                    removed.append(job_id)
                    del self._jobs[job_id]
        return removed


job_store = JobStore()


def ensure_download_dir() -> Path:
    """Ensure the downloads directory exists and return its resolved path."""
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    return DOWNLOAD_DIR


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text).strip()


def classify_ytdlp_error(raw_message: str) -> tuple[str, str]:
    """Map a yt-dlp/ffmpeg exception message to ``(error_code, friendly_message)``."""
    cleaned = _strip_ansi(raw_message)
    low = cleaned.lower()

    if any(
        token in low
        for token in (
            "not a bot",
            "sign in to confirm",
            "captcha",
            "login required",
            "cookies-from-browser",
            "confirm your age",
            "http error 429",
            "too many requests",
        )
    ):
        return (
            "BOT_CHECK",
            "YouTube requested bot verification or sign-in for this video. "
            "Try again shortly or update yt-dlp.",
        )

    if any(
        token in low
        for token in (
            "requested format is not available",
            "format is not available",
            "no video formats found",
            "only images are available",
            "no suitable format",
        )
    ):
        return (
            "FORMAT_UNAVAILABLE",
            "The requested quality is not available for this video.",
        )

    if any(
        token in low
        for token in (
            "postprocessing",
            "ffmpeg",
            "ffprobe",
            "audio conversion",
            "conversion failed",
            "merger",
            "error muxing",
            "muxing",
        )
    ):
        return (
            "MERGE_FAILED",
            "Failed to merge or convert streams with ffmpeg. Retry or pick a lower quality.",
        )

    if any(
        token in low
        for token in (
            "private video",
            "video unavailable",
            "has been removed",
            "not available in your country",
            "members-only",
            "premieres in",
            "live event will begin",
            "account associated with this video has been terminated",
        )
    ):
        return (
            "VIDEO_UNAVAILABLE",
            "This video is private, removed, region-restricted, or otherwise unavailable.",
        )

    if any(token in low for token in ("timed out", "timeout", "read operation timed out")):
        return (
            "NETWORK_TIMEOUT",
            "Timed out waiting for YouTube to respond. Please retry in a moment.",
        )

    return ("EXTRACTION_FAILED", cleaned or "Could not extract media from YouTube.")


def _format_duration(seconds: int | float | None) -> str:
    if seconds is None or seconds < 0:
        return "0:00"
    total = int(seconds)
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def _format_speed(bytes_per_sec: float | None) -> str | None:
    if bytes_per_sec is None or bytes_per_sec <= 0:
        return None
    units = ("B/s", "KB/s", "MB/s", "GB/s")
    value = float(bytes_per_sec)
    unit_idx = 0
    while value >= 1024 and unit_idx < len(units) - 1:
        value /= 1024
        unit_idx += 1
    decimals = 0 if unit_idx <= 1 else 1
    return f"{value:.{decimals}f} {units[unit_idx]}"


def _sanitize_filename(name: str, fallback: str = "mediamint-media") -> str:
    cleaned = _INVALID_FILENAME_CHARS_RE.sub(" ", name or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned:
        cleaned = fallback
    if len(cleaned) > 80:
        cleaned = cleaned[:80].rstrip(" .")
    if cleaned.upper() in _WINDOWS_RESERVED_NAMES:
        cleaned = f"{cleaned}_media"
    return cleaned


def _find_ffmpeg_path() -> str | None:
    return shutil.which("ffmpeg")


def _get_ffmpeg_path() -> str:
    ffmpeg_path = _find_ffmpeg_path()
    if not ffmpeg_path:
        raise FFmpegMissingError(
            "ffmpeg is required to merge MP4 streams or extract MP3 audio, "
            "but it was not found on PATH."
        )
    return ffmpeg_path


def validate_youtube_url(raw_url: str) -> tuple[str, str, bool]:
    """Validate and normalize a YouTube watch, Shorts, or youtu.be URL."""
    if not isinstance(raw_url, str):
        raise InvalidURLError("URL must be a string.")

    trimmed = raw_url.strip()
    if not trimmed:
        raise InvalidURLError("Please provide a YouTube video or Shorts URL.")
    if any(ch.isspace() or ord(ch) < 32 for ch in trimmed):
        raise InvalidURLError("URL contains invalid whitespace or control characters.")

    candidate = trimmed if re.match(r"^https?://", trimmed, re.IGNORECASE) else f"https://{trimmed}"
    parsed = urlparse(candidate)

    if parsed.scheme.lower() not in {"http", "https"}:
        raise InvalidURLError("Only http and https URLs are supported.")
    if parsed.username or parsed.password:
        raise InvalidURLError("URLs with embedded credentials are not allowed.")

    host = (parsed.hostname or "").lower()
    if host not in _YOUTUBE_HOSTS:
        raise InvalidURLError("Only YouTube watch, Shorts, and youtu.be URLs are supported.")

    path = parsed.path or ""
    segments = [seg for seg in path.split("/") if seg]
    video_id: str | None = None
    is_short = False

    if host in {"youtu.be", "www.youtu.be"}:
        if segments:
            video_id = segments[0]
    elif path.lower().rstrip("/") == "/watch":
        v_values = parse_qs(parsed.query).get("v")
        if v_values:
            video_id = v_values[0]
    elif len(segments) >= 2 and segments[0].lower() == "shorts":
        video_id = segments[1]
        is_short = True
    elif len(segments) >= 2 and segments[0].lower() in {"embed", "live"}:
        video_id = segments[1]

    if not video_id or not _VIDEO_ID_RE.match(video_id):
        raise InvalidURLError(
            "Could not find a valid YouTube video or Shorts ID in that URL."
        )

    canonical_url = (
        f"https://www.youtube.com/shorts/{video_id}"
        if is_short
        else f"https://www.youtube.com/watch?v={video_id}"
    )
    return canonical_url, video_id, is_short


def normalize_quality(media_type: str, quality: str) -> tuple[str, int]:
    """Validate requested media type and quality."""
    if media_type not in {"video", "audio"}:
        raise InvalidOptionError("type must be either 'video' or 'audio'.")

    raw = str(quality or "").strip().lower()
    cleaned = re.sub(r"\b(?:mp3|mp4)\b", "", raw).strip()
    tokens = re.findall(r"\d+", cleaned)

    if media_type == "video":
        if not cleaned:
            return "1080p", 1080
        if len(tokens) != 1:
            allowed = ", ".join(f"{q}p" for q in VIDEO_QUALITIES)
            raise InvalidOptionError(f"Unsupported video quality '{quality}'. Choose one of: {allowed}.")
        height = int(tokens[0])
        if height not in VIDEO_QUALITIES:
            allowed = ", ".join(f"{q}p" for q in VIDEO_QUALITIES)
            raise InvalidOptionError(f"Unsupported video quality '{quality}'. Choose one of: {allowed}.")
        return f"{height}p", height

    if not cleaned:
        return "320kbps", 320
    if len(tokens) != 1:
        allowed = ", ".join(f"{b}kbps" for b in AUDIO_BITRATES)
        raise InvalidOptionError(f"Unsupported audio quality '{quality}'. Choose one of: {allowed}.")
    bitrate = int(tokens[0])
    if bitrate not in AUDIO_BITRATES:
        allowed = ", ".join(f"{b}kbps" for b in AUDIO_BITRATES)
        raise InvalidOptionError(f"Unsupported audio quality '{quality}'. Choose one of: {allowed}.")
    return f"{bitrate}kbps", bitrate


def _estimate_format_bytes(fmt: dict[str, Any], duration: float | None) -> int | None:
    for key in ("filesize", "filesize_approx"):
        val = fmt.get(key)
        if isinstance(val, (int, float)) and val > 0:
            return int(val)
    tbr = fmt.get("tbr")
    if isinstance(tbr, (int, float)) and tbr > 0 and duration and duration > 0:
        return int((tbr * 1000 / 8) * duration)
    return None


def _short_side(fmt: dict[str, Any]) -> int | None:
    width = fmt.get("width")
    height = fmt.get("height")
    if isinstance(width, int) and isinstance(height, int) and width > 0 and height > 0:
        return min(width, height)
    if isinstance(height, int) and height > 0:
        return height
    return None


def _is_usable_stream(fmt: dict[str, Any]) -> bool:
    if not isinstance(fmt, dict):
        return False
    if fmt.get("has_drm"):
        return False
    ext = str(fmt.get("ext") or "").lower()
    if ext == "mhtml":
        return False
    note = str(fmt.get("format_note") or "").lower()
    if "storyboard" in note:
        return False
    protocol = str(fmt.get("protocol") or "").lower()
    if protocol == "mhtml":
        return False
    url = str(fmt.get("url") or "")
    manifest = str(fmt.get("manifest_url") or "")
    if not url.startswith(("http://", "https://")) and not manifest.startswith(("http://", "https://")):
        return False
    return True


def _is_direct_progressive_mp4(fmt: dict[str, Any]) -> bool:
    protocol = str(fmt.get("protocol") or "").lower()
    return (
        _is_usable_stream(fmt)
        and protocol in _DIRECT_PROTOCOLS
        and str(fmt.get("ext") or "").lower() == "mp4"
        and fmt.get("vcodec") not in (None, "none")
        and fmt.get("acodec") not in (None, "none")
    )


def _match_video_tier(fmt: dict[str, Any], target: int) -> bool:
    side = _short_side(fmt)
    if side is None:
        return False
    return abs(side - target) <= QUALITY_TOLERANCE_PX


def _rank_video_candidate(fmt: dict[str, Any], target: int) -> tuple[int, int, int, int, float]:
    side = _short_side(fmt) or 0
    is_exact = 1 if side == target else 0
    is_direct = 1 if _is_direct_progressive_mp4(fmt) else 0
    is_mp4 = 1 if str(fmt.get("ext") or "").lower() == "mp4" else 0
    is_h264 = 1 if str(fmt.get("vcodec") or "").lower().startswith("avc1") else 0
    tbr = float(fmt.get("tbr") or 0)
    return (is_exact, is_direct, is_mp4, is_h264, tbr)


def _suggest_fallback_quality(
    media_type: str,
    requested_value: int,
    available_formats: list[dict[str, Any]],
) -> str | None:
    """Choose the closest working fallback quality label for retry prompts."""
    if media_type == "video":
        heights = sorted(
            {
                int(f["height"])
                for f in available_formats
                if f.get("type") == "video" and isinstance(f.get("height"), int)
            },
            reverse=True,
        )
        candidates = [h for h in heights if h != requested_value]
        if candidates:
            lower = [h for h in candidates if h < requested_value]
            chosen = max(lower) if lower else min(candidates)
            return f"{chosen}p"
        # Fall back to audio if video tiers are completely unavailable.
        audio_rates = sorted(
            {
                int(f["bitrate"])
                for f in available_formats
                if f.get("type") == "audio" and isinstance(f.get("bitrate"), int)
            },
            reverse=True,
        )
        return f"{audio_rates[0]}kbps" if audio_rates else None

    rates = sorted(
        {
            int(f["bitrate"])
            for f in available_formats
            if f.get("type") == "audio" and isinstance(f.get("bitrate"), int)
        },
        reverse=True,
    )
    candidates = [r for r in rates if r != requested_value]
    if candidates:
        lower = [r for r in candidates if r < requested_value]
        chosen = max(lower) if lower else min(candidates)
        return f"{chosen}kbps"
    return None


def _build_available_formats(
    raw_formats: list[dict[str, Any]],
    duration: float | None,
    has_ffmpeg: bool | None = None,
) -> list[dict[str, Any]]:
    """Return only formats with a verified usable stream or merge path."""
    ffmpeg_available = (_find_ffmpeg_path() is not None) if has_ffmpeg is None else has_ffmpeg
    usable = [f for f in raw_formats if _is_usable_stream(f)]

    audio_only = [
        f
        for f in usable
        if f.get("vcodec") == "none" and f.get("acodec") not in (None, "none")
    ]
    muxed = [
        f
        for f in usable
        if f.get("vcodec") not in (None, "none") and f.get("acodec") not in (None, "none")
    ]
    best_audio = max(
        audio_only,
        key=lambda f: (
            1 if str(f.get("ext") or "").lower() == "m4a" else 0,
            float(f.get("abr") or f.get("tbr") or 0),
        ),
        default=None,
    )
    best_audio_bytes = _estimate_format_bytes(best_audio, duration) if best_audio else None

    # Video candidates with a real playback path:
    # - muxed streams always work directly
    # - video-only streams work only when audio_only AND ffmpeg exist to merge
    video_streams = [
        f
        for f in usable
        if f.get("vcodec") not in (None, "none")
        and _short_side(f) is not None
        and (
            f.get("acodec") not in (None, "none")
            or (best_audio is not None and ffmpeg_available)
        )
    ]

    formats: list[dict[str, Any]] = []
    for target in VIDEO_QUALITIES:
        matches = [f for f in video_streams if _match_video_tier(f, target)]
        if not matches:
            continue

        chosen = max(matches, key=lambda f: _rank_video_candidate(f, target))
        is_direct = _is_direct_progressive_mp4(chosen)
        video_bytes = _estimate_format_bytes(chosen, duration)
        needs_audio = chosen.get("acodec") in (None, "none")
        if video_bytes is not None and needs_audio and best_audio_bytes is not None:
            total_est: int | None = video_bytes + best_audio_bytes
        else:
            total_est = video_bytes

        width = chosen.get("width")
        height = chosen.get("height")
        formats.append(
            {
                "type": "video",
                "format_id": f"video-{target}p",
                "source_format_id": chosen.get("format_id"),
                "quality": f"{target}p",
                "height": target,
                "source_resolution": f"{width}x{height}" if width and height else None,
                "ext": "mp4",
                "fps": chosen.get("fps"),
                "filesize": total_est,
                "filesize_approx": total_est,
                "direct_stream": is_direct,
                "requires_ffmpeg": not is_direct,
                "available": True,
            }
        )

    # Audio MP3 formats require any usable audio stream plus ffmpeg for extraction.
    has_audio_source = bool(audio_only or muxed)
    if has_audio_source and ffmpeg_available:
        for bitrate in AUDIO_BITRATES:
            est_bytes = (
                int(((bitrate * 1000) / 8) * duration)
                if duration and duration > 0
                else None
            )
            formats.append(
                {
                    "type": "audio",
                    "format_id": f"audio-{bitrate}",
                    "quality": f"{bitrate}kbps",
                    "abr": bitrate,
                    "bitrate": bitrate,
                    "ext": "mp3",
                    "filesize": est_bytes,
                    "filesize_approx": est_bytes,
                    "direct_stream": False,
                    "requires_ffmpeg": True,
                    "available": True,
                }
            )

    # Populate closest fallback quality on every returned option.
    for fmt in formats:
        val = int(fmt["height"]) if fmt["type"] == "video" else int(fmt["bitrate"])
        fmt["fallback_quality"] = _suggest_fallback_quality(fmt["type"], val, formats)

    return formats


def _pick_thumbnail(info: dict[str, Any]) -> str | None:
    thumb = info.get("thumbnail")
    if isinstance(thumb, str) and thumb.startswith(("http://", "https://")):
        return thumb
    thumbnails = info.get("thumbnails")
    if isinstance(thumbnails, list) and thumbnails:
        ranked = [
            t
            for t in thumbnails
            if isinstance(t, dict) and str(t.get("url") or "").startswith(("http://", "https://"))
        ]
        if ranked:
            ranked.sort(key=lambda t: int(t.get("width") or 0), reverse=True)
            return str(ranked[0]["url"])
    return None


DEFAULT_COOKIES_FILE = Path("/etc/secrets/cookies.txt")
WRITABLE_COOKIES_FILE = Path(tempfile.gettempdir()) / "mediamint_cookies.txt"
_cookies_lock = threading.Lock()
_last_cookies_sig: tuple[str, int, int] | None = None


def _ensure_writable_cookies_copy(source: Path) -> str | None:
    """Copy a cookies file to a writable temp path using shutil.copyfile."""
    global _last_cookies_sig
    try:
        resolved_source = source.resolve()
        resolved_dest = WRITABLE_COOKIES_FILE.resolve()
        if resolved_source == resolved_dest:
            return str(resolved_dest)

        stat = resolved_source.stat()
        sig = (str(resolved_source), stat.st_mtime_ns, stat.st_size)

        with _cookies_lock:
            if _last_cookies_sig != sig or not WRITABLE_COOKIES_FILE.is_file():
                WRITABLE_COOKIES_FILE.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(resolved_source, WRITABLE_COOKIES_FILE)
                try:
                    os.chmod(WRITABLE_COOKIES_FILE, 0o600)
                except OSError:
                    pass
                _last_cookies_sig = sig
        return str(WRITABLE_COOKIES_FILE)
    except OSError as exc:
        logger.warning("Could not copy cookies file %s to %s: %s", source, WRITABLE_COOKIES_FILE, exc)
        return None


def _resolve_cookies_file() -> str | None:
    """Return a writable yt-dlp cookies file copy from env or Render secret default."""
    env_path = os.getenv("MEDIAMINT_YTDLP_COOKIES_FILE", "").strip()
    source: Path | None = None
    if env_path:
        candidate = Path(env_path).expanduser()
        if candidate.is_file():
            source = candidate
        else:
            logger.warning("MEDIAMINT_YTDLP_COOKIES_FILE does not exist or is not a file: %s", env_path)
            return None
    elif DEFAULT_COOKIES_FILE.is_file():
        source = DEFAULT_COOKIES_FILE

    if source is None:
        return None
    return _ensure_writable_cookies_copy(source)


def _base_ydl_opts() -> dict[str, Any]:
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "no_color": True,
        "noplaylist": True,
        "socket_timeout": 20,
        "retries": 3,
        "fragment_retries": 3,
        "extractor_args": {"youtube": {"player_client": ["android", "web", "tv"]}},
    }
    cookies_file = _resolve_cookies_file()
    if cookies_file:
        opts["cookiefile"] = cookies_file
    return opts


def _extract_info_with_errors(canonical_url: str) -> dict[str, Any]:
    ydl_opts = {**_base_ydl_opts(), "skip_download": True}
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(canonical_url, download=False)
    except DownloadError as exc:
        code, message = classify_ytdlp_error(str(exc))
        raise MediaExtractionError(message, error_code=code) from exc
    except TimeoutError as exc:
        raise MediaExtractionError(
            "Timed out waiting for YouTube to respond. Please retry in a moment.",
            error_code="NETWORK_TIMEOUT",
        ) from exc
    except Exception as exc:
        code, message = classify_ytdlp_error(str(exc))
        raise MediaExtractionError(message, error_code=code) from exc

    if not isinstance(info, dict):
        raise MediaExtractionError(
            "YouTube returned empty metadata for this link.",
            error_code="EXTRACTION_FAILED",
        )
    return info


def get_media_info_sync(raw_url: str) -> dict[str, Any]:
    """Synchronously fetch metadata and usable formats for a YouTube URL."""
    canonical_url, video_id, url_is_short = validate_youtube_url(raw_url)
    info = _extract_info_with_errors(canonical_url)

    width = info.get("width")
    height = info.get("height")
    is_portrait = (
        isinstance(width, int) and isinstance(height, int) and height > width
    )
    duration = info.get("duration")
    duration_val = float(duration) if isinstance(duration, (int, float)) else None
    is_short = bool(
        url_is_short
        or (is_portrait and duration_val is not None and duration_val <= 180)
    )

    has_ffmpeg = _find_ffmpeg_path() is not None
    raw_formats = info.get("formats") or []
    formats = _build_available_formats(raw_formats, duration_val, has_ffmpeg=has_ffmpeg)

    first_video = next((f["quality"] for f in formats if f["type"] == "video"), None)
    first_audio = next((f["quality"] for f in formats if f["type"] == "audio"), None)

    return {
        "url": canonical_url,
        "video_id": info.get("id") or video_id,
        "title": info.get("title") or "Untitled Video",
        "thumbnail": _pick_thumbnail(info),
        "duration": duration_val,
        "duration_string": (
            _format_duration(duration_val)
            if duration_val is not None
            else (info.get("duration_string") or "0:00")
        ),
        "channel": info.get("channel") or info.get("uploader") or "Unknown Channel",
        "is_short": is_short,
        "has_ffmpeg": has_ffmpeg,
        "recommended_quality": first_video or first_audio,
        "formats": formats,
    }


async def get_media_info(url: str) -> dict[str, Any]:
    """Async wrapper around ``get_media_info_sync``."""
    import asyncio

    return await asyncio.to_thread(get_media_info_sync, url)


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _latest_entry_mtime(directory: Path) -> float:
    latest = directory.stat().st_mtime
    for child in directory.iterdir():
        try:
            child_mtime = child.stat().st_mtime
            if child_mtime > latest:
                latest = child_mtime
        except OSError:
            continue
    return latest


def cleanup_expired_downloads(ttl_seconds: int = DOWNLOAD_TTL_SECONDS) -> int:
    """Remove expired job records and UUID subdirectories under DOWNLOAD_DIR."""
    ensure_download_dir()
    active_ids = job_store.active_job_ids()
    expired_ids = set(job_store.prune_expired(ttl_seconds))

    cutoff = time.time() - ttl_seconds
    removed_count = 0

    for entry in DOWNLOAD_DIR.iterdir():
        if not entry.is_dir():
            continue
        if not _UUID_HEX_RE.match(entry.name):
            continue
        if entry.name in active_ids:
            continue
        if not _is_within(entry, DOWNLOAD_DIR):
            continue

        try:
            is_expired = entry.name in expired_ids or _latest_entry_mtime(entry) < cutoff
            if is_expired:
                shutil.rmtree(entry, ignore_errors=True)
                removed_count += 1
        except OSError:
            logger.debug("Skipping cleanup for %s due to OS error", entry)

    return removed_count


def _cleanup_worker(interval_seconds: int, ttl_seconds: int) -> None:
    while not _cleanup_stop_event.wait(interval_seconds):
        try:
            removed = cleanup_expired_downloads(ttl_seconds)
            if removed:
                logger.info("Cleaned up %d expired download folder(s)", removed)
        except Exception:
            logger.exception("Background download cleanup sweep failed")


def start_cleanup_scheduler(
    interval_seconds: int = CLEANUP_INTERVAL_SECONDS,
    ttl_seconds: int = DOWNLOAD_TTL_SECONDS,
) -> None:
    """Start a daemon background thread that periodically purges expired downloads."""
    global _cleanup_thread
    with _cleanup_lock:
        if _cleanup_thread is not None and _cleanup_thread.is_alive():
            return
        _cleanup_stop_event.clear()
        _cleanup_thread = threading.Thread(
            target=_cleanup_worker,
            args=(max(1, interval_seconds), max(1, ttl_seconds)),
            daemon=True,
            name="mediamint-cleanup",
        )
        _cleanup_thread.start()


def stop_cleanup_scheduler(timeout: float = 2.0) -> None:
    """Signal the background cleanup thread to stop and wait briefly for exit."""
    global _cleanup_thread
    with _cleanup_lock:
        thread = _cleanup_thread
        _cleanup_stop_event.set()
        _cleanup_thread = None
    if thread is not None and thread.is_alive():
        thread.join(timeout=timeout)


def _build_video_format_selector(height: int, is_short: bool, relaxed: bool = False) -> str:
    """Build a prioritized yt-dlp format selector for a target video tier."""
    lo_hi = f"{height + QUALITY_TOLERANCE_PX}"
    if is_short:
        if relaxed:
            return (
                f"bestvideo[width<={lo_hi}]+bestaudio/"
                f"bestvideo[height<={lo_hi}]+bestaudio/"
                f"best[width<={lo_hi}]/best[height<={lo_hi}]"
            )
        return (
            f"best[width<={lo_hi}][ext=mp4][acodec!=none][vcodec!=none]/"
            f"bestvideo[width<={lo_hi}][ext=mp4]+bestaudio[ext=m4a]/"
            f"bestvideo[width<={lo_hi}]+bestaudio/"
            f"bestvideo[height<={lo_hi}][ext=mp4]+bestaudio[ext=m4a]/"
            f"bestvideo[height<={lo_hi}]+bestaudio/"
            f"best[width<={lo_hi}]/best[height<={lo_hi}]"
        )

    if relaxed:
        return (
            f"bestvideo[height<={lo_hi}]+bestaudio/"
            f"best[height<={lo_hi}]"
        )
    return (
        f"best[height<={lo_hi}][ext=mp4][acodec!=none][vcodec!=none]/"
        f"bestvideo[height<={lo_hi}][ext=mp4]+bestaudio[ext=m4a]/"
        f"bestvideo[height<={lo_hi}]+bestaudio/"
        f"best[height<={lo_hi}]"
    )


def _build_audio_format_selector() -> str:
    return "bestaudio[ext=m4a]/bestaudio[ext=webm]/bestaudio/best"


def _select_direct_stream_for_video(
    info: dict[str, Any],
    target_height: int,
) -> dict[str, Any] | None:
    """Pick a progressive HTTP/HTTPS MP4 stream for ``target_height`` if available."""
    raw_formats = info.get("formats") or []
    candidates = [
        f
        for f in raw_formats
        if _is_direct_progressive_mp4(f) and _match_video_tier(f, target_height)
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda f: _rank_video_candidate(f, target_height))


def _filter_stream_headers(headers: Any) -> dict[str, str]:
    if not isinstance(headers, dict):
        return {}
    return {
        str(k): str(v)
        for k, v in headers.items()
        if str(k) in _SAFE_STREAM_HEADERS and isinstance(v, str)
    }


def _locate_output_file(job_dir: Path, expected_ext: str) -> Path:
    candidates = [
        p
        for p in job_dir.iterdir()
        if p.is_file() and p.suffix.lower() == f".{expected_ext.lower()}" and _is_within(p, job_dir)
    ]
    if not candidates:
        candidates = [
            p
            for p in job_dir.iterdir()
            if p.is_file()
            and not p.name.endswith((".part", ".ytdl", ".temp"))
            and _is_within(p, job_dir)
        ]
    if not candidates:
        raise MediaExtractionError(
            "Download finished but no output file was produced.",
            error_code="MERGE_FAILED",
        )
    return max(candidates, key=lambda p: p.stat().st_mtime)


def _fail_job(
    job_id: str,
    job_dir: Path,
    error_code: str,
    message: str,
    suggested_quality: str | None = None,
) -> None:
    shutil.rmtree(job_dir, ignore_errors=True)
    job_store.update(
        job_id,
        status="failed",
        error=message,
        error_code=error_code,
        suggested_quality=suggested_quality,
        speed=None,
        speed_bps=None,
        finished_at=time.time(),
    )


def run_download_job(job_id: str, url: str, media_type: str, quality: str) -> None:
    """Resolve a direct stream or prepare a merged/converted file in the background."""
    ensure_download_dir()
    canonical_url, video_id, url_is_short = validate_youtube_url(url)
    normalized_label, numeric_val = normalize_quality(media_type, quality)

    job_dir = (DOWNLOAD_DIR / job_id).resolve()
    if not _is_within(job_dir, DOWNLOAD_DIR):
        job_store.update(
            job_id,
            status="failed",
            error="Invalid job output directory.",
            error_code="EXTRACTION_FAILED",
            finished_at=time.time(),
        )
        return

    available_formats: list[dict[str, Any]] = []
    suggested_quality: str | None = None

    try:
        # Phase 1: Resolve metadata and usable stream paths.
        job_store.update(job_id, status="preparing", percentage=10.0)
        info = _extract_info_with_errors(canonical_url)

        width = info.get("width")
        height = info.get("height")
        is_portrait = isinstance(width, int) and isinstance(height, int) and height > width
        duration = info.get("duration")
        duration_val = float(duration) if isinstance(duration, (int, float)) else None
        is_short = bool(
            url_is_short or (is_portrait and duration_val is not None and duration_val <= 180)
        )

        has_ffmpeg = _find_ffmpeg_path() is not None
        available_formats = _build_available_formats(
            info.get("formats") or [],
            duration_val,
            has_ffmpeg=has_ffmpeg,
        )
        suggested_quality = _suggest_fallback_quality(media_type, numeric_val, available_formats)

        raw_title = info.get("title") or video_id
        safe_title = _sanitize_filename(str(raw_title), fallback=f"mediamint-{video_id}")

        # Fast path: progressive muxed MP4 stream can stream directly to browser Downloads.
        if media_type == "video":
            direct_fmt = _select_direct_stream_for_video(info, numeric_val)
            if direct_fmt is not None and str(direct_fmt.get("url") or "").startswith(
                ("http://", "https://")
            ):
                est_bytes = _estimate_format_bytes(direct_fmt, duration_val)
                download_filename = f"{safe_title} ({normalized_label}).mp4"
                job_store.update(
                    job_id,
                    status="completed",
                    mode="direct_stream",
                    percentage=100.0,
                    speed=None,
                    speed_bps=None,
                    eta=0,
                    total_bytes=est_bytes,
                    filename=download_filename,
                    stream_url=str(direct_fmt["url"]),
                    stream_headers=_filter_stream_headers(direct_fmt.get("http_headers")),
                    media_mime="video/mp4",
                    error=None,
                    error_code=None,
                    suggested_quality=None,
                    finished_at=time.time(),
                )
                return

        # Verify requested tier exists before running expensive extraction/merge.
        exact_match = next(
            (
                f
                for f in available_formats
                if f["type"] == media_type
                and (
                    (media_type == "video" and f.get("height") == numeric_val)
                    or (media_type == "audio" and f.get("bitrate") == numeric_val)
                )
            ),
            None,
        )
        if exact_match is None:
            if not has_ffmpeg and (media_type == "audio" or available_formats == []):
                raise FFmpegMissingError(
                    "ffmpeg is required to merge MP4 streams or extract MP3 audio, "
                    "but it was not found on PATH.",
                    suggested_quality=suggested_quality,
                )
            raise MediaExtractionError(
                f"{normalized_label} is not available for this video.",
                error_code="FORMAT_UNAVAILABLE",
                suggested_quality=suggested_quality,
            )

        # Phase 2: Merge video+audio or extract MP3 via ffmpeg.
        ffmpeg_path = _get_ffmpeg_path()
        job_dir.mkdir(parents=True, exist_ok=True)
        stream_tracker = {"seen": [], "max_pct": 12.0}

        def progress_hook(data: dict[str, Any]) -> None:
            status = data.get("status")
            if status == "downloading":
                filename = str(data.get("filename") or "")
                if filename and filename not in stream_tracker["seen"]:
                    stream_tracker["seen"].append(filename)

                total = data.get("total_bytes") or data.get("total_bytes_estimate")
                downloaded = data.get("downloaded_bytes") or 0
                raw_pct = (downloaded / total) * 100.0 if total and total > 0 else 0.0

                if media_type == "video":
                    stream_idx = len(stream_tracker["seen"]) - 1
                    mapped = (
                        min(85.0, 12.0 + raw_pct * 0.73)
                        if stream_idx <= 0
                        else min(94.0, 85.0 + raw_pct * 0.09)
                    )
                else:
                    mapped = min(88.0, 12.0 + raw_pct * 0.76)

                stream_tracker["max_pct"] = max(stream_tracker["max_pct"], mapped)
                raw_speed = data.get("speed")
                speed_bps = float(raw_speed) if isinstance(raw_speed, (int, float)) else None
                eta_raw = data.get("eta")
                eta = int(eta_raw) if isinstance(eta_raw, (int, float)) else None

                job_store.update(
                    job_id,
                    status="downloading",
                    mode="file",
                    percentage=stream_tracker["max_pct"],
                    speed=_format_speed(speed_bps),
                    speed_bps=speed_bps,
                    eta=eta,
                    downloaded_bytes=int(downloaded) if downloaded else None,
                    total_bytes=int(total) if total else None,
                )
            elif status == "finished":
                target_pct = 92.0 if media_type == "video" else 88.0
                stream_tracker["max_pct"] = max(stream_tracker["max_pct"], target_pct)
                job_store.update(
                    job_id,
                    status="processing",
                    mode="file",
                    percentage=stream_tracker["max_pct"],
                    speed=None,
                    speed_bps=None,
                    eta=0,
                )

        def postprocessor_hook(data: dict[str, Any]) -> None:
            if data.get("status") == "started":
                target_pct = 96.0 if media_type == "video" else 93.0
                stream_tracker["max_pct"] = max(stream_tracker["max_pct"], target_pct)
                job_store.update(
                    job_id,
                    status="processing",
                    mode="file",
                    percentage=stream_tracker["max_pct"],
                    speed=None,
                    speed_bps=None,
                    eta=None,
                )

        def build_ydl_opts(relaxed: bool = False) -> dict[str, Any]:
            opts: dict[str, Any] = {
                **_base_ydl_opts(),
                "outtmpl": str(job_dir / "%(id)s.%(ext)s"),
                "ffmpeg_location": ffmpeg_path,
                "progress_hooks": [progress_hook],
                "postprocessor_hooks": [postprocessor_hook],
            }
            if media_type == "video":
                opts["format"] = _build_video_format_selector(numeric_val, is_short, relaxed=relaxed)
                opts["merge_output_format"] = "mp4"
            else:
                opts["format"] = _build_audio_format_selector()
                opts["postprocessors"] = [
                    {
                        "key": "FFmpegExtractAudio",
                        "preferredcodec": "mp3",
                        "preferredquality": str(numeric_val),
                    }
                ]
            return opts

        expected_ext = "mp4" if media_type == "video" else "mp3"
        media_mime = "video/mp4" if media_type == "video" else "audio/mpeg"

        try:
            with yt_dlp.YoutubeDL(build_ydl_opts(relaxed=False)) as ydl:
                ydl.extract_info(canonical_url, download=True)
        except DownloadError as exc:
            code, _ = classify_ytdlp_error(str(exc))
            if media_type == "video" and code == "FORMAT_UNAVAILABLE":
                logger.info(
                    "Primary format selector failed for job %s (%s); retrying with relaxed selector",
                    job_id,
                    normalized_label,
                )
                with yt_dlp.YoutubeDL(build_ydl_opts(relaxed=True)) as ydl:
                    ydl.extract_info(canonical_url, download=True)
            else:
                raise

        output_path = _locate_output_file(job_dir, expected_ext)
        download_filename = f"{safe_title} ({normalized_label}).{output_path.suffix.lstrip('.')}"
        file_size = output_path.stat().st_size

        job_store.update(
            job_id,
            status="completed",
            mode="file",
            percentage=100.0,
            speed=None,
            speed_bps=None,
            eta=0,
            downloaded_bytes=file_size,
            total_bytes=file_size,
            filename=download_filename,
            filepath=output_path,
            media_mime=media_mime,
            error=None,
            error_code=None,
            suggested_quality=None,
            finished_at=time.time(),
        )
    except FFmpegMissingError as exc:
        _fail_job(job_id, job_dir, exc.error_code, str(exc), exc.suggested_quality or suggested_quality)
    except MediaExtractionError as exc:
        _fail_job(job_id, job_dir, exc.error_code, str(exc), exc.suggested_quality or suggested_quality)
    except DownloadError as exc:
        code, message = classify_ytdlp_error(str(exc))
        _fail_job(job_id, job_dir, code, message, suggested_quality)
    except Exception as exc:
        logger.exception("Download job %s failed", job_id)
        code, message = classify_ytdlp_error(str(exc))
        _fail_job(job_id, job_dir, code, message, suggested_quality)


def start_download_job(
    raw_url: str,
    media_type: str,
    quality: str,
    schedule: Callable[[Callable[..., Any], Any, Any, Any, Any], None] | None = None,
) -> DownloadJob:
    """Validate inputs, clean expired temp files, register a job, and start it.

    Note: ffmpeg is checked inside ``run_download_job`` only when a merge or
    MP3 extraction is required, allowing progressive MP4 streams to download
    directly even if ffmpeg is absent.
    """
    canonical_url, _, _ = validate_youtube_url(raw_url)
    normalized_label, _ = normalize_quality(media_type, quality)

    if media_type == "audio":
        _get_ffmpeg_path()

    cleanup_expired_downloads()
    job = job_store.create(canonical_url, media_type, normalized_label)

    if schedule is not None:
        schedule(run_download_job, job.job_id, canonical_url, media_type, normalized_label)
    else:
        thread = threading.Thread(
            target=run_download_job,
            args=(job.job_id, canonical_url, media_type, normalized_label),
            daemon=True,
            name=f"mediamint-dl-{job.job_id[:8]}",
        )
        thread.start()

    return job


def get_job_progress(job_id: str) -> dict[str, Any]:
    """Return progress dict for a job ID or raise JobNotFoundError."""
    if not _UUID_HEX_RE.match(job_id):
        raise JobNotFoundError(f"Download job '{job_id}' was not found.")
    job = job_store.get(job_id)
    if job is None:
        raise JobNotFoundError(f"Download job '{job_id}' was not found.")
    return job.to_progress_dict()


def get_completed_job_target(job_id: str) -> CompletedJobTarget:
    """Return resolved file or direct-stream target for ``GET /api/file/{job_id}``."""
    if not _UUID_HEX_RE.match(job_id):
        raise JobNotFoundError(f"Download job '{job_id}' was not found.")
    job = job_store.get(job_id)
    if job is None or job.status != "completed":
        raise JobNotFoundError(f"Completed download for job '{job_id}' was not found.")

    if job.mode == "direct_stream" and job.stream_url:
        parsed = urlparse(job.stream_url)
        if parsed.scheme.lower() not in _DIRECT_PROTOCOLS or not parsed.hostname:
            raise JobNotFoundError(f"Stream URL for job '{job_id}' is invalid.")
        return CompletedJobTarget(
            mode="direct_stream",
            filename=job.filename or "mediamint-video.mp4",
            media_mime=job.media_mime or "video/mp4",
            stream_url=job.stream_url,
            stream_headers=dict(job.stream_headers),
            content_length=job.total_bytes,
        )

    if job.filepath is None:
        raise JobNotFoundError(f"Completed file for job '{job_id}' was not found.")
    resolved = job.filepath.resolve()
    if not _is_within(resolved, DOWNLOAD_DIR) or not resolved.is_file():
        raise JobNotFoundError(f"Downloaded file for job '{job_id}' is no longer available.")
    return CompletedJobTarget(
        mode="file",
        filename=job.filename or resolved.name,
        media_mime=job.media_mime or "application/octet-stream",
        filepath=resolved,
        content_length=resolved.stat().st_size,
    )


def get_completed_job_file(job_id: str) -> tuple[Path, str, str]:
    """Backward-compatible wrapper returning ``(filepath, filename, media_mime)``."""
    target = get_completed_job_target(job_id)
    if target.filepath is None:
        raise JobNotFoundError(f"File path unavailable for direct-stream job '{job_id}'.")
    return target.filepath, target.filename, target.media_mime
