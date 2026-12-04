import json
import sys
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from redis.exceptions import RedisError

from app.api.system import (
    _current_recording_pipeline,
    _decode_inference_pipeline,
    _inference_worker_backends,
    _proof_of_life_state,
    _runtime_camera_status,
    proof_of_life,
    stream_health,
    system_health,
)


def test_fresh_frames_override_pending_configuration() -> None:
    status, age = _runtime_camera_status(
        "pending",
        {"last_frame_at": 995.0, "fps": 1.2},
        now=1000.0,
    )

    assert status == "online"
    assert age == 5.0


def test_old_frame_is_reported_as_stale() -> None:
    status, age = _runtime_camera_status(
        "online",
        {"last_frame_at": 980.0, "fps": 5.0},
        now=1000.0,
    )

    assert status == "stale"
    assert age == 20.0


def test_stream_error_is_offline_even_when_camera_is_pending() -> None:
    status, age = _runtime_camera_status(
        "pending",
        {"fps": 0, "error": "RTSP OPTIONS failed: 404 Not Found"},
        now=1000.0,
    )

    assert status == "offline"
    assert age is None


def test_pending_without_streamer_evidence_remains_pending() -> None:
    assert _runtime_camera_status("pending", {}, now=1000.0) == (
        "pending", None,
    )


def test_invalid_health_values_fail_closed() -> None:
    assert _runtime_camera_status(
        "online",
        {"last_frame_at": "not-a-timestamp", "fps": "unknown"},
        now=1000.0,
    ) == ("offline", None)


def test_inference_pipeline_telemetry_decodes_only_json_objects() -> None:
    assert _decode_inference_pipeline(b'{"cameras_fresh": 65}') == {
        "cameras_fresh": 65,
    }
    assert _decode_inference_pipeline("not-json") is None
    assert _decode_inference_pipeline("[]") is None
    assert _decode_inference_pipeline(None) is None


def test_proof_of_life_distinguishes_active_degraded_and_offline() -> None:
    now = 1_000.0
    healthy = {
        "last_run_ts": 990,
        "cameras_total": 10,
        "cameras_fresh": 10,
        "cameras_actively_inferencing": 2,
        "cameras_waiting_for_worker": 0,
        "critical_cameras_overdue": 0,
        "standard_cameras_overdue": 0,
    }
    assert _proof_of_life_state(healthy, now=now) == "active"
    assert _proof_of_life_state({**healthy, "cameras_fresh": 8}, now=now) == "degraded"
    assert _proof_of_life_state({**healthy, "cameras_waiting_for_worker": 2}, now=now) == "degraded"
    assert _proof_of_life_state(
        {**healthy, "critical_cameras_overdue": 1}, now=now,
    ) == "degraded"
    assert _proof_of_life_state(
        {**healthy, "standard_cameras_overdue": 1}, now=now,
    ) == "degraded"
    assert _proof_of_life_state({**healthy, "last_run_ts": 300}, now=now) == "offline"
    assert _proof_of_life_state(None, now=now) == "offline"


@pytest.mark.parametrize("metric", ["critical_cameras_overdue", "standard_cameras_overdue"])
def test_proof_of_life_degrades_without_sla_measurement(metric: str) -> None:
    pipeline = {
        "last_run_ts": 990,
        "cameras_total": 10,
        "cameras_fresh": 10,
        "cameras_actively_inferencing": 2,
        "cameras_waiting_for_worker": 0,
        "critical_cameras_overdue": 0,
        "standard_cameras_overdue": 0,
    }
    assert _proof_of_life_state({**pipeline, metric: None}, now=1000) == "degraded"
    del pipeline[metric]
    assert _proof_of_life_state(pipeline, now=1000) == "degraded"


@pytest.mark.parametrize("active", [0, None, "unavailable"])
def test_proof_of_life_degrades_without_active_inference(active) -> None:
    pipeline = {
        "last_run_ts": 990,
        "cameras_total": 10,
        "cameras_fresh": 10,
        "cameras_actively_inferencing": active,
        "cameras_waiting_for_worker": 0,
        "critical_cameras_overdue": 0,
        "standard_cameras_overdue": 0,
    }
    assert _proof_of_life_state(pipeline, now=1000) == "degraded"
    del pipeline["cameras_actively_inferencing"]
    assert _proof_of_life_state(pipeline, now=1000) == "degraded"


