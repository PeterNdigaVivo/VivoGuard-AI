import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from app.utils.inference_recovery import (
    _configured_recording_recovery_error,
    inference_recovered,
    read_release_sample,
    recording_recovery_error,
)


NOW = 1_000.0
HEALTH = {
    "last_run_ts": 980,
    "cameras_total": 10,
    "cameras_fresh": 8,
    "cameras_actively_inferencing": 2,
    "critical_cameras_overdue": 0,
}


@pytest.mark.parametrize(
    ("metrics", "expected"),
    [
        ({}, True),
        ({"cameras_total": 0, "cameras_fresh": 0, "cameras_actively_inferencing": 0}, True),
        ({"cameras_total": 0}, False),
        ({"cameras_fresh": 0, "cameras_actively_inferencing": 0}, False),
        ({"cameras_actively_inferencing": 0}, False),
        ({"cameras_fresh": None}, False),
        ({"critical_cameras_overdue": None}, False),
        ({"critical_cameras_overdue": 1}, False),
        ({"last_run_ts": NOW - 120}, True),
        ({"last_run_ts": NOW - 121}, False),
        ({"last_run_ts": NOW + 1}, False),
    ],
)
def test_inference_recovery_requires_current_coverage(metrics, expected):
    assert inference_recovered({**HEALTH, **metrics}, now=NOW) is expected


@pytest.mark.parametrize("fresh", [8, 0])
def test_recovery_command_exit_code(fresh):
    heartbeat = {**HEALTH, "last_run_ts": time.time(), "cameras_fresh": fresh}
    command = [sys.executable, "-B", "-m", "app.utils.inference_recovery"]
    result = subprocess.run(
        command, input=json.dumps(heartbeat), text=True, capture_output=True,
        cwd=Path(__file__).resolve().parents[1], timeout=10, check=False,
    )
    assert result.returncode == (0 if fresh else 1)


@pytest.mark.parametrize(("offset", "expected"), [(-1, 1), (0, 1), (0.5, 1), (1.25, 0)])
def test_recovery_command_requires_heartbeat_after_service_recreation(offset, expected):
    cutoff = int(time.time()) - 5
    heartbeat = {**HEALTH, "last_run_ts": cutoff + offset, "standard_cameras_overdue": 0}
    command = [
        sys.executable, "-B", "-m", "app.utils.inference_recovery", "--after", str(cutoff),
    ]
    result = subprocess.run(
        command, input=json.dumps(heartbeat), text=True, capture_output=True,
        cwd=Path(__file__).resolve().parents[1], timeout=10, check=False,
    )

    assert result.returncode == expected, result.stderr
    assert result.stderr == ""


@pytest.mark.parametrize(("metrics", "recovered"), [
    ({"standard_cameras_overdue": 0}, True),
    ({}, False),
    ({"standard_cameras_overdue": 1}, False),
    ({"standard_cameras_overdue": None}, False),
    ({"standard_cameras_overdue": False}, False),
    ({"standard_cameras_overdue": -1}, False),
    ({"standard_cameras_overdue": 0, "cameras_actively_inferencing": 9}, False),
    ({
        "standard_cameras_overdue": 0, "cameras_total": 0,
        "cameras_fresh": 0, "cameras_actively_inferencing": 0,
    }, True),
])
def test_recovery_after_recreation_requires_both_inference_slas(metrics, recovered):
    health = {**HEALTH, **metrics}
    assert inference_recovered(health, now=NOW, after=970) is recovered


def test_recovery_after_recreation_rejects_standard_overdue_via_cli():
    cutoff = int(time.time()) - 5
    heartbeat = {**HEALTH, "last_run_ts": cutoff + 2, "standard_cameras_overdue": 1}
    command = [sys.executable, "-B", "-m", "app.utils.inference_recovery", "--after", str(cutoff)]
    result = subprocess.run(
        command, input=json.dumps(heartbeat), text=True, capture_output=True,
        cwd=Path(__file__).resolve().parents[1], timeout=10, check=False,
    )
    assert result.returncode == 1
    assert result.stdout == result.stderr == ""


