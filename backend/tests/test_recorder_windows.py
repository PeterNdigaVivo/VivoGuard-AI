"""Recorder coverage and evidence retention."""
import io
import json
import os
import signal
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.database import Base
from app.models import Camera, DetectionEvent, RecordingClip, Zone
from app.services.incident_foundations import clip_eligibility
from app.tasks import recorder
from app.tasks.recorder import (
    _classify_ffmpeg_exit,
    _close_stale_camera_recordings, _close_window, _current_window,
    _owned_recorder_outputs, _pid_is_ffmpeg, _prune_expired_source_windows,
    _recording_health_snapshot,
    _recording_output_has_data, _recording_path, _repair_missing_recordings,
    _start_camera, _stop_all, _stop_tracked_camera_recorder,
    _tracking_ttl, _watch_recorder_exit,
)


EAT = ZoneInfo("Africa/Nairobi")


def _at(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 8, 21, hour, minute, tzinfo=EAT)


def test_recorder_has_no_daily_coverage_gap() -> None:
    assert all(_current_window(_at(hour, 30)) is not None for hour in range(24))


def test_tracking_ttl_outlives_longest_recording_window() -> None:
    seven_hours = 7 * 60 * 60

    assert _tracking_ttl(seven_hours) == seven_hours + 10 * 60
    assert _tracking_ttl(seven_hours) > 6 * 60 * 60


@pytest.mark.parametrize(("saved_transport", "expected_flag"), [
    ("tcp", "tcp"), ("http", "http"), ("udp", "udp"),
    (None, "tcp"), ("legacy-invalid", "tcp"),
])
def test_started_camera_uses_saved_transport_and_tracks_full_runtime(
    monkeypatch, tmp_path, saved_transport, expected_flag,
) -> None:
    writes = []

    class _Redis:
        def set(self, key, value, **kwargs):
            writes.append((key, json.loads(value), kwargs))
            return True

        def delete(self, _key):
            pass

    class _Db:
        def add(self, row):
            self.started_at = row.started_at

    monkeypatch.setattr(
        "app.tasks.recorder._substream_url", lambda _cam: "rtsp://redacted",
    )
    monkeypatch.setattr("app.tasks.recorder._clips_root", lambda: tmp_path)
    spawn = Mock(return_value=SimpleNamespace(pid=321))
    monkeypatch.setattr("app.tasks.recorder.subprocess.Popen", spawn)
    monkeypatch.setattr("app.tasks.recorder._start_exit_watcher", lambda *_args: None)

    seconds = 7 * 60 * 60
    camera = SimpleNamespace(id=7, store_id=3, rtsp_transport=saved_transport)
    db = _Db()
    assert _start_camera(db, _Redis(), camera, "window", seconds)
    args = spawn.call_args.args[0]
    assert args[args.index("-rtsp_transport") + 1] == expected_flag
    assert args[args.index("-i") - 2 : args.index("-i")] == ["-timeout", "30000000"]
    assert args[-2] == "-n"
    output = Path(args[-1])
    assert output.parent == tmp_path / "window" / "3"
    assert output.name.startswith("7_")
    assert output.suffix == ".mp4"
    assert writes == [(
        "vg:recording:pid:7",
        {"pid": 321, "window_id": "window", "path": str(output),
         "started_at": db.started_at.timestamp()},
        {"ex": seconds + 10 * 60},
    )]


def test_window_sources_use_each_ffmpeg_launch_time(monkeypatch, tmp_path):
    first_launch = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
    second_launch = first_launch + timedelta(seconds=5)
    transaction_start = first_launch - timedelta(seconds=4)
    cameras = [SimpleNamespace(id=7, store_id=3), SimpleNamespace(id=8, store_id=3)]
    db = Mock()
    redis = Mock()
    clock = Mock(wraps=datetime)
    clock.now.side_effect = [first_launch, second_launch]
    spawn_times = []

    def spawn(argv, **_kwargs):
        spawn_times.append(clock.now.call_count)
        output = Path(argv[-1])
        output.write_bytes(b"synthetic source media")
        os.utime(output, (second_launch.timestamp(), second_launch.timestamp()))
        return SimpleNamespace(pid=320 + len(spawn_times))

    monkeypatch.setattr(recorder, "datetime", clock)
    monkeypatch.setattr(recorder, "_clips_root", lambda: tmp_path)
    monkeypatch.setattr(recorder, "_key_cameras", lambda _db: cameras)
    monkeypatch.setattr(recorder, "_substream_url", lambda _camera: "rtsp://camera.invalid/stream")
    monkeypatch.setattr(recorder.subprocess, "Popen", spawn)
    monkeypatch.setattr(recorder, "_start_exit_watcher", Mock())

    assert recorder._start_window(db, redis, "window", 600) == 2

    first, second = [call.args[0] for call in db.add.call_args_list]
    assert (first.started_at, second.started_at) == (first_launch, second_launch)
    assert spawn_times == [1, 2]
    assert not recorder._recording_covers_event(first, transaction_start)
    between_launches = first_launch + timedelta(seconds=2)
    assert recorder._recording_covers_event(first, between_launches)
    assert not recorder._recording_covers_event(second, between_launches)
    db.commit.assert_called_once_with()


@pytest.mark.parametrize("failure", [False, RuntimeError("private tracking error")])
def test_unregistered_recorder_is_stopped_and_reaped(monkeypatch, tmp_path, caplog, failure):
    redis = Mock()
    if isinstance(failure, Exception):
        redis.set.side_effect = failure
    else:
        redis.set.return_value = failure
    db = Mock()
    proc = Mock(pid=321)
    watcher = Mock()
    monkeypatch.setattr(recorder, "_substream_url", lambda _camera: "rtsp://camera.example/stream")
    monkeypatch.setattr(recorder, "_clips_root", lambda: tmp_path)
    monkeypatch.setattr(recorder.subprocess, "Popen", lambda *_args, **_kwargs: proc)
    monkeypatch.setattr(recorder, "_start_exit_watcher", watcher)

    assert not _start_camera(db, redis, SimpleNamespace(id=7, store_id=3), "window", 600)

    proc.kill.assert_called_once_with()
    watcher.assert_called_once_with(proc, 7, None)
    db.add.assert_not_called()
    redis.delete.assert_not_called()
    assert "could not register newly spawned source" in caplog.text
    assert "private tracking error" not in caplog.text


def test_window_start_continues_when_one_store_output_path_is_blocked(
    monkeypatch, tmp_path, caplog,
) -> None:
    blocked_dir = tmp_path / "window" / "3"
    blocked_dir.parent.mkdir()
    blocked_dir.write_text("existing data", encoding="utf-8")
    cameras = [SimpleNamespace(id=7, store_id=3), SimpleNamespace(id=8, store_id=4)]
    redis = Mock()
    db = Mock()
    proc = Mock(pid=321)
    spawn = Mock(return_value=proc)
    watcher = Mock()
    monkeypatch.setattr(recorder, "_clips_root", lambda: tmp_path)
    monkeypatch.setattr(recorder, "_key_cameras", lambda _db: cameras)
    monkeypatch.setattr(recorder, "_substream_url", lambda _camera: "rtsp://redacted")
    monkeypatch.setattr(recorder.subprocess, "Popen", spawn)
    monkeypatch.setattr(recorder, "_start_exit_watcher", watcher)

    assert recorder._start_window(db, redis, "window", 600) == 1

    assert spawn.call_count == 1
    output = Path(spawn.call_args.args[0][-1])
    assert output.parent == tmp_path / "window" / "4"
    assert output.name.startswith("8_")
    tracked_attempt = redis.set.call_args_list[1].args[1]
    watcher.assert_called_once_with(proc, 8, redis, tracked_attempt)
    assert db.add.call_args.args[0].camera_id == 8
    db.commit.assert_called_once_with()
    assert redis.set.call_args_list[0].args == (
        "vg:recording:failure:7", "output_path_unavailable",
    )
    assert blocked_dir.read_text(encoding="utf-8") == "existing data"
    assert str(tmp_path) not in caplog.text


