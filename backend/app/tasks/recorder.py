"""Rolling recording system — runs in the dedicated `recorder` compose
service (celery worker -Q recorder), so it survives worker/inference
rebuilds. ffmpeg subprocesses are children of THIS container.

Windows (EAT), 24/7 for key/entrance cameras:
    00:00-07:00  window "<date>_0000"  (25200s)
    07:00-14:00  window "<date>_0700"  (25200s)
    14:00-19:00  window "<date>_1400"  (18000s)
    19:00-20:00  window "<date>_1900"  ( 3600s)
    20:00-24:00  window "<date>_2000"  (14400s)
Overnight coverage is intentional: intrusion evidence is most valuable
outside trading hours. Only key cameras are recorded. Completed source
windows are retained for a bounded recovery period, allowing delayed incident
clip extraction without turning the recorder into an unbounded archive.

At each transition the PREVIOUS window is finalised. A separate hourly task
deletes source windows after the configured retention period. Recording is
substream, stream-copy (no re-encode), fragmented-mp4 so an in-progress file
stays seekable for alert-clip extraction:
    ffmpeg -rtsp_transport <saved_mode> -timeout <usec> -i <sub_url> -t <secs> -c copy \
           -movflags +frag_keyframe+empty_moov -n out.mp4

Scheduling uses an interval TICK + EAT-clock gate (NOT crontab): the beat
worker fires recorder.tick every 60s; window start/end/delete is driven off
the EAT wall clock, so it is correct regardless of APP_TIMEZONE.

RTSP URLs contain decrypted camera passwords — they are NEVER logged.
"""
from __future__ import annotations

import errno
import json
import logging
import os
import shutil
import signal
import subprocess
import threading
import time
from collections import Counter
from collections.abc import Collection, Iterator
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from itertools import groupby
from pathlib import Path
from stat import S_ISDIR, S_ISREG
from tempfile import TemporaryDirectory
from uuid import uuid4

import redis
from filelock import FileLock, Timeout
from sqlalchemy import and_, or_, select

from app.config import settings
from app.tasks.celery_app import celery_app
from app.utils.evidence_files import (
    RECORDING_WINDOW_ID, clip_event_time, encoded_video_duration_seconds, evidence_sha256,
    resolve_alert_clip_path, resolve_recording_source,
)
from app.utils.network import normalize_rtsp_transport

log = logging.getLogger(__name__)

# Ordered windows: (start_hour, end_hour, suffix, seconds).
_WINDOWS = [
    (0, 7, "0000", 25200),
    (7, 14, "0700", 25200),
    (14, 19, "1400", 18000),
    (19, 20, "1900", 3600),
    (20, 24, "2000", 14400),
]

_PID_KEY_FMT = "vg:recording:pid:{cam}"          # → json {pid, window_id, path, started_at}
_REPAIR_KEY_FMT = "vg:recording:repair:{cam}"
_PROVEN_KEY_FMT = "vg:recording:proven:{cam}"
_CURRENT_WINDOW_KEY = "vg:recording:current_window"
_HEALTH_KEY = "vg:recording:health"
_FAILURE_KEY_FMT = "vg:recording:failure:{cam}"
_FAILURE_TTL_SECONDS = 24 * 3600
_RECORD_CURRENT_EXIT_LUA = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then
    return 0
