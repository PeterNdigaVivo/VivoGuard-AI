from __future__ import annotations

import shutil
import subprocess
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.models import Alert, Camera, DetectionEvent, RecordingClip, Store, Zone
from app.tasks import recorder
from app.tasks.recorder import (
    _clip_source_matches_event, _entrance_clip_for,
    _pending_alert_clip_rows, _pending_open_close_clip_rows, _prunable_alert_clip_rows,
    _recording_covers_event,
)


_MP4_HEADER = b"\x00\x00\x00\x08moov"
_MP4_MEDIA = b"\x00\x00\x00\x09mdat\x01"


def _session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def test_closed_recording_must_cover_event_timestamp(tmp_path):
    event_ts = datetime(2026, 8, 24, 9, 30, tzinfo=timezone.utc)
    path = tmp_path / "old.mp4"
    path.write_bytes(b"old recording")
    clip = RecordingClip(
        camera_id=1, window_id="old", file_path=str(path),
        started_at=event_ts - timedelta(minutes=30),
        ended_at=event_ts - timedelta(seconds=1), status="completed",
    )

    assert _recording_covers_event(clip, event_ts) is False


@pytest.mark.parametrize("status", ["recording", "completed"])
def test_source_coverage_requires_nonempty_media(tmp_path, status):
    event_ts = datetime.now(timezone.utc)
    path = tmp_path / "source.mp4"
    clip = RecordingClip(
        camera_id=1, window_id="current", file_path=str(path),
        started_at=event_ts - timedelta(minutes=1), status=status,
        ended_at=event_ts + timedelta(seconds=1) if status == "completed" else None,
    )

    assert not _recording_covers_event(clip, event_ts)
    path.touch()
    assert not _recording_covers_event(clip, event_ts)
    path.write_bytes(b"recorded source fixture")
    assert _recording_covers_event(clip, event_ts)


@pytest.mark.parametrize(
    "unusable",
    ["ended", "missing_path", "empty_path", "deleted", "missing_file", "empty_file",
     "wrong_camera", "wrong_recorded_store", "headers_only", "truncated_media"],
)
def test_entrance_selection_reaches_valid_source_after_unusable_rows(tmp_path, monkeypatch, unusable):
    monkeypatch.setattr(recorder.settings, "recordings_dir", str(tmp_path))
    db = _session()
    store = Store(name="Evidence Store", country="Kenya")
    previous_store = Store(name="Previous Store", country="Kenya")
    db.add_all([store, previous_store]); db.flush()
    anchor = Camera(
        name="Anchor", brand="generic", connection_type="lan_rtsp",
        host="127.0.0.1", store_id=store.id,
    )
    entrance = Camera(
        name="Entrance", brand="generic", connection_type="lan_rtsp",
        host="127.0.0.2", store_id=store.id,
    )
    db.add_all([anchor, entrance]); db.flush()
    db.add(Zone(
        camera_id=entrance.id, name="Door", shape="polygon",
        polygon_coords_json=[[0, 0], [1, 0], [1, 1]],
        detection_types_json=["entry_exit"],
    ))
    event_ts = datetime(2026, 8, 24, 9, 30, tzinfo=timezone.utc)
    window_id = "20260824_0900"
    source_dir = tmp_path / "clips" / window_id / str(store.id)
    source_dir.mkdir(parents=True)
    valid_path = source_dir / f"{entrance.id}.mp4"
    source_camera_id = anchor.id if unusable == "wrong_camera" else entrance.id
    recorded_store = previous_store if unusable == "wrong_recorded_store" else store
    unusable_dir = source_dir.parent / str(recorded_store.id)
    unusable_dir.mkdir(exist_ok=True)
    unusable_path = unusable_dir / f"{source_camera_id}_unusable.mp4"
    valid_path.write_bytes(_MP4_HEADER + _MP4_MEDIA)
    if unusable != "missing_file":
        unusable_path.write_bytes({
            "empty_file": b"",
            "headers_only": _MP4_HEADER,
            "truncated_media": _MP4_HEADER + _MP4_MEDIA[:-1],
        }.get(unusable, _MP4_HEADER + _MP4_MEDIA))
    valid = RecordingClip(
        camera_id=entrance.id, store_id=store.id, window_id=window_id,
        file_path=str(valid_path), started_at=event_ts - timedelta(hours=1),
        ended_at=event_ts + timedelta(minutes=1), status="completed",
    )
    paths = {"missing_path": None, "empty_path": ""}
    ended_at = event_ts + timedelta(minutes=1)
    if unusable == "ended":
        ended_at = event_ts - timedelta(minutes=5)
    status = "deleted" if unusable == "deleted" else "completed"
    db.add(valid)
    for index in range(21):
        db.add(RecordingClip(
            camera_id=entrance.id, store_id=recorded_store.id, window_id=window_id,
            file_path=paths.get(unusable, str(unusable_path)),
            started_at=event_ts - timedelta(minutes=10, seconds=index),
            ended_at=ended_at, status=status,
        ))
    db.flush()
    event = DetectionEvent(
        camera_id=anchor.id, detection_type="shop_open_close", confidence=1,
        bbox_json=[0, 0, 1, 1], timestamp=event_ts,
        extra={"store_id": store.id},
    )

    selected = _entrance_clip_for(db, event, event_ts)

    assert selected.id == valid.id


