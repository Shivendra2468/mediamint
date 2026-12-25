"""FastAPI entry point for MediaMint.

Endpoints:
- ``GET  /api/health``              Health check
- ``POST /api/info``                Validate YouTube URL and return usable metadata/formats
- ``POST /api/download``            Resolve a direct stream or start a background merge/MP3 job
- ``GET  /api/progress/{job_id}``   Poll status, mode, error_code, and fallback suggestion
- ``GET  /api/file/{job_id}``       Stream the finished file or direct upstream MP4 with attachment headers

Environment variables:
- ``MEDIAMINT_ALLOWED_ORIGINS``          Comma-separated CORS origins (defaults to local dev origins + ``null``)
- ``MEDIAMINT_API_BASE_URL``             Optional public API base URL prepended to returned progress/file links
- ``MEDIAMINT_INFO_RATE_LIMIT``          Max ``/api/info`` requests per client IP per window (default: 20)
- ``MEDIAMINT_DOWNLOAD_RATE_LIMIT``      Max ``/api/download`` requests per client IP per window (default: 6)
- ``MEDIAMINT_RATE_WINDOW_SECONDS``      Sliding rate-limit window in seconds (default: 60)
- ``MEDIAMINT_MAX_CONCURRENT_INFO``      Max simultaneous ``/api/info`` extractions (default: 4)
- ``MEDIAMINT_MAX_CONCURRENT_DOWNLOADS`` Max simultaneous active download jobs (default: 3)

Note on rate limiting & concurrency guards:
The in-memory guards below protect a single-process local or small deployment
from accidental bursts and disk/CPU exhaustion. For multi-worker or public
production deployments, enforce rate limiting and concurrency limits in a shared
store (e.g. Redis) or reverse proxy (Nginx/Caddy), and configure Uvicorn
``--proxy-headers`` only behind a trusted proxy rather than trusting raw
``X-Forwarded-For`` headers.

Note on temp-file cleanup:
Prepared files download into ``backend/downloads/<job_id>/`` (direct progressive
MP4 streams bypass temp disk storage entirely). Failed jobs clean up immediately,
and completed folders expire after ``DOWNLOAD_TTL_SECONDS`` (1 hour by default,
configurable via ``MEDIAMINT_DOWNLOAD_TTL_SECONDS``), swept on startup, before
new jobs, and every ``CLEANUP_INTERVAL_SECONDS`` (default: 5 minutes).
"""

from __future__ import annotations

import ipaddress
import os
import socket
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Iterator, Literal
from urllib.parse import quote, urlparse

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from downloader import (
    FFmpegMissingError,
    InvalidOptionError,
    InvalidURLError,
    JobNotFoundError,
    MediaExtractionError,
    cleanup_expired_downloads,
    ensure_download_dir,
    get_completed_job_target,
    get_job_progress,
    get_media_info,
    job_store,
    start_cleanup_scheduler,
    start_download_job,
    stop_cleanup_scheduler,
)

DEFAULT_ALLOWED_ORIGINS = [
    "http://127.0.0.1:4173",
    "http://localhost:4173",
    "http://127.0.0.1:5500",
    "http://localhost:5500",
    "http://127.0.0.1:3000",
    "http://localhost:3000",
    "http://127.0.0.1:8000",
    "http://localhost:8000",
    "null",
]
STREAM_CHUNK_SIZE = 64 * 1024


def _env_positive_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if not raw:
        return default
    try:
        value = int(raw)
        return value if value > 0 else default
    except ValueError:
        return default


def _load_allowed_origins() -> list[str]:
    raw = os.getenv("MEDIAMINT_ALLOWED_ORIGINS", "")
    if not raw.strip():
        return list(DEFAULT_ALLOWED_ORIGINS)
    origins = [item.strip().rstrip("/") for item in raw.split(",") if item.strip()]
    return origins or list(DEFAULT_ALLOWED_ORIGINS)


def _load_api_base_url() -> str:
    return os.getenv("MEDIAMINT_API_BASE_URL", "").strip().rstrip("/")


ALLOWED_ORIGINS = _load_allowed_origins()
API_BASE_URL = _load_api_base_url()
RATE_WINDOW_SECONDS = _env_positive_int("MEDIAMINT_RATE_WINDOW_SECONDS", 60)
INFO_RATE_LIMIT = _env_positive_int("MEDIAMINT_INFO_RATE_LIMIT", 20)
DOWNLOAD_RATE_LIMIT = _env_positive_int("MEDIAMINT_DOWNLOAD_RATE_LIMIT", 6)
MAX_CONCURRENT_INFO = _env_positive_int("MEDIAMINT_MAX_CONCURRENT_INFO", 4)
MAX_CONCURRENT_DOWNLOADS = _env_positive_int("MEDIAMINT_MAX_CONCURRENT_DOWNLOADS", 3)