@pytest.mark.parametrize(("field", "value"), [
    ("cameras_total", "unknown"),
    ("cameras_fresh", 11),
    ("cameras_actively_inferencing", 11),
    ("cameras_waiting_for_worker", -1),
    ("critical_cameras_overdue", False),
    ("standard_cameras_overdue", []),
    ("last_run_ts", 879),
])
def test_proof_of_life_degrades_when_coverage_cannot_be_verified(field, value):
    pipeline = {
        "last_run_ts": 990,
        "cameras_total": 10,
        "cameras_fresh": 10,
        "cameras_actively_inferencing": 2,
        "cameras_waiting_for_worker": 0,
        "critical_cameras_overdue": 0,
        "standard_cameras_overdue": 0,
        field: value,
    }
    assert _proof_of_life_state(pipeline, now=1000) == "degraded"


def test_proof_of_life_keeps_valid_counts_when_other_metrics_are_malformed(monkeypatch):
    frame_buffer = Mock()
    frame_buffer.r.get.return_value = json.dumps({
        "last_run_ts": int(datetime.now(timezone.utc).timestamp()),
        "cameras_total": 113, "cameras_fresh": {"invalid": True},
        "cameras_actively_inferencing": 31, "cameras_waiting_for_worker": "unknown",
        "inference_queue_depth": True, "estimated_full_rotation_seconds": "Infinity",
    })
    monkeypatch.setattr("app.api.system.FrameBuffer", lambda: frame_buffer)
    db = Mock()
    db.query.return_value.scalar.return_value = None

    result = proof_of_life(db=db, _u=None)

    assert result["state"] == "degraded"
    assert result["cameras_total"] == 113
    assert result["cameras_actively_inferencing"] == 31
    for field in ("cameras_fresh", "cameras_waiting_for_worker", "inference_queue_depth",
                  "estimated_full_rotation_seconds"):
        assert result[field] is None


def test_proof_of_life_distinguishes_redis_read_failure_from_offline(monkeypatch):
    frame_buffer = Mock()
    frame_buffer.r.get.side_effect = RedisError("test broker read failure")
    monkeypatch.setattr("app.api.system.FrameBuffer", lambda: frame_buffer)
    latest = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
    db = Mock()
    db.query.return_value.scalar.return_value = latest

    result = proof_of_life(db=db, _u=None)

    assert result["state"] == "unavailable"
    assert result["pipeline_age_seconds"] is None
    assert result["cameras_fresh"] is None
    assert result["latest_detection_at"] == latest.isoformat()


def test_batch_shadow_telemetry_retains_non_authoritative_marker() -> None:
    payload = _decode_inference_pipeline(
        b'{"mode":"shadow","authoritative":false,"frames_processed":110}'
    )
    assert payload == {
        "mode": "shadow", "authoritative": False, "frames_processed": 110,
    }


@pytest.mark.parametrize("timestamp", [None, "invalid", 820, 700, 1001, "NaN", "Infinity", True, 0])
def test_recording_pipeline_omits_unavailable_or_expired_coverage(timestamp):
    raw = json.dumps({"status": "healthy", "last_run_ts": timestamp})

    assert _current_recording_pipeline(raw, now=1_000) is None


def test_recording_pipeline_retains_fresh_degraded_coverage():
    snapshot = {
        "status": "degraded", "last_run_ts": 950,
        "cameras_recording": 43, "cameras_expected": 81, "cameras_missing": 38,
    }

    assert _current_recording_pipeline(json.dumps(snapshot), now=1_000) == snapshot


@pytest.mark.parametrize("fresh, expected", [(14, 21), (0, 35), (35, 0)])
def test_recording_pipeline_breaks_down_gaps_by_frame_status(fresh, expected):
    raw = json.dumps({
        "status": "degraded", "last_run_ts": 950,
        "cameras_recording": 46, "cameras_expected": 81, "cameras_missing": 35,
        "recorders_missing_with_fresh_frame": fresh,
    })

    snapshot = _current_recording_pipeline(raw, now=1_000)

    assert snapshot["missing_recordings_by_frame_status"] == {
        "fresh": fresh, "no_fresh_frame": expected,
    }