end
redis.call('SET', KEYS[2], ARGV[2], 'EX', ARGV[3])
return 1
"""
_PROVEN_TTL_SECONDS = 24 * 3600
_ROLLOVER_PROOF_GRACE_SECONDS = 10 * 60
_RECORDER_FAILURE_REASONS = {
    "authentication_failed",
    "access_forbidden",
    "connection_refused",
    "connection_timeout",
    "connection_limit",
    "stream_not_found",
    "invalid_stream_data",
    "unsupported_output_codec",
    "ffmpeg_input_einval",
    "ffmpeg_output_einval",
    "ffmpeg_einval",
    "output_path_unavailable",
    "source_configuration_unavailable",
    "ffmpeg_spawn_failed",
    "unclassified",
}
_TRACKING_TTL_GRACE_SECONDS = 10 * 60
_REPAIR_SETTLE_SECONDS = 5
_REPAIR_COOLDOWN_SECONDS = 5 * 60
_RECORDING_OUTPUT_MAX_STALE_SECONDS = 180
# Bound stalled socket reads even when there is no fresh frame to trigger repair.
_RECORDER_RTSP_IO_TIMEOUT_US = 30_000_000
# Give the RTSP handshake and the next 60-second tick time to observe media.
_RECORDING_STARTUP_GRACE_SECONDS = 90


def _tracking_ttl(seconds: int) -> int:
    """Keep recorder ownership alive beyond the process' planned runtime.

    The longest recording windows run for seven hours. A fixed six-hour
    Redis TTL made their PID and current-window keys disappear while ffmpeg
    was still running. The next tick then spawned a second full window and
    could no longer stop the first process at rollover. Deriving the TTL
    from the requested runtime preserves ownership until normal cleanup.
    """
    return max(60, int(seconds)) + _TRACKING_TTL_GRACE_SECONDS


def _recording_tracking_payload(pid: int, window_id: str, path: str, started_at: datetime) -> str:
    return json.dumps({
        "pid": pid, "window_id": window_id, "path": path,
        "started_at": _as_utc(started_at).timestamp(),
    })


def _redis():
    return redis.from_url(settings.redis_url, decode_responses=True)


def _eat_now() -> datetime:
    from zoneinfo import ZoneInfo
    return datetime.now(timezone.utc).astimezone(ZoneInfo("Africa/Nairobi"))


def _clips_root() -> Path:
    return Path(settings.recordings_dir) / "clips"


def _alert_clips_root() -> Path:
    return Path(settings.recordings_dir) / "alert_clips"


def _recording_path(out_dir: Path, camera_id: int) -> Path:
    """Give every attempt its own path, even before any recorder opens it."""
    return out_dir / f"{camera_id}_{uuid4().hex}.mp4"


def _current_window(now_eat: datetime):
    """Return (window_id, seconds, window_start_eat) for the active window, or
    None only if the window configuration has a gap."""
    h = now_eat.hour
    for start_h, end_h, suffix, secs in _WINDOWS:
        if start_h <= h < end_h:
            wid = f"{now_eat.strftime('%Y%m%d')}_{suffix}"
            start = now_eat.replace(hour=start_h, minute=0, second=0, microsecond=0)
            return wid, secs, start
    return None


def _key_cameras(db):
    """KEY cameras = those carrying a counter / entry_exit / staff_zone zone."""
    from app.models import Camera, Zone
    tags = {"counter", "entry_exit", "staff_zone"}
    cam_ids = {
        z.camera_id for z in db.query(Zone.camera_id, Zone.detection_types_json).all()
        if tags & set(z.detection_types_json or [])
    }
    if not cam_ids:
        return []
    return db.query(Camera).filter(
        Camera.id.in_(cam_ids), Camera.is_deleted.is_(False),
    ).all()


def _substream_url(cam) -> str | None:
    """Build the substream RTSP URL for a camera (decrypted creds). Returns
    None if the camera lacks a host. NEVER log the return value."""
    try:
        from app.utils.crypto import decrypt
        from app.utils.network import build_rtsp_url
        if not cam.host:
            return None
        pw = decrypt(cam.password_encrypted or "") if cam.password_encrypted else ""
        return build_rtsp_url(
            brand=cam.brand, host=cam.host, port=cam.rtsp_port,
            username=cam.username, password=pw,
            channel=cam.channel_number, subtype=1,
            override=cam.rtsp_url_override,
        )
    except Exception as e:
        log.warning(
            "recorder: could not build RTSP url for cam=%s (%s)", cam.id, type(e).__name__,
        )
        return None


def _classify_ffmpeg_exit(stderr: bytes, *, returncode: int | None = None) -> str:
    """Return a credential-safe reason for a recorder ffmpeg failure.

    ffmpeg often repeats the full RTSP URL in stderr.  Never log or persist
    that text; reduce it to a small operational category instead.
    """
    message = stderr.decode("utf-8", errors="replace").lower()
    if "401 unauthorized" in message or "authentication failed" in message:
        return "authentication_failed"
    if "403 forbidden" in message:
        return "access_forbidden"
    if "connection refused" in message:
        return "connection_refused"
    if "timed out" in message or "timeout" in message:
        return "connection_timeout"
    if "453 not enough bandwidth" in message or "too many connections" in message:
        return "connection_limit"
    if "404 not found" in message:
        return "stream_not_found"
    if "invalid data found" in message:
        return "invalid_stream_data"
    if "codec not currently supported in container" in message:
        return "unsupported_output_codec"
    # FFmpeg may report the stage in a generic error line without naming the
    # endpoint. Only use stage-specific categories when stderr identifies it.
    for line in message.splitlines():
        line = line.rstrip()
        if line.endswith(("error opening input: invalid argument",
                          "error opening input files: invalid argument")):
            return "ffmpeg_input_einval"
        if line.endswith(("error opening output: invalid argument",
                          "error opening output files: invalid argument")) or (
            "could not write header" in line and line.endswith(": invalid argument")
        ):
            return "ffmpeg_output_einval"
    # FFmpeg 7 returns negative AVERROR values. POSIX exposes the low byte.
    # EINVAL alone cannot identify whether input, codec or output failed.
    if message.rstrip().endswith("invalid argument") or returncode == (-errno.EINVAL & 0xFF):
        return "ffmpeg_einval"
    return "unclassified"


def _record_failure_reason(
    r, camera_id: int, reason: str, *, tracking: str | None = None,
) -> None:
    key = _FAILURE_KEY_FMT.format(cam=camera_id)
    try:
        if tracking is None:
            r.set(key, reason, ex=_FAILURE_TTL_SECONDS)
        else:
            r.eval(
                _RECORD_CURRENT_EXIT_LUA, 2, _PID_KEY_FMT.format(cam=camera_id), key,
                tracking, reason, _FAILURE_TTL_SECONDS,
            )
    except Exception:
        log.warning("recorder: could not persist failure reason cam=%s", camera_id)


def _watch_recorder_exit(
    proc: subprocess.Popen, camera_id: int, r=None, tracking: str | None = None,
) -> None:
    """Reap a recorder child and emit only credential-safe diagnostics."""
    try:
        _, stderr = proc.communicate()
    except Exception as exc:
        log.warning("recorder: could not reap ffmpeg cam=%s (%s)", camera_id, type(exc).__name__)
        return
    if proc.returncode and proc.returncode > 0:
        reason = _classify_ffmpeg_exit(stderr or b"", returncode=proc.returncode)
        if r is not None and tracking is not None:
            # The reaper may finish after repair or rollover registered a new attempt.
            _record_failure_reason(r, camera_id, reason, tracking=tracking)
        log.warning(
            "recorder: ffmpeg exited cam=%s code=%s reason=%s",
            camera_id, proc.returncode, reason,
        )


def _start_exit_watcher(
    proc: subprocess.Popen, camera_id: int, r, tracking: str | None = None,
) -> None:
    threading.Thread(
        target=_watch_recorder_exit,
        args=(proc, camera_id, r, tracking),
        daemon=True,
        name=f"recorder-reaper-{camera_id}",
    ).start()


def _start_camera(db, r, cam, window_id: str, seconds: int) -> bool:
    """Start one non-destructive recorder segment without committing."""
    from app.models import RecordingClip

    url = _substream_url(cam)
    if not url:
        _record_failure_reason(r, cam.id, "source_configuration_unavailable")
        return False
    out_dir = _clips_root() / window_id / str(cam.store_id or 0)
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = _recording_path(out_dir, cam.id)
    except OSError:
        log.warning("recorder: recording output unavailable cam=%s", cam.id)
        _record_failure_reason(r, cam.id, "output_path_unavailable")
        return False
    transport = normalize_rtsp_transport(getattr(cam, "rtsp_transport", None))
    cmd = [
        "ffmpeg", "-nostdin", "-loglevel", "error",
        "-rtsp_transport", transport,
        "-timeout", str(_RECORDER_RTSP_IO_TIMEOUT_US), "-i", url,
        "-t", str(seconds), "-c", "copy",
        "-movflags", "+frag_keyframe+empty_moov",
        "-n", str(out_path),
    ]
    try:
        # Detached so it isn't reaped when the tick task returns; it lives
        # for the window (or until -t / SIGTERM). If the camera refuses a
        # 2nd connection, ffmpeg exits quickly and the file stays tiny -
        # inference always keeps priority (we never touch the streamer).
        # Each attempt has its own launch time, even within one database transaction.
        started_at = datetime.now(timezone.utc)
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, start_new_session=True)
    except Exception as e:
        log.warning("recorder: ffmpeg spawn failed cam=%s (%s)", cam.id, type(e).__name__)
        _record_failure_reason(r, cam.id, "ffmpeg_spawn_failed")
        return False
    tracking = _recording_tracking_payload(proc.pid, window_id, str(out_path), started_at)
    try:
        registered = r.set(
            _PID_KEY_FMT.format(cam=cam.id), tracking, ex=_tracking_ttl(seconds),
        )
    except Exception:
        registered = False
    if not registered:
        log.warning("recorder: could not register newly spawned source cam=%s", cam.id)
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        except OSError:
            log.warning("recorder: could not stop unregistered source cam=%s", cam.id)
        # Reap the owned child without overwriting another attempt's telemetry.
        _start_exit_watcher(proc, cam.id, None)
        return False

    try:
        r.delete(_FAILURE_KEY_FMT.format(cam=cam.id))
    except Exception:
        log.exception("recorder: could not clear failure reason cam=%s", cam.id)
    _start_exit_watcher(proc, cam.id, r, tracking)
    db.add(RecordingClip(camera_id=cam.id, store_id=cam.store_id,
                         window_id=window_id, file_path=str(out_path),
                         started_at=started_at, status="recording"))
    return True


def _reserve_repair(r, camera_id: int) -> bool:
    return bool(r.set(
        _REPAIR_KEY_FMT.format(cam=camera_id), "1", nx=True, ex=_REPAIR_COOLDOWN_SECONDS,
    ))


def _start_window(db, r, window_id: str, seconds: int, *, recovering: bool = False) -> int:
    """Spawn one stream-copy ffmpeg per eligible camera. Returns count started."""
    started = sum(
        _start_camera(db, r, cam, window_id, seconds)
        for cam in _key_cameras(db)
        if not recovering or _reserve_repair(r, int(cam.id))
    )
    db.commit()
    log.info("Started recording %d cameras for window %s", started, window_id)
    return started


def _source_recording_at(event_timestamp):
    """Exclude known unusable source rows before applying candidate limits."""
    from app.models import RecordingClip

    return and_(
        RecordingClip.status.in_(("recording", "completed")),
        RecordingClip.file_path.is_not(None),
        RecordingClip.file_path != "",
        # Older rows and sources with a transient stat failure have unknown
        # size and still need the existing filesystem verification.
        or_(RecordingClip.file_size_mb.is_(None), RecordingClip.file_size_mb > 0),
        RecordingClip.started_at <= event_timestamp,
        or_(RecordingClip.ended_at.is_(None), RecordingClip.ended_at >= event_timestamp),
    )


def _first_covering_recording(
    db, camera_ids: Collection[int], event_ts: datetime, *,
    require_recent_write: bool = False, store_id: int | None = None,
):
    """Fetch sources in batches so unusable files cannot mask a later match."""
    from app.models import RecordingClip

    filters = [RecordingClip.camera_id.in_(camera_ids), _source_recording_at(event_ts)]
    if store_id is not None:
        filters.append(or_(RecordingClip.store_id == store_id, RecordingClip.store_id.is_(None)))
    candidates = (
        select(RecordingClip)
        .where(*filters)
        .order_by(RecordingClip.started_at.desc(), RecordingClip.id.desc())
        .execution_options(yield_per=20)
    )
    with closing(db.scalars(candidates)) as rows:
        for clip in rows:
            if _covering_recording_source(
                clip, event_ts, require_recent_write=require_recent_write,
            ) is not None:
                return clip
    return None


def _opening_event_store_id(db, ev) -> int | None:
    """Bind alternate recordings to the event camera's store."""
    from app.models import Camera

    store_id = db.query(Camera.store_id).filter(Camera.id == ev.camera_id).scalar()
    declared_store_id = (ev.extra or {}).get("store_id")
    if declared_store_id is not None and str(declared_store_id) != str(store_id):
        return None
    return store_id