def test_cross_camera_evidence_requires_same_store_entrance(tmp_path):
    db = _session()
    store = Store(name="Bound Store", country="Kenya")
    other_store = Store(name="Other Store", country="Kenya")
    db.add_all([store, other_store]); db.flush()
    anchor = Camera(
        name="Anchor", brand="generic", connection_type="lan_rtsp",
        host="127.0.0.1", store_id=store.id,
    )
    entrance = Camera(
        name="Entrance", brand="generic", connection_type="lan_rtsp",
        host="127.0.0.2", store_id=store.id,
    )
    wrong_store = Camera(
        name="Wrong entrance", brand="generic", connection_type="lan_rtsp",
        host="127.0.0.3", store_id=other_store.id,
    )
    db.add_all([anchor, entrance, wrong_store]); db.flush()
    db.add_all([
        Zone(camera_id=entrance.id, name="Door", shape="polygon",
             polygon_coords_json=[[0, 0], [1, 0], [1, 1]],
             detection_types_json=["entry_exit"]),
        Zone(camera_id=wrong_store.id, name="Other door", shape="polygon",
             polygon_coords_json=[[0, 0], [1, 0], [1, 1]],
             detection_types_json=["entry_exit"]),
    ])
    db.flush()
    event = DetectionEvent(
        camera_id=anchor.id, detection_type="shop_open_close", confidence=1,
        bbox_json=[0, 0, 1, 1], extra={"store_id": store.id},
    )
    valid = RecordingClip(
        camera_id=entrance.id, store_id=store.id, window_id="valid",
        file_path=str(tmp_path / "valid.mp4"),
    )
    invalid = RecordingClip(
        camera_id=wrong_store.id, store_id=other_store.id, window_id="invalid",
        file_path=str(tmp_path / "invalid.mp4"),
    )

    assert _clip_source_matches_event(db, event, valid) is True
    assert _clip_source_matches_event(db, event, invalid) is False
    event.extra = {"store_id": other_store.id}
    assert _clip_source_matches_event(db, event, invalid) is False
    select_source = Mock()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(recorder, "_first_covering_recording", select_source)
        assert _entrance_clip_for(db, event, datetime.now(timezone.utc)) is None
    select_source.assert_not_called()

    event.extra = {}
    assert _clip_source_matches_event(db, event, valid) is True
    valid.store_id = None
    assert _clip_source_matches_event(db, event, valid) is True
    invalid.store_id = store.id
    assert _clip_source_matches_event(db, event, invalid) is False
    event.detection_type = "intrusion"
    assert _clip_source_matches_event(db, event, valid) is False


