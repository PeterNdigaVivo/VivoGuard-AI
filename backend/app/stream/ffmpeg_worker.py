"""One FFmpeg subprocess per camera.

We invoke ffmpeg with `-f mjpeg` output to stdout — each frame is a
self-delimited JPEG that we can split on SOI/EOI markers. This avoids the
need for piped raw YUV decoding and keeps memory predictable.

Frames land in Redis via `FrameBuffer.push_frame`. The worker also
writes a *health* row to Redis at three points so the Live View UI can
explain itself even when ffmpeg is blocked in connection negotiation:

  - "starting" — written the moment we call Popen, before any frame.
  - "running"  — every 5s while frames flow, with observed fps.
  - "hung"     — every 5s while ffmpeg is alive but no frame has
                 arrived yet (e.g. RTSP server is unreachable and the
                 socket is still waiting on -timeout). Without this,
                 the UI tile sat on 'Streamer not yet attempting' for
                 tens of seconds.
  - "exited"   — when ffmpeg dies, with stderr captured.
"""
from __future__ import annotations

import logging
import os
import shlex
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from math import ceil

from redis.exceptions import RedisError

from app.stream.frame_buffer import FrameBuffer
from app.stream.reconnect import Backoff
from app.utils.network import normalize_rtsp_transport
from app.utils.stream_secrets import redact_stream_credentials

log = logging.getLogger(__name__)


# JPEG markers — JPEGs always start with FFD8 and end with FFD9.
SOI = b"\xff\xd8"
EOI = b"\xff\xd9"


def _build_cmd(rtsp_url: str, *, fps: int, width: int = 640,
               rtsp_transport: str = "tcp", threads: int = 1) -> str:
    """Build the ffmpeg command. Scales to 640w to keep AI bandwidth
    light and emits MJPEG to stdout.

    `rtsp_transport`:
      'tcp'  (default) — reliable, works on most networks
      'http' — RTSP-over-HTTP tunnel. Use when the store router
               blocks 554 but forwards an HTTP port (80, 8000, 8080,
               7000, 800). The RTSP URL still says rtsp://, but
               FFmpeg negotiates over the HTTP port instead.
      'udp'  — lower latency on clean networks; not for the open
               internet.
    """
    rtsp_transport = normalize_rtsp_transport(rtsp_transport)
    threads = max(1, int(threads))
    return (
        "ffmpeg -hide_banner -loglevel warning "
        f"-rtsp_transport {rtsp_transport} "
        "-timeout 5000000 -fflags nobuffer -flags low_delay "
        f"-threads {threads} -filter_threads {threads} "
        f"-i {shlex.quote(rtsp_url)} "
        f"-vf scale={width}:-2,fps={fps} "
        f"-threads {threads} "
        "-f mjpeg -q:v 6 pipe:1"
    )


def _spawn_ffmpeg(cmd: str) -> subprocess.Popen:
    """Start FFmpeg directly so the worker owns the process it must stop.

    ``shell=True`` makes ``Popen`` track an intermediate shell. Killing that
    shell can leave FFmpeg running and holding its pipes, so repeated worker
    replacement slowly grows an orphan process fleet. The command contains no
    shell operators; splitting it into argv preserves quoted URLs and gives us
    direct lifecycle ownership of FFmpeg.
    """
    return subprocess.Popen(
        shlex.split(cmd), shell=False,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        bufsize=0,
    )


def _retry_url_after_failure(
    *, active_url: str, preferred_url: str,
    fallback_url: str, frames_received: int,
) -> str:
    """Fail back to the saved mainstream after any preferred-stream exit.

    A preferred substream may yield a few frames and then repeatedly collapse.
    Treating that as healthy made its Redis frame expire between retries. Stable
    substreams never take this path; cameras that do exit prioritise coverage.
    ``frames_received`` stays in the signature for explicit call-site telemetry
    and backwards compatibility with focused tests.
    """
    if (
        active_url == preferred_url
        and fallback_url
        and fallback_url != preferred_url
    ):
        return fallback_url
    return active_url


def _stream_has_stalled(
    *, last_frame_at: float, started_at: float,
    now: float, stall_seconds: float,
) -> bool:
    """Return true when a run has not produced a frame within its SLA.

    A process can stay alive indefinitely after negotiating RTSP while never
    emitting a JPEG. Treat startup silence and post-frame silence alike so the
    worker can restart or fall back instead of reporting "connecting" forever.
    """
    reference = last_frame_at if last_frame_at >= started_at else started_at
    return now - reference >= max(5.0, float(stall_seconds))