def _entrance_clip_for(db, ev, ev_ts):
    """Entrance-camera preference for store-open clips (Issue 3, Aug
    2026): shop_opened_via_occupancy / inferred alerts anchor on
    counter/aisle cameras, so their clip showed the inside of the store
    instead of the door opening. Returns an ACTIVE RecordingClip from
    one of the store's entry_exit-tagged cameras covering the event
    time, or None (caller keeps the event camera's clip). No-op when
    the event camera already IS an entrance camera."""
    from app.services.incident_foundations import entrance_camera_ids

    store_id = _opening_event_store_id(db, ev)
    if store_id is None:
        return None
    entrance = entrance_camera_ids(db, store_id)
    if not entrance or ev.camera_id in entrance:
        return None
    return _first_covering_recording(db, entrance, ev_ts, store_id=store_id)


def _as_utc(value: datetime) -> datetime:
    return (value.replace(tzinfo=timezone.utc) if value.tzinfo is None
            else value.astimezone(timezone.utc))


def _recording_covers_event(clip, event_ts: datetime) -> bool:
    """Prove that a recording row/file covers the event instant.

    A `started_at <= event` test alone is unsafe: an old row can survive a
    recorder crash with `ended_at=NULL`, and a prior window's file may still
    exist briefly.  For closed rows the durable end timestamp is authoritative.
    For open rows, require the file to have been written at approximately the
    event time as an additional stale-recorder guard.
    """
    if not clip or not clip.started_at or not clip.file_path:
        return False
    event_utc = _as_utc(event_ts)
    if _as_utc(clip.started_at) > event_utc:
        return False
    try:
        info = Path(clip.file_path).stat()
    except (OSError, ValueError):
        return False
    if not S_ISREG(info.st_mode) or info.st_size == 0:
        return False
    if clip.ended_at is not None:
        return _as_utc(clip.ended_at) >= event_utc
    # Fragmented MP4 writes may update in chunks. Two minutes tolerates a
    # slow share while rejecting a recorder that stopped before the event.
    return info.st_mtime >= event_utc.timestamp() - 120


def _covering_recording_source(
    clip, event_ts: datetime, *, require_recent_write: bool = False,
) -> Path | None:
    """Find media in the recording bound to this camera and event."""
    if not _recording_covers_event(clip, event_ts):
        return None
    source = resolve_recording_source(clip, recordings_dir=settings.recordings_dir)
    if source is None:
        return None
    if not _recording_output_has_data(
        str(source), now=_as_utc(event_ts).timestamp(), require_recent_write=require_recent_write,
    ):
        return None
    return source


def _clip_source_matches_event(db, ev, clip) -> bool:
    """Allow alternate-camera evidence only for a same-store entrance.

    Store-open alerts may intentionally be anchored on an occupancy camera
    while showing the door camera. Every other cross-camera attachment is an
    evidence mismatch and must be rejected.
    """
    if int(clip.camera_id) == int(ev.camera_id):
        return True
    if (ev.detection_type or "") != "shop_open_close":
        return False
    from app.models import Camera, Zone
    store_id = _opening_event_store_id(db, ev)
    if store_id is None or (clip.store_id is not None and clip.store_id != store_id):
        return False
    source_zones = (
        db.query(Zone.detection_types_json)
        .join(Camera, Camera.id == Zone.camera_id)
        .filter(Camera.id == clip.camera_id, Camera.store_id == store_id)
        .all()
    )
    return any("entry_exit" in (types or []) for (types,) in source_zones)


def _recorder_output_from_cmdline(raw: bytes) -> str | None:
    cmdline = raw.rstrip(b"\0").split(b"\0")
    if (
        cmdline[-1]
        and Path(os.fsdecode(cmdline[0])).name == "ffmpeg"
        and b"+frag_keyframe+empty_moov" in cmdline
        and b"copy" in cmdline
    ):
        return os.fsdecode(cmdline[-1])
    return None


def _source_recorder_output(pid: int) -> str | None:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            return _recorder_output_from_cmdline(fh.read())
    except (OSError, ValueError):
        return None


def _pid_is_ffmpeg(pid: int, *, output_path: str | None = None) -> bool:
    """Identify a source recorder and optionally verify its exact output file."""
    actual = _source_recorder_output(pid)
    return actual is not None and (output_path is None or actual == output_path)


def _owned_recorder_outputs() -> dict[int, str]:
    """Find source recorders, including those whose Redis tracking expired."""
    outputs: dict[int, str] = {}
    try:
        entries = list(Path("/proc").iterdir())
    except OSError:
        return outputs
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            output = _recorder_output_from_cmdline((entry / "cmdline").read_bytes())
        except (OSError, ValueError):
            continue
        if output is not None:
            outputs[int(entry.name)] = output
    return outputs


def _any_recording_alive(r) -> bool:
    """True if at least one tracked ffmpeg recorder is still running."""
    for key in r.scan_iter(match="vg:recording:pid:*", count=200):
        try:
            item = json.loads(r.get(key) or "{}")
            pid = int(item.get("pid") or 0)
            path = item.get("path") or None
        except Exception:
            continue
        if pid and _pid_is_ffmpeg(pid, output_path=path):
            return True
    return False


def _remember_recording_coverage(r, window_id: str, camera_ids: set[int]) -> None:
    """Keep a recovery hint for cameras with recently verified recording media."""
    for camera_id in camera_ids:
        try:
            r.set(
                _PROVEN_KEY_FMT.format(cam=camera_id),
                window_id,
                ex=_PROVEN_TTL_SECONDS,
            )
        except Exception:
            # Coverage can still be measured if writing a recovery hint fails.
            pass