class SlidingWindowRateLimiter:
    """Lightweight per-client in-memory sliding-window rate limiter."""

    def __init__(self, max_requests: int, window_seconds: int) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._lock = threading.Lock()
        self._buckets: dict[str, deque[float]] = {}

    def check(self, key: str) -> tuple[bool, int]:
        """Return ``(allowed, retry_after_seconds)`` for the given client key."""
        now = time.monotonic()
        cutoff = now - self.window_seconds
        with self._lock:
            if len(self._buckets) > 1024:
                stale = [k for k, q in self._buckets.items() if not q or q[-1] < cutoff]
                for k in stale:
                    del self._buckets[k]

            bucket = self._buckets.setdefault(key, deque())
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()

            if len(bucket) >= self.max_requests:
                retry_after = max(1, int(self.window_seconds - (now - bucket[0])) + 1)
                return False, retry_after

            bucket.append(now)
            return True, 0


info_rate_limiter = SlidingWindowRateLimiter(INFO_RATE_LIMIT, RATE_WINDOW_SECONDS)
download_rate_limiter = SlidingWindowRateLimiter(DOWNLOAD_RATE_LIMIT, RATE_WINDOW_SECONDS)
_info_inflight_lock = threading.Lock()
_info_inflight = 0


def _client_key(request: Request) -> str:
    return request.client.host if request.client and request.client.host else "unknown"


def _build_api_url(path: str) -> str:
    return f"{API_BASE_URL}{path}" if API_BASE_URL else path


def _error_response(
    status_code: int,
    error_code: str,
    detail: str,
    suggested_quality: str | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    body: dict[str, Any] = {
        "detail": detail,
        "error_code": error_code,
    }
    if suggested_quality:
        body["suggested_quality"] = suggested_quality
    return JSONResponse(status_code=status_code, content=body, headers=headers)


def _status_for_error_code(error_code: str) -> int:
    return {
        "INVALID_URL": 400,
        "INVALID_OPTION": 400,
        "FORMAT_UNAVAILABLE": 422,
        "VIDEO_UNAVAILABLE": 404,
        "BOT_CHECK": 403,
        "FFMPEG_MISSING": 503,
        "NETWORK_TIMEOUT": 504,
        "RATE_LIMITED": 429,
        "JOB_NOT_FOUND": 404,
    }.get(error_code, 502)


def _build_content_disposition(filename: str) -> str:
    ascii_fallback = filename.encode("ascii", "ignore").decode("ascii").strip() or "mediamint-media"
    ascii_fallback = ascii_fallback.replace('"', "")
    encoded = quote(filename, safe="")
    return f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded}'


def _is_public_stream_host(url: str) -> bool:
    parsed = urlparse(url)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return False
    try:
        infos = socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80))
    except socket.gaierror:
        return False
    for info in infos:
        ip_str = info[4][0]
        try:
            addr = ipaddress.ip_address(ip_str)
        except ValueError:
            return False
        if (
            addr.is_private
            or addr.is_loopback
            or addr.is_link_local
            or addr.is_reserved
            or addr.is_multicast
        ):
            return False
    return True


def _iter_upstream(resp: Any) -> Iterator[bytes]:
    try:
        while True:
            chunk = resp.read(STREAM_CHUNK_SIZE)
            if not chunk:
                break
            yield chunk
    finally:
        resp.close()


class MediaInfoRequest(BaseModel):
    """Request payload for fetching YouTube media metadata."""

    url: str = Field(..., min_length=1, description="YouTube watch, Shorts, or youtu.be URL")


class DownloadRequest(BaseModel):
    """Request payload for starting a YouTube media download job."""

    url: str = Field(..., min_length=1, description="YouTube watch, Shorts, or youtu.be URL")
    type: Literal["video", "audio"] = Field(..., description="Download type: 'video' or 'audio'")
    quality: str = Field(
        default="1080p",
        description="Video: 1080p, 720p, 480p, 360p. Audio: 320kbps, 128kbps.",
    )


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    """Ensure downloads directory exists and run periodic temp-file cleanup."""
    ensure_download_dir()
    cleanup_expired_downloads()
    start_cleanup_scheduler()
    try:
        yield
    finally:
        stop_cleanup_scheduler()


app = FastAPI(
    title="MediaMint API",
    description="YouTube Video & Shorts downloader backend powered by yt-dlp and ffmpeg.",
    version="1.1.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "Accept"],
    expose_headers=["Content-Disposition", "Content-Length"],
)


@app.get("/api/health")
async def health_check() -> dict[str, str]:
    """Return service health status."""
    return {"status": "ok", "service": "MediaMint"}


