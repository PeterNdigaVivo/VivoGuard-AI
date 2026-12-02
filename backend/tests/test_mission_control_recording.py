import json
from unittest.mock import Mock

import pytest

from app.tasks.system_health_report import _friendly_health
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