@pytest.mark.parametrize("unusable_source", [
    "missing_path", "empty_path", "known_empty", "legacy_empty", "missing_file", "wrong_store",
    "headers_only", "truncated_media",
])
def test_pending_clip_batch_excludes_completed_work_and_unusable_sources(
    tmp_path, monkeypatch, unusable_source,
):
    monkeypatch.setattr(recorder.settings, "recordings_dir", str(tmp_path))
    db = _session()
    camera = Camera(
        name="Busy Camera", brand="generic", connection_type="lan_rtsp",
        host="127.0.0.5",
    )
    db.add(camera); db.flush()
    now = datetime(2026, 8, 25, 9, 0, tzinfo=timezone.utc)
    window_id = "20260825_0700"
    source_dir = tmp_path / "clips" / window_id / "0"
    source_dir.mkdir(parents=True)
    source = source_dir / f"{camera.id}.mp4"
    source.write_bytes(_MP4_HEADER + _MP4_MEDIA)
    recording = RecordingClip(
        camera_id=camera.id, window_id=window_id, file_path=str(source),
        started_at=now - timedelta(hours=1),
        ended_at=now + timedelta(hours=1), status="completed",
    )
    empty_file = source_dir / f"{camera.id}_empty.mp4"
    empty_file.touch()
    wrong_store = source_dir.parent / "2" / f"{camera.id}.mp4"
    wrong_store.parent.mkdir()
    wrong_store.write_bytes(_MP4_HEADER + _MP4_MEDIA)
    incomplete = source_dir / f"{camera.id}_incomplete.mp4"
    incomplete.write_bytes({
        "headers_only": _MP4_HEADER,
        "truncated_media": _MP4_HEADER + _MP4_MEDIA[:-1],
    }.get(unusable_source, b""))
    unusable_path = {
        "missing_path": None,
        "empty_path": "",
        "known_empty": str(empty_file),
        "legacy_empty": str(empty_file),
        "missing_file": str(source_dir / f"{camera.id}_missing.mp4"),
        "wrong_store": str(wrong_store),
        "headers_only": str(incomplete),
        "truncated_media": str(incomplete),
    }[unusable_source]
    # Legacy candidate rows span more than one database fetch batch.
    failures = 105 if unusable_source in {
        "legacy_empty", "missing_file", "wrong_store", "headers_only", "truncated_media",
    } else 1
    db.add(recording)
    db.add_all(
        RecordingClip(
            camera_id=camera.id, window_id=window_id, file_path=unusable_path,
            started_at=now - timedelta(minutes=30),
            ended_at=now + timedelta(minutes=1), status="completed",
            file_size_mb=0 if unusable_source == "known_empty" else None,
        )
        for _ in range(failures)
    )
    completed_event = DetectionEvent(
        camera_id=camera.id, detection_type="intrusion", confidence=0.9,
        bbox_json=[0, 0, 1, 1], timestamp=now,
        extra={"alert_clip_path": "/clips/already-done.mp4"},
    )
    missing_event = DetectionEvent(
        camera_id=camera.id, detection_type="intrusion", confidence=0.9,
        bbox_json=[0, 0, 1, 1], timestamp=now - timedelta(minutes=10),
        extra={},
    )
    outage_event = DetectionEvent(
        camera_id=camera.id, detection_type="camera_offline", confidence=1,
        bbox_json=[0, 0, 1, 1], timestamp=now - timedelta(minutes=15),
        extra={"rule": "camera_offline"},
    )
    db.add_all([completed_event, missing_event, outage_event]); db.flush()
    completed_alert = Alert(
        event_id=completed_event.id, created_at=now,
    )
    missing_alert = Alert(
        event_id=missing_event.id, created_at=now - timedelta(minutes=10),
    )
    outage_alert = Alert(event_id=outage_event.id, created_at=outage_event.timestamp)
    db.add_all([completed_alert, missing_alert, outage_alert]); db.commit()

    rows = _pending_alert_clip_rows(
        db, now - timedelta(hours=2), limit=1,
    )

    assert [(alert.id, clip.id) for alert, _event, clip in rows] == [
        (missing_alert.id, recording.id),
    ]


def test_pending_clip_batch_prioritizes_distinct_alerts_before_fallbacks(tmp_path, monkeypatch):
    monkeypatch.setattr(recorder.settings, "recordings_dir", str(tmp_path))
    now = datetime(2026, 8, 25, 9, 0, tzinfo=timezone.utc)
    window = "20260825_0700"
    source_dir = tmp_path / "clips" / window / "0"
    source_dir.mkdir(parents=True)
    with _session() as db:
        cameras = [
            Camera(name=f"Camera {index}", brand="generic",
                   connection_type="lan_rtsp", host="127.0.0.1")
            for index in range(2)
        ]
        db.add_all(cameras)
        db.flush()
        alerts = []
        recordings = []
        for camera, alert_age, recording_count in zip(cameras, (2, 1), (4, 1)):
            event_at = now - timedelta(minutes=alert_age)
            event = DetectionEvent(
                camera_id=camera.id, detection_type="intrusion", confidence=0.9,
                bbox_json=[0, 0, 1, 1], timestamp=event_at, extra={},
            )
            db.add(event)
            db.flush()
            alert = Alert(event_id=event.id, created_at=event_at)
            db.add(alert)
            alerts.append(alert)
            camera_recordings = []
            for attempt in range(recording_count):
                path = source_dir / f"{camera.id}_{attempt}.mp4"
                path.write_bytes(_MP4_HEADER + _MP4_MEDIA)
                recording = RecordingClip(
                    camera_id=camera.id, window_id=window, file_path=str(path),
                    started_at=event_at - timedelta(minutes=attempt + 1),
                    ended_at=now, status="completed",
                )
                db.add(recording)
                camera_recordings.append(recording)
            recordings.append(camera_recordings)
        db.commit()

        since = now - timedelta(hours=1)
        primary = [(alerts[0].id, recordings[0][0].id), (alerts[1].id, recordings[1][0].id)]
        fallback = (alerts[0].id, recordings[0][1].id)
        for limit, expected in [(0, []), (1, primary[:1]), (2, primary), (4, [*primary, fallback])]:
            rows = _pending_alert_clip_rows(db, since, limit=limit)
            assert [(alert.id, clip.id) for alert, _event, clip in rows] == expected