@pytest.mark.parametrize(("threshold", "expected"), [(7, 0), (8, 0), (9, 1)])
def test_post_restart_inference_cannot_pass_below_configured_minimum(threshold, expected):
    cutoff = int(time.time()) - 5
    heartbeat = {**HEALTH, "last_run_ts": cutoff + 2, "standard_cameras_overdue": 0}
    command = [
        sys.executable, "-B", "-m", "app.utils.inference_recovery", "--after", str(cutoff),
        "--minimum-cameras", str(threshold),
    ]
    result = subprocess.run(
        command, input=json.dumps(heartbeat), text=True, capture_output=True,
        cwd=Path(__file__).resolve().parents[1], timeout=10, check=False,
    )

    assert result.returncode == expected, result.stderr


@pytest.mark.parametrize(("changes", "age_seconds", "minimum", "expected"), [
    ({}, 0, 0, 8),
    ({}, 0, 9, 9),
    ({"critical_cameras_overdue": 2, "standard_cameras_overdue": 3}, 0, 1, 8),
    ({"cameras_total": 0, "cameras_fresh": 0}, 0, 0, 0),
    ({"cameras_fresh": True}, 0, 1, None),
    ({"cameras_fresh": 11}, 0, 1, None),
    ({"cameras_fresh": "8"}, 0, 1, None),
    ({}, 121, 0, None),
    ({}, -60, 0, None),
])
def test_pre_release_inference_baseline_sets_a_validated_minimum(changes, age_seconds, minimum, expected):
    health = {**HEALTH, "last_run_ts": time.time() - age_seconds, **changes}
    command = [
        sys.executable, "-B", "-m", "app.utils.inference_recovery",
        "--baseline-fresh-minimum", "--minimum-cameras", str(minimum),
    ]
    result = subprocess.run(
        command, input=json.dumps(health), text=True, capture_output=True,
        cwd=Path(__file__).resolve().parents[1], timeout=10, check=False,
    )

    assert result.returncode == (1 if expected is None else 0)
    assert result.stdout.strip() == ("" if expected is None else str(expected))
    assert result.stderr == ""


@pytest.mark.parametrize(("change", "age", "enabled", "minimum", "expected"), [
    ({}, 0, True, 0, 51),
    ({}, 0, True, 55, 55),
    ({"cameras_recording": 0}, 0, True, 0, 0),
    ({"window_active": False, "cameras_recording": 0, "cameras_expected": 0}, 0, True, 0, 0),
    ({"window_active": False}, 0, True, 0, None),
    ({"cameras_recording": 82}, 0, True, 0, None),
    ({"cameras_recording": True}, 0, True, 0, None),
    ({"last_run_ts": True}, 0, True, 0, None),
    ({}, 121, True, 0, None),
    ({}, -60, True, 0, None),
    (None, 0, True, 0, None),
    (None, 0, False, 0, 0),
    (None, 0, False, 1, None),
])
def test_pre_release_recording_baseline_preserves_valid_coverage(change, age, enabled, minimum, expected):
    heartbeat = "" if change is None else json.dumps({
        "last_run_ts": time.time() - age,
        "window_active": True,
        "cameras_expected": 81,
        "cameras_recording": 51,
        **change,
    })
    command = [
        sys.executable, "-B", "-m", "app.utils.inference_recovery",
        "--baseline-recording-minimum", "--minimum-cameras", str(minimum),
    ]
    result = subprocess.run(
        command, input=heartbeat, text=True, capture_output=True,
        cwd=Path(__file__).resolve().parents[1], timeout=10, check=False,
        env={**os.environ, "RECORDING_ENABLED": str(enabled).lower()},
    )

    assert result.returncode == (1 if expected is None else 0)
    assert result.stdout.strip() == ("" if expected is None else str(expected))
    assert result.stderr == ""


def test_recovery_summary_prints_only_known_aggregate_fields():
    heartbeat = {
        **HEALTH, "last_run_ts": "invalid-timestamp", "cameras_fresh": "opaque-value",
        "inference_queue_depth": 3, "standard_cameras_overdue": 2,
        "standard_camera_ids_overdue": [199, 299], "details": "private detail",
    }
    command = [sys.executable, "-B", "-m", "app.utils.inference_recovery", "--summary"]
    result = subprocess.run(
        command, input=json.dumps(heartbeat), text=True, capture_output=True,
        cwd=Path(__file__).resolve().parents[1], timeout=10, check=True,
    )

    assert json.loads(result.stdout.removeprefix("latest inference health: ")) == {
        "heartbeat_age_seconds": None,
        "cameras_total": 10,
        "cameras_fresh": None,
        "cameras_actively_inferencing": 2,
        "critical_cameras_overdue": 0,
        "standard_cameras_overdue": 2,
        "inference_queue_depth": 3,
    }


