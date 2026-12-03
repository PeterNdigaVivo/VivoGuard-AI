import json
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from app.models import Camera
from app.tasks.system_health_report import _friendly_health
from app.utils import system_health
from app.utils.system_health import _recording_coverage, overall_status


NOW = 1000
HEARTBEAT = {
    "last_run_ts": 960,
    "window_active": True,
    "cameras_expected": 81,
    "cameras_recording": 51,
    "private_details": ["not part of the report"],
}


def _coverage(heartbeat):
    redis = Mock()
    redis.get.return_value = json.dumps(heartbeat)
    return _recording_coverage(redis, enabled=True, now=NOW)


def test_partial_coverage_surfaces_in_summary_and_daily_report():
    coverage = _coverage(HEARTBEAT)
    assert coverage == {"status": "degraded", "expected": 81, "recording": 51}
    snapshot = {"recording": coverage, "cameras": {"total": 81, "streaming": 81}}
    assert overall_status(snapshot)[1] == "Warning"
    headline, lines = _friendly_health(snapshot)
    assert "Warnings" in headline
    assert ("⚠️", "51 of 81 scheduled cameras recording") in lines


@pytest.mark.parametrize(("overrides", "state", "rollup"), [
    ({"cameras_recording": 81}, "healthy", "Healthy"),
    ({"cameras_recording": 0}, "degraded", "Warning"),
    ({"window_active": False, "cameras_expected": 0, "cameras_recording": 0}, "inactive", "Healthy"),
    ({"window_active": False}, "unavailable", "Warning"),
    ({"last_run_ts": 820}, "unavailable", "Warning"),
    ({"last_run_ts": 1001}, "unavailable", "Warning"),
    ({"last_run_ts": True}, "unavailable", "Warning"),
    ({"cameras_expected": True}, "unavailable", "Warning"),
    ({"cameras_recording": 82}, "unavailable", "Warning"),
])
def test_recording_coverage_states(overrides, state, rollup):
    coverage = _coverage({**HEARTBEAT, **overrides})
    assert coverage["status"] == state
    assert overall_status({"recording": coverage})[1] == rollup
    if state == "unavailable":
        assert coverage["expected"] is None
        assert coverage["recording"] is None


@pytest.mark.parametrize("raw", [None, b"{bad", b"[]"])
def test_absent_or_unreadable_recording_telemetry_is_unavailable(raw):
    redis = Mock()
    redis.get.return_value = raw
    coverage = _recording_coverage(redis, enabled=True, now=NOW)
    assert ("⚠️", "Live recording coverage unavailable") in _friendly_health(
        {"recording": coverage}
    )[1]


def test_disabled_recording_does_not_require_a_heartbeat():
    redis = Mock()
    coverage = _recording_coverage(redis, enabled=False, now=NOW)
    redis.get.assert_not_called()
    assert overall_status({"recording": coverage})[1] == "Healthy"
    assert ("ℹ️", "Recording disabled") in _friendly_health({"recording": coverage})[1]


@pytest.mark.parametrize(("frame", "fps", "reservation", "claim"), [
    ("bad-frame", 3, "task-two", "stale-owner"),
    (NOW + 1, 3, None, "orphaned-owner"),
    (NOW - 1, float("inf"), "pending-owner", None),
    (NOW - 1, True, None, None),
    (NOW - 1, "bad-fps", "", ""),
    (NOW - 10, 3, "task-two", "stale-owner"),
])
def test_mission_control_keeps_valid_camera_counts_with_unusable_telemetry(
    monkeypatch, frame, fps, reservation, claim,
):
    cameras = [
        SimpleNamespace(id=1, name="Synthetic healthy", ai_enabled=True),
        SimpleNamespace(id=2, name="Synthetic unavailable", ai_enabled=True),
    ]
    db = MagicMock()
    other_query = db.query.return_value
    camera_query = Mock()
    camera_query.filter.return_value.all.return_value = cameras
    db.query.side_effect = lambda model, *_: camera_query if model is Camera else other_query
    other_query.filter.return_value.order_by.return_value.first.return_value = None
    other_query.join.return_value.filter.return_value.scalar.return_value = 0

    broker = Mock()
    broker.mget.return_value = ["task-one", reservation, "task-one", claim]
    broker.get.return_value = None
    frames = Mock()
    frames.health_many.return_value = {
        1: {"last_frame_at": NOW - 2, "fps": 3},
        2: {"last_frame_at": frame, "fps": fps},
    }
    monkeypatch.setattr("redis.from_url", lambda *args, **kwargs: broker)
    monkeypatch.setattr("app.stream.frame_buffer.FrameBuffer", lambda: frames)
    monkeypatch.setattr(system_health, "time", SimpleNamespace(time=lambda: NOW))
    monkeypatch.setattr(system_health, "_containers", lambda _broker: [])
    monkeypatch.setattr(system_health, "_du_gb", lambda _path: None)

    snapshot = system_health.collect_system_health(db)

    assert snapshot["cameras"] == {
        "total": 2, "streaming": 1, "offline": 1,
        "offline_names": ["Synthetic unavailable"], "ai_enabled_active": 1,
    }
    assert "cameras" not in snapshot["collection_errors"]
    frames.health_many.assert_called_once_with([1, 2])
    broker.mget.assert_called_once_with([
        "vg:inference-lock:1", "vg:inference-lock:2",
        "vg:inference-hb:1", "vg:inference-hb:2",
    ])