@pytest.mark.parametrize(("phase", "reason"), [
    ("missing_host", "source_configuration_unavailable"),
    ("build_url", "source_configuration_unavailable"),
    ("spawn", "ffmpeg_spawn_failed"),
])
def test_recorder_launch_failure_persists_only_safe_reason(
    monkeypatch, tmp_path, caplog, phase, reason,
):
    marker = "synthetic-private-rtsp-input"
    url = f"rtsp://{marker}@camera.invalid/stream"
    camera = SimpleNamespace(
        id=7, store_id=3, host=None if phase == "missing_host" else "camera.invalid",
        password_encrypted="", brand="generic", rtsp_port=554, username=None,
        channel_number=1, rtsp_url_override=url,
    )
    spawn = Mock(side_effect=OSError(url))
    monkeypatch.setattr(recorder.subprocess, "Popen", spawn)
    monkeypatch.setattr(recorder, "_clips_root", lambda: tmp_path)
    if phase == "build_url":
        monkeypatch.setattr("app.utils.network.build_rtsp_url", Mock(side_effect=ValueError(url)))
    db, redis = Mock(), Mock()

    assert not _start_camera(db, redis, camera, "window", 600)

    redis.set.assert_called_once_with("vg:recording:failure:7", reason, ex=24 * 3600)
    db.add.assert_not_called()
    assert spawn.call_count == (1 if phase == "spawn" else 0)
    assert reason in recorder._RECORDER_FAILURE_REASONS
    assert marker not in caplog.text


def test_recorder_reap_failure_omits_exception_details(caplog):
    marker = "synthetic-private-rtsp-input"
    proc = Mock()
    proc.communicate.side_effect = OSError(f"ffmpeg failed for rtsp://{marker}@camera.invalid")
    redis = Mock()

    _watch_recorder_exit(proc, 7, redis, "active-tracking")

    redis.eval.assert_not_called()
    assert "could not reap ffmpeg" in caplog.text
    assert marker not in caplog.text


def test_ffmpeg_exit_reason_never_contains_rtsp_credentials() -> None:
    stderr = (
        b"[rtsp] method DESCRIBE failed: 401 Unauthorized\n"
        b"rtsp://operator:super-secret@camera.internal/Streaming/Channels/102"
    )

    assert _classify_ffmpeg_exit(stderr) == "authentication_failed"


def test_ffmpeg_exit_reason_classifies_connection_limit() -> None:
    assert _classify_ffmpeg_exit(b"RTSP/1.0 453 Not Enough Bandwidth") == (
        "connection_limit"
    )


@pytest.mark.parametrize(("stderr", "returncode", "reason"), [
    (
        b"[mp4] Could not find tag for codec pcm_mulaw in stream #1, "
        b"codec not currently supported in container\n"
        b"Could not write header: Invalid argument",
        234,
        "unsupported_output_codec",
    ),
    (b"", 234, "ffmpeg_einval"),
    (
        b"[in#0 @ 0x123] Error opening input: Invalid argument\n"
        b"Error opening input file rtsp://operator:example-secret@camera.invalid/\n"
        b"Error opening input files: Invalid argument\n",
        234,
        "ffmpeg_input_einval",
    ),
    (
        b"Error opening input files: Invalid argument\n",
        1,
        "ffmpeg_input_einval",
    ),
    (
        b"Error opening output files: Invalid argument",
        1,
        "ffmpeg_output_einval",
    ),
    (
        b"[out#0/mp4 @ 0x123] Could not write header "
        b"(incorrect codec parameters ?): Invalid argument\n",
        234,
        "ffmpeg_output_einval",
    ),
    (b"Error initializing filters: Invalid argument", 1, "ffmpeg_einval"),
    (
        b"[rtsp] method DESCRIBE failed: 401 Unauthorized\n"
        b"Error opening input files: Invalid argument",
        234,
        "authentication_failed",
    ),
    (b"RTSP/1.0 401 Unauthorized", 234, "authentication_failed"),
    (b"Unexpected failure", 1, "unclassified"),
])
def test_ffmpeg_exit_preserves_specific_reason_before_errno_fallback(
    stderr, returncode, reason,
):
    assert _classify_ffmpeg_exit(stderr, returncode=returncode) == reason


@pytest.mark.parametrize(("detail", "reason"), [
    (b"", "ffmpeg_einval"),
    (b"Error opening input files: Invalid argument\n", "ffmpeg_input_einval"),
    (b"Error opening output files: Invalid argument\n", "ffmpeg_output_einval"),
])
def test_recorder_watcher_reports_einval_without_persisting_stderr(caplog, detail, reason):
    redis = Mock()
    proc = SimpleNamespace(
        returncode=234,
        communicate=lambda: (b"", b"rtsp://operator:example-secret@camera.invalid/\n" + detail),
    )

    _watch_recorder_exit(proc, camera_id=7, r=redis, tracking="attempt")

    redis.eval.assert_called_once_with(
        recorder._RECORD_CURRENT_EXIT_LUA, 2,
        "vg:recording:pid:7", "vg:recording:failure:7",
        "attempt", reason, 24 * 3600,
    )
    redis.set.assert_not_called()
    assert f"reason={reason}" in caplog.text
    assert "example-secret" not in caplog.text
    assert "camera.invalid" not in caplog.text


def test_ffmpeg_exit_log_never_exposes_rtsp_credentials(caplog) -> None:
    proc = SimpleNamespace(
        returncode=1,
        communicate=lambda: (
            b"",
            b"rtsp://operator:super-secret@camera.internal failed: "
            b"401 Unauthorized",
        ),
    )

    _watch_recorder_exit(proc, camera_id=7)

    assert "reason=authentication_failed" in caplog.text
    assert "super-secret" not in caplog.text
    assert "camera.internal" not in caplog.text


@pytest.mark.parametrize("replacement", [False, True])
def test_ffmpeg_exit_only_updates_failure_for_current_attempt(replacement) -> None:
    old_tracking = '{"pid":42,"path":"old.mp4"}'
    new_tracking = '{"pid":42,"path":"new.mp4"}'
    pid_key = "vg:recording:pid:7"
    failure_key = "vg:recording:failure:7"
    values = {pid_key: old_tracking}

    def finish():
        if replacement:
            values[pid_key] = new_tracking
            values[failure_key] = "connection_limit"
        return b"", b"rtsp://operator:super-secret@camera.internal failed: 401 Unauthorized"

    def eval_script(script, numkeys, attempt_key, reason_key, tracking, reason, ttl):
        assert script == recorder._RECORD_CURRENT_EXIT_LUA
        assert numkeys == 2
        assert ttl == 24 * 3600
        if values.get(attempt_key) != tracking:
            return 0
        values[reason_key] = reason
        return 1

    redis = Mock()
    redis.eval.side_effect = eval_script
    proc = SimpleNamespace(returncode=1, communicate=finish)

    _watch_recorder_exit(proc, camera_id=7, r=redis, tracking=old_tracking)

    assert values[failure_key] == ("connection_limit" if replacement else "authentication_failed")
    redis.set.assert_not_called()


def test_owned_recorder_output_discovery_excludes_alert_extractors(
    monkeypatch, tmp_path,
) -> None:
    proc = tmp_path / "proc"
    source = proc / "101"
    extract = proc / "202"
    unrelated = proc / "303"
    for directory in (source, extract, unrelated):
        directory.mkdir(parents=True)
    (source / "cmdline").write_bytes(
        b"ffmpeg\0-i\0rtsp://redacted\0-c\0copy\0-movflags\0"
        b"+frag_keyframe+empty_moov\0/source.mp4\0"
    )
    (extract / "cmdline").write_bytes(
        b"ffmpeg\0-i\0/source.mp4\0-c:v\0libx264\0-movflags\0"
        b"+faststart\0/alert.mp4\0"
    )
    (unrelated / "cmdline").write_bytes(b"sleep\060\0")
    monkeypatch.setattr("app.tasks.recorder.Path", lambda value: (
        proc if value == "/proc" else Path(value)
    ))

    assert _owned_recorder_outputs() == {101: "/source.mp4"}


def test_pid_check_excludes_alert_clip_ffmpeg(monkeypatch) -> None:
    source = (
        b"/usr/bin/ffmpeg\0-i\0rtsp://redacted\0-c\0copy\0-movflags\0"
        b"+frag_keyframe+empty_moov\0/source.mp4\0"
    )
    alert_clip = (
        b"/usr/bin/ffmpeg\0-i\0/source.mp4\0-c:v\0libx264\0"
        b"-movflags\0+faststart\0/alert.mp4\0"
    )
    payload = source

    def _open(_path, _mode):
        return io.BytesIO(payload)

    monkeypatch.setattr("builtins.open", _open)
    assert _pid_is_ffmpeg(101)

    payload = alert_clip
    assert not _pid_is_ffmpeg(202)