def test_open_close_backfill_excludes_completed_clips_before_limit():
    now = datetime(2026, 8, 25, 9, 0, tzinfo=timezone.utc)
    with _session() as db:
        camera = Camera(
            name="Unrecorded Anchor", brand="generic", connection_type="lan_rtsp",
            host="127.0.0.1",
        )
        db.add(camera); db.flush()

        cases = [
            (now, "shop_open_close", {"alert_clip_path": "/clips/done.mp4"}),
            (now, "intrusion", {}),
            (now - timedelta(minutes=5), "shop_open_close", {"alert_clip_path": ""}),
            (now - timedelta(minutes=10), "shop_open_close", {}),
            (now - timedelta(minutes=15), "shop_open_close", None),
            (now - timedelta(days=2), "shop_open_close", {}),
        ]
        alerts = []
        for timestamp, detection_type, extra in cases:
            event = DetectionEvent(
                camera_id=camera.id, detection_type=detection_type, confidence=0.9,
                bbox_json=[0, 0, 1, 1], timestamp=timestamp, extra=extra,
            )
            db.add(event); db.flush()
            alert = Alert(event_id=event.id, created_at=timestamp)
            db.add(alert)
            alerts.append(alert)
        db.flush()

        rows = _pending_open_close_clip_rows(db, now - timedelta(days=1), limit=3)

        assert [alert.id for alert, _event in rows] == [alert.id for alert in alerts[2:5]]


def test_clip_recovery_respects_terminal_clip_retention(monkeypatch, tmp_path):
    monkeypatch.setattr(recorder.settings, "recordings_dir", str(tmp_path))
    monkeypatch.setattr(recorder.settings, "recording_alert_clip_retention_hours", 2)
    now = datetime.now(timezone.utc)
    old = now - timedelta(hours=3)
    recent = now - timedelta(hours=1)
    cases = [
        ("dismissed", old, None, False),
        ("resolved", old, None, False),
        ("confirmed", old, old, False),
        ("new", old, None, True),
        ("escalated", old, None, True),
        ("confirmed", old, None, True),
        ("dismissed", recent, None, True),
    ]
    with _session() as db:
        camera = Camera(
            name="Retention Camera", brand="generic", connection_type="lan_rtsp",
            host="127.0.0.1",
        )
        db.add(camera)
        db.flush()
        source = _extraction_source(tmp_path, f"{camera.id}.mp4")
        source.write_bytes(_MP4_HEADER + _MP4_MEDIA)
        db.add(RecordingClip(
            camera_id=camera.id, window_id="20260825_0900", file_path=str(source),
            started_at=now - timedelta(hours=4), ended_at=now, status="completed",
        ))
        expected = set()
        for status, timestamp, resolved_at, recoverable in cases:
            event = DetectionEvent(
                camera_id=camera.id, detection_type="shop_open_close", confidence=0.9,
                bbox_json=[0, 0, 1, 1], timestamp=timestamp, extra={},
            )
            db.add(event)
            db.flush()
            alert = Alert(
                event_id=event.id, status=status, created_at=timestamp, resolved_at=resolved_at,
            )
            db.add(alert)
            db.flush()
            if recoverable:
                expected.add(alert.id)

        since = now - timedelta(hours=4)
        assert {row[0].id for row in _pending_alert_clip_rows(db, since)} == expected
        assert {row[0].id for row in _pending_open_close_clip_rows(db, since)} == expected


@pytest.mark.parametrize(
    ("successful_source", "expected_attempts"),
    [(3, [3]), (2, [3, 2]), (None, [3, 2])],
)
def test_clip_extractor_retries_one_distinct_overlapping_source(
    monkeypatch, tmp_path, successful_source, expected_attempts,
):
    event_ts = datetime(2026, 8, 25, 9, 0, tzinfo=timezone.utc)
    alert = SimpleNamespace(id=1)
    event = SimpleNamespace(timestamp=event_ts, detection_type="intrusion", extra={})
    outside, newest, fallback, third = [
        SimpleNamespace(
            id=source_id,
            file_path=str(tmp_path / f"{source_id}.mp4"),
            started_at=event_ts - timedelta(minutes=10),
            ended_at=event_ts + timedelta(seconds=end_offset),
        )
        for source_id, end_offset in [(4, -1), (3, 30), (2, 30), (1, 30)]
    ]
    for source in (outside, newest, fallback, third):
        Path(source.file_path).write_bytes(b"recorded source fixture")
    rows = [(alert, event, source) for source in (outside, newest, newest, fallback, third)]
    attempted = []

    def extract(_db, _alert, _event, clip, _timestamp):
        attempted.append(clip.id)
        return clip.id == successful_source

    monkeypatch.setattr(recorder.settings, "recording_enabled", True)
    monkeypatch.setattr(recorder.settings, "recordings_dir", str(tmp_path))
    monkeypatch.setattr("app.database.SessionLocal", lambda: nullcontext(object()))
    monkeypatch.setattr(recorder, "_alert_clips_root", lambda: tmp_path)
    monkeypatch.setattr(recorder, "_pending_alert_clip_rows", lambda *_args: rows)
    monkeypatch.setattr(recorder, "_pending_open_close_clip_rows", lambda *_args: [])
    monkeypatch.setattr(recorder, "_extract_one", extract)

    recorder.extract_pending_clips.run()

    assert attempted == expected_attempts


