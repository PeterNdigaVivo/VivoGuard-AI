"""Inference Celery tasks.

Two tasks here:

  inference.supervise_all  — short, fires every 30s via Celery beat.
                             Lists every `ai_enabled` camera, sweeps
                             stale locks, then enqueues a long-running
                             `run_camera_inference` task for any
                             camera that isn't already covered. The
                             stale-lock sweep is the self-healing
                             primitive that lets the system recover
                             from worker crashes / OOM / SIGKILL
                             without manual intervention — the only
                             remaining downtime is bounded by
                             LOCK_TTL (150s).

  inference.run_camera     — long-running task; pulls frames from the
                             Redis frame buffer for one camera and runs
                             the full detector chain. ALWAYS releases
                             its lock on exit via try/finally; the
                             stale-lock sweep covers the cases where
                             finally itself can't run (SIGKILL etc.).
"""
from __future__ import annotations
import json
import logging
import math
import time
from uuid import uuid4

import redis

from app.ai.perf_tracker import REDIS_KEY_FMT as PERF_KEY_FMT
from app.config import settings
from app.tasks.celery_app import celery_app

log = logging.getLogger(__name__)


# ---- Tunables -----------------------------------------------------------
# Each per-camera task runs this long then exits. Keep it well under the
# supervisor lock TTL so we don't end up with double-coverage.
RUN_SECONDS    = settings.inference_run_seconds   # default 120s, env-overridable
CRITICAL_RUN_SECONDS = settings.inference_critical_slice_seconds
CRITICAL_GAP_SLA_SECONDS = settings.inference_critical_gap_sla_seconds
STANDARD_GAP_SLA_SECONDS = settings.inference_standard_gap_sla_seconds
# A due critical camera can wait for the next supervisor tick and for one
# already-running ordinary task (Celery cannot pre-empt it), then still needs
# its own slice to complete. Keep explicit headroom for broker/decoder jitter.
SUPERVISOR_INTERVAL_SECONDS = settings.inference_supervisor_interval_seconds
CRITICAL_GAP_HEADROOM_SECONDS = 15
_CRITICAL_REQUEUE_BUDGET = max(
    30,
    CRITICAL_GAP_SLA_SECONDS
    - RUN_SECONDS
    - SUPERVISOR_INTERVAL_SECONDS
    - CRITICAL_RUN_SECONDS
    - CRITICAL_GAP_HEADROOM_SECONDS,
)
CRITICAL_REQUEUE_SECONDS = min(
    settings.inference_critical_requeue_seconds,
    CRITICAL_GAP_SLA_SECONDS,
    _CRITICAL_REQUEUE_BUDGET,
)
# Tightened from RUN_SECONDS+60 to RUN_SECONDS+30. A lock that outlives
# its task by >30s is stale by definition; the self-healing sweep clears
# it before TTL expiry anyway, this just bounds the worst case when
# Redis-side TTL is the only remaining safety net (e.g. supervisor itself
# down).
LOCK_TTL       = RUN_SECONDS + 30                  # 150s
# A reservation is created before publishing a task. With a large live fleet,
# a legitimately queued task can wait several minutes
# before it starts.  Giving pending reservations an hour prevents Beat from
# publishing the same camera every LOCK_TTL while still bounding recovery if
# the broker loses a task entirely.
PENDING_LOCK_TTL = max(3600, RUN_SECONDS * 32)
# Heartbeat TTL must comfortably exceed LOCK_TTL so a missing-hb on a
# still-live lock is unambiguously "task is dead", never a race.
HB_TTL         = LOCK_TTL + 30                     # 180s
LOCK_KEY_FMT   = "vg:inference-lock:{camera_id}"
HB_KEY_FMT     = "vg:inference-hb:{camera_id}"     # set once at task start
LAST_RUN_KEY_FMT = "vg:inference:last-run:{camera_id}"
HEALTH_KEY     = "vg:inference:health"             # supervisor breadcrumb
LOCK_KEY_PREFIX = "vg:inference-lock:"
REDIS_PRIORITY_SEP = "\x06\x16"

# These risks need prompt observation even while the CPU host is rotating
# through slower dwell, analytics and merchandising work. ``person`` is
# intentionally absent: including it would classify almost the whole fleet as
# critical and defeat the fast lane.
CRITICAL_DETECTION_TYPES = frozenset({
    "entry_exit", "shutter", "intrusion", "trespass", "tripwire",
    "tailgating", "fall", "fight", "weapon", "weapon_brandished",
    "fire", "smoke", "staff_zone", "stockroom_access",
})