@pytest.mark.parametrize("tracked", [False, True])
@pytest.mark.parametrize("reused_output", ["/source.mp4", "/replacement.mp4", None])
def test_stop_all_rechecks_attempt_after_grace(monkeypatch, tracked, reused_output) -> None:
    signals = []
    output = "/source.mp4"
    tracked_key = "vg:recording:pid:101"
    redis = Mock()
    redis.scan_iter.return_value = iter([tracked_key] if tracked else [])
    redis.get.return_value = json.dumps({"pid": 101, "path": output})
    discovered = {} if tracked else {101: output}

    def finish_grace(seconds):
        nonlocal output
        assert seconds == 3
        output = reused_output

    monkeypatch.setattr(recorder, "_owned_recorder_outputs", lambda: discovered)
    monkeypatch.setattr(recorder, "_source_recorder_output", lambda _pid: output)
    monkeypatch.setattr(recorder.os, "kill", lambda pid, sig: signals.append((pid, sig)))
    monkeypatch.setattr(recorder.signal, "SIGKILL", 9, raising=False)
    monkeypatch.setattr(recorder.time, "sleep", finish_grace)

    _stop_all(redis)

    assert signals[0] == (101, signal.SIGTERM)
    assert signals[1:] == ([(101, 9)] if reused_output == "/source.mp4" else [])
    if tracked:
        redis.delete.assert_called_once_with(tracked_key)
    else:
        redis.delete.assert_not_called()


def test_after_hours_windows_are_bounded_and_date_stamped() -> None:
    midnight = _current_window(_at(3, 22))
    evening = _current_window(_at(23, 59))
    assert midnight is not None and midnight[:2] == ("20260821_0000", 25200)
    assert evening is not None and evening[:2] == ("20260821_2000", 14400)


def test_recording_attempts_have_distinct_paths_before_files_exist(tmp_path) -> None:
    first = _recording_path(tmp_path, 7)
    second = _recording_path(tmp_path, 7)

    assert first != second
    assert not first.exists()
    assert not second.exists()


def test_restart_uses_continuation_path_without_truncating_source(tmp_path) -> None:
    original = tmp_path / "7.mp4"
    original.write_bytes(b"pre-restart evidence")

    continuation = _recording_path(tmp_path, 7)

    assert continuation != original
    assert continuation.name.startswith("7_")
    assert continuation.suffix == ".mp4"
    assert original.read_bytes() == b"pre-restart evidence"


def _session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def test_window_start_skips_removed_cameras_until_restored(monkeypatch) -> None:
    started = Mock(return_value=True)
    monkeypatch.setattr(recorder, "_start_camera", started)
    queue = Mock()

    with _session() as db:
        retained = Camera(
            name="Retained", brand="generic", connection_type="nvr_channel",
            host="retained.invalid", ai_enabled=False,
        )
        removed = Camera(
            name="Removed", brand="generic", connection_type="nvr_channel",
            host="removed.invalid", ai_enabled=False, is_deleted=True,
        )
        db.add_all([retained, removed])
        db.flush()
        db.add_all([
            Zone(
                camera_id=camera.id, name="Synthetic entrance",
                polygon_coords_json=[], detection_types_json=["entry_exit"],
            )
            for camera in (retained, removed)
        ])
        db.commit()

        assert recorder._start_window(db, queue, "current", 600) == 1
        started.assert_called_once_with(db, queue, retained, "current", 600)

        removed.is_deleted = False
        db.commit()
        started.reset_mock()

        assert recorder._start_window(db, queue, "next", 600) == 2
        assert {call.args[2].id for call in started.call_args_list} == {retained.id, removed.id}


class _RecorderHealthRedis:
    def __init__(self):
        self.values = {
            "vg:recording:pid:1": json.dumps({
                "pid": 101, "window_id": "current", "path": "/clips/1.mp4",
            }),
            "vg:recording:pid:2": json.dumps({
                "pid": 102, "window_id": "current", "path": "/clips/2.mp4",
            }),
            "vg:recording:pid:3": json.dumps({
                "pid": 103, "window_id": "previous", "path": "/clips/3.mp4",
            }),
            "vg:recording:pid:99": json.dumps({
                "pid": 199, "window_id": "current", "path": "/clips/99.mp4",
            }),
        }

    def scan_iter(self, *, match: str, count: int):
        assert match == "vg:recording:pid:*"
        assert count == 200
        return iter(self.values)

    def get(self, key: str):
        if key.startswith("vg:health:") and key not in self.values:
            camera_id = int(key.rsplit(":", 1)[-1])
            return json.dumps({"camera_id": camera_id, "last_frame_at": recorder.time.time()})
        return self.values.get(key)

    def exists(self, key: str) -> bool:
        return int(key.rsplit(":", 1)[-1]) in {2, 3}

    def pipeline(self, *, transaction):
        assert transaction is True
        operations = []
        pipeline = MagicMock()
        pipeline.__enter__.return_value = pipeline
        pipeline.exists.side_effect = lambda key: operations.append((self.exists, key))
        pipeline.get.side_effect = lambda key: operations.append((self.get, key))
        pipeline.execute.side_effect = lambda: [read(key) for read, key in operations]
        return pipeline


def test_recording_health_counts_only_expected_live_cameras(monkeypatch) -> None:
    expected_cameras = [
        SimpleNamespace(id=camera_id) for camera_id in range(1, 4)
    ]
    monkeypatch.setattr(
        "app.tasks.recorder._key_cameras", lambda _db: expected_cameras,
    )
    monkeypatch.setattr(
        "app.tasks.recorder._pid_is_ffmpeg", lambda pid, *, output_path=None: pid in {101, 102, 103, 199},
    )
    monkeypatch.setattr(
        "app.tasks.recorder._recording_output_has_data",
        lambda path: path in {"/clips/1.mp4", "/clips/99.mp4"},
    )

    result = _recording_health_snapshot(
        object(), _RecorderHealthRedis(), "current", now=1_000.0,
    )

    assert result == {
        "last_run_ts": 1_000.0,
        "window_active": True,
        "cameras_expected": 3,
        "cameras_recording": 1,
        "cameras_missing": 2,
        "recorders_missing_with_live_process": 1,
        "cameras_frame_fresh": 2,
        "cameras_frame_stale": 1,
        "recorders_missing_with_fresh_frame": 2,
        "fresh_snapshot_cameras_without_recording": 0,
        "recorders_active_without_fresh_frame": 1,
        "recorder_failure_reasons": {},
        "recorders_missing_without_failure_reason": 2,
        "status": "degraded",
    }
    assert "camera_ids" not in result


def _mp4_box(kind: bytes, payload: bytes = b"") -> bytes:
    return (8 + len(payload)).to_bytes(4, "big") + kind + payload


@pytest.mark.parametrize(("payload", "expected"), [
    (b"", False),
    (_mp4_box(b"mdat"), False),
    (_mp4_box(b"mdat", b"sample")[:-1], False),
    (_mp4_box(b"free", b"mdat appears only inside another box"), False),
    (_mp4_box(b"moof") + _mp4_box(b"mdat", b"sample"), True),
    (b"\x00\x00\x00\x01mdat" + (22).to_bytes(8, "big") + b"sample", True),
    (b"\x00\x00\x00\x00mdat" + b"sample", True),
])
def test_recording_output_requires_a_complete_media_payload(tmp_path, payload, expected):
    path = tmp_path / "source.mp4"
    path.write_bytes(_mp4_box(b"ftyp") + _mp4_box(b"moov") + payload)

    assert _recording_output_has_data(str(path)) is expected


def test_recording_output_requires_non_empty_evidence(tmp_path) -> None:
    missing = tmp_path / "missing.mp4"
    empty = tmp_path / "empty.mp4"
    evidence = tmp_path / "evidence.mp4"
    empty.touch()
    evidence.write_bytes(_mp4_box(b"mdat", b"fragment"))

    assert not _recording_output_has_data("")
    assert not _recording_output_has_data(str(missing))
    assert not _recording_output_has_data(str(empty))
    assert _recording_output_has_data(str(evidence))


def test_recording_output_must_still_be_growing(tmp_path) -> None:
    evidence = tmp_path / "evidence.mp4"
    evidence.write_bytes(_mp4_box(b"mdat", b"fragment"))
    modified_at = evidence.stat().st_mtime

    assert _recording_output_has_data(
        str(evidence), now=modified_at + 180,
    )
    assert not _recording_output_has_data(
        str(evidence), now=modified_at + 181,
    )


def test_stalled_recorder_is_terminated_before_repair(monkeypatch) -> None:
    signals = []
    sleeps = []

    class _Redis:
        deleted = []

        def get(self, key):
            assert key == "vg:recording:pid:7"
            return json.dumps({"pid": 707, "path": "/clips/source.mp4"})

        def delete(self, key):
            self.deleted.append(key)

    redis = _Redis()
    monkeypatch.setattr("app.tasks.recorder._pid_is_ffmpeg", lambda pid, *, output_path=None: (pid, 9) not in signals)
    monkeypatch.setattr(
        "app.tasks.recorder.os.kill",
        lambda pid, sig: signals.append((pid, sig)),
    )
    if not hasattr(signal, "SIGKILL"):
        # The mocked recorder follows the Linux container's signal contract.
        monkeypatch.setattr(signal, "SIGKILL", 9, raising=False)
    monkeypatch.setattr(
        "app.tasks.recorder.time.sleep", lambda seconds: sleeps.append(seconds),
    )

    assert _stop_tracked_camera_recorder(redis, 7)
    assert signals == [(707, signal.SIGTERM), (707, 9)]
    assert sleeps == [0.5, 0.1]
    assert redis.deleted == ["vg:recording:pid:7"]