def _recording_coverage_ids(
    r, window_id: str, expected_ids: set[int],
) -> tuple[set[int], set[int], set[int], set[str]]:
    """Return recording, live and starting camera IDs plus dead attempt paths."""
    active_ids: set[int] = set()
    live_process_ids: set[int] = set()
    starting_ids: set[int] = set()
    dead_paths: set[str] = set()
    now = time.time()
    for key in r.scan_iter(match="vg:recording:pid:*", count=200):
        try:
            item = json.loads(r.get(key) or "{}")
            camera_id = int(str(key).rsplit(":", 1)[-1])
            if camera_id not in expected_ids or item.get("window_id") != window_id:
                continue
            pid = int(item.get("pid") or 0)
            path = str(item.get("path") or "")
            if pid <= 0:
                continue
            if _pid_is_ffmpeg(pid, output_path=path or None):
                live_process_ids.add(camera_id)
                if _recording_output_has_data(path):
                    active_ids.add(camera_id)
                elif path:
                    started_at = item.get("started_at")
                    if (
                        type(started_at) in (int, float)
                        and 0 <= now - started_at < _RECORDING_STARTUP_GRACE_SECONDS
                    ):
                        starting_ids.add(camera_id)
            elif path:
                dead_paths.add(path)
        except Exception:
            continue
    # Save the recovery hints after iterating the process tracking keys.
    _remember_recording_coverage(r, window_id, active_ids)
    return active_ids, live_process_ids, starting_ids, dead_paths


def _has_complete_mp4_media_box(output: Path, file_size: int) -> bool:
    """Check early top-level MP4 headers for a complete, nonempty media box."""
    offset = 0
    with output.open("rb", buffering=0) as stream:
        # Recorder output puts the first media box just after its startup headers.
        for _ in range(32):
            stream.seek(offset)
            header = stream.read(8)
            if len(header) < 8:
                return False
            box_size = int.from_bytes(header[:4], "big")
            header_size = 8
            if box_size == 1:
                extended_size = stream.read(8)
                if len(extended_size) < 8:
                    return False
                box_size = int.from_bytes(extended_size, "big")
                header_size = 16
            elif box_size == 0:
                box_size = file_size - offset
            if box_size < header_size or offset + box_size > file_size:
                return False
            if header[4:] == b"mdat" and box_size > header_size:
                return True
            offset += box_size
    return False


def _recording_output_has_data(
    path: str, *, now: float | None = None, require_recent_write: bool = True,
) -> bool:
    """Check for complete media and, by default, a recent file write."""
    if not path:
        return False
    try:
        output = Path(path)
        stat = output.stat()
        observed_at = time.time() if now is None else float(now)
        return (
            S_ISREG(stat.st_mode)
            and stat.st_size > 0
            and (
                not require_recent_write
                or observed_at - stat.st_mtime <= _RECORDING_OUTPUT_MAX_STALE_SECONDS
            )
            and _has_complete_mp4_media_box(output, stat.st_size)
        )
    except (OSError, ValueError):
        return False


def _stop_tracked_camera_recorder(r, camera_id: int) -> bool:
    """Return whether a replacement can safely start after stopping a recorder."""
    key = _PID_KEY_FMT.format(cam=camera_id)
    try:
        raw = r.get(key)
    except Exception:
        return False
    try:
        item = json.loads(raw or "{}")
        pid = int(item.get("pid") or 0)
        path = item.get("path") or None
    except (AttributeError, TypeError, ValueError, OverflowError):
        pid, path = 0, None
    if pid and _pid_is_ffmpeg(pid, output_path=path):
        if path is None:
            # Keep unverified legacy tracking until the source exits or rollover.
            return False
        # The source may have resumed writing since the fleet coverage scan.
        if _recording_output_has_data(path):
            return False
        try:
            os.kill(pid, signal.SIGTERM)
            time.sleep(0.5)
            if _pid_is_ffmpeg(pid, output_path=path):
                os.kill(pid, signal.SIGKILL)
                time.sleep(0.1)
        except ProcessLookupError:
            pass
        except OSError:
            log.warning("recorder: could not stop stale ffmpeg cam=%s", camera_id)
            return False
        if _pid_is_ffmpeg(pid, output_path=path):
            log.warning("recorder: stale ffmpeg still running cam=%s", camera_id)
            return False
    r.delete(key)
    return True


def _recording_health_snapshot(db, r, window_id: str | None, *,
                               now: float | None = None) -> dict:
    """Return aggregate expected-camera coverage without exposing identities."""
    cameras = _key_cameras(db) if window_id else []
    expected_ids = {int(camera.id) for camera in cameras}
    active_ids, live_process_ids, _, _ = (
        _recording_coverage_ids(r, window_id, expected_ids)
        if window_id else (set(), set(), set(), set())
    )
    if window_id:
        # Redis tracking can disappear while a source keeps recording.
        verified_ids = _current_window_writing_camera_ids(
            db, window_id, camera_ids=expected_ids - active_ids,
        )
        active_ids.update(verified_ids)
        _remember_recording_coverage(r, window_id, verified_ids)
    # A vg:frame key proves fresh pixels reached the streamer within its
    # short TTL. Its absence does not prove the camera/NVR feed is offline:
    # an independent recorder process can still be receiving that feed.
    frame_fresh_ids = (
        {
            camera_id for camera_id in expected_ids
            if r.exists(f"vg:frame:{camera_id}")
        }
        if window_id else set()
    )
    expected = len(expected_ids)
    active = len(active_ids)
    missing_ids = expected_ids - active_ids
    missing = len(missing_ids)
    frame_stale = len(expected_ids - frame_fresh_ids)
    missing_with_fresh_frames = missing_ids & frame_fresh_ids
    fresh_snapshot_cameras_without_recording = sum(
        int(camera.id) in missing_with_fresh_frames
        and getattr(camera, "transport", None) == "http_snapshot"
        for camera in cameras
    )
    recorder_active_without_fresh_frame = len(active_ids - frame_fresh_ids)
    failure_reasons: dict[str, int] = {}
    missing_without_failure_reason = 0
    for camera_id in missing_ids:
        reason = r.get(_FAILURE_KEY_FMT.format(cam=camera_id))
        if not reason:
            missing_without_failure_reason += 1
            continue
        safe_reason = (
            str(reason) if str(reason) in _RECORDER_FAILURE_REASONS
            else "unclassified"
        )
        failure_reasons[safe_reason] = failure_reasons.get(safe_reason, 0) + 1
    return {
        "last_run_ts": float(now if now is not None else time.time()),
        "window_active": bool(window_id),
        "cameras_expected": expected,
        "cameras_recording": active,
        "cameras_missing": missing,
        "recorders_missing_with_live_process": len(missing_ids & live_process_ids),
        "cameras_frame_fresh": len(frame_fresh_ids),
        "cameras_frame_stale": frame_stale,
        "recorders_missing_with_fresh_frame": len(missing_with_fresh_frames),
        "fresh_snapshot_cameras_without_recording": fresh_snapshot_cameras_without_recording,
        "recorders_active_without_fresh_frame": (
            recorder_active_without_fresh_frame
        ),
        "recorder_failure_reasons": failure_reasons,
        "recorders_missing_without_failure_reason": (
            missing_without_failure_reason
        ),
        "status": (
            "inactive" if not window_id
            else "healthy" if expected > 0 and missing == 0
            else "degraded"
        ),
    }


def _publish_recording_health(db, r, window_id: str | None) -> None:
    """Publish short-lived aggregate coverage for the operator health API."""
    try:
        payload = _recording_health_snapshot(db, r, window_id)
        r.set(_HEALTH_KEY, json.dumps(payload), ex=180)
    except Exception as exc:
        log.warning("recorder: health telemetry publish failed: %s", exc)


def _signal_source_recorders(outputs: dict[int, str], sig: int) -> None:
    for pid, output in outputs.items():
        if _pid_is_ffmpeg(pid, output_path=output):
            try:
                os.kill(pid, sig)
            except OSError:
                pass


