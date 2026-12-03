import os
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.config import settings
from app.database import Base
from app.models import Alert, Camera, DetectionEvent, RecordingClip
from app.tasks import alert_snapshots, alerting


def test_filmstrips_follow_their_own_retention(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "recordings_dir", str(tmp_path))
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    monkeypatch.setattr("app.database.SessionLocal", lambda: Session(engine))
    now = datetime.now(timezone.utc)
    cases = [
        ("checkout_dwell", "checkout_snaps/alerts", 36, None, False),
        ("checkout_dwell", "checkout_snaps/alerts", 23, None, True),
        ("intrusion", "alert_snaps/8", 36, None, True),
        ("intrusion", "after_hours_snaps/8", 36, "after_hours_intrusion", True),
    ]
    with Session(engine) as db:
        camera = Camera(name="Filmstrip retention test", brand="generic",
                        connection_type="lan_rtsp", host="127.0.0.1")
        db.add(camera)
        db.flush()
        alerts = []
        for detection_type, directory, age, rule, keep in cases:
            recorded_at = now - timedelta(hours=age)
            event = DetectionEvent(
                camera_id=camera.id, detection_type=detection_type, timestamp=recorded_at,
                confidence=0.9, bbox_json=[0, 0, 1, 1], extra={"rule": rule} if rule else {},
            )
            alert = Alert(event=event, created_at=recorded_at)
            db.add(alert)
            db.flush()
            frame = tmp_path / directory / str(alert.id) / "frame.jpg"
            frame.parent.mkdir(parents=True)
            frame.write_bytes(b"synthetic evidence")
            alert.snapshot_paths = [str(frame)]
            alerts.append((alert.id, frame, keep))
        db.commit()

    alerting.prune_checkout_snapshots.run()

    with Session(engine) as db:
        for alert_id, frame, keep in alerts:
            assert db.get(Alert, alert_id).snapshot_paths == ([str(frame)] if keep else None)
            assert frame.exists() is keep


    business_id, business_frame, _ = alerts[2]
    aged_frame = business_frame.with_name("first_frame.jpg")
    aged_frame.write_bytes(b"older frame")
    with Session(engine) as db:
        alert = db.get(Alert, business_id)
        alert.snapshot_paths = [str(aged_frame), str(business_frame)]
        db.commit()

    expired_at = (now - timedelta(hours=49)).timestamp()
    os.utime(aged_frame, (expired_at, expired_at))
    alert_snapshots.prune_alert_snapshots.run()
    with Session(engine) as db:
        assert db.get(Alert, business_id).snapshot_paths == [str(aged_frame), str(business_frame)]
    assert not aged_frame.exists()
    assert business_frame.is_file()

    os.utime(business_frame, (expired_at, expired_at))
    alert_snapshots.prune_alert_snapshots.run()
    with Session(engine) as db:
        assert db.get(Alert, business_id).snapshot_paths is None
        after_hours_id, after_hours_frame, _ = alerts[3]
        assert db.get(Alert, after_hours_id).snapshot_paths == [str(after_hours_frame)]
        assert after_hours_frame.is_file()
    assert not business_frame.parent.exists()


def test_filmstrip_save_keeps_first_published_bytes(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "recordings_dir", str(tmp_path))
    path = tmp_path / "alert_snaps" / "5" / "7" / "store5_ts123.jpg"

    assert alert_snapshots._save_jpeg(
        b"first capture", store_id=5, alert_id=7, epoch_ts=123,
    ) == str(path)
    assert alert_snapshots._save_jpeg(
        b"retry capture", store_id=5, alert_id=7, epoch_ts=123,
    ) == str(path)

    assert path.read_bytes() == b"first capture"
    assert list(path.parent.iterdir()) == [path]


def test_filmstrip_does_not_reindex_an_empty_existing_file(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "recordings_dir", str(tmp_path))
    path = tmp_path / "alert_snaps" / "5" / "7" / "store5_ts123.jpg"
    path.parent.mkdir(parents=True)
    path.touch()

    assert alert_snapshots._save_jpeg(
        b"retry capture", store_id=5, alert_id=7, epoch_ts=123,
    ) is None
    assert path.read_bytes() == b""
    assert list(path.parent.iterdir()) == [path]