def test_recording_health_counts_only_fresh_snapshot_cameras_missing_recording(monkeypatch):
    cameras = [
        SimpleNamespace(id=1, transport="http_snapshot"),
        SimpleNamespace(id=2, transport="http_snapshot"),
        SimpleNamespace(id=3, transport="rtsp"),
        SimpleNamespace(id=4, transport="http_snapshot"),
    ]
    redis = _RecorderHealthRedis()
    monkeypatch.setattr(redis, "exists", lambda key: key in {
        "vg:frame:1", "vg:frame:2", "vg:frame:3",
    })
    monkeypatch.setattr(recorder, "_key_cameras", lambda _db: cameras)
    monkeypatch.setattr(recorder, "_pid_is_ffmpeg", lambda pid, *, output_path=None: pid == 101)
    monkeypatch.setattr(recorder, "_recording_output_has_data", lambda _path: True)

    snapshot = _recording_health_snapshot(object(), redis, "current", now=1_000.0)

    assert snapshot["cameras_expected"] == 4
    assert snapshot["cameras_recording"] == 1
    assert snapshot["cameras_missing"] == 3
    assert snapshot["recorders_missing_with_fresh_frame"] == 2
    assert snapshot["fresh_snapshot_cameras_without_recording"] == 1
    assert snapshot["status"] == "degraded"


@pytest.mark.parametrize(("health", "has_jpeg", "is_fresh"), [
    ('{"camera_id":2,"last_frame_at":970}', True, True),
    ('{"last_frame_at":999}', True, True),
    ('{"camera_id":2,"last_frame_at":969}', True, False),
    ('{"camera_id":2,"last_frame_at":1001}', True, False),
    ('{"camera_id":3,"last_frame_at":999}', True, False),
    ('{"camera_id":2,"last_health_at":999}', True, False),
    ('{"camera_id":2,"last_frame_at":true}', True, False),
    ('invalid JSON', True, False),
    (None, True, False),
    ('{"camera_id":2,"last_frame_at":999}', False, False),
])
def test_recorder_health_and_repair_require_current_buffered_frame(
    monkeypatch, health, has_jpeg, is_fresh,
):
    redis = _RepairRedis()
    redis.live_frames = {2} if has_jpeg else set()
    redis.values["vg:health:2"] = health
    camera = SimpleNamespace(id=2, transport="http_snapshot")
    monkeypatch.setattr(recorder, "_key_cameras", lambda _db: [camera])
    monkeypatch.setattr(recorder, "_pid_is_ffmpeg", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(recorder, "_owned_recorder_outputs", dict)
    monkeypatch.setattr(recorder, "_close_dead_recording_attempts", Mock())
    monkeypatch.setattr(recorder, "_close_stale_camera_recordings", Mock())
    monkeypatch.setattr(recorder.time, "time", lambda: 1000.0)
    monkeypatch.setattr(recorder.time, "sleep", Mock())
    start = Mock(return_value=True)
    monkeypatch.setattr(recorder, "_start_camera", start)
    db = Mock()

    snapshot = _recording_health_snapshot(db, redis, "current")
    assert snapshot["cameras_recording"] == 0
    assert snapshot["recorders_missing_with_fresh_frame"] == int(is_fresh)
    assert snapshot["fresh_snapshot_cameras_without_recording"] == int(is_fresh)
    assert _repair_missing_recordings(db, redis, "current", 600) == int(is_fresh)
    assert start.call_count == int(is_fresh)


def test_recording_health_aggregates_safe_failure_reasons(monkeypatch) -> None:
    expected_cameras = [
        SimpleNamespace(id=camera_id) for camera_id in range(1, 6)
    ]
    monkeypatch.setattr(
        "app.tasks.recorder._key_cameras", lambda _db: expected_cameras,
    )
    monkeypatch.setattr(
        "app.tasks.recorder._pid_is_ffmpeg", lambda pid, *, output_path=None: pid == 101,
    )
    monkeypatch.setattr(
        "app.tasks.recorder._recording_output_has_data",
        lambda path: path == "/clips/1.mp4",
    )
    redis = _RecorderHealthRedis()
    redis.values["vg:recording:failure:2"] = "output_path_unavailable"
    redis.values["vg:recording:failure:3"] = "rtsp://should-never-be-exposed"
    redis.values["vg:recording:failure:4"] = "ffmpeg_einval"
    redis.values["vg:recording:failure:5"] = "ffmpeg_output_einval"

    result = _recording_health_snapshot(
        object(), redis, "current", now=1_000.0,
    )

    assert result["recorder_failure_reasons"] == {
        "output_path_unavailable": 1,
        "unclassified": 1,
        "ffmpeg_einval": 1,
        "ffmpeg_output_einval": 1,
    }
    assert result["recorders_missing_without_failure_reason"] == 0
    assert "rtsp" not in json.dumps(result)


class _RepairRedis(_RecorderHealthRedis):
    def __init__(self):
        super().__init__()
        self.values.pop("vg:recording:pid:99")
        self.live_frames = {2, 3}
        self.locks = set()
        self.deleted = []

    def exists(self, key: str) -> bool:
        return int(key.rsplit(":", 1)[-1]) in self.live_frames

    def set(self, key: str, value: str, **kwargs) -> bool:
        if key.startswith("vg:recording:repair:"):
            if key in self.locks:
                return False
            assert kwargs == {"nx": True, "ex": 300}
            self.locks.add(key)
            return True
        self.values[key] = value
        return True

    def delete(self, key: str) -> None:
        self.deleted.append(key)
        self.values.pop(key, None)


def test_stale_pid_cannot_credit_or_stop_another_source_recorder(monkeypatch, tmp_path):
    stale = str(tmp_path / "retired.mp4")
    current = str(tmp_path / "current.mp4")
    argv = [b"ffmpeg", b"-c", b"copy", b"-movflags", b"+frag_keyframe+empty_moov",
            os.fsencode(current), b""]
    redis = _RepairRedis()
    key = "vg:recording:pid:2"
    redis.values[key] = json.dumps({"pid": 102, "window_id": "current", "path": stale})
    monkeypatch.setattr("builtins.open", lambda _path, _mode: io.BytesIO(b"\0".join(argv)))
    monkeypatch.setattr(recorder, "_recording_output_has_data", lambda _path: True)
    kill = Mock()
    monkeypatch.setattr(recorder.os, "kill", kill)

    active, live, starting, dead = recorder._recording_coverage_ids(redis, "current", {2})

    assert active == live == starting == set()
    assert dead == {stale}
    assert not recorder._any_recording_alive(redis)
    assert _stop_tracked_camera_recorder(redis, 2)
    kill.assert_not_called()
    assert key not in redis.values


def test_legacy_tracking_without_path_does_not_signal_unverified_recorder(monkeypatch):
    argv = b"ffmpeg\0-c\0copy\0-movflags\0+frag_keyframe+empty_moov\0/source.mp4\0"
    redis = _RepairRedis()
    key = "vg:recording:pid:2"
    redis.values[key] = json.dumps({"pid": 102, "window_id": "current"})
    monkeypatch.setattr("builtins.open", lambda _path, _mode: io.BytesIO(argv))
    kill = Mock(side_effect=ProcessLookupError)
    monkeypatch.setattr(recorder.os, "kill", kill)

    assert not _stop_tracked_camera_recorder(redis, 2)
    kill.assert_not_called()
    assert key in redis.values


@pytest.mark.parametrize("has_media", [False, True])
def test_repair_closes_only_dead_attempt_even_without_a_fresh_frame(
    monkeypatch, tmp_path, has_media,
) -> None:
    started = datetime.now(timezone.utc) - timedelta(minutes=5)
    last_write = started + timedelta(minutes=2)
    dead_path = tmp_path / "dead.mp4"
    if has_media:
        dead_path.write_bytes(_mp4_box(b"mdat", b"partial recording"))
        os.utime(dead_path, (last_write.timestamp(), last_write.timestamp()))
    current_path = tmp_path / "different-attempt.mp4"
    with _session() as db:
        clips = [
            RecordingClip(camera_id=2, window_id=window, file_path=str(path),
                          started_at=started, status="recording")
            for window, path in (
                ("current", dead_path), ("current", current_path), ("previous", dead_path),
            )
        ]
        db.add_all(clips)
        db.commit()
        redis = _RepairRedis()
        redis.live_frames.clear()
        redis.values["vg:recording:pid:2"] = json.dumps({
            "pid": 102, "window_id": "current", "path": str(dead_path),
        })
        monkeypatch.setattr(recorder, "_key_cameras", lambda _db: [SimpleNamespace(id=2)])
        monkeypatch.setattr(recorder, "_pid_is_ffmpeg", lambda pid, *, output_path=None: pid == 101)
        start = Mock()
        monkeypatch.setattr(recorder, "_start_camera", start)

        assert _repair_missing_recordings(db, redis, "current", 600) == 0
        assert _repair_missing_recordings(db, redis, "current", 600) == 0

        assert clips[0].status == "completed"
        expected_end = last_write if has_media else started
        assert abs((_as_utc_for_test(clips[0].ended_at) - expected_end).total_seconds()) < 1
        assert [(clip.status, clip.ended_at) for clip in clips[1:]] == [
            ("recording", None), ("recording", None),
        ]
        assert not redis.locks
        assert not redis.deleted
        start.assert_not_called()


def test_repair_preserves_live_output_with_missing_pid_tracking(monkeypatch, tmp_path):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)
    broker = _RepairRedis()
    broker.values.pop("vg:recording:pid:2", None)
    broker.values.pop("vg:recording:pid:3", None)
    live_path = str(tmp_path / "current" / "2.mp4")
    other_path = str(tmp_path / "previous" / "3.mp4")
    owned = {202: live_path, 303: other_path}
    monkeypatch.setattr(recorder, "_owned_recorder_outputs", lambda: owned)
    monkeypatch.setattr(recorder, "_key_cameras", lambda _db: [
        SimpleNamespace(id=2), SimpleNamespace(id=3),
    ])
    started = Mock(return_value=True)
    monkeypatch.setattr(recorder, "_start_camera", started)
    monkeypatch.setattr(recorder.time, "sleep", lambda _seconds: None)

    with session() as db:
        untracked = RecordingClip(
            camera_id=2, window_id="current", file_path=live_path,
            started_at=datetime.now(timezone.utc), status="recording",
        )
        previous = RecordingClip(
            camera_id=3, window_id="previous", file_path=other_path,
            started_at=datetime.now(timezone.utc), status="recording",
        )
        db.add_all([untracked, previous])
        db.commit()

        assert _repair_missing_recordings(db, broker, "current", 600) == 1
        assert untracked.status == "recording"
        assert [call.args[2].id for call in started.call_args_list] == [3]
        assert "vg:recording:repair:2" not in broker.locks

        owned.pop(202)
        assert _repair_missing_recordings(db, broker, "current", 600) == 1
        assert untracked.status == "completed"
        assert previous.status == "recording"
        assert [call.args[2].id for call in started.call_args_list] == [3, 2]