def _stop_all(r) -> None:
    """Stop the same source attempts on both sides of the grace period."""
    outputs = _owned_recorder_outputs()
    for key in r.scan_iter(match="vg:recording:pid:*", count=200):
        try:
            item = json.loads(r.get(key) or "{}")
            pid = int(item.get("pid") or 0)
            tracked_output = item.get("path")
        except (AttributeError, TypeError, ValueError, OverflowError):
            pid, tracked_output = 0, None
        if pid > 0 and pid not in outputs:
            output = _source_recorder_output(pid)
            if output is not None and (not tracked_output or output == tracked_output):
                outputs[pid] = output
        r.delete(key)
    if outputs:
        _signal_source_recorders(outputs, signal.SIGTERM)
        time.sleep(3)   # brief grace; most self-terminated at -t already
        _signal_source_recorders(outputs, signal.SIGKILL)


def _delete_window(db, window_id: str) -> bool:
    """Delete a completed window's directory + mark its rows deleted."""
    from app.models import RecordingClip
    if RECORDING_WINDOW_ID.fullmatch(window_id) is None:
        log.warning("recorder: rejected invalid source window ID during removal")
        return False

    freed = 0
    try:
        source_root = _clips_root()
        root = source_root.parent.resolve() / source_root.name
        if not S_ISDIR(root.lstat().st_mode) or root.resolve(strict=True) != root:
            log.warning("recorder: source root is not an owned directory")
            return False
        directory = root / window_id
        try:
            entry = directory.lstat()
        except FileNotFoundError:
            # An already-absent window is safe to reconcile after its root
            # has been verified. A missing root can indicate unavailable storage.
            pass
        else:
            if not S_ISDIR(entry.st_mode) or directory.resolve(strict=True) != directory:
                log.warning("recorder: source window is not an owned directory")
                return False
            for file in directory.rglob("*"):
                try:
                    freed += file.stat().st_size
                except OSError:
                    pass
            shutil.rmtree(directory)
    except (OSError, RuntimeError):
        log.warning("recorder: source window removal failed; it will be retried")
        return False
    # The retained row describes when footage existed, even after it is pruned.
    (db.query(RecordingClip)
       .filter(RecordingClip.window_id == window_id,
               RecordingClip.status != "deleted")
       .update({"status": "deleted", "file_path": None},
               synchronize_session=False))
    db.commit()
    log.info("Deleted recording window %s — freed %.1f GB", window_id, freed / 1024**3)
    return True


def _recording_metadata_from_file(clip, *, closed_at: datetime) -> tuple[datetime, float | None]:
    started = _as_utc(clip.started_at) if clip.started_at else closed_at
    if not clip.file_path:
        return started, None
    try:
        source = Path(clip.file_path)
        info = source.stat()
        if not S_ISREG(info.st_mode) or info.st_size == 0:
            return started, 0.0
        # Startup headers can be written before any footage is captured.
        # Keep the file while marking the attempt as empty for recovery.
        if not _has_complete_mp4_media_box(source, info.st_size):
            return started, 0.0
        last_write = datetime.fromtimestamp(info.st_mtime, tz=timezone.utc)
        return max(started, min(closed_at, last_write)), info.st_size / 1024**2
    except (OSError, OverflowError, ValueError):
        return started, None


def _finalize_recording_rows(rows, *, closed_at: datetime) -> None:
    for clip in rows:
        clip.status = "completed"
        clip.ended_at, clip.file_size_mb = _recording_metadata_from_file(clip, closed_at=closed_at)


def _close_window(db, window_id: str, *, ended_at: datetime | None = None) -> int:
    """Finalise a source window without destroying recoverable evidence."""
    from app.models import RecordingClip
    closed_at = _as_utc(ended_at or datetime.now(timezone.utc))
    rows = (db.query(RecordingClip)
              .filter(RecordingClip.window_id == window_id,
                      RecordingClip.status == "recording")
              .all())
    _finalize_recording_rows(rows, closed_at=closed_at)
    db.commit()
    log.info("Completed recording window %s (%d camera files retained)",
             window_id, len(rows))
    return len(rows)


def _close_stale_camera_recordings(
    db, camera_id: int, window_id: str, *, now: datetime | None = None,
) -> int:
    """Close dead recorder rows at their last provable file-write time."""
    from app.models import RecordingClip

    now_utc = _as_utc(now or datetime.now(timezone.utc))
    rows = (db.query(RecordingClip)
             .filter(RecordingClip.camera_id == camera_id,
                     RecordingClip.window_id == window_id,
                     RecordingClip.status == "recording")
             .all())
    _finalize_recording_rows(rows, closed_at=now_utc)
    return len(rows)


def _close_dead_recording_attempts(db, window_id: str, dead_paths: set[str]) -> None:
    """Close exact dead attempts even when their cameras cannot be retried."""
    from app.models import RecordingClip

    if not dead_paths:
        return
    rows = (db.query(RecordingClip)
            .filter(RecordingClip.window_id == window_id,
                    RecordingClip.status == "recording",
                    RecordingClip.file_path.in_(dead_paths))
            .all())
    _finalize_recording_rows(rows, closed_at=datetime.now(timezone.utc))


def _live_recording_outputs(db, window_id: str, camera_ids: set[int], live_paths: set[str]):
    """Match source processes to open recording attempts for the current window."""
    from app.models import RecordingClip

    return (
        db.query(RecordingClip)
        .filter(RecordingClip.window_id == window_id,
                RecordingClip.status == "recording",
                RecordingClip.camera_id.in_(camera_ids),
                RecordingClip.file_path.in_(live_paths))
        .all()
    )


def _current_window_writing_camera_ids(
    db, window_id: str, *, camera_ids: set[int] | None = None,
) -> set[int]:
    """Recover camera coverage from live outputs with verifiable recording media."""
    if camera_ids is not None and not camera_ids:
        return set()
    live_paths = set(_owned_recorder_outputs().values())
    if not live_paths:
        return set()
    if camera_ids is None:
        camera_ids = {int(camera.id) for camera in _key_cameras(db)}
    return {
        attempt.camera_id
        for attempt in _live_recording_outputs(db, window_id, camera_ids, live_paths)
        if _recording_output_has_data(attempt.file_path)
    }


def _restore_recording_tracking(r, attempts, outputs: dict[int, str], seconds: int) -> None:
    """Restore missing bookkeeping for a uniquely owned live recording attempt."""
    camera_counts = Counter(attempt.camera_id for attempt in attempts)
    path_counts = Counter(outputs.values())
    pid_by_path = {path: pid for pid, path in outputs.items() if path_counts[path] == 1}
    for attempt in attempts:
        pid = pid_by_path.get(attempt.file_path)
        if pid is None or camera_counts[attempt.camera_id] != 1 or attempt.ended_at is not None:
            continue
        if resolve_recording_source(attempt, recordings_dir=settings.recordings_dir) is None:
            continue
        if not _pid_is_ffmpeg(pid, output_path=attempt.file_path):
            continue
        tracking = _recording_tracking_payload(
            pid, attempt.window_id, attempt.file_path, attempt.started_at,
        )
        try:
            r.set(
                _PID_KEY_FMT.format(cam=attempt.camera_id), tracking,
                nx=True, ex=_tracking_ttl(seconds),
            )
        except Exception:
            log.warning("recorder: could not restore tracking cam=%s", attempt.camera_id)