@app.post("/api/info")
async def fetch_info(payload: MediaInfoRequest, request: Request) -> Any:
    """Validate a YouTube URL and return metadata with usable formats."""
    global _info_inflight

    allowed, retry_after = info_rate_limiter.check(_client_key(request))
    if not allowed:
        return _error_response(
            429,
            "RATE_LIMITED",
            "Too many metadata requests. Please wait a moment and try again.",
            headers={"Retry-After": str(retry_after)},
        )

    with _info_inflight_lock:
        if _info_inflight >= MAX_CONCURRENT_INFO:
            return _error_response(
                429,
                "RATE_LIMITED",
                "Server is busy inspecting other links. Please retry shortly.",
                headers={"Retry-After": "3"},
            )
        _info_inflight += 1

    try:
        return await get_media_info(payload.url)
    except InvalidURLError as exc:
        return _error_response(400, exc.error_code, str(exc))
    except MediaExtractionError as exc:
        return _error_response(
            _status_for_error_code(exc.error_code),
            exc.error_code,
            str(exc),
            suggested_quality=exc.suggested_quality,
        )
    finally:
        with _info_inflight_lock:
            _info_inflight -= 1


@app.post("/api/download", status_code=202)
async def start_download(payload: DownloadRequest, request: Request) -> Any:
    """Queue stream resolution or background merge/MP3 conversion."""
    allowed, retry_after = download_rate_limiter.check(_client_key(request))
    if not allowed:
        return _error_response(
            429,
            "RATE_LIMITED",
            "Too many download requests. Please wait before starting another.",
            headers={"Retry-After": str(retry_after)},
        )

    if len(job_store.active_job_ids()) >= MAX_CONCURRENT_DOWNLOADS:
        return _error_response(
            429,
            "RATE_LIMITED",
            "Maximum concurrent downloads reached. Wait for a current download to finish.",
            headers={"Retry-After": "5"},
        )

    try:
        job = start_download_job(payload.url, payload.type, payload.quality)
    except (InvalidURLError, InvalidOptionError) as exc:
        return _error_response(400, exc.error_code, str(exc))
    except FFmpegMissingError as exc:
        return _error_response(
            503,
            exc.error_code,
            str(exc),
            suggested_quality=exc.suggested_quality,
        )

    return {
        "job_id": job.job_id,
        "status": job.status,
        "type": job.media_type,
        "quality": job.quality,
        "progress_url": _build_api_url(f"/api/progress/{job.job_id}"),
        "file_url": _build_api_url(f"/api/file/{job.job_id}"),
    }


@app.get("/api/progress/{job_id}")
async def fetch_progress(job_id: str) -> Any:
    """Return status, mode, error_code, fallback hint, and download URL for a job."""
    try:
        progress = get_job_progress(job_id)
    except JobNotFoundError as exc:
        return _error_response(404, exc.error_code, str(exc))

    if progress.get("download_url") and progress["download_url"].startswith("/"):
        progress["download_url"] = _build_api_url(progress["download_url"])
    return progress


@app.get("/api/file/{job_id}")
async def download_file(job_id: str, request: Request) -> Any:
    """Stream a completed file or direct upstream MP4 directly to the browser."""
    try:
        target = get_completed_job_target(job_id)
    except JobNotFoundError as exc:
        return _error_response(404, exc.error_code, str(exc))

    if target.mode == "file" and target.filepath is not None:
        return FileResponse(
            path=target.filepath,
            media_type=target.media_mime,
            filename=target.filename,
            headers={
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "no-store",
            },
        )

    if not target.stream_url or not _is_public_stream_host(target.stream_url):
        return _error_response(
            502,
            "STREAM_FAILED",
            "Resolved upstream media stream is unavailable or unsafe to proxy.",
        )

    req_headers = dict(target.stream_headers)
    range_header = request.headers.get("range")
    if range_header:
        req_headers["Range"] = range_header

    upstream_req = urllib.request.Request(target.stream_url, headers=req_headers, method="GET")
    try:
        upstream_resp = urllib.request.urlopen(upstream_req, timeout=20)
    except urllib.error.HTTPError as exc:
        code = "BOT_CHECK" if exc.code in {403, 429} else "STREAM_FAILED"
        return _error_response(
            502,
            code,
            f"Upstream media stream refused the request (HTTP {exc.code}). Please retry.",
        )
    except Exception:
        return _error_response(
            502,
            "STREAM_FAILED",
            "Could not connect to the upstream media stream. Please retry.",
        )

    headers: dict[str, str] = {
        "Content-Disposition": _build_content_disposition(target.filename),
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "no-store",
    }
    content_length = upstream_resp.headers.get("Content-Length")
    if content_length and content_length.isdigit():
        headers["Content-Length"] = content_length
    elif target.content_length and target.content_length > 0 and not range_header:
        headers["Content-Length"] = str(target.content_length)

    content_range = upstream_resp.headers.get("Content-Range")
    if content_range:
        headers["Content-Range"] = content_range
    accept_ranges = upstream_resp.headers.get("Accept-Ranges")
    if accept_ranges:
        headers["Accept-Ranges"] = accept_ranges

    status_code = getattr(upstream_resp, "status", 200) or 200
    return StreamingResponse(
        _iter_upstream(upstream_resp),
        status_code=status_code,
        media_type=target.media_mime,
        headers=headers,
    )
