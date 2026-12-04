from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.api.alerts import get_alert
from app.database import Base
from app.models import Alert, Camera, DetectionEvent, Store
from app.stream.frame_buffer import FrameBuffer
from app.tasks import alerting

NOW = datetime(2026, 8, 21, 11, tzinfo=timezone.utc)


@pytest.fixture
def monitoring(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        opened = Store(name="Open test store", country="Kenya")
        closed = Store(name="Closed test store", country="Kenya")
        db.add_all([opened, closed])
        db.flush()
        cameras = {}
        for name, store, deleted, last_seen in [
            ("fresh", opened, False, None),
            ("stale", opened, False, NOW),
            ("deleted", opened, True, None),
            ("closed", closed, False, None),
        ]:
            camera = Camera(
                name=name, brand="generic", connection_type="lan_rtsp", host="127.0.0.1",
                ai_enabled=True, is_deleted=deleted, store_id=store.id, last_seen_at=last_seen,
            )
            db.add(camera)
            cameras[name] = camera
        db.commit()

        monkeypatch.setattr("app.database.SessionLocal", lambda: nullcontext(db))
        monkeypatch.setattr(alerting, "is_store_open", lambda store, _now: store.id == opened.id)
        clock = SimpleNamespace(now=NOW)
        monkeypatch.setattr(alerting, "datetime", SimpleNamespace(
            now=lambda _tz: clock.now, fromtimestamp=datetime.fromtimestamp,
        ))
        broker = Mock()
        fresh_id, stale_id = cameras["fresh"].id, cameras["stale"].id
        fresh_start = f"vg:cam_offline:start:{fresh_id}"
        fresh_sent = f"vg:cam_offline:sent:{fresh_id}"
        stale_sent = f"vg:cam_offline:sent:{stale_id}"
        stale_start = f"vg:cam_offline:start:{stale_id}"
        episode = str(int((NOW - timedelta(minutes=1)).timestamp()))
        fresh_episode = str(int((NOW - timedelta(minutes=6)).timestamp()))
        states = {
            fresh_start: fresh_episode,
            f"vg:cam_offline:recovery:{fresh_id}:{fresh_episode}": str((NOW - timedelta(seconds=90)).timestamp()),
            fresh_sent: "1",
            stale_start: episode,
            stale_sent: "1",
        }

        def clear_episode(_script, key_count, start, sent, expected):
            assert key_count == 2
            if states.get(start) == expected:
                states.pop(start, None)
                states.pop(sent, None)

        broker.eval.side_effect = clear_episode
        broker.get.side_effect = states.get
        broker.set.side_effect = lambda key, value, **_kwargs: states.__setitem__(key, value)
        broker.delete.side_effect = lambda *keys: [states.pop(key, None) for key in keys]
        monkeypatch.setattr(alerting, "_redis", lambda: broker)
        monkeypatch.setattr(alerting, "_dashboard_recipients", lambda: ["synthetic"])
        send = Mock(return_value=1)
        monkeypatch.setattr(alerting, "_send_whatsapp", send)
        read_health = Mock(return_value={
            fresh_id: {"last_frame_at": (NOW - timedelta(seconds=30)).timestamp()},
            stale_id: {"last_frame_at": (NOW - timedelta(minutes=6)).timestamp()},
        })
        monkeypatch.setattr(FrameBuffer, "health_samples", read_health)
        yield SimpleNamespace(
            broker=broker, send=send, read_health=read_health, states=states, db=db,
            fresh_id=fresh_id, stale_id=stale_id,
            fresh_start=fresh_start, fresh_sent=fresh_sent, stale_sent=stale_sent,
            stale_start=stale_start, episode=episode, clock=clock,
        )


def _set_camera_frame(monitoring, when, *, frame_at=None):
    monitoring.clock.now = when
    monitoring.read_health.return_value[monitoring.stale_id] = {
        "last_frame_at": (when if frame_at is None else frame_at).timestamp(),
    }


def _prepare_camera_recovery(monitoring):
    _set_camera_frame(monitoring, NOW)
    alerting.camera_health_check.run()
    _set_camera_frame(monitoring, NOW + timedelta(minutes=1))


def test_camera_outage_notice_uses_live_frames_and_preserves_dedup(monitoring):
    alerting.camera_health_check.run()
    alerting.camera_health_check.run()

    assert monitoring.read_health.call_args_list == [
        call([monitoring.fresh_id, monitoring.stale_id]),
        call([monitoring.fresh_id, monitoring.stale_id]),
    ]
    assert monitoring.fresh_start not in monitoring.states
    assert monitoring.fresh_sent not in monitoring.states
    monitoring.send.assert_not_called()
    event = monitoring.db.query(DetectionEvent).one()
    alert = monitoring.db.query(Alert).one()
    assert event.camera_id == monitoring.stale_id
    assert event.detection_type == "camera_offline"
    assert event.extra["outage_started_at"] == monitoring.episode
    assert event.extra["last_frame_at"] == (NOW - timedelta(minutes=6)).timestamp()
    assert "10:54 UTC" in event.extra["message"]
    assert event.thumbnail_path is None
    assert alert.event_id == event.id
    assert alert.status == "new"
    assert alert.training_eligible is False
    assert monitoring.states[monitoring.stale_sent] == monitoring.episode

    detail = get_alert(alert.id, db=monitoring.db, _u=None)
    assert detail.plain_title == "Camera Feed Unavailable"
    assert detail.body == event.extra["message"]


def test_camera_outage_retry_and_recovery_do_not_duplicate_or_resolve_alerts(monitoring):
    alerting.camera_health_check.run()
    monitoring.states.pop(monitoring.stale_sent)
    alerting.camera_health_check.run()
    assert monitoring.db.query(Alert).count() == 1
    assert monitoring.states[monitoring.stale_sent] == monitoring.episode

    _prepare_camera_recovery(monitoring)
    alerting.camera_health_check.run()
    assert monitoring.stale_start not in monitoring.states
    assert monitoring.stale_sent not in monitoring.states
    alert = monitoring.db.query(Alert).one()
    event = monitoring.db.query(DetectionEvent).one()
    assert alert.status == "new"
    assert alert.resolved_at is None
    assert event.extra["recovery_first_frame_at"] == NOW.timestamp()
    assert event.extra["recovery_frame_at"] == (NOW + timedelta(minutes=1)).timestamp()
    detail = get_alert(alert.id, db=monitoring.db, _u=None)
    assert "fresh frame at 11:01 UTC" in detail.body

    monitoring.clock.now = NOW + timedelta(minutes=10)
    monitoring.read_health.return_value[monitoring.fresh_id] = {
        "last_frame_at": monitoring.clock.now.timestamp(),
    }
    alerting.camera_health_check.run()
    assert monitoring.db.query(Alert).count() == 1
    monitoring.clock.now += timedelta(minutes=1)
    alerting.camera_health_check.run()
    events = monitoring.db.query(DetectionEvent).filter_by(camera_id=monitoring.stale_id).all()
    assert len(events) == 2
    assert len({event.extra["outage_started_at"] for event in events}) == 2
    monitoring.send.assert_not_called()


def test_camera_recovery_requires_a_frame_after_the_outage_started(monitoring):
    alerting.camera_health_check.run()
    monitoring.read_health.return_value[monitoring.stale_id] = {
        "last_frame_at": float(monitoring.episode),
    }

    alerting.camera_health_check.run()

    assert monitoring.states[monitoring.stale_start] == monitoring.episode
    assert monitoring.states[monitoring.stale_sent] == monitoring.episode
    assert "recovery_frame_at" not in monitoring.db.query(DetectionEvent).one().extra


def test_camera_recovery_commit_failure_keeps_the_outage_pending(monitoring, monkeypatch):
    alerting.camera_health_check.run()
    _prepare_camera_recovery(monitoring)
    real_commit = monitoring.db.commit
    monkeypatch.setattr(monitoring.db, "commit", Mock(side_effect=RuntimeError("synthetic recovery failure")))

    with pytest.raises(RuntimeError):
        alerting.camera_health_check.run()
    monitoring.db.rollback()

    assert monitoring.states[monitoring.stale_start] == monitoring.episode
    assert monitoring.states[monitoring.stale_sent] == monitoring.episode
    assert "recovery_frame_at" not in monitoring.db.query(DetectionEvent).one().extra

    monkeypatch.setattr(monitoring.db, "commit", real_commit)
    alerting.camera_health_check.run()
    assert monitoring.stale_start not in monitoring.states
    assert monitoring.db.query(DetectionEvent).one().extra["recovery_frame_at"] == (
        NOW + timedelta(minutes=1)
    ).timestamp()


def test_camera_recovery_preserves_a_newer_outage_marker(monitoring):
    alerting.camera_health_check.run()
    _prepare_camera_recovery(monitoring)
    compare_and_clear = monitoring.broker.eval.side_effect
    newer_episode = str(int(monitoring.clock.now.timestamp()) + 1)

    def clear_after_new_episode(script, key_count, start, sent, expected):
        monitoring.states[start] = newer_episode
        monitoring.states[sent] = newer_episode
        return compare_and_clear(script, key_count, start, sent, expected)

    monitoring.broker.eval.side_effect = clear_after_new_episode
    alerting.camera_health_check.run()

    assert monitoring.states[monitoring.stale_start] == newer_episode
    assert monitoring.states[monitoring.stale_sent] == newer_episode
    assert monitoring.db.query(DetectionEvent).one().extra["recovery_frame_at"] == (
        NOW + timedelta(minutes=1)
    ).timestamp()


@pytest.mark.parametrize("sample", ["same_frame", "short_burst", "expired", "interrupted"])
def test_camera_recovery_stays_pending_until_frames_are_sustained(monitoring, sample):
    alerting.camera_health_check.run()
    _set_camera_frame(monitoring, NOW)
    alerting.camera_health_check.run()

    first_event = monitoring.db.query(DetectionEvent).one()
    assert monitoring.states[monitoring.stale_start] == monitoring.episode
    assert "recovery_frame_at" not in first_event.extra

    if sample == "same_frame":
        _set_camera_frame(monitoring, NOW + timedelta(minutes=1), frame_at=NOW)
    elif sample == "short_burst":
        _set_camera_frame(monitoring, NOW + timedelta(minutes=1), frame_at=NOW + timedelta(seconds=15))
    elif sample == "expired":
        _set_camera_frame(monitoring, NOW + timedelta(seconds=121))
    else:
        monitoring.clock.now = NOW + timedelta(seconds=30)
        monitoring.read_health.return_value.pop(monitoring.stale_id)
        alerting.camera_health_check.run()
        _set_camera_frame(monitoring, NOW + timedelta(minutes=1))
    alerting.camera_health_check.run()

    assert monitoring.states[monitoring.stale_start] == monitoring.episode
    assert monitoring.db.query(Alert).count() == 1
    assert "recovery_frame_at" not in first_event.extra


def test_camera_outage_commit_failure_leaves_notice_pending(monitoring, monkeypatch):
    real_commit = monitoring.db.commit
    monkeypatch.setattr(monitoring.db, "commit", Mock(side_effect=RuntimeError("synthetic persistence failure")))

    with pytest.raises(RuntimeError):
        alerting.camera_health_check.run()
    monitoring.db.rollback()
    assert monitoring.states[monitoring.stale_sent] == "1"

    monkeypatch.setattr(monitoring.db, "commit", real_commit)
    alerting.camera_health_check.run()
    assert monitoring.db.query(Alert).count() == 1
    assert monitoring.states[monitoring.stale_sent] == monitoring.episode


def test_camera_health_preserves_alert_state_when_redis_telemetry_is_unavailable(monitoring):
    monitoring.read_health.side_effect = RedisConnectionError("synthetic telemetry failure")

    alerting.camera_health_check.run()

    monitoring.read_health.assert_called_once()
    monitoring.send.assert_not_called()
    monitoring.broker.set.assert_not_called()
    monitoring.broker.delete.assert_not_called()


@pytest.mark.parametrize("sample", [
    None,
    {"last_frame_at": "invalid"},
    {"last_frame_at": True},
    {"last_frame_at": "Infinity"},
    {"last_frame_at": (NOW + timedelta(minutes=2)).timestamp()},
    {"camera_id": "invalid", "last_frame_at": (NOW - timedelta(minutes=6)).timestamp()},
])
def test_camera_health_does_not_open_an_outage_from_invalid_samples(monitoring, sample):
    monitoring.read_health.return_value[monitoring.stale_id] = sample

    alerting.camera_health_check.run()

    assert monitoring.states[monitoring.stale_start] == monitoring.episode
    assert monitoring.states[monitoring.stale_sent] == "1"
    assert monitoring.db.query(Alert).count() == 0


def test_camera_health_cannot_confirm_recovery_with_another_cameras_frame(monitoring):
    alerting.camera_health_check.run()
    _prepare_camera_recovery(monitoring)
    monitoring.read_health.return_value[monitoring.stale_id]["camera_id"] = monitoring.fresh_id

    alerting.camera_health_check.run()

    assert monitoring.states[monitoring.stale_start] == monitoring.episode
    assert monitoring.states[monitoring.stale_sent] == monitoring.episode
    assert "recovery_frame_at" not in monitoring.db.query(DetectionEvent).one().extra


@pytest.mark.parametrize("sample", ["absent", "status_only", "explicit_no_frame"])
def test_camera_health_keeps_alerting_when_there_is_no_frame(monitoring, sample):
    if sample == "absent":
        monitoring.read_health.return_value.pop(monitoring.stale_id)
    else:
        health = {"camera_id": monitoring.stale_id, "fps": 0}
        if sample == "explicit_no_frame":
            health["last_frame_at"] = None
        monitoring.read_health.return_value[monitoring.stale_id] = health

    alerting.camera_health_check.run()

    event = monitoring.db.query(DetectionEvent).one()
    assert event.camera_id == monitoring.stale_id
    assert event.detection_type == "camera_offline"
    assert event.extra["last_frame_at"] is None