def _repair_missing_recordings(
    db, r, window_id: str, seconds: int, *, previous_window_id: str | None = None,
) -> int:
    """Restart only missing live-camera recorders, with bounded retries."""
    cameras = {int(camera.id): camera for camera in _key_cameras(db)}
    active_ids, live_ids, starting_ids, dead_paths = _recording_coverage_ids(r, window_id, set(cameras))
    repair_ids = set(cameras) - active_ids - starting_ids
    untracked_ids = repair_ids - live_ids
    outputs = _owned_recorder_outputs() if untracked_ids or dead_paths else {}
    live_paths = set(outputs.values())
    if untracked_ids and live_paths:
        # Let the usual per-camera checks handle a recovered attempt on the next tick.
        untracked_writers = _live_recording_outputs(db, window_id, untracked_ids, live_paths)
        repair_ids.difference_update(attempt.camera_id for attempt in untracked_writers)
        _restore_recording_tracking(r, untracked_writers, outputs, seconds)
    _close_dead_recording_attempts(db, window_id, dead_paths - live_paths)

    repaired = 0
    for camera_id in sorted(repair_ids):
        # Do not create futile rows for an offline feed, and do not retry a
        # camera more than once per five minutes when a second RTSP connection
        # is refused. The authoritative streamer remains untouched.
        proof_key = _PROVEN_KEY_FMT.format(cam=camera_id)
        proof_window = r.get(proof_key)
        recorder_was_proven = proof_window == window_id
        if (
            not recorder_was_proven and previous_window_id is not None
            and proof_window == previous_window_id
        ):
            # The health tick refreshes this expiry only after observing a
            # live recorder writing evidence. Ignore old or non-expiring proof.
            proof_ttl = r.ttl(proof_key)
            recorder_was_proven = (
                _PROVEN_TTL_SECONDS - _ROLLOVER_PROOF_GRACE_SECONDS
                <= proof_ttl <= _PROVEN_TTL_SECONDS
            )
        if (not r.exists(f"vg:frame:{camera_id}")
                and not recorder_was_proven):
            continue
        if not _reserve_repair(r, camera_id):
            continue
        if not _stop_tracked_camera_recorder(r, camera_id):
            continue
        _close_stale_camera_recordings(db, camera_id, window_id)
        if _start_camera(db, r, cameras[camera_id], window_id, seconds):
            repaired += 1
    db.commit()
    if repaired:
        log.warning(
            "recorder: started %d missing camera recorder repair(s)", repaired,
        )
        # A refused second RTSP connection normally exits within a few
        # seconds.  Let those attempts settle before the caller publishes
        # health, otherwise freshly spawned-but-doomed PIDs temporarily make
        # coverage look healthy even though no evidence is being recorded.
        time.sleep(_REPAIR_SETTLE_SECONDS)
    return repaired


def _prune_expired_source_windows(
    db, *, now: datetime | None = None, retention_hours: int | None = None,
) -> int:
    """Delete only fully completed source windows beyond retention.

    The per-window safety check prevents a stale completed row from deleting a
    directory that is still shared by an active recorder after a restart.
    """
    from datetime import timedelta
    from app.models import RecordingClip
    now = now or datetime.now(timezone.utc)
    hours = (int(retention_hours) if retention_hours is not None else
             int(getattr(settings, "recording_source_retention_hours", 8)))
    cutoff = now - timedelta(hours=max(1, hours))
    candidates = [wid for (wid,) in (
        db.query(RecordingClip.window_id)
          .filter(RecordingClip.status == "completed",
                  RecordingClip.ended_at.is_not(None),
                  RecordingClip.ended_at < cutoff)
          .distinct()
          .all()
    )]
    pruned = 0
    for window_id in candidates:
        unsafe = (db.query(RecordingClip.id)
                    .filter(RecordingClip.window_id == window_id,
                            or_(RecordingClip.status != "completed",
                                RecordingClip.ended_at.is_(None),
                                RecordingClip.ended_at >= cutoff))
                    .first())
        if not unsafe and _delete_window(db, window_id):
            pruned += 1
    return pruned


@contextmanager
def _recorder_job_lock(filename: str) -> Iterator[bool]:
    """Try to own a recorder job for its full run on the shared mount."""
    lock = FileLock(Path(settings.recordings_dir) / filename)
    try:
        lock.acquire(blocking=False)
    except Timeout:
        yield False
        return
    try:
        yield True
    finally:
        lock.release()


@celery_app.task(name="recorder.tick", ignore_result=True)
def tick() -> None:
    """Every 60s: drive window start/stop/finalise off the EAT wall clock."""
    if not bool(getattr(settings, "recording_enabled", True)):
        return
    with _recorder_job_lock(".recorder-tick.lock") as acquired:
        if acquired:
            _run_tick(_redis())


def _run_tick(r) -> None:
    from app.database import SessionLocal

    now_eat = _eat_now()
    win = _current_window(now_eat)
    prev = r.get(_CURRENT_WINDOW_KEY)

    # A configuration gap → ensure everything is stopped + finalised.
    if win is None:
        if prev:
            _stop_all(r)
            with SessionLocal() as db:
                _close_window(db, prev)
            r.delete(_CURRENT_WINDOW_KEY)
        with SessionLocal() as db:
            _publish_recording_health(db, r, None)
        return

    window_id, seconds, wstart = win
    if prev == window_id:
        remaining = int((wstart.timestamp() + seconds) - now_eat.timestamp())
        with SessionLocal() as db:
            if remaining > 30:
                # A restart can leave the window marker but kill its recorders.
                # Missing PID keys can also leave healthy writers in the same window.
                if _any_recording_alive(r) or _current_window_writing_camera_ids(db, window_id):
                    previous_window_id = None
                    window_age = now_eat.timestamp() - wstart.timestamp()
                    if 0 <= window_age < _ROLLOVER_PROOF_GRACE_SECONDS:
                        previous = _current_window(wstart - timedelta(seconds=1))
                        previous_window_id = previous[0] if previous is not None else None
                    _repair_missing_recordings(
                        db, r, window_id, remaining, previous_window_id=previous_window_id,
                    )
                else:
                    _stop_all(r)
                    # Close stale files before adding continuation rows.
                    _close_window(db, window_id, ended_at=datetime.now(timezone.utc))
                    started = _start_window(db, r, window_id, remaining, recovering=True)
                    if started:
                        log.warning("recorder: launched %d mid-window recovery attempts for %s "
                                    "(%ds remaining)", started, window_id, remaining)
            _publish_recording_health(db, r, window_id)
        return
    # Transition: stop + retain the previous source window, start the new one.
    _stop_all(r)
    with SessionLocal() as db:
        if prev:
            _close_window(db, prev)
        _start_window(db, r, window_id, seconds)
        _publish_recording_health(db, r, window_id)
    r.set(_CURRENT_WINDOW_KEY, window_id, ex=_tracking_ttl(seconds))


# ── Alert clip extraction ─────────────────────────────────────────────────