@pytest.mark.parametrize("backfill", [False, True])
@pytest.mark.parametrize("entrance_succeeds", [False, True])
@pytest.mark.parametrize("opening_timestamp", ["absent", "observed", "invalid", "future"])
def test_open_clip_falls_back_to_event_recording_after_entrance_failure(
    monkeypatch, tmp_path, backfill, entrance_succeeds, opening_timestamp,
):
    event_ts = datetime(2026, 8, 25, 9, 0, tzinfo=timezone.utc)
    alert = SimpleNamespace(id=1)
    saved_at = event_ts if opening_timestamp == "absent" else event_ts + timedelta(minutes=20)
    extra = {"rule": "shop_opened_inferred"}
    if opening_timestamp != "absent":
        extra["opened_at_iso"] = {
            "observed": event_ts.astimezone(timezone(timedelta(hours=3))).isoformat(),
            "invalid": "unreadable",
            "future": (saved_at + timedelta(seconds=1)).isoformat(),
        }[opening_timestamp]
    event = SimpleNamespace(
        camera_id=1, timestamp=saved_at, detection_type="shop_open_close", extra=extra,
    )
    source_dir = tmp_path / "clips" / "20260825_0900" / "0"
    source_dir.mkdir(parents=True)
    recorded_until = event_ts if opening_timestamp == "observed" else saved_at
    entrance, own, unused = [
        SimpleNamespace(
            id=source_id, camera_id=camera_id, store_id=None, window_id="20260825_0900",
            file_path=str(source_dir / f"{camera_id}_{source_id}.mp4"),
            started_at=event_ts - timedelta(minutes=10),
            ended_at=recorded_until + timedelta(minutes=1),
        )
        for source_id, camera_id in [(2, 2), (1, 1), (3, 1)]
    ]
    for source in (entrance, own, unused):
        Path(source.file_path).write_bytes(_MP4_HEADER + _MP4_MEDIA)
    db = Mock()
    candidates = MagicMock()
    candidates.__iter__.return_value = [own, unused]
    db.scalars.return_value = candidates
    attempted = []

    def extract(_db, _alert, _event, source, timestamp):
        attempted.append((source.id, timestamp))
        return source.id == entrance.id and entrance_succeeds

    rows = [] if backfill else [(alert, event, own), (alert, event, unused)]
    pending = [(alert, event)] if backfill else []
    monkeypatch.setattr(recorder.settings, "recording_enabled", True)
    monkeypatch.setattr(recorder.settings, "recordings_dir", str(tmp_path))
    monkeypatch.setattr("app.database.SessionLocal", lambda: nullcontext(db))
    monkeypatch.setattr(recorder, "_alert_clips_root", lambda: tmp_path)
    monkeypatch.setattr(recorder, "_pending_alert_clip_rows", lambda *_args: rows)
    monkeypatch.setattr(recorder, "_pending_open_close_clip_rows", lambda *_args: pending)
    monkeypatch.setattr(recorder, "_entrance_clip_for", lambda *_args: entrance)
    monkeypatch.setattr(recorder, "_extract_one", extract)

    recorder.extract_pending_clips.run()

    expected = [entrance.id] if entrance_succeeds else [entrance.id, own.id]
    if opening_timestamp in ("invalid", "future"):
        expected = []
    assert attempted == [(source_id, event_ts) for source_id in expected]
    assert event.timestamp == saved_at
    if backfill and expected and not entrance_succeeds:
        candidates.close.assert_called_once_with()


def test_overlapping_extractor_skips_candidate_selection_without_blocking_tick(
    monkeypatch, tmp_path,
):
    db = Mock()
    open_session = Mock(side_effect=lambda: nullcontext(db))
    tick = Mock()

    def select_candidates(_db, _since):
        recorder.extract_pending_clips.run()
        recorder.tick.run()
        return []

    pending = Mock(side_effect=select_candidates)
    monkeypatch.setattr(recorder.settings, "recording_enabled", True)
    monkeypatch.setattr(recorder.settings, "recordings_dir", str(tmp_path))
    monkeypatch.setattr("app.database.SessionLocal", open_session)
    monkeypatch.setattr(recorder, "_pending_alert_clip_rows", pending)
    monkeypatch.setattr(recorder, "_pending_open_close_clip_rows", lambda *_args: [])
    monkeypatch.setattr(recorder, "_redis", Mock())
    monkeypatch.setattr(recorder, "_run_tick", tick)

    recorder.extract_pending_clips.run()

    open_session.assert_called_once_with()
    assert pending.call_count == 1
    tick.assert_called_once()

    pending.side_effect = None
    pending.return_value = []
    recorder.extract_pending_clips.run()
    assert pending.call_count == 2


