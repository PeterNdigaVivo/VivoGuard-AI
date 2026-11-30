"""RTSP probing — verify a stream URL works and grab a thumbnail.

Uses ffprobe (for liveness) and ffmpeg (for a JPEG frame). Both are present
in the backend image. We don't rely on python opencv for connection
testing because OpenCV's RTSP backend is finicky over WAN.
"""
from __future__ import annotations
import asyncio
import base64
import logging
from pathlib import Path
import tempfile

from app.utils.stream_secrets import redact_stream_credentials

log = logging.getLogger(__name__)


async def _run(argv: list[str], timeout: float = 15.0) -> tuple[int, str, str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError:
        return 127, "", "media executable not found"
    except OSError:
        return 126, "", "media executable could not start"

    # Keep draining pipes during interruption so the media child can be reaped.
    communication = asyncio.create_task(proc.communicate())
    try:
        out, err = await asyncio.wait_for(asyncio.shield(communication), timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await communication
        if isinstance(exc, asyncio.CancelledError):
            raise
        return 124, "", "timeout"
    return proc.returncode or 0, out.decode(errors="ignore"), err.decode(errors="ignore")


async def probe_rtsp(url: str, timeout: float = 12.0,
                     rtsp_transport: str = "tcp") -> tuple[bool, str | None]:
    """Return (ok, error). `ok=True` means ffprobe could open the stream.

    `rtsp_transport` is the FFmpeg flag: 'tcp' (default), 'http' (RTSP
    over HTTP — for NVRs behind routers that block 554 but forward an
    HTTP port), or 'udp'.

    Uses `-timeout` (microseconds) — the canonical RTSP demuxer socket
    timeout in modern FFmpeg.
    """
    if rtsp_transport not in ("tcp", "http", "udp"):
        rtsp_transport = "tcp"
    argv = [
        "ffprobe", "-hide_banner", "-loglevel", "error", "-rtsp_transport", rtsp_transport,
        "-timeout", "5000000", "-i", url,
    ]
    code, _, err = await _run(argv, timeout=timeout)
    if code == 0:
        return True, None
    safe_url = redact_stream_credentials(url)
    safe_err = redact_stream_credentials(err).strip()[:200]
    log.info("ffprobe failed for %s (transport=%s): %s",
             safe_url, rtsp_transport, safe_err)
    return False, safe_err or f"ffprobe exit={code}"


async def grab_thumbnail(url: str, timeout: float = 15.0,
                          rtsp_transport: str = "tcp") -> str | None:
    """Capture a single JPEG frame and return it base64-encoded.
    Returns None on failure. Stderr is logged for debugging.

    `rtsp_transport` honors the camera's per-row setting so HTTP-
    tunnel cameras (Moi Ave / TRM / Capital — port 554 blocked at
    the router) still grab a snapshot via the tunnel instead of
    timing out on TCP."""
    if rtsp_transport not in ("tcp", "http", "udp"):
        rtsp_transport = "tcp"
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "thumb.jpg"
        argv = [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-rtsp_transport", rtsp_transport,
            "-timeout", "5000000", "-y", "-i", url, "-frames:v", "1", "-q:v", "5", str(out),
        ]
        code, _, err = await _run(argv, timeout=timeout)
        if code != 0 or not out.exists():
            safe_err = redact_stream_credentials(err).strip()[:300]
            log.info("grab_thumbnail failed (code=%s, transport=%s): %s",
                     code, rtsp_transport, safe_err)
            return None
        return base64.b64encode(out.read_bytes()).decode()


async def grab_thumbnail_verbose(url: str, timeout: float = 15.0,
                                  rtsp_transport: str = "tcp") -> tuple[str | None, str | None]:
    """Like grab_thumbnail, but also returns FFmpeg stderr for the
    /diagnose endpoint so operators can see why a stream is failing."""
    if rtsp_transport not in ("tcp", "http", "udp"):
        rtsp_transport = "tcp"
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "thumb.jpg"
        argv = [
            "ffmpeg", "-hide_banner", "-loglevel", "info", "-rtsp_transport", rtsp_transport,
            "-timeout", "5000000", "-y", "-i", url, "-frames:v", "1", "-q:v", "5", str(out),
        ]
        code, _, err = await _run(argv, timeout=timeout)
        b64 = None
        if code == 0 and out.exists():
            b64 = base64.b64encode(out.read_bytes()).decode()
        return b64, redact_stream_credentials(err).strip()[:4000]
