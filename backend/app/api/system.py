"""System health endpoints — used by the System Health page (step 14)."""
from __future__ import annotations
import json
import math
import shutil
import time
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException
from redis.exceptions import RedisError
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.ai.perf_tracker import REDIS_KEY_FMT as PERF_KEY_FMT
from app.config import settings
from app.database import get_db
from app.deps import get_current_user
from app.models import Alert, Camera, DetectionEvent
from app.stream.frame_buffer import FrameBuffer
from app.utils.inference_recovery import (
    INFERENCE_HEARTBEAT_MAX_AGE_SECONDS,
    current_recording_heartbeat,
)
from app.utils.stream_secrets import redact_stream_credentials

router = APIRouter(prefix="/system", tags=["system"])

STREAM_FRESH_SECONDS = 10.0
WORKER_BACKEND_MAX_AGE_SECONDS = 180.0
INFERENCE_BACKENDS = {"cpu", "cuda", "rocm", "mps", "intel"}


def _finite_metric(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _current_timestamp(value: object, *, now: float) -> float | None:
    timestamp = _finite_metric(value)
    return timestamp if timestamp is not None and 0 < timestamp <= now else None


def _pipeline_age_seconds(
    pipeline: dict | None, *, now: float, timestamp_field: str = "last_run_ts",
) -> float | None:
    """Return the age of a heartbeat with a usable timestamp."""
    timestamp = _current_timestamp((pipeline or {}).get(timestamp_field), now=now)
    return now - timestamp if timestamp is not None else None


def _coverage_count(pipeline: dict, field: str) -> int | None:
    value = pipeline.get(field)
    return value if type(value) is int and value >= 0 else None


def _inference_inputs_by_camera(pipeline: dict | None) -> dict[int, str]:
    """Use only exact camera membership from a single, reconciled heartbeat."""
    if pipeline is None:
        return {}
    fresh = pipeline.get("fresh_camera_ids")
    missing = pipeline.get("camera_ids_without_frames")
    total = _coverage_count(pipeline, "cameras_total")
    if (
        not isinstance(fresh, list)
        or not isinstance(missing, list)
        or len(fresh) != _coverage_count(pipeline, "cameras_fresh")
        or len(missing) != _coverage_count(pipeline, "cameras_without_frames")
        or len(fresh) + len(missing) != total
    ):
        return {}

    camera_ids = fresh + missing
    if any(type(camera_id) is not int or camera_id <= 0 for camera_id in camera_ids):
        return {}
    if len(set(camera_ids)) != total:
        return {}
    return dict.fromkeys(fresh, "fresh") | dict.fromkeys(missing, "missing")


def _proof_of_life_state(pipeline: dict | None, *, now: float) -> str:
    """Classify monitoring liveness without treating a quiet store as failed."""
    age = _pipeline_age_seconds(pipeline, now=now)
    if not pipeline or age is None or age > 10 * 60:
        return "offline"
    total = _coverage_count(pipeline, "cameras_total")
    fresh = _coverage_count(pipeline, "cameras_fresh")
    active = _coverage_count(pipeline, "cameras_actively_inferencing")
    if (
        age > INFERENCE_HEARTBEAT_MAX_AGE_SECONDS
        or total is None
        or fresh != total
        or active is None
        or not 1 <= active <= total
        or _coverage_count(pipeline, "cameras_waiting_for_worker") != 0
        or _coverage_count(pipeline, "critical_cameras_overdue") != 0
        or _coverage_count(pipeline, "standard_cameras_overdue") != 0
    ):
        return "degraded"
    return "active"


def _runtime_camera_status(configured_status: str, health: dict,
                           *, now: float) -> tuple[str, float | None]:
    """Return stream health independently from operator workflow state.

    ``Camera.status`` also carries onboarding/maintenance intent (notably
    ``pending`` and ``degraded``), so presenting it as runtime health makes a
    camera with fresh frames look unavailable.  Redis frame telemetry is the
    source of truth for the System Health page; the configured state is still
    returned separately for operators who need it.
    """
    age = _pipeline_age_seconds(health, now=now, timestamp_field="last_frame_at")
    fps = _finite_metric(health.get("fps")) or 0.0

    if age is not None and age < STREAM_FRESH_SECONDS and fps > 0:
        return "online", age
    if age is not None:
        return "stale", age
    if health.get("error"):
        return "offline", None
    if configured_status in {"offline", "pending", "degraded"}:
        return configured_status, None
    return "offline", None


def _decode_inference_pipeline(raw_pipeline) -> dict | None:
    """Decode supervisor telemetry without breaking the health endpoint."""
    try:
        if isinstance(raw_pipeline, bytes):
            raw_pipeline = raw_pipeline.decode()
        if not raw_pipeline:
            return None
        value = json.loads(raw_pipeline)
        return value if isinstance(value, dict) else None
    except (TypeError, ValueError, UnicodeDecodeError):
        return None


def _inference_worker_backends(r, pipeline: dict | None, *, now: float | None = None) -> dict[str, int]:
    """Count recent processing reports by the backend detected in inference workers."""
    age = _pipeline_age_seconds(pipeline, now=time.time() if now is None else now)
    if pipeline is None or age is None or age >= WORKER_BACKEND_MAX_AGE_SECONDS:
        return {}
    fresh_ids = pipeline.get("fresh_camera_ids")
    if not isinstance(fresh_ids, list):
        return {}
    ids = sorted({cid for cid in fresh_ids if type(cid) is int and cid > 0})
    if not ids:
        return {}

    try:
        reports = r.mget([PERF_KEY_FMT.format(camera_id=cid) for cid in ids])
    except RedisError:
        return {}

    observed_at = time.time() if now is None else now
    counts: dict[str, int] = {}
    for cid, raw in zip(ids, reports):
        sample = _decode_inference_pipeline(raw)
        if sample is None or sample.get("camera_id") != cid:
            continue
        backend = sample.get("backend")
        frames = sample.get("window_n")
        if not isinstance(backend, str) or backend not in INFERENCE_BACKENDS:
            continue
        if type(frames) is not int or frames <= 0:
            continue
        sample_age = _pipeline_age_seconds(sample, now=observed_at, timestamp_field="ts")
        if sample_age is not None and sample_age < WORKER_BACKEND_MAX_AGE_SECONDS:
            counts[backend] = counts.get(backend, 0) + 1
    return counts


def _current_recording_pipeline(raw_pipeline, *, now: float) -> dict | None:
    snapshot = current_recording_heartbeat(raw_pipeline, now=now)
    if snapshot is None:
        return None

    # Derive this breakdown only from counts that reconcile within one heartbeat.
    snapshot.pop("missing_recordings_by_frame_status", None)
    if snapshot.get("status") != "degraded" or snapshot.get("window_active") is False:
        return snapshot

    expected = _coverage_count(snapshot, "cameras_expected")
    recording = _coverage_count(snapshot, "cameras_recording")
    missing = _coverage_count(snapshot, "cameras_missing")
    fresh = _coverage_count(snapshot, "recorders_missing_with_fresh_frame")
    if (
        expected is not None and recording is not None
        and missing is not None and fresh is not None
        and fresh <= missing == expected - recording
    ):
        snapshot["missing_recordings_by_frame_status"] = {
            "fresh": fresh,
            "no_fresh_frame": missing - fresh,
        }
    return snapshot


def _inference_baseline(db: Session, *, now: datetime) -> dict:
    """Summarise 24h authoritative CPU telemetry for capacity comparison."""
    from app.models import InferencePerfLog

    rows = (
        db.query(
            func.count(func.distinct(InferencePerfLog.camera_id)),
            func.coalesce(func.sum(InferencePerfLog.frame_count), 0),
            func.max(InferencePerfLog.p95_ms),
            func.max(InferencePerfLog.p99_ms),
        )
        .filter(InferencePerfLog.timestamp >= now - timedelta(hours=24))
        .one()
    )
    return {
        "window_hours": 24,
        "cameras_reporting": int(rows[0] or 0),
        "frames": int(rows[1] or 0),
        "p95_ms_worst_camera_window": float(rows[2]) if rows[2] is not None else None,
        "p99_ms_worst_camera_window": float(rows[3]) if rows[3] is not None else None,
    }


def _capacity_acceptance(db: Session, fb: FrameBuffer, *, now: float) -> dict:
    from app.services.inference_acceptance import (
        CapacityThresholds,
        evaluate_capacity_acceptance,
    )

    authoritative = _decode_inference_pipeline(fb.r.get("vg:inference:health"))
    shadow = _decode_inference_pipeline(
        fb.r.get("vg:inference:batch-shadow-health"),
    )
    baseline = _inference_baseline(
        db, now=datetime.fromtimestamp(now, tz=timezone.utc),
    )
    result = evaluate_capacity_acceptance(
        authoritative,
        shadow,
        now=now,
        baseline=baseline,
        thresholds=CapacityThresholds(
            max_health_age_seconds=settings.inference_batch_health_max_age_seconds,
            min_uptime_seconds=(
                settings.inference_batch_acceptance_min_uptime_seconds
            ),
            min_frames_per_camera=(
                settings.inference_batch_acceptance_min_frames_per_camera
            ),
            max_p95_per_frame_ms=(
                settings.inference_batch_acceptance_max_p95_ms
            ),
            max_schedule_wait_seconds=(
                settings.inference_batch_acceptance_max_wait_seconds
            ),
        ),
    )
    result["baseline"] = baseline
    return result


@router.get("/inference-acceptance")
def inference_acceptance(
    db: Session = Depends(get_db), _u=Depends(get_current_user),
):
    """Report capacity evidence without over-claiming alert accuracy."""
    return _capacity_acceptance(db, FrameBuffer(), now=time.time())


@router.get("/cameras/{camera_id}/stream-health")
def stream_health(camera_id: int, db: Session = Depends(get_db),
                  _u=Depends(get_current_user)):
    """What's the streamer doing for one camera? Used by Live View tiles
    to explain a black square instead of just showing it.

    Combines:
      - vg:health:{id}   (streamer's per-camera fps/error heartbeat)
      - Inference reservation and worker claim for this camera
      - Camera row metadata
    """
    import redis

    from app.tasks.inference import read_inference_reservations

    cam = db.get(Camera, camera_id)
    if not cam:
        raise HTTPException(404, "camera not found")

    r = redis.from_url(settings.redis_url)
    health = _decode_inference_pipeline(r.get(f"vg:health:{camera_id}")) or {}
    [(_, claim)] = read_inference_reservations(r, [camera_id])

    now = time.time()
    last_frame_at = _current_timestamp(health.get("last_frame_at"), now=now)
    last_health_at = _current_timestamp(health.get("last_health_at"), now=now)
    # Only legacy numeric claims carry a timestamp. Current task IDs are opaque.
    inference_hb = _current_timestamp(claim, now=now)
    fps = max(0.0, _finite_metric(health.get("fps")) or 0.0)
    frame_age = now - last_frame_at if last_frame_at is not None else None
    is_streaming = frame_age is not None and frame_age < STREAM_FRESH_SECONDS and fps > 0

    return {
        "camera_id": cam.id,
        "camera_name": cam.name,
        "ai_enabled": cam.ai_enabled,
        "is_streaming": is_streaming,
        "fps": fps,
        "last_frame_at": last_frame_at,
        "last_health_at": last_health_at,
        "seconds_since_last_frame": frame_age,
        "seconds_since_last_health_write":
            now - last_health_at if last_health_at is not None else None,
        "error": redact_stream_credentials(health.get("error")) or None,
        "inference_last_heartbeat": inference_hb,
        "inference_running": claim is not None,
    }


@router.get("/schema-check")
def schema_check(db: Session = Depends(get_db), _u=Depends(get_current_user)):
    """Compare actual DB columns to what the ORM expects. Use this to
    diagnose 'alembic claims head but rows still 500' situations."""
    from sqlalchemy import text
    expected = {
        "stores":  ["manager_name", "manager_phone", "business_hours_json", "capacity"],
        "cameras": ["store_id"],
    }
    out: dict = {}
    for table, cols in expected.items():
        rows = db.execute(text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name=:t"), {"t": table}).fetchall()
        present = {r[0] for r in rows}
        out[table] = {
            "expected": {c: (c in present) for c in cols},
            "missing":  sorted(c for c in cols if c not in present),
        }
    try:
        alembic_current = db.execute(text("SELECT version_num FROM alembic_version")).scalar()
    except Exception:
        alembic_current = None
    out["alembic_current"] = alembic_current
    out["recommendation"] = (
        "If 'missing' is non-empty anywhere but alembic_current is the latest, "
        "the alembic_version table is ahead of reality. Recover with: "
        "`alembic stamp 0001 && alembic upgrade head` inside the api container."
    )
    return out


@router.get("/health")
def system_health(db: Session = Depends(get_db), _u=Depends(get_current_user)):
    fb = FrameBuffer()
    cameras = db.query(Camera).filter(Camera.is_deleted.is_(False)).all()
    health_by_camera = fb.health_many([c.id for c in cameras])
    now = time.time()

    inference_pipeline = _decode_inference_pipeline(fb.r.get("vg:inference:health"))
    pipeline_age = _pipeline_age_seconds(inference_pipeline, now=time.time())
    if pipeline_age is None or pipeline_age > INFERENCE_HEARTBEAT_MAX_AGE_SECONDS:
        inference_pipeline = None
    input_by_camera = _inference_inputs_by_camera(inference_pipeline)

    cam_health = []
    for c in cameras:
        h = health_by_camera.get(c.id, {})
        runtime_status, frame_age = _runtime_camera_status(
            c.status, h, now=now,
        )
        error = None
        if runtime_status != "online":
            error = redact_stream_credentials(h.get("error") or c.last_error) or None
        cam_health.append({
            "camera_id": c.id,
            "name":      c.name,
            "status":    runtime_status,
            "configured_status": c.status,
            "inference_input": input_by_camera.get(c.id, "unavailable") if c.ai_enabled else "disabled",
            "fps":       _finite_metric(h.get("fps")),
            "last_frame_at": _current_timestamp(h.get("last_frame_at"), now=now),
            "seconds_since_last_frame": frame_age,
            "error":     error,
            "network_type": c.network_type,
        })

    # Disk usage on the recordings volume.
    du = shutil.disk_usage(settings.recordings_dir)

    # GPU info (best effort).
    gpu_info: list[dict] = []
    try:
        import torch
        if torch.cuda.is_available():
            for i in range(torch.cuda.device_count()):
                p = torch.cuda.get_device_properties(i)
                free, total = torch.cuda.mem_get_info(i)
                gpu_info.append({
                    "index": i,
                    "name": p.name,
                    "total_mb": total // (1024 * 1024),
                    "free_mb":  free  // (1024 * 1024),
                })
    except Exception:
        pass

    new_alerts_24h = (db.query(func.count(Alert.id))
                        .filter(Alert.created_at >= datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0))
                        .scalar() or 0)

    inference_batch_shadow = _decode_inference_pipeline(
        fb.r.get("vg:inference:batch-shadow-health"),
    )
    recording_pipeline = _current_recording_pipeline(
        fb.r.get("vg:recording:health"), now=time.time(),
    )
    return {
        "now":            datetime.now(timezone.utc).isoformat(),
        "cameras":        cam_health,
        "disk_total_gb":  round(du.total / (1024 ** 3), 1),
        "disk_used_gb":   round(du.used  / (1024 ** 3), 1),
        "disk_free_gb":   round(du.free  / (1024 ** 3), 1),
        "gpus":           gpu_info,
        "inference_worker_backends": _inference_worker_backends(fb.r, inference_pipeline),
        "alerts_today":   int(new_alerts_24h),
        "inference_pipeline": inference_pipeline,
        "inference_batch_shadow": inference_batch_shadow,
        "recording_pipeline": recording_pipeline,
    }


@router.get("/proof-of-life")
def proof_of_life(db: Session = Depends(get_db), _u=Depends(get_current_user)):
    """Lightweight operator signal that distinguishes quiet from offline."""
    now_dt = datetime.now(timezone.utc)
    now_ts = now_dt.timestamp()
    try:
        pipeline = _decode_inference_pipeline(FrameBuffer().r.get("vg:inference:health"))
    except RedisError:
        pipeline = None
        state = "unavailable"
    else:
        state = _proof_of_life_state(pipeline, now=now_ts)
    pipeline_age = _pipeline_age_seconds(pipeline, now=now_ts)
    coverage = pipeline or {}
    rotation = _finite_metric(coverage.get("estimated_full_rotation_seconds"))
    latest_detection = db.query(func.max(DetectionEvent.timestamp)).scalar()
    latest_alert = db.query(func.max(Alert.created_at)).scalar()

    def age_seconds(value: datetime | None) -> int | None:
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return max(0, int((now_dt - value).total_seconds()))

    return {
        "now": now_dt.isoformat(),
        "state": state,
        "latest_detection_at": latest_detection.isoformat() if latest_detection else None,
        "latest_detection_age_seconds": age_seconds(latest_detection),
        "latest_alert_at": latest_alert.isoformat() if latest_alert else None,
        "latest_alert_age_seconds": age_seconds(latest_alert),
        "pipeline_age_seconds": int(pipeline_age) if pipeline_age is not None else None,
        "cameras_total": _coverage_count(coverage, "cameras_total"),
        "cameras_fresh": _coverage_count(coverage, "cameras_fresh"),
        "cameras_actively_inferencing": _coverage_count(coverage, "cameras_actively_inferencing"),
        "cameras_waiting_for_worker": _coverage_count(coverage, "cameras_waiting_for_worker"),
        "inference_queue_depth": _coverage_count(coverage, "inference_queue_depth"),
        "estimated_full_rotation_seconds": rotation if rotation is not None and rotation >= 0 else None,
    }