def _extraction_source(tmp_path, filename="2.mp4"):
    source = tmp_path / "clips" / "20260825_0900" / "0" / filename
    source.parent.mkdir(parents=True)
    return source


@pytest.mark.parametrize("source_layout", [
    "outside_recorder", "wrong_window", "wrong_store", "wrong_camera", "non_mp4",
])
def test_extraction_refuses_a_source_outside_its_recording_layout(
    monkeypatch, tmp_path, source_layout,
):
    now = datetime(2026, 8, 25, 9, 0, tzinfo=timezone.utc)
    source = tmp_path.joinpath(*{
        "outside_recorder": ("external", "2.mp4"),
        "wrong_window": ("clips", "20260825_0700", "0", "2.mp4"),
        "wrong_store": ("clips", "20260825_0900", "3", "2.mp4"),
        "wrong_camera": ("clips", "20260825_0900", "0", "22_attempt.mp4"),
        "non_mp4": ("clips", "20260825_0900", "0", "2.mkv"),
    }[source_layout])
    source.parent.mkdir(parents=True)
    source.write_bytes(_MP4_HEADER + _MP4_MEDIA)
    clip = RecordingClip(
        id=3, camera_id=2, window_id="20260825_0900", file_path=str(source),
        started_at=now - timedelta(minutes=1),
        ended_at=now + timedelta(minutes=1), status="completed",
    )
    event = SimpleNamespace(camera_id=2, detection_type="intrusion", extra={})
    db = Mock()
    encode = Mock()
    monkeypatch.setattr(recorder.settings, "recordings_dir", str(tmp_path))
    monkeypatch.setattr(recorder, "_alert_clips_root", lambda: tmp_path)
    monkeypatch.setattr(recorder.subprocess, "run", encode)

    assert not recorder._extract_one(db, SimpleNamespace(id=1), event, clip, now)
    encode.assert_not_called()
    db.commit.assert_not_called()
    assert event.extra == {}


@pytest.mark.parametrize(
    "scenario", [
        "complete", "ffmpeg", "timeout", "checksum", "audio_only", "zero_frames",
        "ends_before_event", "active_short", "active_ready",
    ],
)
def test_extraction_publishes_only_usable_hashed_video(monkeypatch, tmp_path, scenario):
    event_ts = datetime(2026, 8, 25, 9, 0, tzinfo=timezone.utc)
    alert = SimpleNamespace(id=1)
    published = tmp_path / "1.mp4"
    previous_bytes = b"previous clip"
    published.write_bytes(previous_bytes)
    original_extra = {"alert_clip_path": str(published),
                      "alert_clip_sha256": sha256(previous_bytes).hexdigest()}
    event = SimpleNamespace(camera_id=2, detection_type="intrusion", extra=original_extra)
    filename = {"complete": "2_" + "a" * 32 + ".mp4",
                "active_ready": "2_" + "1" * 19 + ".mp4"}.get(scenario, "2.mp4")
    source = _extraction_source(tmp_path, filename)
    source.write_bytes(_MP4_HEADER + _MP4_MEDIA)
    clip = RecordingClip(
        id=3, camera_id=2, window_id="20260825_0900", file_path=str(source),
        started_at=event_ts - timedelta(minutes=10),
        ended_at=event_ts + timedelta(minutes=1), status="completed",
    )

    if scenario in {"active_short", "active_ready"}:
        clip.ended_at = None
        clip.status = "recording"

    encoded = b"new encoded clip"

    def encode(cmd, **kwargs):
        if cmd[0] == "ffprobe":
            assert cmd[cmd.index("-select_streams") + 1] == "v:0"
            duration = {
                "ends_before_event": b"4.0",
                "active_short": b"18.0",
            }.get(scenario, b"30.0")
            return SimpleNamespace(returncode=0, stdout=duration)
        assert Path(cmd[cmd.index("-i") + 1]) == source.resolve()
        assert cmd[cmd.index("-progress") + 1] == "pipe:1"
        assert kwargs["stdout"] == recorder.subprocess.PIPE
        staged = Path(cmd[-1])
        assert staged.parent.parent == tmp_path
        staged.write_bytes(encoded)
        assert published.read_bytes() == previous_bytes
        if scenario == "timeout":
            raise recorder.subprocess.TimeoutExpired(cmd, 180)
        progress = {
            "audio_only": b"total_size=200\nprogress=end\n",
            "zero_frames": b"frame=0\nprogress=continue\nframe=  0\nprogress=end\n",
        }.get(scenario, b"frame=0\nprogress=continue\nframe=  5\nprogress=end\n")
        return SimpleNamespace(returncode=int(scenario == "ffmpeg"), stdout=progress)

    def fail_checksum(_path):
        raise OSError("unreadable staged clip")

    monkeypatch.setattr(recorder.settings, "recordings_dir", str(tmp_path))
    monkeypatch.setattr(recorder, "_alert_clips_root", lambda: tmp_path)
    monkeypatch.setattr(recorder.settings, "incident_foundations_enabled", False)
    monkeypatch.setattr(recorder.subprocess, "run", encode)
    if scenario == "checksum":
        monkeypatch.setattr(recorder, "evidence_sha256", fail_checksum)

    db = Mock()
    should_publish = scenario in {"complete", "active_ready"}
    assert recorder._extract_one(db, alert, event, clip, event_ts) is should_publish
    assert set(tmp_path.iterdir()) == {published, tmp_path / "clips"}
    assert source.read_bytes() == _MP4_HEADER + _MP4_MEDIA
    if should_publish:
        assert published.read_bytes() == encoded
        assert event.extra["alert_clip_sha256"] == sha256(encoded).hexdigest()
        assert event.extra["alert_clip_source_recording_id"] == clip.id
        db.commit.assert_called_once_with()
    else:
        assert published.read_bytes() == previous_bytes
        assert event.extra == original_extra
        db.commit.assert_not_called()