def _extract_one(db, alert, ev, clip, ev_ts) -> bool:
    """Cut + re-encode ONE alert clip from `clip` and stamp
    extra.alert_clip_path. Shared by the fast-path join pass and the
    24h shop_open_close backfill pass. Returns True on success.

    Standardised 30s clip (10s before + 20s after) for most types;
    shop_open_close gets the 60s "Yaya 9:13" clip — 45s of approach +
    15s of the door opening. RE-ENCODED (libx264+aac+faststart), not
    stream-copied: the window recordings are fragmented mp4, which
    HTML5 <video> can't play directly."""
    source = _covering_recording_source(clip, ev_ts)
    if source is None or not _clip_source_matches_event(db, ev, clip):
        log.warning(
            "recorder: rejected unbound evidence alert=%s cam=%s src_cam=%s",
            alert.id, ev.camera_id, getattr(clip, "camera_id", None),
        )
        return False
    if (ev.detection_type or "") == "shop_open_close":
        pre_buffer, post_buffer = 45, 15      # approach + door opening
    else:
        pre_buffer, post_buffer = 10, 20
    event_at = _as_utc(ev_ts)
    if datetime.now(timezone.utc) < event_at + timedelta(seconds=post_buffer):
        return False
    dur = pre_buffer + post_buffer
    event_offset = (event_at - _as_utc(clip.started_at)).total_seconds()
    offset = max(0, int(event_offset) - pre_buffer)
    event_position = event_offset - offset
    post_window_duration = min(dur, event_position + post_buffer)
    out = _alert_clips_root() / f"{alert.id}.mp4"
    try:
        # Keep failed and in-flight encodes away from the published path.
        with TemporaryDirectory(
            dir=out.parent, prefix=f".{alert.id}-", ignore_cleanup_errors=True,
        ) as staging_dir:
            staged = Path(staging_dir) / out.name
            cmd = ["ffmpeg", "-nostdin", "-loglevel", "error", "-nostats",
                   "-progress", "pipe:1", "-y", "-ss", str(offset), "-i", str(source),
                   "-t", str(dur),
                   "-c:v", "libx264", "-preset", "veryfast",
                   "-c:a", "aac",
                   "-movflags", "+faststart", str(staged)]
            res = subprocess.run(cmd, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, timeout=180)
            if res.returncode != 0 or staged.stat().st_size == 0:
                return False
            # A successful audio-only encode can still produce a nonempty MP4.
            frame_count = next(
                (line.removeprefix(b"frame=").strip()
                 for line in reversed(res.stdout.splitlines())
                 if line.startswith(b"frame=")),
                b"",
            )
            if not frame_count.isdigit() or int(frame_count) == 0:
                log.warning("recorder: clip encode produced no verified video frames alert=%s", alert.id)
                return False
            video_duration = encoded_video_duration_seconds(staged)
            if video_duration is None or video_duration <= event_position:
                return False
            # An open fragmented recording may need another write before the
            # post-event footage can be encoded. Allow one second for rounding.
            if clip.ended_at is None and video_duration + 1 < post_window_duration:
                return False
            digest = evidence_sha256(staged)
            staged.replace(out)
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("recorder: clip extract failed alert=%s: %s", alert.id, type(exc).__name__)
        return False

    ev.extra = {
        **(ev.extra or {}),
        "alert_clip_path": str(out),
        "alert_clip_source_camera_id": int(clip.camera_id),
        "alert_clip_source_recording_id": int(clip.id),
        "alert_clip_event_timestamp": _as_utc(ev_ts).isoformat(),
        "alert_clip_offset_seconds": offset,
        "alert_clip_sha256": digest,
    }
    if bool(getattr(settings, "incident_foundations_enabled", False)):
        try:
            from app.services.incident_foundations import (
                sync_evidence_manifest,
            )
            sync_evidence_manifest(db, alert, ev)
        except Exception as e:
            log.warning(
                "recorder: evidence-manifest sync failed alert=%s: %s",
                alert.id, e,
            )
    db.commit()
    log.info("recorder: extracted clip alert=%s cam=%s src_cam=%s dur=%ds",
             alert.id, ev.camera_id, clip.camera_id, dur)
    return True


def _missing_alert_clip_path():
    from app.models import DetectionEvent

    path = DetectionEvent.extra["alert_clip_path"].as_string()
    return or_(path.is_(None), path == "")


def _alert_clip_retention_cutoff() -> datetime:
    hours = int(getattr(settings, "recording_alert_clip_retention_hours", 48))
    return datetime.now(timezone.utc) - timedelta(hours=hours)


def _alert_clip_retention_expired(cutoff: datetime):
    from app.models import Alert

    return and_(
        Alert.created_at < cutoff,
        or_(Alert.status.in_(("dismissed", "resolved")), Alert.resolved_at.is_not(None)),
    )


def _pending_alert_clip_rows(db, since: datetime, *, limit: int = 1000):
    """Select a covering source per alert before filling spare slots with fallbacks."""
    from app.models import Alert, DetectionEvent, RecordingClip

    if limit <= 0:
        return []
    candidates = (
        select(Alert, DetectionEvent, RecordingClip)
        .select_from(Alert)
        .join(DetectionEvent, DetectionEvent.id == Alert.event_id)
        .join(RecordingClip, RecordingClip.camera_id == DetectionEvent.camera_id)
        .where(
            Alert.created_at >= since,
            DetectionEvent.detection_type != "camera_offline",
            _source_recording_at(DetectionEvent.timestamp),
            _missing_alert_clip_path(),
            ~_alert_clip_retention_expired(_alert_clip_retention_cutoff()),
        )
        .order_by(Alert.created_at, Alert.id, RecordingClip.started_at.desc(), RecordingClip.id.desc())
        .execution_options(yield_per=100)
    )
    # Legacy rows may have no stored size, and files can disappear after
    # finalization. Close the cursor before extraction commits any changes.
    primary_rows = []
    fallback_rows = []
    with closing(db.execute(candidates)) as rows:
        for _, alert_rows in groupby(rows, key=lambda row: row[0].id):
            eligible = (
                row for row in alert_rows
                if (event_at := clip_event_time(row[1])) is not None
                and _covering_recording_source(row[2], event_at) is not None
            )
            primary = next(eligible, None)
            if primary is None:
                continue
            primary_rows.append(primary)
            if len(primary_rows) == limit:
                break
            fallback = next(eligible, None)
            if fallback is not None:
                fallback_rows.append(fallback)
    return primary_rows + fallback_rows[:limit - len(primary_rows)]


def _pending_open_close_clip_rows(db, since: datetime, *, limit: int = 200):
    """Find opening alerts needing clips even without an anchor recording."""
    from app.models import Alert, DetectionEvent

    return (db.query(Alert, DetectionEvent)
              .join(DetectionEvent, DetectionEvent.id == Alert.event_id)
              .filter(Alert.created_at >= since,
                      DetectionEvent.detection_type == "shop_open_close",
                      _missing_alert_clip_path(),
                      ~_alert_clip_retention_expired(_alert_clip_retention_cutoff()))
              .order_by(Alert.created_at.desc(), Alert.id.desc())
              .limit(limit)
              .all())


@celery_app.task(name="recorder.extract_pending_clips", ignore_result=True)
def extract_pending_clips() -> None:
    """Every 60s: recover alert clips while their source recording exists.

    The recording_clips table is the single source of truth — there is NO
    clip_pending flag and no dependency on the Redis window marker: we join
    alerts to active or retained completed recordings that cover the alert.
    The lookback matches source retention, so a brief extractor outage does
    not permanently discard incident evidence. Works for ALL detection types.
    Idempotent via the alert_clip_path guard."""
    if not bool(getattr(settings, "recording_enabled", True)):
        return
    # Lock before selecting candidates and hold through their publication.
    # A second extractor could otherwise overwrite a clip with a different hash.
    with _recorder_job_lock(".recorder-clip-extractor.lock") as acquired:
        if acquired:
            _recover_pending_clips()