@pytest.mark.parametrize(
    "state",
    ["unique", "resumed", "duplicate_process", "duplicate_attempt", "new_tracking", "wrong_source"],
)
def test_repair_restores_missing_tracking_for_one_owned_attempt(monkeypatch, tmp_path, state):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)
    window_id = "20260821_0700"
    root = tmp_path / "clips" / window_id
    source = root / ("9" if state == "wrong_source" else "3") / "2.mp4"
    source.parent.mkdir(parents=True)
    source.write_bytes(_mp4_box(b"mdat", b"sample"))
    started_at = datetime.now(timezone.utc) - timedelta(minutes=10)
    stale = started_at.timestamp()
    os.utime(source, (stale, stale))
    broker = _RepairRedis()
    broker.values.clear()
    key = "vg:recording:pid:2"
    concurrent_tracking = json.dumps({"pid": 404, "path": "/new.mp4"})

    def track_once(key, value, **kwargs):
        if key.startswith("vg:recording:pid:"):
            assert kwargs == {"nx": True, "ex": _tracking_ttl(600)}
            if state == "new_tracking":
                broker.values[key] = concurrent_tracking
            if key in broker.values:
                return False
        return _RepairRedis.set(broker, key, value, **kwargs)

    monkeypatch.setattr(broker, "set", track_once)
    owned = {202: str(source)}
    if state == "duplicate_process":
        owned[203] = str(source)

    monkeypatch.setattr(settings, "recordings_dir", str(tmp_path))
    monkeypatch.setattr(recorder, "_key_cameras", lambda _db: [SimpleNamespace(id=2)])
    monkeypatch.setattr(recorder, "_owned_recorder_outputs", lambda: owned.copy())
    monkeypatch.setattr(
        recorder, "_pid_is_ffmpeg", lambda pid, *, output_path: owned.get(pid) == output_path,
    )
    kill = Mock(side_effect=lambda pid, _sig: owned.pop(pid))
    monkeypatch.setattr(recorder.os, "kill", kill)
    monkeypatch.setattr(recorder.time, "sleep", lambda _seconds: None)
    launch = Mock(return_value=True)
    monkeypatch.setattr(recorder, "_start_camera", launch)

    with session() as db:
        clip = RecordingClip(
            camera_id=2, store_id=3, window_id=window_id, file_path=str(source),
            started_at=started_at, status="recording",
        )
        db.add(clip)
        if state == "duplicate_attempt":
            extra = source.with_name("2_second.mp4")
            extra.write_bytes(_mp4_box(b"mdat", b"other"))
            owned[203] = str(extra)
            db.add(RecordingClip(
                camera_id=2, store_id=3, window_id=window_id, file_path=str(extra),
                started_at=started_at, status="recording",
            ))
        db.commit()

        assert _repair_missing_recordings(db, broker, window_id, 600) == 0
        kill.assert_not_called()
        launch.assert_not_called()
        assert clip.status == "recording"

        if state in ("unique", "resumed"):
            assert json.loads(broker.get(key)) == {
                "pid": 202, "window_id": window_id, "path": str(source),
                "started_at": started_at.timestamp(),
            }
            if state == "resumed":
                source.write_bytes(_mp4_box(b"mdat", b"fresh"))
                assert _repair_missing_recordings(db, broker, window_id, 600) == 0
                kill.assert_not_called()
                launch.assert_not_called()
                assert clip.status == "recording"
            else:
                assert _repair_missing_recordings(db, broker, window_id, 600) == 1
                kill.assert_called_once_with(202, signal.SIGTERM)
                launch.assert_called_once()
                assert clip.status == "completed"
        elif state == "new_tracking":
            assert broker.get(key) == concurrent_tracking
        else:
            assert broker.get(key) is None


def test_repairs_only_missing_live_recorders_with_retry_bound(monkeypatch) -> None:
    cameras = [
        SimpleNamespace(id=camera_id, store_id=1) for camera_id in range(1, 4)
    ]
    redis = _RepairRedis()
    closed = []
    started = []
    sleeps = []

    class _Db:
        commits = 0

        def commit(self):
            self.commits += 1

    db = _Db()
    monkeypatch.setattr(recorder, "_close_dead_recording_attempts", Mock())
    monkeypatch.setattr(
        "app.tasks.recorder._key_cameras", lambda _db: cameras,
    )
    monkeypatch.setattr(
        "app.tasks.recorder._pid_is_ffmpeg", lambda pid, *, output_path=None: pid == 101,
    )
    monkeypatch.setattr(
        "app.tasks.recorder._recording_output_has_data",
        lambda path: path == "/clips/1.mp4",
    )
    monkeypatch.setattr(
        "app.tasks.recorder._close_stale_camera_recordings",
        lambda _db, camera_id, window_id: closed.append(
            (camera_id, window_id),
        ),
    )
    monkeypatch.setattr(
        "app.tasks.recorder._start_camera",
        lambda _db, _r, camera, window_id, seconds: started.append(
            (camera.id, window_id, seconds),
        ) or True,
    )
    monkeypatch.setattr(
        "app.tasks.recorder.time.sleep", lambda seconds: sleeps.append(seconds),
    )

    assert _repair_missing_recordings(db, redis, "current", 600) == 2
    assert started == [(2, "current", 600), (3, "current", 600)]
    assert closed == [(2, "current"), (3, "current")]
    assert "vg:recording:pid:1" not in redis.deleted
    assert db.commits == 1
    assert sleeps == [5]

    assert _repair_missing_recordings(db, redis, "current", 600) == 0
    assert db.commits == 2
    assert sleeps == [5]