@pytest.mark.parametrize(("overrides", "after", "expected_error"), [
    ({}, 970, None),
    ({}, 981, "recording heartbeat predates the release cutoff"),
    ({"last_run_ts": NOW - 120}, 800, "recording heartbeat expired"),
    ({"last_run_ts": NOW + 1}, 970, "recording heartbeat expired"),
    ({"window_active": False, "cameras_recording": 0}, 970, None),
    ({"window_active": False}, 970, "inactive window"),
    ({"cameras_expected": 0, "cameras_recording": 0}, 970, None),
    ({"cameras_recording": 0}, 970, "no cameras recording"),
    ({"cameras_recording": 8}, 970, "invalid recording coverage"),
    ({"cameras_recording": True}, 970, "invalid recording coverage"),
    ({"window_active": None}, 970, "invalid recording coverage"),
])
def test_recording_recovery_requires_new_coverage_during_an_active_window(
    overrides, after, expected_error,
):
    heartbeat = {
        "last_run_ts": 981.8, "window_active": True,
        "cameras_recording": 6, "cameras_expected": 7, **overrides,
    }
    error = recording_recovery_error(heartbeat, now=NOW, after=after)
    if expected_error is None:
        assert error is None
    else:
        assert error is not None and expected_error in error


@pytest.mark.parametrize(("window_active", "recording", "minimum", "expected"), [
    (True, 6, 5, None),
    (True, 6, 6, None),
    (True, 6, 7, "recording coverage 6/7 is below 7"),
    (False, 0, 0, None),
    (False, 0, 7, "recording window is inactive but a recovery minimum is set"),
])
def test_post_restart_recording_enforces_configured_minimum(
    window_active, recording, minimum, expected,
):
    heartbeat = {
        "last_run_ts": 981.8, "window_active": window_active,
        "cameras_expected": 7, "cameras_recording": recording,
    }

    assert recording_recovery_error(heartbeat, now=NOW, after=970, min_recording=minimum) == expected


def test_configured_recording_recovery_distinguishes_disabled_from_missing(monkeypatch):
    import redis

    from app.config import settings

    class EmptyBroker:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def get(self, key):
            assert key == "vg:recording:health"
            return None

    def redis_client(*args, **kwargs):
        assert settings.recording_enabled
        return EmptyBroker()

    monkeypatch.setattr(redis.Redis, "from_url", redis_client)
    monkeypatch.setattr(settings, "recording_enabled", True)
    assert _configured_recording_recovery_error(970) == (
        "recording heartbeat unavailable or unreadable"
    )
    monkeypatch.setattr(settings, "recording_enabled", False)
    assert _configured_recording_recovery_error(970) is None
    assert _configured_recording_recovery_error(970, min_recording=1) == (
        "recording is disabled but a recovery minimum is set"
    )


class _BrokerSample:
    def __init__(self, inference, recording, queue_depths):
        self.heartbeats = [json.dumps(recording), json.dumps(inference)]
        self.queue_depths = queue_depths
        self.keys = []

    def pipeline(self, *, transaction):
        assert transaction is True
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def mget(self, *keys):
        assert keys == ("vg:recording:health", "vg:inference:health")

    def llen(self, key):
        self.keys.append(key)

    def execute(self):
        return [self.heartbeats, *(self.queue_depths.get(key, 0) for key in self.keys)]