def _recover_pending_clips() -> None:
    from app.database import SessionLocal
    recovery_hours = int(getattr(settings, "recording_source_retention_hours", 8))
    since = datetime.now(timezone.utc) - timedelta(hours=max(1, recovery_hours))
    _alert_clips_root().mkdir(parents=True, exist_ok=True)

    with SessionLocal() as db:
        rows = _pending_alert_clip_rows(db, since)
        seen: set[int] = set()
        attempted_sources: dict[int, set[int]] = {}
        for alert, ev, clip in rows:
            tried = attempted_sources.get(alert.id)
            if alert.id in seen or (tried and len(tried) >= 2):
                continue
            if (ev.extra or {}).get("alert_clip_path"):
                seen.add(alert.id)
                continue
            ev_ts = clip_event_time(ev)
            if ev_ts is None or not _recording_covers_event(clip, ev_ts):
                continue
            # Prefer doorway footage for opening and closing events.
            # A failed entrance extraction still leaves the event camera available.
            sources = (clip,)
            if (ev.detection_type or "") == "shop_open_close":
                entrance = _entrance_clip_for(db, ev, ev_ts)
                if (entrance is not None and entrance.file_path
                        and Path(entrance.file_path).exists()):
                    sources = (entrance, clip)
            tried = attempted_sources.setdefault(alert.id, set())
            for source in sources:
                if len(tried) >= 2:
                    break
                if source.id in tried:
                    continue
                tried.add(source.id)
                if _extract_one(db, alert, ev, source, ev_ts):
                    seen.add(alert.id)
                    break

        # ── PASS 2: shop_open_close backfill (last 24h) ─────────────────
        # THE FIX (Aug 2026) for beat-created store-open alerts with no
        # clips: the inner JOIN above requires the alert's OWN camera to
        # have a recording row, so alerts anchored on non-recorded
        # cameras (occupancy anchors, ffmpeg spawn failures) never
        # reached the loop — and the entrance-preference swap inside it
        # never ran for exactly the alerts that needed it. The 10-min
        # `since` also aged out anything that missed one cycle. This
        # pass selects the ALERTS first (24h window, no clip yet, no
        # camera-join precondition), then resolves the best clip per
        # alert: entrance camera first, the event's own camera second.
        # Bounded (limit 200) + idempotent via the alert_clip_path guard.
        day_ago = datetime.now(timezone.utc) - timedelta(hours=24)
        for alert, ev in _pending_open_close_clip_rows(db, day_ago):
            if (alert.id in seen or alert.id in attempted_sources
                    or (ev.extra or {}).get("alert_clip_path")):
                continue
            seen.add(alert.id)
            ev_ts = clip_event_time(ev)
            if ev_ts is None:
                continue
            entrance = _entrance_clip_for(db, ev, ev_ts)
            if (_recording_covers_event(entrance, ev_ts)
                    and _extract_one(db, alert, ev, entrance, ev_ts)):
                continue
            if not ev.camera_id:
                continue
            clip = _first_covering_recording(db, (ev.camera_id,), ev_ts)
            if clip is not None:
                _extract_one(db, alert, ev, clip, ev_ts)


@celery_app.task(name="recorder.prune_source_recordings", ignore_result=True)
def prune_source_recordings() -> None:
    """Hourly: remove expired source windows after recovery has had time."""
    if not bool(getattr(settings, "recording_enabled", True)):
        return
    from app.database import SessionLocal
    with SessionLocal() as db:
        pruned = _prune_expired_source_windows(db)
    if pruned:
        log.info("recorder: pruned %d expired source windows", pruned)


@celery_app.task(name="recorder.prune_alert_clips", ignore_result=True)
def prune_alert_clips() -> None:
    """Delete alert clips older than the retention window (default 48h) and
    clear their extra path.

    Unresolved or escalated evidence is never pruned merely because it aged
    past the normal window. Dismissed false alerts and explicitly resolved
    incidents are terminal and can follow the standard retention policy.
    """
    from app.database import SessionLocal
    from app.services.incident_foundations import sync_evidence_manifest
    cutoff = _alert_clip_retention_cutoff()
    cleared = 0
    failed = 0
    with SessionLocal() as db:
        rows = _prunable_alert_clip_rows(db, cutoff)
        for alert, ev in rows:
            stored_path = (ev.extra or {}).get("alert_clip_path")
            if not stored_path:
                continue
            path = resolve_alert_clip_path(
                stored_path, alert_id=alert.id, recordings_dir=settings.recordings_dir,
            )
            if path is None:
                failed += 1
                continue
            try:
                path.unlink(missing_ok=True)
            except OSError:
                # Keep the retention reference so a later run can retry.
                failed += 1
                continue
            provenance_keys = {
                "alert_clip_path", "alert_clip_source_camera_id",
                "alert_clip_source_recording_id", "alert_clip_event_timestamp",
                "alert_clip_offset_seconds", "alert_clip_sha256",
            }
            ev.extra = {k: v for k, v in (ev.extra or {}).items()
                        if k not in provenance_keys}
            sync_evidence_manifest(db, alert, ev)
            cleared += 1
        if cleared:
            db.commit()
            log.info("recorder: pruned %d alert clips", cleared)
    if failed:
        log.warning("recorder: alert clip removal failed for %d retention candidate(s)", failed)


def _prunable_alert_clip_rows(db, cutoff: datetime):
    """Return only terminal alerts whose normal evidence retention expired."""
    from app.models import Alert, DetectionEvent
    return (db.query(Alert, DetectionEvent)
              .join(DetectionEvent, DetectionEvent.id == Alert.event_id)
              .filter(_alert_clip_retention_expired(cutoff))
              .all())


@celery_app.task(name="recorder.backfill_evidence_hashes", ignore_result=True)
def backfill_evidence_hashes() -> None:
    """Bounded legacy evidence verification; never touches inference."""
    from app.database import SessionLocal
    from app.services.incident_foundations import (
        backfill_evidence_hashes as backfill_batch,
    )
    with SessionLocal() as db:
        result = backfill_batch(db, limit=100)
        db.commit()
    if result["processed"]:
        log.info("recorder: legacy evidence verification %s", result)


# ── Storage health ─────────────────────────────────────────────────────────
def _dir_size_bytes(p: Path) -> int:
    total = 0
    if not p.exists():
        return 0
    for f in p.rglob("*"):
        try: total += f.stat().st_size
        except Exception: pass
    return total


@celery_app.task(name="recorder.storage_health_check", ignore_result=True)
def storage_health_check() -> None:
    """Every 30min: warn/urgent-alert on recording-storage usage."""
    used_gb = _dir_size_bytes(_clips_root()) / 1024**3
    used_gb += _dir_size_bytes(_alert_clips_root()) / 1024**3
    warn = int(getattr(settings, "recording_max_used_gb_warning", 550))
    crit = int(getattr(settings, "recording_max_used_gb_critical", 580))
    r = _redis()
    if used_gb >= crit:
        _storage_alert(r, "URGENT", f"Recording storage critical: {used_gb:.0f} GB used (>{crit} GB)")
    elif used_gb >= warn:
        _storage_alert(r, "WARNING", f"Recording storage high: {used_gb:.0f} GB used (>{warn} GB)")
    else:
        log.info("recorder: storage healthy — %.0f GB used", used_gb)


def _storage_alert(r, level: str, body: str) -> None:
    """Dedup one storage alert per level per hour → ops channel + log."""
    key = f"vg:recording:storage_alert:{level}"
    try:
        if r.get(key):
            return
        r.set(key, "1", ex=3600)
    except Exception:
        pass
    try:
        from app.tasks.alerting import _dashboard_recipients
        from app.tasks.briefings import _send_whatsapp
        _send_whatsapp(_dashboard_recipients(), f"[VivoGuard recorder] {level}: {body}")
    except Exception:
        pass
    log.warning("recorder storage %s: %s", level, body)