@pytest.mark.parametrize(
    "override",
    [
        {"recorders_missing_with_fresh_frame": None},
        {"recorders_missing_with_fresh_frame": True},
        {"recorders_missing_with_fresh_frame": "14"},
        {"recorders_missing_with_fresh_frame": -1},
        {"recorders_missing_with_fresh_frame": 36},
        {"cameras_missing": 36},
        {"cameras_recording": -1, "cameras_expected": 34},
        {"status": "inactive"},
    ],
)
def test_recording_pipeline_preserves_summary_without_a_valid_gap_breakdown(override):
    raw = json.dumps({
        "status": "degraded", "last_run_ts": 950,
        "cameras_recording": 46, "cameras_expected": 81, "cameras_missing": 35,
        "recorders_missing_with_fresh_frame": 14,
        "missing_recordings_by_frame_status": {"fresh": 35, "no_fresh_frame": 0},
        **override,
    })

    snapshot = _current_recording_pipeline(raw, now=1_000)

    assert snapshot["cameras_missing"] == override.get("cameras_missing", 35)
    assert "missing_recordings_by_frame_status" not in snapshot


@pytest.mark.parametrize("timestamp", [b'"invalid"', b'"NaN"', b'"-Infinity"', b'"Infinity"', b"null"])
def test_proof_of_life_responds_when_heartbeat_is_invalid(monkeypatch, timestamp: bytes) -> None:
    frame_buffer = Mock()
    frame_buffer.r.get.return_value = (
        b'{"last_run_ts":' + timestamp
        + b',"cameras_total":1,"cameras_fresh":1,'
        b'"critical_cameras_overdue":0,"standard_cameras_overdue":0}'
    )
    monkeypatch.setattr("app.api.system.FrameBuffer", lambda: frame_buffer)
    db = Mock()
    db.query.return_value.scalar.return_value = None

    payload = proof_of_life(db=db, _u=None)

    assert payload["state"] == "offline"
    assert payload["pipeline_age_seconds"] is None


def test_stream_health_redacts_stored_diagnostic(monkeypatch):
    private_error = "Connection failed for rtsp://demo-user:demo-password@camera.example/stream"
    redis = Mock()
    redis.get.side_effect = {"vg:health:1": json.dumps({"error": private_error})}.get
    redis.mget.return_value = [None, None]
    monkeypatch.setattr("redis.from_url", lambda _url: redis)
    db = Mock()
    db.get.return_value = SimpleNamespace(id=1, name="Camera", ai_enabled=True)

    result = stream_health(1, db=db, _u=None)

    assert result["error"] == "Connection failed for rtsp://****:****@camera.example/stream"


@pytest.mark.parametrize("source", ["redis", "database"])
def test_system_health_redacts_diagnostics_from_either_source(monkeypatch, source):
    error = "HTTP timeout https://camera.example/snapshot?token=demo-token&mode=still"
    camera = SimpleNamespace(
        id=1, name="Camera", status="offline", network_type="lan", ai_enabled=True,
        last_error=error if source == "database" else None,
    )
    fb = Mock()
    fb.health_many.return_value = {1: {"error": error}} if source == "redis" else {}
    fb.r.get.return_value = None
    monkeypatch.setattr("app.api.system.FrameBuffer", lambda: fb)
    monkeypatch.setattr("app.api.system.shutil.disk_usage", lambda _path: SimpleNamespace(
        total=100, used=10, free=90,
    ))
    monkeypatch.setitem(sys.modules, "torch", None)
    db = Mock()
    db.query.return_value.filter.return_value.all.return_value = [camera]
    db.query.return_value.filter.return_value.scalar.return_value = 0

    result = system_health(db=db, _u=None)

    assert result["cameras"][0]["error"] == (
        "HTTP timeout https://camera.example/snapshot?token=****&mode=still"
    )


def test_system_health_keeps_valid_camera_when_another_has_a_non_object_heartbeat(monkeypatch):
    from app.stream.frame_buffer import FrameBuffer

    redis_client = Mock()
    redis_client.mget.return_value = [b'{"last_frame_at": 998, "fps": 2}', b'["unknown"]']
    redis_client.get.return_value = None
    monkeypatch.setattr("app.api.system.FrameBuffer", lambda: FrameBuffer(redis_client))
    monkeypatch.setattr("app.api.system.time", SimpleNamespace(time=lambda: 1000))
    monkeypatch.setattr("app.api.system.shutil.disk_usage", lambda _path: SimpleNamespace(
        total=100, used=10, free=90,
    ))
    monkeypatch.setitem(sys.modules, "torch", None)
    db = Mock()
    db.query.return_value.filter.return_value.all.return_value = [
        SimpleNamespace(
            id=camera_id, name="Camera", status="online", network_type="lan",
            last_error=None, ai_enabled=True,
        )
        for camera_id in (1, 2)
    ]
    db.query.return_value.filter.return_value.scalar.return_value = 0

    result = system_health(db=db, _u=None)

    assert [(row["camera_id"], row["status"]) for row in result["cameras"]] == [
        (1, "online"), (2, "offline"),
    ]