@pytest.mark.parametrize(
    ("inf", "rec", "queue_depth", "expected"),
    [
        ({}, {}, 5, (980, 8, 6, 2, 5, 39)),
        ({}, {}, 6, None),
        ({"inference_queue_depth": 0}, {}, 8, None),
        ({"inference_queue_depth": None}, {}, 0, None),
        ({"critical_cameras_overdue": 1}, {}, 0, None),
        ({"standard_cameras_overdue": 1}, {}, 0, None),
        ({"standard_cameras_overdue": None}, {}, 0, None),
        ({"cameras_fresh": 7}, {}, 0, None),
        ({"last_run_ts": 970}, {}, 0, None),
        ({}, {"last_run_ts": 969}, 0, None),
        ({}, {"last_run_ts": NOW + 1}, 0, None),
        ({}, {"window_active": False}, 0, None),
        ({}, {"window_active": None}, 0, None),
        ({}, {"window_active": "active"}, 0, None),
        ({}, {"cameras_recording": 5}, 0, None),
        ({}, {"cameras_recording": 8}, 0, None),
    ],
)
def test_release_sample_checks_live_priority_queues_and_current_coverage(
    inf, rec, queue_depth, expected,
):
    broker = _BrokerSample(
        {**HEALTH, "inference_queue_depth": 39, "standard_cameras_overdue": 0, **inf},
        {"last_run_ts": 981.5, "window_active": True, "cameras_recording": 6, "cameras_expected": 7, **rec},
        {"inference.1\x06\x169": queue_depth},
    )
    assert read_release_sample(
        broker, queue_names=["inference.0", "inference.1"], after=970,
        min_fresh=8, min_recording=6, max_queue=5, now=NOW,
    ) == expected
    assert broker.keys == [
        name if priority == 0 else f"{name}\x06\x16{priority}"
        for name in ("inference.0", "inference.1")
        for priority in range(10)
    ]


@pytest.mark.parametrize(("window_active", "minimum", "expected"), [
    (True, 0, "no cameras recording in an active window (0/7)"),
    (False, 0, None),
    (False, 1, "recording window is inactive but a recovery minimum is set"),
])
def test_release_sample_requires_consistent_recording_recovery(window_active, minimum, expected):
    broker = _BrokerSample(
        {**HEALTH, "inference_queue_depth": 0, "standard_cameras_overdue": 0},
        {"last_run_ts": 981.5, "window_active": window_active,
         "cameras_recording": 0, "cameras_expected": 7},
        {},
    )
    reasons = []

    sample = read_release_sample(
        broker, queue_names=["inference.0"], after=970,
        min_fresh=8, min_recording=minimum, max_queue=5, now=NOW,
        on_rejection=reasons.append,
    )

    assert sample == ((980, 8, 0, 2, 0, 0) if expected is None else None)
    assert reasons == ([] if expected is None else [expected])


@pytest.mark.parametrize(("overrides", "queue_depth", "expected"), [
    ({"cameras_fresh": 7}, 0, "fresh camera coverage 7 is below 8"),
    ({"standard_cameras_overdue": 1}, 0, "standard cameras overdue: 1"),
    ({}, 6, "live inference broker depth 6 exceeds 5"),
    ({}, 5, None),
])
def test_release_sample_reports_only_the_failed_check(overrides, queue_depth, expected):
    broker = _BrokerSample(
        {
            **HEALTH, "inference_queue_depth": 39, "standard_cameras_overdue": 0,
            "private_message": "synthetic sensitive text", **overrides,
        },
        {"last_run_ts": 981.5, "window_active": True, "cameras_recording": 6, "cameras_expected": 7},
        {"inference.1\x06\x169": queue_depth},
    )
    reasons: list[str] = []

    sample = read_release_sample(
        broker, queue_names=["inference.0", "inference.1"], after=970,
        min_fresh=8, min_recording=6, max_queue=5, now=NOW,
        on_rejection=reasons.append,
    )

    if expected is None:
        assert sample == (980, 8, 6, 2, 5, 39)
        assert reasons == []
    else:
        assert sample is None
        assert reasons == [expected]


@pytest.mark.parametrize("explain", [False, True])
def test_release_sample_cli_prints_failure_only_when_requested(explain):
    command = [
        sys.executable, "-B", "-m", "app.utils.inference_recovery",
        "--release-sample", "-1", "92", "51", "5",
    ]
    if explain:
        command.append("--explain")
    result = subprocess.run(
        command, text=True, capture_output=True,
        cwd=Path(__file__).resolve().parents[1], timeout=20, check=False,
    )

    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr == ("release thresholds must be nonnegative\n" if explain else "")