def test_filmstrip_failed_publication_exposes_no_partial_frame(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "recordings_dir", str(tmp_path))
    path = tmp_path / "alert_snaps" / "5" / "7" / "store5_ts123.jpg"

    def fail_publish(staged, destination):
        assert staged.read_bytes() == b"complete capture"
        assert staged.parent == path.parent
        assert destination == path
        assert not path.exists()
        raise PermissionError

    publish = Mock(side_effect=fail_publish)
    monkeypatch.setattr(alert_snapshots.os, "link", publish)

    assert alert_snapshots._save_jpeg(
        b"complete capture", store_id=5, alert_id=7, epoch_ts=123,
    ) is None
    publish.assert_called_once()
    assert list(path.parent.iterdir()) == []


@pytest.mark.parametrize("has_recorded_frame", [True, False])
def test_pre_event_frame_requires_recorded_footage(monkeypatch, has_recorded_frame):
    when = datetime(2026, 8, 25, 9, tzinfo=timezone.utc)
    recorded = b"recorded pre-event JPEG"
    live = b"current JPEG"
    pre = Mock(side_effect=lambda _camera, timestamp: recorded if has_recorded_frame and timestamp < when else None)
    redis_frame = Mock(return_value=live)
    save = Mock(return_value="stored")
    append = Mock()
    schedule = Mock()
    monkeypatch.setattr(alert_snapshots, "settings", SimpleNamespace(business_hours_snapshot_enabled=True))
    monkeypatch.setattr(alert_snapshots, "_extract_recording_frame", pre)
    monkeypatch.setattr(alert_snapshots, "_redis_frame", redis_frame)
    monkeypatch.setattr(alert_snapshots, "_save_jpeg", save)
    monkeypatch.setattr(alert_snapshots, "_append_path", append)
    monkeypatch.setattr(alert_snapshots.capture_filmstrip_frame, "apply_async", schedule)

    alert_snapshots.schedule_alert_filmstrip.run(5, 6, 7, "intrusion", when.timestamp())

    pre_at = when - timedelta(seconds=10)
    assert [call.args for call in pre.call_args_list if call.args[1] < when] == [(6, pre_at)]
    redis_frame.assert_called_once_with(6, when)
    saved = [(call.args[0], call.kwargs["epoch_ts"]) for call in save.call_args_list]
    current = (live, int(when.timestamp()))
    if has_recorded_frame:
        assert saved == [(recorded, int(pre_at.timestamp())), current]
    else:
        assert saved == [current]
    assert append.call_count == len(saved)
    assert [call.kwargs["eta"] for call in schedule.call_args_list] == [
        when + timedelta(seconds=off) for off in alert_snapshots.DEFAULT_POST_OFFSETS_S
    ]


@pytest.mark.parametrize(("exit_code", "output", "expected"), [
    (0, b"JPEG", b"JPEG"),
    (0, b"", None),
    (1, b"partial", None),
])
def test_pre_event_extractor_only_accepts_successful_ffmpeg_output(
    monkeypatch, tmp_path, exit_code, output, expected,
):
    when = datetime(2026, 8, 25, 9, tzinfo=timezone.utc)
    monkeypatch.setattr(settings, "recordings_dir", str(tmp_path))
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    directory = tmp_path / "clips" / "20260825_0700" / "0"
    directory.mkdir(parents=True)
    with Session(engine) as db:
        camera = Camera(name="Filmstrip test camera", brand="generic",
                        connection_type="lan_rtsp", host="127.0.0.1")
        db.add(camera)
        db.flush()
        camera_id = camera.id
        source = directory / f"{camera_id}.mp4"
        wrong_camera_source = directory / f"{camera_id + 1}.mp4"
        expired_source = directory / f"{camera_id}_expired.mp4"
        for path in (source, wrong_camera_source, expired_source):
            path.write_bytes(b"\x00\x00\x00\x09mdat\x01")
        for path, started, ended in (
            (source, when - timedelta(seconds=15), when + timedelta(seconds=1)),
            (wrong_camera_source, when - timedelta(seconds=10), None),
            (expired_source, when - timedelta(seconds=5), when - timedelta(seconds=1)),
        ):
            db.add(RecordingClip(
                camera_id=camera_id, window_id="20260825_0700",
                file_path=str(path), started_at=started, ended_at=ended,
                status="completed" if ended is not None else "recording",
            ))
        db.commit()

    encode = Mock(return_value=SimpleNamespace(returncode=exit_code, stdout=output))
    monkeypatch.setattr("app.database.SessionLocal", lambda: Session(engine))
    monkeypatch.setattr(alert_snapshots.subprocess, "run", encode)

    assert alert_snapshots._extract_recording_frame(camera_id, when) == expected

    args = encode.call_args.args[0]
    assert args[args.index("-ss") + 1] == "15"
    assert args[args.index("-i") + 1] == str(source)
    assert args[-1] == "pipe:1"
    assert encode.call_args.kwargs["stdout"] == alert_snapshots.subprocess.PIPE