@pytest.mark.parametrize(("started_at", "alive", "should_repair"), [
    (911.0, True, False),
    (910.0, True, True),
    (1001.0, True, True),
    (None, True, True),
    (999.0, False, True),
])
def test_repair_waits_only_for_recent_live_recorder_startup(
    monkeypatch, started_at, alive, should_repair,
):
    redis = _RepairRedis()
    camera = SimpleNamespace(id=2, store_id=1)
    key = "vg:recording:pid:2"
    tracking = json.loads(redis.values[key])
    if started_at is not None:
        tracking["started_at"] = started_at
    redis.values[key] = json.dumps(tracking)
    monkeypatch.setattr(recorder, "_key_cameras", lambda _db: [camera])
    monkeypatch.setattr(recorder, "_pid_is_ffmpeg", lambda *_args, **_kwargs: alive)
    monkeypatch.setattr(recorder, "_recording_output_has_data", lambda _path: False)
    monkeypatch.setattr(recorder.time, "time", lambda: 1000.0)
    monkeypatch.setattr(recorder.time, "sleep", Mock())
    monkeypatch.setattr(recorder, "_close_dead_recording_attempts", Mock())
    monkeypatch.setattr(recorder, "_close_stale_camera_recordings", Mock())
    stop = Mock(return_value=True)
    start = Mock(return_value=True)
    monkeypatch.setattr(recorder, "_stop_tracked_camera_recorder", stop)
    monkeypatch.setattr(recorder, "_start_camera", start)

    db = Mock()
    health = recorder._recording_health_snapshot(db, redis, "current")
    assert health["cameras_recording"] == 0
    assert health["recorders_missing_with_live_process"] == int(alive)
    assert "vg:recording:proven:2" not in redis.values

    assert _repair_missing_recordings(db, redis, "current", 600) == int(should_repair)
    if should_repair:
        stop.assert_called_once_with(redis, 2)
        start.assert_called_once_with(db, redis, camera, "current", 600)
    else:
        stop.assert_not_called()
        start.assert_not_called()
        assert not redis.locks


def test_repair_preserves_recorder_that_resumes_writing_before_stop(monkeypatch):
    redis = _RepairRedis()
    key = "vg:recording:pid:2"
    original = redis.values[key]
    camera = SimpleNamespace(id=2, store_id=1)
    monkeypatch.setattr(recorder, "_key_cameras", lambda _db: [camera])
    monkeypatch.setattr(recorder, "_pid_is_ffmpeg", lambda *_args, **_kwargs: True)
    output_is_fresh = Mock(side_effect=[False, True])
    monkeypatch.setattr(recorder, "_recording_output_has_data", output_is_fresh)
    monkeypatch.setattr(recorder, "_close_dead_recording_attempts", Mock())
    close = Mock()
    start = Mock()
    signal_process = Mock(side_effect=PermissionError("synthetic signal failure"))
    monkeypatch.setattr(recorder, "_close_stale_camera_recordings", close)
    monkeypatch.setattr(recorder, "_start_camera", start)
    monkeypatch.setattr(recorder.os, "kill", signal_process)

    assert _repair_missing_recordings(Mock(), redis, "current", 600) == 0

    assert output_is_fresh.call_count == 2
    assert redis.values[key] == original
    signal_process.assert_not_called()
    close.assert_not_called()
    start.assert_not_called()


@pytest.mark.parametrize("failure", [PermissionError("private diagnostic"), None])
def test_repair_keeps_tracking_when_source_remains_alive(monkeypatch, caplog, failure):
    redis = _RepairRedis()
    camera = SimpleNamespace(id=2, store_id=1)
    monkeypatch.setattr(recorder, "_key_cameras", lambda _db: [camera])
    monkeypatch.setattr(recorder, "_pid_is_ffmpeg", lambda pid, *, output_path=None: pid == 102)
    monkeypatch.setattr(recorder, "_recording_output_has_data", lambda _path: False)
    monkeypatch.setattr(recorder.time, "sleep", lambda _seconds: None)
    if not hasattr(signal, "SIGKILL"):
        monkeypatch.setattr(signal, "SIGKILL", 9, raising=False)
    monkeypatch.setattr(recorder.os, "kill", Mock(side_effect=failure))
    start = Mock()
    close = Mock()
    monkeypatch.setattr(recorder, "_start_camera", start)
    monkeypatch.setattr(recorder, "_close_stale_camera_recordings", close)

    assert _repair_missing_recordings(Mock(), redis, "current", 600) == 0

    assert "vg:recording:pid:2" in redis.values
    assert "vg:recording:pid:2" not in redis.deleted
    start.assert_not_called()
    close.assert_not_called()
    assert "private diagnostic" not in caplog.text


@pytest.mark.parametrize(("proof", "ttl", "prior_window", "expected"), [
    ("current", 600, None, 1),
    ("previous", 86_340, "previous", 1),
    ("previous", 85_799, "previous", 0),
    ("previous", -1, "previous", 0),
    ("previous", 86_340, None, 0),
    ("older", 86_340, "previous", 0),
])
def test_repairs_proven_recorder_without_streamer_frame(
    monkeypatch, proof, ttl, prior_window, expected,
) -> None:
    cameras = [
        SimpleNamespace(id=camera_id, store_id=1) for camera_id in range(1, 4)
    ]
    redis = _RepairRedis()
    redis.live_frames = set()
    proof_key = "vg:recording:proven:2"
    redis.values[proof_key] = proof
    redis.ttl = Mock(return_value=ttl)
    monkeypatch.setattr(recorder, "_close_dead_recording_attempts", Mock())
    started = []

    class _Db:
        def commit(self):
            pass

    monkeypatch.setattr(
        "app.tasks.recorder._key_cameras", lambda _db: cameras,
    )
    monkeypatch.setattr(
        "app.tasks.recorder._pid_is_ffmpeg", lambda pid, *, output_path=None: pid == 101,
    )
    monkeypatch.setattr(
        "app.tasks.recorder._recording_output_has_data",
        lambda path: path == "/clips/1.mp4",
    )
    monkeypatch.setattr(
        "app.tasks.recorder._close_stale_camera_recordings",
        lambda *_args: 1,
    )
    monkeypatch.setattr(
        "app.tasks.recorder._start_camera",
        lambda _db, _r, camera, window_id, seconds: started.append(
            (camera.id, window_id, seconds),
        ) or True,
    )
    monkeypatch.setattr("app.tasks.recorder.time.sleep", lambda _seconds: None)

    assert _repair_missing_recordings(
        _Db(), redis, "current", 600, previous_window_id=prior_window,
    ) == expected
    assert started == ([(2, "current", 600)] if expected else [])
    if prior_window is not None and proof == prior_window:
        redis.ttl.assert_called_once_with(proof_key)
    else:
        redis.ttl.assert_not_called()
    assert _repair_missing_recordings(
        _Db(), redis, "current", 600, previous_window_id=prior_window,
    ) == 0


@pytest.mark.parametrize(("now", "proof_window"), [
    (_at(0, 5), "20260820_2000"),
    (_at(0, 10), None),
    (_at(14), "20260821_0700"),
])
def test_tick_limits_prior_window_proof_to_rollover(monkeypatch, tmp_path, now, proof_window):
    current, _, _ = _current_window(now)
    broker = Mock()
    broker.get.return_value = current
    db = Mock()
    repair = Mock()
    monkeypatch.setattr(recorder.settings, "recording_enabled", True)
    monkeypatch.setattr(recorder.settings, "recordings_dir", str(tmp_path))
    monkeypatch.setattr("app.database.SessionLocal", lambda: nullcontext(db))
    monkeypatch.setattr(recorder, "_redis", lambda: broker)
    monkeypatch.setattr(recorder, "_eat_now", lambda: now)
    monkeypatch.setattr(recorder, "_any_recording_alive", lambda _broker: True)
    monkeypatch.setattr(recorder, "_repair_missing_recordings", repair)
    monkeypatch.setattr(recorder, "_publish_recording_health", Mock())

    recorder.tick.run()

    repair.assert_called_once()
    assert repair.call_args.args[:3] == (db, broker, current)
    assert repair.call_args.kwargs == {"previous_window_id": proof_window}


def test_mid_window_recovery_respects_per_camera_retry_cooldowns(monkeypatch, tmp_path):
    now = _at(10)
    window_id, _, _ = _current_window(now)
    cameras = [SimpleNamespace(id=7), SimpleNamespace(id=8)]
    broker = _RepairRedis()
    broker.values[recorder._CURRENT_WINDOW_KEY] = window_id
    broker.locks.add("vg:recording:repair:8")
    db = Mock()
    launch = Mock(return_value=False)
    publish = Mock()
    monkeypatch.setattr(recorder.settings, "recording_enabled", True)
    monkeypatch.setattr(recorder.settings, "recordings_dir", str(tmp_path))
    monkeypatch.setattr("app.database.SessionLocal", lambda: nullcontext(db))
    monkeypatch.setattr(recorder, "_redis", lambda: broker)
    monkeypatch.setattr(recorder, "_eat_now", lambda: now)
    monkeypatch.setattr(recorder, "_any_recording_alive", lambda _broker: False)
    monkeypatch.setattr(recorder, "_stop_all", Mock())
    monkeypatch.setattr(recorder, "_close_window", Mock())
    monkeypatch.setattr(recorder, "_key_cameras", lambda _db: cameras)
    monkeypatch.setattr(recorder, "_start_camera", launch)
    monkeypatch.setattr(recorder, "_publish_recording_health", publish)

    recorder.tick.run()
    recorder.tick.run()

    assert [call.args[2].id for call in launch.call_args_list] == [7]
    assert publish.call_count == 2

    broker.locks.clear()  # Simulate expiration of both Redis cooldowns.
    recorder.tick.run()

    assert [call.args[2].id for call in launch.call_args_list] == [7, 7, 8]
    assert all(call.args[3:] == (window_id, 4 * 3600) for call in launch.call_args_list)
    assert publish.call_count == 3