_CLAIM_LUA = """
if redis.call('get', KEYS[1]) ~= ARGV[1] or redis.call('get', KEYS[2]) == ARGV[1] then
  return 0
end
redis.call('expire', KEYS[1], tonumber(ARGV[2]))
redis.call('set', KEYS[2], ARGV[1], 'EX', tonumber(ARGV[3]))
return 1
"""

_RECORD_COMPLETED_WORK_LUA = """
if redis.call('get', KEYS[1]) ~= ARGV[1] or redis.call('get', KEYS[2]) ~= ARGV[1] then
  return 0
end
local previous = tonumber(redis.call('get', KEYS[3]))
if previous and previous >= tonumber(ARGV[2]) and previous <= tonumber(ARGV[3]) then
  return 0
end
redis.call('set', KEYS[3], ARGV[2], 'EX', tonumber(ARGV[4]))
return 1
"""

_RELEASE_LUA = """
local released = 0
if redis.call('get', KEYS[1]) == ARGV[1] then
  released = released + redis.call('del', KEYS[1])
end
if redis.call('get', KEYS[2]) == ARGV[1] then
  released = released + redis.call('del', KEYS[2])
end
return released
"""

_RELEASE_STALLED_PENDING_LUA = """
if redis.call('get', KEYS[1]) ~= ARGV[1] then
  return 0
end
if redis.call('get', KEYS[2]) == ARGV[1] then
  return 0
end
local ttl = redis.call('ttl', KEYS[1])
if ttl > tonumber(ARGV[2]) and ttl <= tonumber(ARGV[3]) then
  return redis.call('del', KEYS[1])
end
return 0
"""

_SWEEP_STALE_LUA = """
local owner = redis.call('get', KEYS[1])
if not owner or redis.call('get', KEYS[2]) == owner then
  return -1
end
local ttl = redis.call('ttl', KEYS[1])
if ttl < 0 or ttl > tonumber(ARGV[1]) then
  return -1
end
redis.call('del', KEYS[1])
return ttl
"""


SWEEP_TTL_THRESHOLD_S = 30


def _redis() -> redis.Redis:
    return redis.from_url(settings.redis_url)


def _inference_queue(camera_id: int, shard_count: int | None = None) -> str:
    """Return the stable worker queue for a camera.

    The one-shard default deliberately retains the historical ``inference``
    queue, making this feature a no-op until operators provision all shard
    consumers. Modulo assignment is deterministic across supervisor restarts
    and does not require mutable routing state.
    """
    count = int(
        settings.inference_shard_count if shard_count is None else shard_count
    )
    if count < 1:
        raise ValueError("INFERENCE_SHARD_COUNT must be at least 1")
    return "inference" if count == 1 else f"inference.{int(camera_id) % count}"


def _inference_queue_names(shard_count: int | None = None) -> list[str]:
    count = int(
        settings.inference_shard_count if shard_count is None else shard_count
    )
    if count < 1:
        raise ValueError("INFERENCE_SHARD_COUNT must be at least 1")
    return ["inference"] if count == 1 else [
        f"inference.{index}" for index in range(count)
    ]


def _camera_ids_with_fresh_frames(
    r: redis.Redis, camera_ids: list[int],
) -> set[int] | None:
    """Return cameras with raw frames, or None when freshness is unknown.

    A camera without ``vg:frame:{id}`` has no pixels to analyse. Scheduling
    its two-minute task only occupies a scarce CPU worker while it polls an
    empty buffer, delaying every live camera behind it. The streamer gives
    raw-frame keys a 30-second TTL, so this is also a precise freshness gate.

    The supervisor schedules all eligible cameras when the observation fails.
    Coverage telemetry records the observation as unavailable.
    """
    if not camera_ids:
        return set()
    try:
        pipe = r.pipeline(transaction=False)
        for camera_id in camera_ids:
            pipe.exists(f"vg:frame:{camera_id}")
        present = pipe.execute()
        return {
            camera_id
            for camera_id, exists in zip(camera_ids, present)
            if bool(exists)
        }
    except Exception as exc:
        log.warning(
            "supervise_all: frame-freshness check failed; scheduling all "
            "AI-enabled cameras: %s", exc,
        )
        return None