@pytest.mark.parametrize("detection_type", ["intrusion", "shop_open_close"])
def test_recent_event_waits_for_post_event_window(monkeypatch, tmp_path, detection_type):
    now = datetime(2026, 8, 25, 9, 0, tzinfo=timezone.utc)
    event_ts = now - timedelta(seconds=5)
    monkeypatch.setattr(recorder, "datetime", SimpleNamespace(now=lambda _tz: now))
    event = SimpleNamespace(camera_id=2, detection_type=detection_type, extra={})
    source = _extraction_source(tmp_path)
    source.write_bytes(_MP4_HEADER + _MP4_MEDIA)
    clip = RecordingClip(
        id=3, camera_id=2, window_id="20260825_0900", file_path=str(source),
        started_at=event_ts - timedelta(minutes=1), status="recording",
    )
    encode = Mock(return_value=SimpleNamespace(returncode=1))
    monkeypatch.setattr(recorder.subprocess, "run", encode)
    monkeypatch.setattr(recorder.settings, "recordings_dir", str(tmp_path))
    monkeypatch.setattr(recorder, "_alert_clips_root", lambda: tmp_path)
    db = Mock()

    assert not recorder._extract_one(db, SimpleNamespace(id=1), event, clip, event_ts)
    encode.assert_not_called()
    db.commit.assert_not_called()
    assert event.extra == {}


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="FFmpeg and ffprobe are required",
)
@pytest.mark.parametrize("with_video", [True, False], ids=["video", "audio_only"])
def test_clip_publish_checks_encoded_video_frames(monkeypatch, tmp_path, with_video):
    source = _extraction_source(tmp_path)
    media_args = (
        ["-i", "color=size=64x64:rate=5", "-c:v", "mpeg4"]
        if with_video else ["-i", "sine=frequency=400", "-c:a", "aac"]
    )
    subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi",
         *media_args, "-t", "1", str(source)],
        check=True, capture_output=True, timeout=10,
    )
    event_ts = datetime(2026, 8, 25, 9, 0, tzinfo=timezone.utc)
    event = SimpleNamespace(camera_id=2, detection_type="intrusion", extra={})
    clip = RecordingClip(
        id=3, camera_id=2, window_id="20260825_0900", file_path=str(source),
        started_at=event_ts, ended_at=event_ts + timedelta(seconds=1), status="completed",
    )
    db = Mock()
    monkeypatch.setattr(recorder.settings, "recordings_dir", str(tmp_path))
    monkeypatch.setattr(recorder, "_alert_clips_root", lambda: tmp_path)
    monkeypatch.setattr(recorder.settings, "incident_foundations_enabled", False)

    assert recorder._extract_one(db, SimpleNamespace(id=1), event, clip, event_ts) is with_video

    output = tmp_path / "1.mp4"
    assert output.is_file() is with_video
    assert db.commit.call_count == int(with_video)
    if with_video:
        assert event.extra["alert_clip_sha256"] == sha256(output.read_bytes()).hexdigest()
    else:
        assert event.extra == {}


def test_alert_clip_pruning_protects_unresolved_and_escalated_evidence():
    db = _session()
    store = Store(name="Retention Store", country="Kenya")
    db.add(store); db.flush()
    camera = Camera(
        name="Retention Camera", brand="generic", connection_type="lan_rtsp",
        host="127.0.0.4", store_id=store.id,
    )
    db.add(camera); db.flush()
    now = datetime(2026, 8, 25, 9, 0, tzinfo=timezone.utc)
    cutoff = now - timedelta(hours=48)
    cases = [
        ("dismissed", None, now - timedelta(hours=72), True),
        ("confirmed", now - timedelta(hours=60), now - timedelta(hours=72), True),
        ("resolved", now - timedelta(hours=60), now - timedelta(hours=72), True),
        ("new", None, now - timedelta(hours=72), False),
        ("escalated", None, now - timedelta(hours=72), False),
        ("confirmed", None, now - timedelta(hours=72), False),
        ("dismissed", None, now - timedelta(hours=12), False),
    ]
    expected: set[int] = set()
    for status, resolved_at, created_at, prunable in cases:
        event = DetectionEvent(
            camera_id=camera.id, detection_type="intrusion", confidence=0.9,
            bbox_json=[0, 0, 1, 1],
            extra={"alert_clip_path": f"/clips/{status}-{created_at.hour}.mp4"},
        )
        db.add(event); db.flush()
        alert = Alert(
            event_id=event.id, status=status, resolved_at=resolved_at,
            created_at=created_at,
        )
        db.add(alert); db.flush()
        if prunable:
            expected.add(alert.id)
    db.commit()

    rows = _prunable_alert_clip_rows(db, cutoff)

    assert {alert.id for alert, _event in rows} == expected