@pytest.mark.parametrize("timestamp", ["NaN", 10**20, True])
def test_proof_of_life_rejects_heartbeat_without_current_timestamp(monkeypatch, timestamp):
    frame_buffer = Mock()
    frame_buffer.r.get.return_value = json.dumps({
        "last_run_ts": timestamp, "cameras_total": 1, "cameras_fresh": 1,
        "critical_cameras_overdue": 0, "standard_cameras_overdue": 0,
    })
    monkeypatch.setattr("app.api.system.FrameBuffer", lambda: frame_buffer)
    db = Mock()
    db.query.return_value.outerjoin.return_value.order_by.return_value.first.return_value = None
    db.query.return_value.scalar.return_value = None

    payload = proof_of_life(db=db, _u=None)

    assert payload["state"] == "offline"
    assert payload["pipeline_age_seconds"] is None


def test_worker_backend_counts_only_current_processing_samples():
    def sample(camera_id, backend, ts=995, frames=100):
        return json.dumps({"camera_id": camera_id, "backend": backend, "ts": ts, "window_n": frames})

    redis = Mock()
    redis.mget.return_value = [
        sample(1, "cuda"), sample(2, "cpu"), sample(3, "cuda", ts=820),
        sample(4, "cuda", ts=1001), sample(5, "cuda", frames=0),
        sample(6, "unknown"), sample(12, "cuda"), b"\xff", sample(9, "cuda", frames=True),
    ]
    pipeline = {"last_run_ts": 995, "fresh_camera_ids": [1, 1, True, *range(2, 10)]}

    assert _inference_worker_backends(redis, pipeline, now=1000) == {"cuda": 1, "cpu": 1}
    redis.mget.assert_called_once_with([f"vg:perf:{cid}" for cid in range(1, 10)])


@pytest.mark.parametrize("pipeline", [
    None, {"last_run_ts": 820, "fresh_camera_ids": [1]},
    {"last_run_ts": 1001, "fresh_camera_ids": [1]},
    {"last_run_ts": 995, "fresh_camera_ids": []},
])
def test_worker_backend_evidence_requires_current_supervisor_coverage(pipeline):
    redis = Mock()

    assert _inference_worker_backends(redis, pipeline, now=1000) == {}
    redis.mget.assert_not_called()


def test_worker_backend_evidence_is_empty_when_redis_read_fails():
    redis = Mock()
    redis.mget.side_effect = RedisError
    pipeline = {"last_run_ts": 995, "fresh_camera_ids": [1]}

    assert _inference_worker_backends(redis, pipeline, now=1000) == {}


@pytest.mark.parametrize("frame_time", [1001, "NaN", float("inf"), True, 0])
def test_invalid_frame_timestamp_cannot_mark_camera_online(frame_time):
    assert _runtime_camera_status(
        "online", {"last_frame_at": frame_time, "fps": 1}, now=1000.0,
    ) == ("offline", None)


@pytest.mark.parametrize(("owner", "claim", "running", "legacy_timestamp"), [
    (b"active-task", b"active-task", True, None),
    (b"new-task", b"old-task", False, None),
    (None, b"orphaned-task", False, None),
    (b"pending-task", None, False, None),
    (b"999", b"999", True, 999.0),
])
def test_camera_stream_health_reports_only_the_current_inference_claim(
    monkeypatch, owner, claim, running, legacy_timestamp,
):
    redis = Mock()
    redis.get.return_value = b'{"last_frame_at":998,"fps":2}'
    redis.mget.return_value = [owner, claim]
    monkeypatch.setattr("redis.from_url", lambda _: redis)
    monkeypatch.setattr("app.api.system.time.time", lambda: 1000.0)
    db = Mock()
    db.get.return_value = SimpleNamespace(id=1, name="Synthetic Camera", ai_enabled=True)

    result = stream_health(1, db=db, _u=None)

    assert result["is_streaming"] is True
    assert result["inference_running"] is running
    assert result["inference_last_heartbeat"] == legacy_timestamp
    assert "active-task" not in json.dumps(result)
    redis.mget.assert_called_once_with(["vg:inference-lock:1", "vg:inference-hb:1"])