def _camera_is_latency_critical(camera) -> bool:
    """Return whether a camera protects a time-critical retail risk."""
    if any(
        bool(config.enabled)
        and str(config.detection_type) in CRITICAL_DETECTION_TYPES
        for config in (camera.detection_configs or [])
    ):
        return True
    return any(
        not bool(zone.suppressed)
        and bool(
            CRITICAL_DETECTION_TYPES.intersection(
                str(value) for value in (zone.detection_types_json or [])
            )
        )
        for zone in (camera.zones or [])
    )


def _task_profile(camera) -> tuple[int, int]:
    """Return ``(slice_seconds, priority)`` for one camera reservation."""
    if _camera_is_latency_critical(camera):
        # Kombu's Redis transport checks the priority-0 list before priority-9
        # (RabbitMQ uses the inverse convention). This service uses Redis.
        return int(CRITICAL_RUN_SECONDS), 0
    return int(RUN_SECONDS), 9


def _valid_last_run_timestamp(value, *, now: float) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        timestamp = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return timestamp if 0 < timestamp <= now else None


def _critical_due_from_timestamp(value, *, now: float) -> bool:
    """Fail open unless the camera completed inference inside its cooldown."""
    timestamp = _valid_last_run_timestamp(value, now=now)
    return timestamp is None or now - timestamp >= CRITICAL_REQUEUE_SECONDS


def _last_run_timestamps(
    r: redis.Redis,
    camera_ids: list[int],
) -> dict[int, float | None]:
    """Read completed-run timestamps in one Redis round trip.

    Missing or malformed values deliberately become ``None`` so scheduling
    fails open: a camera without trustworthy coverage history is treated as
    the oldest and therefore receives service first.
    """
    if not camera_ids:
        return {}
    try:
        pipe = r.pipeline(transaction=False)
        for camera_id in camera_ids:
            pipe.get(LAST_RUN_KEY_FMT.format(camera_id=camera_id))
        values = pipe.execute()
    except Exception as exc:
        log.warning(
            "supervise_all: last-run batch read failed; treating all "
            "critical cameras as overdue: %s", exc,
        )
        return {camera_id: None for camera_id in camera_ids}

    observed_at = time.time()
    result: dict[int, float | None] = dict.fromkeys(camera_ids)
    for camera_id, value in zip(camera_ids, values):
        result[camera_id] = _valid_last_run_timestamp(value, now=observed_at)
    return result


def _schedule_order(
    cameras: list,
    last_run_by_camera: dict[int, float | None] | None = None,
) -> list:
    """Publish critical work first, then oldest successful analysis.

    Stable camera/DB ordering repeatedly favoured low IDs whenever CPU
    capacity was saturated. Ordering the critical fast lane by its actual
    last completed run prevents that starvation pattern. Applying the same
    oldest-first rule inside the ordinary lane ensures every remaining live
    camera rotates fairly instead of repeatedly favouring low database IDs.
    """
    last_runs = last_run_by_camera or {}

    def priority(camera) -> tuple[int, float]:
        timestamp = last_runs.get(int(camera.id))
        return (
            0 if _camera_is_latency_critical(camera) else 1,
            float("-inf") if timestamp is None else float(timestamp),
        )

    return sorted(cameras, key=priority)


def _critical_gap_budget_seconds() -> int:
    """Conservative completion-to-completion gap under CPU saturation."""
    return int(
        CRITICAL_REQUEUE_SECONDS
        + SUPERVISOR_INTERVAL_SECONDS
        + RUN_SECONDS
        + CRITICAL_RUN_SECONDS
    )


def _critical_gap_headroom_seconds() -> int:
    return int(CRITICAL_GAP_SLA_SECONDS - _critical_gap_budget_seconds())


def _last_run_ages(
    r: redis.Redis, camera_ids: list[int], *, now: float | None,
) -> dict[int, float | None]:
    pipe = r.pipeline(transaction=False)
    for camera_id in camera_ids:
        pipe.get(LAST_RUN_KEY_FMT.format(camera_id=camera_id))
    values = pipe.execute()
    # Sample the clock after reading so a completion during the read is valid.
    observed_at = time.time() if now is None else float(now)
    ages: dict[int, float | None] = dict.fromkeys(camera_ids)
    for camera_id, value in zip(camera_ids, values):
        timestamp = _valid_last_run_timestamp(value, now=observed_at)
        if timestamp is not None:
            ages[camera_id] = observed_at - timestamp
    return ages