@pytest.mark.parametrize(
    ("attempt", "preserve"), [
        ("current_writer", True),
        ("previous_window", False),
        ("different_output", False),
        ("unscheduled_camera", False),
        ("empty_output", False),
        ("stale_output", False),
    ],
)
def test_recorder_tick_checks_live_outputs_when_all_pid_keys_are_missing(
    monkeypatch, tmp_path, attempt, preserve,
):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)
    now = _at(10)
    window_id, _, _ = _current_window(now)
    row_window = "20260821_0000" if attempt == "previous_window" else window_id
    camera_id = 3 if attempt == "unscheduled_camera" else 2
    clip = tmp_path / "clips" / row_window / "0" / f"{camera_id}.mp4"
    clip.parent.mkdir(parents=True)
    if attempt == "empty_output":
        clip.touch()
    else:
        clip.write_bytes(b"\x00\x00\x00\x0cmdatdata")
        if attempt == "stale_output":
            stale = clip.stat().st_mtime - 600
            os.utime(clip, (stale, stale))
    output = clip.with_name("2_different.mp4") if attempt == "different_output" else clip
    with session() as db:
        db.add(RecordingClip(
            camera_id=camera_id, window_id=row_window, file_path=str(clip),
            started_at=now - timedelta(minutes=1), status="recording",
        ))
        db.commit()

    broker = _RepairRedis()
    broker.values.clear()
    broker.values[recorder._CURRENT_WINDOW_KEY] = window_id
    stop = Mock()
    restart = Mock(return_value=0)
    repair = Mock()
    monkeypatch.setattr("app.database.SessionLocal", session)
    monkeypatch.setattr(recorder, "_eat_now", lambda: now)
    monkeypatch.setattr(recorder, "_key_cameras", lambda _db: [SimpleNamespace(id=2)])
    monkeypatch.setattr(recorder, "_owned_recorder_outputs", lambda: {202: str(output)})
    monkeypatch.setattr(recorder, "_stop_all", stop)
    monkeypatch.setattr(recorder, "_start_window", restart)
    monkeypatch.setattr(recorder, "_repair_missing_recordings", repair)
    monkeypatch.setattr(recorder, "_publish_recording_health", Mock())

    recorder._run_tick(broker)

    if preserve:
        stop.assert_not_called()
        restart.assert_not_called()
        repair.assert_called_once()
    else:
        stop.assert_called_once_with(broker)
        restart.assert_called_once()
        repair.assert_not_called()
    with session() as db:
        saved = db.query(RecordingClip).one()
        assert saved.status == (
            "recording" if preserve or row_window != window_id else "completed"
        )


