from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.database import Base
from app.models import Camera, Store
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
        monkeypatch.setattr(alerting, "datetime", SimpleNamespace(
            now=lambda _tz: NOW, fromtimestamp=datetime.fromtimestamp,
        ))
        broker = Mock()
        fresh_id, stale_id = cameras["fresh"].id, cameras["stale"].id
        fresh_start = f"vg:cam_offline:start:{fresh_id}"
        fresh_sent = f"vg:cam_offline:sent:{fresh_id}"
        stale_sent = f"vg:cam_offline:sent:{stale_id}"
        states = {fresh_start: "latched", fresh_sent: "sent", f"vg:cam_offline:start:{stale_id}": "latched"}
        broker.get.side_effect = states.get
        broker.set.side_effect = lambda key, value, **_kwargs: states.__setitem__(key, value)
        broker.delete.side_effect = lambda *keys: [states.pop(key, None) for key in keys]
        monkeypatch.setattr(alerting, "_redis", lambda: broker)
        monkeypatch.setattr(alerting, "_dashboard_recipients", lambda: ["synthetic"])
        send = Mock(return_value=1)
        monkeypatch.setattr(alerting, "_send_whatsapp", send)
        read_health = Mock(return_value={
            fresh_id: {"last_frame_at": (NOW - timedelta(minutes=5)).timestamp()},
            stale_id: {"last_frame_at": (NOW - timedelta(minutes=6)).timestamp()},
        })
        monkeypatch.setattr(FrameBuffer, "health_many", read_health)
        yield SimpleNamespace(
            broker=broker, send=send, read_health=read_health, states=states,
            fresh_id=fresh_id, stale_id=stale_id,
            fresh_start=fresh_start, fresh_sent=fresh_sent, stale_sent=stale_sent,
        )


def test_camera_outage_notice_uses_live_frames_and_preserves_dedup(monitoring):
    alerting.camera_health_check.run()
    alerting.camera_health_check.run()

    assert monitoring.read_health.call_args_list == [
        call([monitoring.fresh_id, monitoring.stale_id]),
        call([monitoring.fresh_id, monitoring.stale_id]),
    ]
    assert monitoring.fresh_start not in monitoring.states
    assert monitoring.fresh_sent not in monitoring.states
    monitoring.send.assert_called_once()
    _, body = monitoring.send.call_args.args
    assert "stale at Open test store" in body
    assert "10:54 UTC" in body
    assert "uptime" not in body
    assert monitoring.states[monitoring.stale_sent] == "1"


def test_camera_health_preserves_alert_state_when_redis_telemetry_is_unavailable(monitoring):
    monitoring.read_health.side_effect = RedisConnectionError("synthetic telemetry failure")

    alerting.camera_health_check.run()

    monitoring.read_health.assert_called_once()
    monitoring.send.assert_not_called()
    monitoring.broker.set.assert_not_called()
    monitoring.broker.delete.assert_not_called()