def _critical_gap_health(
    r: redis.Redis,
    camera_ids: list[int],
    *,
    now: float | None = None,
) -> dict:
    """Measure critical-camera gaps from completed inference work."""
    if not camera_ids:
        return {
            "critical_cameras_total": 0,
            "critical_cameras_overdue": 0,
            "critical_camera_ids_overdue": [],
            "critical_cameras_never_started": 0,
            "critical_max_gap_seconds": 0,
            "critical_gap_sla_seconds": int(CRITICAL_GAP_SLA_SECONDS),
            "critical_requeue_seconds": int(CRITICAL_REQUEUE_SECONDS),
            "critical_gap_budget_seconds": _critical_gap_budget_seconds(),
            "critical_gap_headroom_seconds": _critical_gap_headroom_seconds(),
        }
    try:
        ages = _last_run_ages(r, camera_ids, now=now)
        overdue = sorted(
            camera_id for camera_id, age in ages.items()
            if age is None or age > CRITICAL_GAP_SLA_SECONDS
        )
        measured = [age for age in ages.values() if age is not None]
        return {
            "critical_cameras_total": len(camera_ids),
            "critical_cameras_overdue": len(overdue),
            "critical_camera_ids_overdue": overdue,
            "critical_cameras_never_started": sum(
                age is None for age in ages.values()
            ),
            "critical_max_gap_seconds": (
                round(max(measured), 1) if measured else None
            ),
            "critical_gap_sla_seconds": int(CRITICAL_GAP_SLA_SECONDS),
            "critical_requeue_seconds": int(CRITICAL_REQUEUE_SECONDS),
            "critical_gap_budget_seconds": _critical_gap_budget_seconds(),
            "critical_gap_headroom_seconds": _critical_gap_headroom_seconds(),
        }
    except Exception as exc:
        log.warning("supervise_all: critical-gap telemetry failed: %s", exc)
        return {
            "critical_cameras_total": len(camera_ids),
            "critical_cameras_overdue": None,
            "critical_camera_ids_overdue": None,
            "critical_cameras_never_started": None,
            "critical_max_gap_seconds": None,
            "critical_gap_sla_seconds": int(CRITICAL_GAP_SLA_SECONDS),
            "critical_requeue_seconds": int(CRITICAL_REQUEUE_SECONDS),
            "critical_gap_budget_seconds": _critical_gap_budget_seconds(),
            "critical_gap_headroom_seconds": _critical_gap_headroom_seconds(),
        }


def _processed_frame_timestamp(value, *, now: float) -> float | None:
    try:
        sample = json.loads(value)
    except (TypeError, ValueError):
        return None
    if not isinstance(sample, dict):
        return None
    window_frames = sample.get("window_n")
    if type(window_frames) is not int or window_frames <= 0:
        return None
    return _valid_last_run_timestamp(sample.get("ts"), now=now)


def _standard_work_ages(
    r: redis.Redis, camera_ids: list[int], *, now: float | None,
) -> dict[int, float | None]:
    pipe = r.pipeline(transaction=False)
    for camera_id in camera_ids:
        pipe.get(LAST_RUN_KEY_FMT.format(camera_id=camera_id))
    for camera_id in camera_ids:
        pipe.get(PERF_KEY_FMT.format(camera_id=camera_id))
    values = pipe.execute()
    observed_at = time.time() if now is None else now
    count = len(camera_ids)
    ages: dict[int, float | None] = dict.fromkeys(camera_ids)
    for camera_id, completion, sample in zip(camera_ids, values[:count], values[count:]):
        completed = _valid_last_run_timestamp(completion, now=observed_at)
        processed = _processed_frame_timestamp(sample, now=observed_at)
        latest_work = max(completed or 0.0, processed or 0.0)
        if latest_work:
            ages[camera_id] = observed_at - latest_work
    return ages


def _standard_gap_health(
    r: redis.Redis,
    camera_ids: list[int],
    *,
    now: float | None = None,
) -> dict:
    """Measure ordinary-camera gaps from completed tasks and processed frames.

    Critical cameras have a separate, tighter SLA. Together these two
    measurements cover every fresh, schedulable camera instead of relying on
    an estimated rotation time that can hide starvation or queue stalls.
    """
    if not camera_ids:
        return {
            "standard_cameras_total": 0,
            "standard_cameras_overdue": 0,
            "standard_camera_ids_overdue": [],
            "standard_cameras_never_started": 0,
            "standard_max_gap_seconds": 0,
            "standard_gap_sla_seconds": int(STANDARD_GAP_SLA_SECONDS),
        }
    try:
        ages = _standard_work_ages(r, camera_ids, now=now)
        overdue = sorted(
            camera_id for camera_id, age in ages.items()
            if age is None or age > STANDARD_GAP_SLA_SECONDS
        )
        measured = [age for age in ages.values() if age is not None]
        return {
            "standard_cameras_total": len(camera_ids),
            "standard_cameras_overdue": len(overdue),
            "standard_camera_ids_overdue": overdue,
            "standard_cameras_never_started": sum(
                age is None for age in ages.values()
            ),
            "standard_max_gap_seconds": (
                round(max(measured), 1) if measured else None
            ),
            "standard_gap_sla_seconds": int(STANDARD_GAP_SLA_SECONDS),
        }
    except Exception as exc:
        log.warning("supervise_all: standard-gap telemetry failed: %s", exc)
        return {
            "standard_cameras_total": len(camera_ids),
            "standard_cameras_overdue": None,
            "standard_camera_ids_overdue": None,
            "standard_cameras_never_started": None,
            "standard_max_gap_seconds": None,
            "standard_gap_sla_seconds": int(STANDARD_GAP_SLA_SECONDS),
        }


