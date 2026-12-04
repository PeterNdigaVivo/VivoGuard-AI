"""Polls an NVR's snapshot endpoint at N FPS, pushes each JPEG to Redis.

Use case: stores where RTSP (port 554) isn't forwarded by the router
but the NVR's HTTP port (e.g. Dahua default 80, or 7000 in some
installs) IS. Dahua exposes
    GET /cgi-bin/snapshot.cgi?channel=N
on the HTTP port, returning a fresh JPEG each request.

Drop-in interface match with FFmpegWorker: same threading model, same
FrameBuffer writes, same health heartbeat semantics. The StreamManager
picks one or the other based on `Camera.transport`.

Tradeoffs vs RTSP:
  + No port-554 forwarding needed.
  + Works with HTTP Digest / Basic auth (vendor-mixed).
  - ~5-10× the bandwidth of equivalent H.264 RTSP (each JPEG is
    a keyframe).
  - Max practical rate ~5 fps; the streamer caps at 5 for HTTP mode.
  - No audio.
"""
from __future__ import annotations
import logging
import threading
import time
from io import BytesIO
from math import ceil

import httpx
from PIL import Image
from redis.exceptions import RedisError

from app.stream.frame_buffer import FrameBuffer
from app.stream.reconnect import Backoff
from app.utils.stream_secrets import (
    redact_stream_credentials,
    reject_unsafe_snapshot_redirect,
    strip_stream_userinfo,
)

log = logging.getLogger(__name__)


class HttpSnapshotWorker(threading.Thread):
    def __init__(self, camera_id: int, snapshot_url: str, *,
                 fps: int = 2,
                 username: str | None = None,
                 password: str | None = None,
                 buffer: FrameBuffer | None = None):
        super().__init__(daemon=True, name=f"http-{camera_id}")
        self.camera_id = camera_id
        # httpx emits request URLs at INFO. Keep credentials in its auth
        # object only so third-party logging can never print URL userinfo.
        self.snapshot_url = strip_stream_userinfo(snapshot_url)
        self.username = username or ""
        self.password = password or ""
        # Cap at 5 — HTTP polling at higher rates burns NVR CPU + bandwidth
        # without proportional accuracy gain for retail AI workloads.
        self.fps = max(1, min(int(fps), 5))
        self.buffer = buffer or FrameBuffer()
        self.backoff = Backoff()
        # Preserve Thread._stop(), which join()/is_alive() call after exit.
        self._stop_event = threading.Event()
        # Persistent client so we reuse the TCP+TLS connection between
        # polls. The previous version constructed a fresh client every
        # GET, which at 5fps × 40 cameras is 200 socket setups/sec.
        # We use httpx HTTP/1.1 keep-alive by default.
        self._client_lock = threading.Lock()
        self._client: httpx.Client | None = None
        # Auth instance is built once. Falls back to Basic on first
        # 401 and remembers the choice.
        self._auth: httpx.Auth | tuple[str, str] | None = None
        if self.username:
            self._auth = httpx.DigestAuth(self.username, self.password)

    def stop(self) -> None:
        self._stop_event.set()
        self._close_client()

    def _close_client(self) -> None:
        with self._client_lock:
            client = self._client
            self._client = None
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

    def _get_jpeg(self) -> bytes:
        """One HTTP GET. Reuses the persistent client (keep-alive)
        and the previously-negotiated auth. Falls back from Digest to
        Basic on 401 once and sticks with whichever worked."""
        with self._client_lock:
            if self._stop_event.is_set():
                raise RuntimeError("snapshot worker stopped")
            if self._client is None:
                # Some NVR firmware redirects the snapshot URL to HTTPS.
                self._client = httpx.Client(
                    timeout=10.0, verify=False, follow_redirects=True,
                    event_hooks={"response": [reject_unsafe_snapshot_redirect]},
                )
            client = self._client
        if self._stop_event.is_set():
            raise RuntimeError("snapshot worker stopped")
        auth = self._auth
        r = client.get(self.snapshot_url, auth=auth)
        if r.status_code == 401 and self.username and isinstance(auth, httpx.DigestAuth):
            # Some old firmware uses Basic. Keep Digest available until a
            # Basic-auth request actually returns a usable snapshot.
            auth = (self.username, self.password)
            r = client.get(self.snapshot_url, auth=auth)
        if r.status_code != 200:
            # Upstream response bodies can contain sensitive data and
            # this error is copied to logs and the camera health record.
            raise RuntimeError(f"HTTP {r.status_code}")
        jpeg = r.content
        if not jpeg.startswith(b"\xff\xd8\xff"):
            raise RuntimeError("response not a JPEG (got HTML / wrong endpoint?)")
        # Some cameras append metadata after the end marker. Decode those
        # responses to distinguish a complete image from a partial payload
        # containing an earlier marker (for example in an EXIF thumbnail).
        if not jpeg.rstrip(b"\x00 \t\r\n").endswith(b"\xff\xd9"):
            if b"\xff\xd9" not in jpeg:
                raise RuntimeError("incomplete JPEG response")
            try:
                with Image.open(BytesIO(jpeg)) as image:
                    image.load()
            except (OSError, ValueError, Image.DecompressionBombError):
                raise RuntimeError("incomplete JPEG response") from None
        self._auth = auth
        return jpeg

    def run(self) -> None:
        try:
            self._poll_snapshots()
        finally:
            self._close_client()

    def _report_health(self, *, fps: float, error: str | None = None) -> None:
        try:
            self.buffer.update_health(self.camera_id, fps=fps, error=error)
        except RedisError:
            log.debug("camera %s: HTTP snapshot health write unavailable", self.camera_id)

    def _poll_snapshots(self) -> None:
        if self._stop_event.is_set():
            return
        log.info("camera %s: starting HTTP-snapshot worker (%dfps, %s)",
                 self.camera_id, self.fps, self._redacted_url())
        self._report_health(fps=0, error="Starting HTTP snapshot poller…")
        sleep_s = 1.0 / self.fps
        last_emit = time.time()
        frames_in_window = 0
        while not self._stop_event.is_set():
            try:
                jpeg = self._get_jpeg()
            except Exception as e:
                if self._stop_event.is_set():
                    return
                if isinstance(e, httpx.TimeoutException):
                    msg = f"{type(e).__name__}: timed out"
                else:
                    msg = redact_stream_credentials(str(e))[:200]
                log.warning("camera %s HTTP snapshot failed: %s", self.camera_id, msg)
                self._report_health(fps=0, error=f"HTTP snapshot: {msg}")
                wait = self.backoff.fail()
                deadline = time.monotonic() + wait
                while not self._stop_event.is_set():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self._report_health(
                        fps=0, error=f"Retrying in {ceil(remaining)}s (last: {msg[:140]})",
                    )
                    if self._stop_event.wait(min(5, remaining)):
                        return
                continue

            if self._stop_event.is_set():
                return
            self.backoff.succeed()
            try:
                self.buffer.push_frame(self.camera_id, jpeg)
            except RedisError:
                log.debug("camera %s: HTTP snapshot frame write unavailable", self.camera_id)
            else:
                frames_in_window += 1
                now = time.time()
                if now - last_emit >= 5:
                    observed = frames_in_window / (now - last_emit)
                    self._report_health(fps=observed)
                    frames_in_window = 0
                    last_emit = now
            if self._stop_event.wait(sleep_s):
                return

    def _redacted_url(self) -> str:
        return redact_stream_credentials(self.snapshot_url)
