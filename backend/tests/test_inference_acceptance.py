import json

import pytest

from app.services.inference_acceptance import (
    CapacityThresholds,
    evaluate_capacity_acceptance,
)


NOW = 10_000.0
THRESHOLDS = CapacityThresholds(
    max_health_age_seconds=120,
    min_uptime_seconds=7200,
    min_frames_per_camera=100,
    max_p95_per_frame_ms=400,
    max_schedule_wait_seconds=2,
)


def _authoritative():
    return {
        "last_run_ts": NOW - 5,
        "cameras_fresh": 58,
        "fresh_camera_ids": list(range(1, 59)),
    }


def _shadow():
    return {
        "last_run_ts": NOW - 2,
        "authoritative": False,
        "uptime_seconds": 7201,
        "errors": 0,
        "cameras_served": 58,
        "served_camera_ids": list(range(1, 59)),
        "frames_processed": 5800,
        "frames_by_camera": {str(camera_id): 100 for camera_id in range(1, 59)},
        "p95_per_frame_ms": 120,
        "max_camera_schedule_wait_seconds": 1.5,
    }


def test_capacity_pass_never_claims_accuracy_or_promotion():
    result = evaluate_capacity_acceptance(
        _authoritative(),
        _shadow(),
        now=NOW,
        baseline={"cameras_reporting": 58, "frames": 10000},
        thresholds=THRESHOLDS,
    )

    assert result["status"] == "capacity_ready"
    assert result["capacity_gate_passed"] is True
    assert result["accuracy_gate_evaluated"] is False
    assert result["promotion_ready"] is False


def test_capacity_fails_when_one_fresh_camera_is_starved():
    shadow = _shadow()
    shadow["cameras_served"] = 57
    shadow["served_camera_ids"] = list(range(1, 58))

    result = evaluate_capacity_acceptance(
        _authoritative(),
        shadow,
        now=NOW,
        baseline={"cameras_reporting": 58, "frames": 10000},
        thresholds=THRESHOLDS,
    )

    assert result["status"] == "failed"
    check = next(
        item for item in result["checks"]
        if item["name"] == "all_fresh_cameras_served"
    )
    assert check["passed"] is False


@pytest.mark.parametrize("reported_count", [1, None, True, 100.0])
def test_capacity_fails_when_total_frames_hide_a_per_camera_shortfall(reported_count):
    shadow = _shadow()
    shadow["frames_by_camera"]["1"] = 200
    shadow["frames_by_camera"]["58"] = reported_count

    result = evaluate_capacity_acceptance(
        _authoritative(),
        shadow,
        now=NOW,
        baseline={"cameras_reporting": 58, "frames": 10000},
        thresholds=THRESHOLDS,
    )

    assert result["capacity_gate_passed"] is False
    checks = {check["name"]: check for check in result["checks"]}
    assert checks["minimum_shadow_frames"]["passed"] is True
    per_camera = checks["minimum_frames_per_fresh_camera"]
    assert per_camera["passed"] is False
    assert per_camera["actual"]["cameras_below_minimum"] == [58]


def test_legacy_shadow_aggregate_cannot_prove_per_camera_capacity():
    shadow = _shadow()
    del shadow["frames_by_camera"]

    result = evaluate_capacity_acceptance(
        _authoritative(),
        shadow,
        now=NOW,
        baseline={"cameras_reporting": 58, "frames": 10000},
        thresholds=THRESHOLDS,
    )

    assert result["status"] == "failed"
    assert result["capacity_gate_passed"] is False


def test_capacity_is_pending_without_shadow_telemetry():
    result = evaluate_capacity_acceptance(
        _authoritative(),
        None,
        now=NOW,
        baseline={"cameras_reporting": 58, "frames": 10000},
        thresholds=THRESHOLDS,
    )

    assert result["status"] == "pending"
    assert result["capacity_gate_passed"] is False


@pytest.mark.parametrize("source", ["authoritative", "shadow"])
@pytest.mark.parametrize(
    ("age", "passes"),
    [(-0.01, False), (0, True), (120, True), (120.01, False)],
    ids=["future", "current", "age-limit", "expired"],
)
def test_capacity_requires_heartbeat_within_freshness_window(source, age, passes):
    telemetry = {"authoritative": _authoritative(), "shadow": _shadow()}
    telemetry[source]["last_run_ts"] = NOW - age

    result = evaluate_capacity_acceptance(
        **telemetry,
        now=NOW,
        baseline={"cameras_reporting": 58, "frames": 10000},
        thresholds=THRESHOLDS,
    )

    checks = {check["name"]: check for check in result["checks"]}
    assert checks[f"{source}_health_fresh"]["passed"] is passes
    assert checks[f"{source}_health_fresh"]["actual"] == (
        round(age, 2) if age >= 0 else None
    )
    assert result["capacity_gate_passed"] is passes


@pytest.mark.parametrize(
    ("source", "field", "value", "check_name"),
    [
        ("authoritative", "last_run_ts", "NaN", "authoritative_health_fresh"),
        ("shadow", "last_run_ts", "Infinity", "shadow_health_fresh"),
        ("authoritative", "cameras_fresh", float("inf"), "all_fresh_cameras_served"),
        ("shadow", "uptime_seconds", float("inf"), "two_hour_canary"),
        ("shadow", "frames_processed", 10**400, "minimum_shadow_frames"),
        ("shadow", "p95_per_frame_ms", -1, "shadow_p95_per_frame"),
        ("shadow", "max_camera_schedule_wait_seconds", float("-inf"),
         "bounded_camera_schedule_wait"),
        ("shadow", "errors", False, "zero_shadow_errors"),
    ],
)
def test_capacity_fails_on_invalid_numeric_telemetry(source, field, value, check_name):
    telemetry = {"authoritative": _authoritative(), "shadow": _shadow()}
    telemetry[source][field] = value

    result = evaluate_capacity_acceptance(
        **telemetry,
        now=NOW,
        baseline={"cameras_reporting": 58, "frames": 10000},
        thresholds=THRESHOLDS,
    )

    assert result["status"] == "failed"
    assert result["capacity_gate_passed"] is False
    check = next(item for item in result["checks"] if item["name"] == check_name)
    assert check["passed"] is False
    json.dumps(result, allow_nan=False)