def _claim_reserved_task(
    r: redis.Redis, *, lock: str, heartbeat: str, task_id: str,
) -> bool:
    """Atomically claim this task's pending reservation once per heartbeat."""
    return bool(r.eval(
        _CLAIM_LUA, 2, lock, heartbeat, task_id, LOCK_TTL, HB_TTL,
    ))


def _release_owned_task(
    r: redis.Redis, *, lock: str, heartbeat: str, task_id: str,
) -> int:
    """Release only keys owned by this task, never a newer task's lease."""
    return int(r.eval(_RELEASE_LUA, 2, lock, heartbeat, task_id))


def _release_pending_task(
    r: redis.Redis, *, lock: str, heartbeat: str, task_id: str,
    max_ttl: int = PENDING_LOCK_TTL,
) -> int:
    """Release the exact reservation only while it is still pending."""
    return int(r.eval(
        _RELEASE_STALLED_PENDING_LUA, 2, lock, heartbeat,
        task_id, LOCK_TTL, max_ttl,
    ))


def _repair_stalled_pending_reservations(
    r: redis.Redis,
    camera_ids: list[int],
    last_run_by_camera: dict[int, float | None],
    *,
    gap_sla_seconds: int,
    now: float,
    require_empty_queue: bool = False,
) -> int:
    """Requeue overdue cameras after their unclaimed reservation has aged past the SLA."""
    max_ttl = PENDING_LOCK_TTL - gap_sla_seconds
    if max_ttl <= LOCK_TTL:
        return 0

    repaired = 0
    empty_queues: dict[str, bool] = {}
    for camera_id in camera_ids:
        last_run = last_run_by_camera.get(camera_id)
        if last_run is not None and now - last_run <= gap_sla_seconds:
            continue
        lock = LOCK_KEY_FMT.format(camera_id=camera_id)
        heartbeat = HB_KEY_FMT.format(camera_id=camera_id)
        try:
            task_id = r.get(lock)
            if task_id is None:
                continue
            if isinstance(task_id, bytes):
                task_id = task_id.decode()
            if require_empty_queue:
                queue = _inference_queue(camera_id)
                if queue not in empty_queues:
                    empty_queues[queue] = _inference_queue_depth(r, queue) == 0
                if not empty_queues[queue]:
                    continue
            # Lua checks the owner, remaining TTL and heartbeat together.
            repaired += _release_pending_task(
                r, lock=lock, heartbeat=heartbeat, task_id=task_id, max_ttl=max_ttl,
            )
        except Exception as exc:
            log.warning("supervise_all: pending reservation repair failed: %s", type(exc).__name__)
    return repaired


def _sweep_stale_locks(r: redis.Redis) -> int:
    """Clear expiring leases without a claim from their current owner.

    Ownership, TTL, and deletion must be checked together because a
    worker can claim a reservation while the supervisor is sweeping.
    """
    cleared = 0
    try:
        for key in r.scan_iter(match=f"{LOCK_KEY_PREFIX}*", count=200):
            try:
                key_s = key.decode() if isinstance(key, bytes) else key
                cam_id = int(key_s.rsplit(":", 1)[-1])
            except (AttributeError, TypeError, ValueError):
                continue
            ttl = int(r.eval(
                _SWEEP_STALE_LUA, 2, key, HB_KEY_FMT.format(camera_id=cam_id),
                SWEEP_TTL_THRESHOLD_S,
            ))
            if ttl >= 0:
                cleared += 1
                log.warning(
                    "supervise_all: cleared stale lock cam=%s "
                    "(no matching claim, ttl was %ss)", cam_id, ttl,
                )
    except Exception as exc:
        # SET NX still works when the sweep is temporarily unavailable.
        log.warning("supervise_all: stale-lock sweep failed: %s", type(exc).__name__)
    return cleared