@pytest.mark.parametrize(
    ("source_state", "count"),
    [
        ("writing", 1),
        ("stale_tracking", 1),
        ("other_window", 0),
        ("completed", 0),
        ("different_output", 0),
        ("stale_media", 0),
        ("incomplete_media", 0),
    ],
)
def test_recording_health_counts_verified_writers_without_pid_tracking(
    monkeypatch, tmp_path, source_state, count,
):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    window_id = "20260821_0700"
    row_window = "20260821_0000" if source_state == "other_window" else window_id
    source = tmp_path / row_window / "0" / "2.mp4"
    source.parent.mkdir(parents=True)
    fragment = _mp4_box(b"mdat", b"sample")
    source.write_bytes(fragment[:-1] if source_state == "incomplete_media" else fragment)
    if source_state == "stale_media":
        stale = source.stat().st_mtime - 600
        os.utime(source, (stale, stale))
    output = source.with_name("2_other.mp4") if source_state == "different_output" else source
    broker = _RepairRedis()
    broker.values.clear()
    broker.live_frames.clear()
    if source_state == "stale_tracking":
        broker.values["vg:recording:pid:2"] = json.dumps({
            "pid": 303, "window_id": window_id, "path": str(source),
        })
    monkeypatch.setattr(recorder, "_pid_is_ffmpeg", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(recorder, "_key_cameras", lambda _db: [SimpleNamespace(id=2)])
    monkeypatch.setattr(recorder, "_owned_recorder_outputs", lambda: {202: str(output)})

    with sessionmaker(bind=engine)() as db:
        db.add(RecordingClip(
            camera_id=2, window_id=row_window, file_path=str(source),
            started_at=datetime.now(timezone.utc) - timedelta(minutes=1),
            status="completed" if source_state == "completed" else "recording",
        ))
        db.commit()
        result = _recording_health_snapshot(db, broker, window_id)

    assert result["cameras_expected"] == 1
    assert result["cameras_recording"] == count
    assert result["cameras_missing"] == 1 - count
    assert result["recorders_active_without_fresh_frame"] == count
    assert result["status"] == ("healthy" if count else "degraded")
    assert broker.get("vg:recording:proven:2") == (window_id if count else None)


def test_overlapping_recorder_tick_skips_window_changes(monkeypatch, tmp_path):
    broker = Mock()
    connect = Mock(return_value=broker)
    body = Mock(side_effect=lambda _broker: recorder.tick.run())
    monkeypatch.setattr(recorder.settings, "recording_enabled", True)
    monkeypatch.setattr(recorder.settings, "recordings_dir", str(tmp_path))
    monkeypatch.setattr(recorder, "_redis", connect)
    monkeypatch.setattr(recorder, "_run_tick", body)

    recorder.tick.run()

    connect.assert_called_once_with()
    body.assert_called_once_with(broker)

    body.side_effect = None
    recorder.tick.run()
    assert body.call_count == 2


def test_recorder_tick_releases_lock_after_window_error(monkeypatch, tmp_path):
    broker = Mock()
    body = Mock(side_effect=RuntimeError("window error"))
    monkeypatch.setattr(recorder.settings, "recording_enabled", True)
    monkeypatch.setattr(recorder.settings, "recordings_dir", str(tmp_path))
    monkeypatch.setattr(recorder, "_redis", lambda: broker)
    monkeypatch.setattr(recorder, "_run_tick", body)

    with pytest.raises(RuntimeError, match="window error"):
        recorder.tick.run()

    body.side_effect = None
    recorder.tick.run()

    assert body.call_count == 2


def test_dead_recorder_row_ends_at_last_provable_file_write(tmp_path) -> None:
    db = _session()
    now = datetime(2026, 10, 2, 6, 30, tzinfo=timezone.utc)
    started = now - timedelta(minutes=10)
    last_write = now - timedelta(minutes=4)
    source = tmp_path / "stopped.mp4"
    source.write_bytes(_mp4_box(b"mdat", b"partial recording"))
    os.utime(source, (last_write.timestamp(), last_write.timestamp()))
    clip = RecordingClip(
        camera_id=7, window_id="current", file_path=str(source),
        status="recording", started_at=started,
    )
    db.add(clip)
    db.commit()

    assert _close_stale_camera_recordings(
        db, 7, "current", now=now,
    ) == 1
    db.commit()
    db.refresh(clip)

    assert clip.status == "completed"
    assert abs((_as_utc_for_test(clip.ended_at) - last_write).total_seconds()) < 1


def _as_utc_for_test(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


@pytest.mark.parametrize(
    ("storage", "write_offset", "end_offset"),
    [
        ("media", -20, -20), ("media", 1, 0), ("empty", -20, -60),
        ("directory", -20, -60), ("missing", -20, -60),
        ("headers_only", -20, -60), ("truncated_media", -20, -60),
    ],
)
def test_close_window_bounds_each_source_to_its_last_write(
    tmp_path, monkeypatch, storage, write_offset, end_offset,
) -> None:
    monkeypatch.setattr(settings, "recordings_dir", str(tmp_path))
    db = _session()
    ended = datetime(2026, 8, 24, 16, 0, tzinfo=timezone.utc)
    started = ended - timedelta(minutes=60)
    source = tmp_path / "clips" / "20260824_1400" / "1" / "7.mp4"
    source.parent.mkdir(parents=True)
    headers = _mp4_box(b"ftyp") + _mp4_box(b"moov")
    media = _mp4_box(b"mdat", b"recoverable incident source")
    payload = {
        "media": headers + media,
        "headers_only": headers,
        "truncated_media": headers + media[:-1],
        "empty": b"",
    }
    if storage == "directory":
        source.mkdir()
    elif storage in payload:
        source.write_bytes(payload[storage])
        last_write = (ended + timedelta(minutes=write_offset)).timestamp()
        os.utime(source, (last_write, last_write))
    clip = RecordingClip(
        camera_id=7, window_id="20260824_1400", file_path=str(source),
        status="recording", started_at=started,
    )
    db.add(clip)
    db.commit()

    assert _close_window(db, clip.window_id, ended_at=ended) == 1

    db.refresh(clip)
    assert clip.status == "completed"
    assert clip.file_path == str(source)
    assert source.exists() == (storage != "missing")
    assert _as_utc_for_test(clip.ended_at) == ended + timedelta(minutes=end_offset)
    expected_size = {
        "media": len(payload["media"]) / 1024**2,
        "empty": 0.0,
        "headers_only": 0.0,
        "truncated_media": 0.0,
        "directory": 0.0,
        "missing": None,
    }
    assert clip.file_size_mb == expected_size[storage]
    if storage in payload:
        assert source.read_bytes() == payload[storage]

    if storage in {"headers_only", "truncated_media"}:
        event = DetectionEvent(
            camera_id=7, timestamp=started + timedelta(minutes=1), detection_type="intrusion",
        )
        assert clip_eligibility(db, event) == (False, "no_recording_coverage")


def test_prune_source_window_only_after_retention(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(settings, "recordings_dir", str(tmp_path))
    db = _session()
    now = datetime(2026, 8, 25, 9, 0, tzinfo=timezone.utc)
    recent = tmp_path / "clips" / "20260824_2000" / "1" / "1.mp4"
    expired = tmp_path / "clips" / "20260824_1400" / "1" / "2.mp4"
    recent.parent.mkdir(parents=True)
    expired.parent.mkdir(parents=True)
    recent.write_bytes(b"recent")
    expired.write_bytes(b"expired")
    expired_end = now - timedelta(hours=13)
    db.add_all([
        RecordingClip(
            camera_id=1, window_id="20260824_2000", file_path=str(recent),
            status="completed", ended_at=now - timedelta(hours=11),
        ),
        RecordingClip(
            camera_id=2, window_id="20260824_1400", file_path=str(expired),
            status="completed", started_at=expired_end - timedelta(hours=1),
            ended_at=expired_end,
        ),
    ])
    db.commit()

    assert _prune_expired_source_windows(
        db, now=now, retention_hours=12,
    ) == 1

    rows = {row.window_id: row for row in db.query(RecordingClip).all()}
    assert rows["20260824_2000"].status == "completed"
    assert rows["20260824_2000"].file_path == str(recent)
    assert recent.exists()
    assert rows["20260824_1400"].status == "deleted"
    assert rows["20260824_1400"].file_path is None
    assert not expired.exists()
    assert _as_utc_for_test(rows["20260824_1400"].ended_at) == expired_end

    event = DetectionEvent(camera_id=2, detection_type="intrusion")
    event.timestamp = expired_end - timedelta(minutes=1)
    assert clip_eligibility(db, event) == (True, None)
    event.timestamp = expired_end + timedelta(minutes=1)
    assert clip_eligibility(db, event) == (False, "no_recording_coverage")


@pytest.mark.parametrize("entry", [
    "parent", "absolute", "non_window_name", "missing_root", "regular_file", "window_alias", "root_alias",
])
def test_source_window_cleanup_rejects_unowned_targets(tmp_path, monkeypatch, caplog, entry):
    monkeypatch.setattr(settings, "recordings_dir", str(tmp_path))
    now = datetime(2026, 8, 25, 9, 0, tzinfo=timezone.utc)
    root = tmp_path / "clips"
    protected = tmp_path / "unrelated"
    protected.mkdir()
    evidence = protected / "evidence.mp4"
    evidence.write_bytes(b"preserve evidence")
    window_id = {
        "parent": "../unrelated",
        "absolute": str(protected),
        "non_window_name": "unrelated",
    }.get(entry, "20260824_1400")
    if entry not in {"missing_root", "root_alias"}:
        root.mkdir()
    if entry == "non_window_name":
        (root / window_id).mkdir()
    elif entry == "regular_file":
        (root / window_id).write_bytes(b"preserve unexpected entry")
    elif entry in {"window_alias", "root_alias"}:
        alias = root if entry == "root_alias" else root / window_id
        try:
            alias.symlink_to(protected, target_is_directory=True)
        except OSError as exc:
            if os.name != "nt" or exc.winerror != 1314:
                raise
            pytest.skip("Creating a directory symlink requires Windows developer mode")

    remove = Mock()
    monkeypatch.setattr(recorder.shutil, "rmtree", remove)
    with _session() as db:
        clip = RecordingClip(
            camera_id=1, window_id=window_id, file_path=str(evidence),
            started_at=now - timedelta(hours=14), ended_at=now - timedelta(hours=13),
            status="completed",
        )
        db.add(clip)
        db.commit()

        assert _prune_expired_source_windows(db, now=now, retention_hours=12) == 0
        db.refresh(clip)
        assert clip.status == "completed"
        assert clip.file_path == str(evidence)
    remove.assert_not_called()
    assert evidence.read_bytes() == b"preserve evidence"
    assert str(protected) not in caplog.text


def test_source_window_cleanup_reconciles_an_absent_window_when_root_is_accessible(
    tmp_path, monkeypatch,
):
    monkeypatch.setattr(settings, "recordings_dir", str(tmp_path))
    root = tmp_path / "clips"
    root.mkdir()
    now = datetime(2026, 8, 25, 9, 0, tzinfo=timezone.utc)
    with _session() as db:
        clip = RecordingClip(
            camera_id=1, window_id="20260824_1400",
            file_path=str(root / "20260824_1400" / "camera.mp4"),
            started_at=now - timedelta(hours=14), ended_at=now - timedelta(hours=13),
            status="completed",
        )
        db.add(clip)
        db.commit()

        assert _prune_expired_source_windows(db, now=now, retention_hours=12) == 1
        db.refresh(clip)
        assert clip.status == "deleted"
        assert clip.file_path is None


def test_source_window_cleanup_retries_a_failed_removal(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(settings, "recordings_dir", str(tmp_path))
    now = datetime(2026, 8, 25, 9, 0, tzinfo=timezone.utc)
    ended = now - timedelta(hours=13)
    window = tmp_path / "clips" / "20260824_1400"
    window.mkdir(parents=True)
    source = window / "camera.mp4"
    source.write_bytes(b"test recording")

    with _session() as db:
        clip = RecordingClip(
            camera_id=1, window_id="20260824_1400", file_path=str(source),
            started_at=ended - timedelta(hours=1), ended_at=ended, status="completed",
        )
        db.add(clip)
        db.commit()

        def fail_removal(path):
            assert path == window
            raise PermissionError("private filesystem diagnostic")

        with monkeypatch.context() as patch:
            patch.setattr(recorder.shutil, "rmtree", fail_removal)
            assert _prune_expired_source_windows(db, now=now, retention_hours=12) == 0

        db.refresh(clip)
        assert source.exists()
        assert clip.status == "completed"
        assert clip.file_path == str(source)
        assert "source window removal failed" in caplog.text
        assert str(window) not in caplog.text
        assert "private filesystem diagnostic" not in caplog.text

        assert _prune_expired_source_windows(db, now=now, retention_hours=12) == 1
        db.refresh(clip)
        assert not window.exists()
        assert clip.status == "deleted"
        assert clip.file_path is None
        assert _as_utc_for_test(clip.ended_at) == ended


def test_prune_does_not_delete_window_shared_with_active_recorder(
    tmp_path, monkeypatch,
) -> None:
    monkeypatch.setattr(settings, "recordings_dir", str(tmp_path))
    db = _session()
    now = datetime(2026, 8, 25, 9, 0, tzinfo=timezone.utc)
    source = tmp_path / "clips" / "20260824_0700" / "1" / "1.mp4"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"active")
    db.add_all([
        RecordingClip(
            camera_id=1, window_id="20260824_0700", file_path=str(source),
            status="completed", ended_at=now - timedelta(hours=13),
        ),
        RecordingClip(
            camera_id=2, window_id="20260824_0700", file_path=str(source),
            status="recording",
        ),
    ])
    db.commit()

    assert _prune_expired_source_windows(
        db, now=now, retention_hours=12,
    ) == 0
    assert source.exists()