@pytest.mark.parametrize("raw", [
    b'{"last_frame_at":1001,"last_health_at":"NaN","fps":"Infinity"}',
    b'{"last_frame_at":"unreadable","last_health_at":true,"fps":"unknown"}',
    b"broken-json",
])
def test_camera_stream_health_rejects_invalid_telemetry(monkeypatch, raw):
    redis = Mock()
    redis.get.return_value = raw
    redis.mget.return_value = [None, b"Infinity"]
    monkeypatch.setattr("redis.from_url", lambda _: redis)
    monkeypatch.setattr("app.api.system.time.time", lambda: 1000.0)
    db = Mock()
    db.get.return_value = SimpleNamespace(id=1, name="Camera", ai_enabled=True)

    result = stream_health(1, db=db, _u=None)

    assert result["is_streaming"] is False
    assert result["inference_running"] is False
    assert result["fps"] == 0
    for field in ("last_frame_at", "last_health_at", "inference_last_heartbeat",
                  "seconds_since_last_frame", "seconds_since_last_health_write"):
        assert result[field] is None


@pytest.mark.parametrize(("timestamp", "is_current"), [
    (990, True),
    (880, True),
    (879, False),
    (1001, False),
    (True, False),
    ("NaN", False),
    (None, False),
])
def test_system_health_only_returns_current_inference_coverage(monkeypatch, timestamp, is_current):
    pipeline = {
        "last_run_ts": timestamp,
        "cameras_total": 113,
        "cameras_fresh": 84,
        "critical_cameras_overdue": 0,
        "standard_cameras_overdue": 0,
    }
    frame_buffer = Mock()
    frame_buffer.r.get.side_effect = {"vg:inference:health": json.dumps(pipeline)}.get
    monkeypatch.setattr("app.api.system.FrameBuffer", lambda: frame_buffer)
    monkeypatch.setattr("app.api.system.time.time", lambda: 1000)
    monkeypatch.setattr("app.api.system.shutil.disk_usage", lambda _path: SimpleNamespace(
        total=100, used=10, free=90,
    ))
    monkeypatch.setitem(sys.modules, "torch", None)
    db = Mock()
    db.query.return_value.filter.return_value.all.return_value = []
    db.query.return_value.filter.return_value.scalar.return_value = 0

    snapshot = system_health(db=db, _u=None)

    assert snapshot["inference_pipeline"] == (pipeline if is_current else None)


@pytest.mark.parametrize(("changes", "expected_input"), [
    ({}, ("fresh", "missing")),
    ({"fresh_camera_ids": [], "camera_ids_without_frames": [1, 2],
      "cameras_fresh": 0, "cameras_without_frames": 2}, ("missing", "missing")),
    ({"last_run_ts": 879}, ("unavailable", "unavailable")),
    ({"camera_ids_without_frames": None}, ("unavailable", "unavailable")),
    ({"camera_ids_without_frames": [1]}, ("unavailable", "unavailable")),
    ({"fresh_camera_ids": [True]}, ("unavailable", "unavailable")),
    ({"cameras_total": 3}, ("unavailable", "unavailable")),
    ({"cameras_without_frames": True}, ("unavailable", "unavailable")),
])
def test_system_health_reports_inference_input_from_one_snapshot(monkeypatch, changes, expected_input):
    pipeline = {
        "last_run_ts": 990,
        "cameras_total": 2,
        "cameras_fresh": 1,
        "cameras_without_frames": 1,
        "fresh_camera_ids": [1],
        "camera_ids_without_frames": [2],
        **changes,
    }
    frame_buffer = Mock()
    frame_buffer.health_many.return_value = {2: {"last_frame_at": 998, "fps": 2}}
    frame_buffer.r.mget.side_effect = lambda keys: [None] * len(keys)
    frame_buffer.r.get.side_effect = {"vg:inference:health": json.dumps(pipeline)}.get
    monkeypatch.setattr("app.api.system.FrameBuffer", lambda: frame_buffer)
    monkeypatch.setattr("app.api.system.time.time", lambda: 1000)
    monkeypatch.setattr("app.api.system.shutil.disk_usage", lambda _path: SimpleNamespace(
        total=100, used=10, free=90,
    ))
    monkeypatch.setitem(sys.modules, "torch", None)
    db = Mock()
    db.query.return_value.filter.return_value.all.return_value = [
        SimpleNamespace(
            id=camera_id, name="Synthetic Camera", status="online", network_type="lan",
            last_error=None, ai_enabled=camera_id != 4,
        )
        for camera_id in (1, 2, 3, 4)
    ]
    db.query.return_value.filter.return_value.scalar.return_value = 0

    snapshot = system_health(db=db, _u=None)

    assert tuple(row["inference_input"] for row in snapshot["cameras"]) == (
        *expected_input, "unavailable", "disabled",
    )
    assert snapshot["cameras"][1]["status"] == "online"