@dataclass
class _FFmpegAttempt:
    started_at: float
    last_frame_at: float = 0.0
    stalled: bool = False
    finished: threading.Event = field(default_factory=threading.Event)


class FFmpegWorker(threading.Thread):
    """Owns one ffmpeg subprocess for a single camera, restarts on failure."""

    def __init__(self, camera_id: int, rtsp_url: str, *,
                 fallback_rtsp_url: str = "",
                 fps: int = 5, width: int = 640,
                 rtsp_transport: str = "tcp",
                 threads: int | None = None,
                 buffer: FrameBuffer | None = None):
        super().__init__(daemon=True, name=f"ffmpeg-{camera_id}")
        self.camera_id = camera_id
        self.rtsp_url = rtsp_url
        self.fallback_rtsp_url = fallback_rtsp_url
        self.fps = fps
        self.width = width
        self.rtsp_transport = rtsp_transport
        self.threads = max(1, int(
            threads if threads is not None
            else os.environ.get("STREAMER_FFMPEG_THREADS", "1")
        ))
        self.stall_seconds = max(10, int(os.environ.get(
            "STREAMER_FRAME_STALL_SECONDS", "20",
        )))
        self.buffer = buffer or FrameBuffer()
        self.backoff = Backoff()
        # ``threading.Thread`` owns a private ``_stop()`` lifecycle method.
        # Shadowing it with an Event makes ``is_alive()``/``join()`` raise
        # ``TypeError: 'Event' object is not callable`` after this worker exits.
        self._stop_event = threading.Event()
        self._proc_lock = threading.Lock()
        self._proc: subprocess.Popen | None = None

    def stop(self) -> None:
        self._stop_event.set()
        # A worker can be blocked indefinitely in ``stdout.read()`` while an
        # RTSP connection is alive but producing no JPEGs. Setting the event
        # alone cannot wake that read, so a reconcile that replaces the worker
        # would leave its FFmpeg child running beside the replacement.
        with self._proc_lock:
            proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                # The process may exit between poll() and kill().
                pass

    def _own_proc(self, proc: subprocess.Popen) -> None:
        """Publish the active child and close the stop/spawn race."""
        with self._proc_lock:
            self._proc = proc
            stopped = self._stop_event.is_set()
        if stopped and proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass

    def _release_proc(self, proc: subprocess.Popen) -> None:
        with self._proc_lock:
            if self._proc is proc:
                self._proc = None

    @staticmethod
    def _iter_jpegs(stream):
        buf = b""
        while True:
            chunk = stream.read(64 * 1024)
            if not chunk:
                return
            buf += chunk
            while True:
                start = buf.find(SOI)
                if start == -1:
                    if len(buf) > 1_048_576:
                        buf = b""
                    break
                end = buf.find(EOI, start + 2)
                if end == -1:
                    buf = buf[start:]
                    break
                yield buf[start:end + 2]
                buf = buf[end + 2:]

    @staticmethod
    def _drain_stderr(proc: subprocess.Popen, tail: deque[bytes]) -> None:
        # Read while the child is running so a full pipe cannot block frames.
        try:
            while chunk := proc.stderr.read(8192):
                tail.append(chunk)
        except (OSError, ValueError):
            pass

    def _report_health(self, *, fps: float, error: str | None = None) -> None:
        try:
            self.buffer.update_health(self.camera_id, fps=fps, error=error)
        except RedisError:
            log.debug("camera %s: RTSP health write unavailable", self.camera_id)

    def _hb_thread(self, proc: subprocess.Popen, attempt: _FFmpegAttempt) -> None:
        """Watch this child's frame progress and report RTSP negotiation."""
        while not attempt.finished.wait(5):
            if self._stop_event.is_set() or proc.poll() is not None:
                return
            last_frame_at = attempt.last_frame_at
            now = time.monotonic()
            if _stream_has_stalled(
                last_frame_at=last_frame_at,
                started_at=attempt.started_at,
                now=now,
                stall_seconds=self.stall_seconds,
            ):
                attempt.stalled = True
                try:
                    proc.kill()
                except ProcessLookupError:
                    # The child may exit between poll() and kill().
                    pass
                log.warning(
                    "camera %s: no frame for %.1fs; restarting ffmpeg",
                    self.camera_id, now - max(last_frame_at, attempt.started_at),
                )
                return
            if last_frame_at:
                continue
            elapsed = int(now - attempt.started_at)
            self._report_health(
                fps=0, error=f"Connecting to RTSP… ({elapsed}s, ffmpeg still negotiating)",
            )

    def run(self) -> None:
        last_emit = time.time()
        frames_in_window = 0
        active_url = self.rtsp_url
        while not self._stop_event.is_set():
            # Mark the camera as "attempting" the moment we enter the
            # loop. Without this, a hang in Popen / RTSP negotiation
            # left no Redis health key, and the UI tile said
            # 'Streamer not yet attempting' for tens of seconds.
            self._report_health(fps=0, error="Starting ffmpeg…")
            cmd = _build_cmd(
                active_url,
                fps=self.fps,
                width=self.width,
                rtsp_transport=self.rtsp_transport,
                threads=self.threads,
            )
            log.info("camera %s: starting ffmpeg", self.camera_id)
            attempt = _FFmpegAttempt(started_at=time.monotonic())
            frames_this_run = 0
            try:
                proc = _spawn_ffmpeg(cmd)
                self._own_proc(proc)
            except Exception as exc:
                error = f"FFmpeg failed to start ({type(exc).__name__})"
                log.warning("camera %s: %s", self.camera_id, error)
                self._report_health(fps=0, error=error)
                if self._stop_event.wait(self.backoff.fail()):
                    return
                continue

            # Background heartbeat keeps the UI informed during long
            # RTSP handshakes.
            hb = threading.Thread(target=self._hb_thread,
                                  args=(proc, attempt),
                                  daemon=True, name=f"hb-{self.camera_id}")
            hb.start()

            stderr_tail: deque[bytes] = deque(maxlen=8)
            drain = threading.Thread(
                target=self._drain_stderr, args=(proc, stderr_tail),
                daemon=True, name=f"err-{self.camera_id}",
            )
            drain.start()
            try:
                for jpeg in self._iter_jpegs(proc.stdout):
                    if self._stop_event.is_set():
                        break
                    attempt.last_frame_at = time.monotonic()
                    frames_this_run += 1
                    self.backoff.succeed()
                    try:
                        self.buffer.push_frame(self.camera_id, jpeg)
                    except RedisError:
                        # The RTSP source is still healthy. Retry with the next frame.
                        log.debug("camera %s: RTSP frame write unavailable", self.camera_id)
                        continue
                    frames_in_window += 1
                    now = time.time()
                    if now - last_emit >= 5:
                        observed = frames_in_window / (now - last_emit)
                        self._report_health(fps=observed)
                        frames_in_window = 0
                        last_emit = now
            finally:
                attempt.finished.set()
                try:
                    if proc.poll() is None:
                        proc.kill()
                    proc.wait(timeout=3)
                finally:
                    self._release_proc(proc)
                    drain.join(timeout=3)

            if self._stop_event.is_set():
                return
            retry_url = _retry_url_after_failure(
                active_url=active_url,
                preferred_url=self.rtsp_url,
                fallback_url=self.fallback_rtsp_url,
                frames_received=frames_this_run,
            )
            if retry_url != active_url:
                active_url = retry_url
                log.warning(
                    "camera %s: preferred substream exited after %d frames; "
                    "falling back to saved mainstream",
                    self.camera_id, frames_this_run,
                )
            wait = self.backoff.fail()
            # FFmpeg repeats its input URL in many failures. Camera URLs carry
            # NVR credentials, so the raw stderr must never reach logs, Redis
            # health state, or the Live View UI.
            chunks = stderr_tail.copy()
            stderr = b"".join(chunks)
            if len(chunks) == chunks.maxlen:
                # The tail can start mid-URL. Drop its first line before redaction.
                stderr = stderr.partition(b"\n")[2]
            err = stderr.decode(errors="ignore")
            err_msg = redact_stream_credentials(err).strip()
            if attempt.stalled:
                err_msg = f"Frame stream stalled: {err_msg}" if err_msg else "Frame stream stalled"
            err_msg = err_msg[:200] or "stream ended"
            log.warning("camera %s: ffmpeg exited (err=%s) — retry in %.1fs",
                        self.camera_id, err_msg[:120], wait)
            self._report_health(fps=0, error=err_msg)
            # During the backoff wait, refresh the health row every 5s
            # with a 'Retrying in Xs (last error: …)' message. Without
            # this, long waits (40s, 80s, 5min) make the Live View tile
            # appear to forget what was happening.
            deadline = time.time() + wait
            while not self._stop_event.is_set():
                remaining = deadline - time.time()
                if remaining <= 0:
                    break
                self._report_health(
                    fps=0, error=f"Retrying in {ceil(remaining)}s (last error: {err_msg[:150]})",
                )
                if self._stop_event.wait(min(5, remaining)):
                    return