def test_alert_clip_retention_retries_failed_file_removal(monkeypatch, tmp_path, caplog):
    clip_directory = tmp_path / "alert_clips"
    clip_directory.mkdir()
    with _session() as db:
        camera = Camera(
            name="Retention Camera", brand="generic", connection_type="lan_rtsp",
            host="127.0.0.1",
        )
        db.add(camera); db.flush()
        old = datetime.now(timezone.utc) - timedelta(days=7)
        event = DetectionEvent(
            camera_id=camera.id, detection_type="intrusion", confidence=0.9,
            bbox_json=[0, 0, 1, 1], timestamp=old,
        )
        db.add(event); db.flush()
        alert = Alert(event_id=event.id, status="resolved", created_at=old, resolved_at=old)
        db.add(alert); db.flush()
        clip = clip_directory / f"{alert.id}.mp4"
        clip.write_bytes(b"test recording")
        evidence = {"alert_clip_path": str(clip), "alert_clip_source_camera_id": camera.id,
                    "alert_clip_sha256": "a" * 64, "other": "retain"}
        event.extra = evidence
        db.commit()
        monkeypatch.setattr("app.database.SessionLocal", lambda: nullcontext(db))
        monkeypatch.setattr(recorder.settings, "recordings_dir", str(tmp_path))
        monkeypatch.setattr(recorder.settings, "recording_alert_clip_retention_hours", 48)
        unlink = Path.unlink

        def denied(path, *, missing_ok=False):
            if path == clip:
                raise PermissionError("private storage diagnostic")
            return unlink(path, missing_ok=missing_ok)

        with monkeypatch.context() as patch:
            patch.setattr(Path, "unlink", denied)
            recorder.prune_alert_clips.run()

        db.refresh(event)
        assert clip.exists()
        assert event.extra == evidence
        assert "removal failed for 1 retention candidate(s)" in caplog.text
        assert str(clip) not in caplog.text
        assert "private storage diagnostic" not in caplog.text

        recorder.prune_alert_clips.run()

        db.refresh(event)
        assert not clip.exists()
        assert event.extra == {"other": "retain"}


@pytest.mark.parametrize("storage", ["missing", "empty", "other_alert", "outside", "external_link"])
def test_retention_only_clears_its_own_clip(monkeypatch, tmp_path, storage):
    alert = SimpleNamespace(id=7)
    directory = tmp_path / "alert_clips"
    directory.mkdir()
    clip = directory / "7.mp4"
    protected = None
    if storage == "empty":
        clip.touch()
    if storage == "other_alert":
        protected = directory / "8.mp4"
    elif storage in {"outside", "external_link"}:
        protected = tmp_path / "7.mp4"
    if protected is not None:
        protected.write_bytes(b"protected evidence")
        if storage == "external_link":
            try:
                clip.symlink_to(protected)
            except OSError as exc:
                if getattr(exc, "winerror", None) == 1314:
                    pytest.skip("Windows denied symbolic-link creation")
                raise
        else:
            clip = protected
    evidence = {"alert_clip_path": str(clip), "alert_clip_sha256": "a" * 64, "other": "retain"}
    event = SimpleNamespace(extra=evidence)
    db = Mock()
    sync = Mock()
    monkeypatch.setattr(recorder.settings, "recordings_dir", str(tmp_path))
    monkeypatch.setattr("app.database.SessionLocal", lambda: nullcontext(db))
    monkeypatch.setattr("app.services.incident_foundations.sync_evidence_manifest", sync)
    monkeypatch.setattr(recorder, "_prunable_alert_clip_rows", lambda *_args: [(alert, event)])

    recorder.prune_alert_clips.run()

    if protected is None:
        assert not clip.exists()
        assert event.extra == {"other": "retain"}
        sync.assert_called_once_with(db, alert, event)
        db.commit.assert_called_once_with()
    else:
        assert protected.read_bytes() == b"protected evidence"
        assert clip.exists()
        assert event.extra == evidence
        sync.assert_not_called()
        db.commit.assert_not_called()