def _inference_queue_depth(r: redis.Redis, queue: str) -> int:
    """Count all Redis priority lists for one inference shard."""
    return sum(
        int(r.llen(queue if priority == 0 else f"{queue}{REDIS_PRIORITY_SEP}{priority}"))
        for priority in range(10)
    )


def read_inference_reservations(
    r: redis.Redis, camera_ids: list[int],
) -> list[tuple[bool, str | bytes | None]]:
    """Read reservation presence and matching claims in camera order."""
    if not camera_ids:
        return []
    ownership = r.mget(
        [LOCK_KEY_FMT.format(camera_id=cid) for cid in camera_ids]
        + [HB_KEY_FMT.format(camera_id=cid) for cid in camera_ids]
    )
    count = len(camera_ids)
    return [
        (bool(owner), claim if owner and owner == claim else None)
        for owner, claim in zip(ownership[:count], ownership[count:], strict=True)
    ]


def _reservation_health(r: redis.Redis, camera_ids: list[int]) -> dict:
    """Report active versus queued camera reservations without side effects."""
    queues = _inference_queue_names()
    if not camera_ids:
        return {
            "cameras_reserved": 0,
            "cameras_actively_inferencing": 0,
            "cameras_waiting_for_worker": 0,
            "inference_queue_depth": 0,
            "inference_queue_depth_by_shard": {queue: 0 for queue in queues},
            "inference_shards": {
                queue: {
                    "cameras": 0,
                    "reserved": 0,
                    "active": 0,
                    "queue_depth": 0,
                }
                for queue in queues
            },
            "estimated_full_rotation_seconds": 0,
        }
    try:
        reservations = read_inference_reservations(r, camera_ids)
        reserved = sum(has_reservation for has_reservation, _ in reservations)
        active = sum(claim is not None for _, claim in reservations)
        # Kombu's Redis priority emulation stores priority 0 in the base list
        # and priorities 1..9 in suffixed lists. Counting only the base queue
        # hides ordinary pending tasks as soon as the fast lane is enabled.
        queue_depths = {queue: _inference_queue_depth(r, queue) for queue in queues}
        shard_health = {
            queue: {
                "cameras": 0,
                "reserved": 0,
                "active": 0,
                "queue_depth": queue_depths[queue],
            }
            for queue in queues
        }
        for camera_id, (has_reservation, claim) in zip(camera_ids, reservations, strict=True):
            queue = _inference_queue(camera_id)
            shard_health[queue]["cameras"] += 1
            shard_health[queue]["reserved"] += int(has_reservation)
            shard_health[queue]["active"] += int(claim is not None)
        return {
            "cameras_reserved": reserved,
            "cameras_actively_inferencing": active,
            "cameras_waiting_for_worker": max(0, reserved - active),
            "inference_queue_depth": sum(queue_depths.values()),
            "inference_queue_depth_by_shard": queue_depths,
            "inference_shards": shard_health,
            "estimated_full_rotation_seconds": (
                math.ceil(len(camera_ids) / active) * RUN_SECONDS
                if active else None
            ),
        }
    except Exception as exc:
        log.warning("supervise_all: reservation telemetry failed: %s", exc)
        return {
            "cameras_reserved": None,
            "cameras_actively_inferencing": None,
            "cameras_waiting_for_worker": None,
            "inference_queue_depth": None,
            "inference_queue_depth_by_shard": None,
            "inference_shards": None,
            "estimated_full_rotation_seconds": None,
        }


def _write_health(r: redis.Redis, *,
                  cameras_total: int, cameras_fresh: int | None,
                  cameras_enqueued: int,
                  cameras_already_running: int, stale_cleared: int,
                  fresh_camera_ids: list[int] | None = None,
                  reservation_health: dict | None = None) -> None:
    """Heartbeat for the inference pipeline. The
    alerting.inference_pipeline_health_check beat task fires URGENT
    when this key ages past 10 min."""
    try:
        payload = {
            "last_run_ts":             int(time.time()),
            "cameras_total":           cameras_total,
            "cameras_fresh":           cameras_fresh,
            "fresh_camera_ids":        sorted(fresh_camera_ids or []),
            "cameras_without_frames": (
                max(0, cameras_total - cameras_fresh) if cameras_fresh is not None else None
            ),
            "cameras_enqueued":        cameras_enqueued,
            "cameras_already_running": cameras_already_running,
            "stale_locks_cleared":     stale_cleared,
            "inference_shard_count":   int(settings.inference_shard_count),
        }
        payload.update(reservation_health or {})
        r.set(HEALTH_KEY, json.dumps(payload), ex=24 * 3600)
    except Exception as e:
        log.debug("supervise_all: health write failed: %s", e)