@pytest.mark.parametrize(
    ("task_delay", "frame_delay", "expected"),
    [
        (1, -2, b"live JPEG"),
        (1, -4, None),
        (6, 5, None),
        (1, 2, None),
        (1, None, None),
        (1, float("nan"), None),
    ],
)
def test_live_frame_must_be_close_to_the_scheduled_time(monkeypatch, task_delay, frame_delay, expected):
    target = datetime(2026, 8, 25, 9, tzinfo=timezone.utc)
    timestamp = target.timestamp()
    frames = Mock()
    frames.latest_timestamped_jpeg.return_value = (
        (timestamp + frame_delay, b"live JPEG") if frame_delay is not None else None
    )
    monkeypatch.setattr("app.stream.frame_buffer.FrameBuffer", lambda: frames)
    monkeypatch.setattr(alert_snapshots.time, "time", lambda: timestamp + task_delay)

    assert alert_snapshots._redis_frame(6, target) == expected

    if task_delay <= alert_snapshots.FILMSTRIP_LIVE_TOLERANCE_SECONDS:
        frames.latest_timestamped_jpeg.assert_called_once_with(6)
    else:
        frames.latest_timestamped_jpeg.assert_not_called()


def test_live_frame_is_rejected_if_the_read_finishes_after_its_window(monkeypatch):
    target = datetime(2026, 8, 25, 9, tzinfo=timezone.utc)
    timestamp = target.timestamp()
    frames = Mock()
    frames.latest_timestamped_jpeg.return_value = (timestamp, b"live JPEG")
    monkeypatch.setattr("app.stream.frame_buffer.FrameBuffer", lambda: frames)
    monkeypatch.setattr(
        alert_snapshots, "time",
        SimpleNamespace(time=Mock(side_effect=[timestamp + 1, timestamp + 4])),
    )

    assert alert_snapshots._redis_frame(6, target) is None
    frames.latest_timestamped_jpeg.assert_called_once_with(6)


def test_filmstrip_append_preserves_a_parallel_update(monkeypatch):
    stale = SimpleNamespace(snapshot_paths=["first.jpg"])
    committed = SimpleNamespace(snapshot_paths=["first.jpg", "parallel.jpg"])
    db = Mock()

    def load(model, alert_id, *, populate_existing=False, with_for_update=False):
        assert model is Alert
        assert alert_id == 11
        return committed if populate_existing and with_for_update else stale

    db.get.side_effect = load
    monkeypatch.setattr("app.database.SessionLocal", lambda: nullcontext(db))

    alert_snapshots._append_path(11, "later.jpg")

    assert committed.snapshot_paths == ["first.jpg", "parallel.jpg", "later.jpg"]
    assert stale.snapshot_paths == ["first.jpg"]
    db.commit.assert_called_once_with()


@pytest.mark.parametrize(("paths", "incoming"), [
    (["first.jpg"], "first.jpg"),
    ([f"{index}.jpg" for index in range(alert_snapshots.MAX_SNAPSHOTS)], "extra.jpg"),
])
def test_filmstrip_locked_append_preserves_deduplication_and_limit(monkeypatch, paths, incoming):
    row = SimpleNamespace(snapshot_paths=paths.copy())
    db = Mock()
    db.get.return_value = row
    monkeypatch.setattr("app.database.SessionLocal", lambda: nullcontext(db))

    alert_snapshots._append_path(11, incoming)

    db.get.assert_called_once_with(Alert, 11, populate_existing=True, with_for_update=True)
    db.commit.assert_not_called()
    assert row.snapshot_paths == paths


def test_post_event_frame_prefers_recorded_footage(monkeypatch):
    target = datetime(2026, 8, 25, 9, tzinfo=timezone.utc)
    extract = Mock(return_value=b"recorded frame")
    live = Mock()
    save = Mock(return_value="stored")
    append = Mock()
    monkeypatch.setattr(alert_snapshots, "_extract_recording_frame", extract)
    monkeypatch.setattr(alert_snapshots, "_redis_frame", live)
    monkeypatch.setattr(alert_snapshots, "_save_jpeg", save)
    monkeypatch.setattr(alert_snapshots, "_append_path", append)

    alert_snapshots.capture_filmstrip_frame.run(5, 6, 7, int(target.timestamp()))

    extract.assert_called_once_with(6, target)
    live.assert_not_called()
    save.assert_called_once_with(b"recorded frame", store_id=7, alert_id=5, epoch_ts=int(target.timestamp()))
    append.assert_called_once_with(5, "stored")