# -------------------------------------------------------------------------
# Supervisor (fired by Celery beat every 30s)
# -------------------------------------------------------------------------

@celery_app.task(name="inference.supervise_all", ignore_result=True)
def supervise_all() -> None:
    """Enqueue an inference task for every active camera that isn't
    currently covered. Cheap — runs in ~milliseconds; the heavy lifting
    is done by the per-camera tasks it enqueues.

    Self-healing: sweeps stale locks (worker crashed without releasing)
    BEFORE attempting the per-camera acquire. A camera whose lock was
    stale will be picked up on the same tick that clears it."""
    from app.database import SessionLocal
    from app.models import Camera
    from sqlalchemy.orm import selectinload

    r = _redis()
    stale_cleared = _sweep_stale_locks(r)
    enqueued: list[int] = []
    skipped:  list[int] = []
    cooling_down: list[int] = []
    with SessionLocal() as db:
        cams = (
            db.query(Camera)
            .options(
                selectinload(Camera.detection_configs),
                selectinload(Camera.zones),
            )
            .filter(Camera.ai_enabled.is_(True), Camera.is_deleted.is_(False))
            .all()
        )
    fresh_ids = _camera_ids_with_fresh_frames(r, [int(cam.id) for cam in cams])
    schedulable = cams if fresh_ids is None else [
        cam for cam in cams if int(cam.id) in fresh_ids
    ]
    configured_critical_ids = {
        int(cam.id) for cam in cams if _camera_is_latency_critical(cam)
    }
    critical_ids = [int(cam.id) for cam in schedulable if int(cam.id) in configured_critical_ids]
    standard_ids = [int(cam.id) for cam in schedulable if int(cam.id) not in configured_critical_ids]
    # Fairness needs history for both lanes. Reading every timestamp is one
    # pipelined Redis round trip and prevents ordinary cameras with higher
    # database IDs from starving indefinitely on a saturated CPU worker.
    last_runs = _last_run_timestamps(
        r, [int(cam.id) for cam in schedulable],
    )
    schedule_now = time.time()
    critical_reservations_repaired = _repair_stalled_pending_reservations(
        r, critical_ids, last_runs, gap_sla_seconds=CRITICAL_GAP_SLA_SECONDS, now=schedule_now,
    )
    standard_reservations_repaired = _repair_stalled_pending_reservations(
        r, standard_ids, last_runs, gap_sla_seconds=STANDARD_GAP_SLA_SECONDS,
        now=schedule_now, require_empty_queue=True,
    )
    # Workers may be idle while this loop publishes. Priority only reorders
    # messages already in Redis, so publishing ordinary tasks first can let
    # them start before a later critical message exists. Critical-first
    # publication closes that race. Within the fast lane, the camera with the
    # oldest completed run is published first; ordinary work uses the same
    # fairness rule after the fast lane.
    for cam in _schedule_order(schedulable, last_runs):
        if _camera_is_latency_critical(cam):
            last_run = last_runs.get(int(cam.id))
            if not _critical_due_from_timestamp(last_run, now=schedule_now):
                cooling_down.append(int(cam.id))
                continue
        lock = LOCK_KEY_FMT.format(camera_id=cam.id)
        # Reserve the exact task ID before the broker can deliver it.
        task_id = str(uuid4())
        if r.set(lock, task_id, ex=PENDING_LOCK_TTL, nx=True):
            try:
                max_seconds, priority = _task_profile(cam)
                run_camera_inference.apply_async(
                    args=[cam.id],
                    kwargs={"max_seconds": max_seconds},
                    queue=_inference_queue(int(cam.id)),
                    priority=priority,
                    task_id=task_id,
                )
                enqueued.append(cam.id)
            except Exception as exc:
                log.warning("supervise_all: enqueue failed cam=%s: %s",
                            cam.id, type(exc).__name__)
                # The broker may have delivered the task before its response
                # failed. Keep any lease already claimed by a worker.
                try:
                    _release_pending_task(
                        r, lock=lock,
                        heartbeat=HB_KEY_FMT.format(camera_id=cam.id),
                        task_id=task_id,
                    )
                except Exception:
                    log.warning("supervise_all: pending cleanup failed cam=%s", cam.id)
        else:
            skipped.append(cam.id)
    fresh_count = len(fresh_ids) if fresh_ids is not None else None
    log.info("inference.supervise_all: total=%d, fresh=%s, enqueued=%s, "
             "already_running=%s, critical_cooldown=%s, "
             "stale_locks_cleared=%d, critical_reservations_repaired=%d, "
             "standard_reservations_repaired=%d",
             len(cams), fresh_count, enqueued, skipped, cooling_down,
             stale_cleared, critical_reservations_repaired, standard_reservations_repaired)
    reservation_health = _reservation_health(
        r, [int(cam.id) for cam in schedulable],
    )
    reservation_health.update(_critical_gap_health(r, critical_ids))
    reservation_health.update(_standard_gap_health(r, standard_ids))
    if fresh_ids is None:
        critical_without_frames = standard_without_frames = None
    else:
        critical_without_frames = len(configured_critical_ids - fresh_ids)
        standard_without_frames = len(cams) - len(schedulable) - critical_without_frames
    reservation_health.update(
        critical_cameras_without_frames=critical_without_frames,
        standard_cameras_without_frames=standard_without_frames,
    )
    reservation_health["standard_reservations_repaired"] = standard_reservations_repaired
    reservation_health["critical_reservations_repaired"] = (
        critical_reservations_repaired
    )
    _write_health(r,
                  cameras_total=len(cams),
                  cameras_fresh=fresh_count,
                  cameras_enqueued=len(enqueued),
                  cameras_already_running=len(skipped),
                  stale_cleared=stale_cleared,
                  fresh_camera_ids=list(fresh_ids or set()),
                  reservation_health=reservation_health)


# -------------------------------------------------------------------------
# Per-camera long-running inference
# -------------------------------------------------------------------------

@celery_app.task(name="inference.run_camera", bind=True, ignore_result=True)
def run_camera_inference(self, camera_id: int, *, max_seconds: int = RUN_SECONDS) -> None:
    """Pull frames + run detectors for one camera. Always releases its
    Redis lock on exit (normal or exceptional). The stale-lock sweep
    in supervise_all covers the cases where this `finally` can't run
    (SIGKILL, OOM-kill, container hard restart, C-level segfault)."""
    from app.ai.inference_worker import run_for_camera
    r = _redis()
    lock = LOCK_KEY_FMT.format(camera_id=camera_id)
    hb   = HB_KEY_FMT.format(camera_id=camera_id)
    task_id = str(self.request.id)
    log.info("inference.run_camera camera=%s max_seconds=%s start", camera_id, max_seconds)
    started = time.time()
    claimed = False
    try:
        # Old/duplicate broker messages must never run.  Only the exact task
        # id recorded by the supervisor may convert the pending reservation
        # into an active lock and heartbeat.
        claimed = _claim_reserved_task(
            r, lock=lock, heartbeat=hb, task_id=task_id,
        )
        if not claimed:
            log.warning(
                "inference.run_camera camera=%s task=%s skipped: "
                "reservation missing, already active, or owned by another task",
                camera_id, task_id,
            )
            return
        last_completed_at = run_for_camera(
            camera_id, max_seconds=max_seconds, lease=(lock, hb, task_id),
        )
        # A task can end long after its last completed frame. Preserve the
        # work timestamp so an idle tail cannot reset the coverage gap.
        observed_at = time.time()
        work_timestamp = _valid_last_run_timestamp(last_completed_at, now=observed_at)
        if work_timestamp is not None:
            # A delayed worker may have outlived its ownership. Keep newer proof.
            r.eval(
                _RECORD_COMPLETED_WORK_LUA, 3, lock, hb,
                LAST_RUN_KEY_FMT.format(camera_id=camera_id),
                task_id, str(work_timestamp), observed_at, 24 * 60 * 60,
            )
    except Exception as e:
        log.exception("inference.run_camera camera=%s failed: %s", camera_id, e)
        # Don't auto-retry the whole task — the supervisor will re-enqueue
        # on the next 30-second tick once the lock is released below
        # (or, on SIGKILL, cleared by the sweep).
    finally:
        # A stale task must not delete a newer task's reservation/heartbeat.
        if claimed:
            try:
                _release_owned_task(
                    r, lock=lock, heartbeat=hb, task_id=task_id,
                )
            except Exception:
                pass
        log.info("inference.run_camera camera=%s exited after %.1fs",
                 camera_id, time.time() - started)
