"""Regression tests for restart-safe, backlog-safe inference reservations."""
import json
import os
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
import redis
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.ai import perf_tracker
from app.database import Base
from app.models import Camera
from app.tasks import inference


class FakeRedis:
    def __init__(self):
        self.values: dict[str, str] = {}
        self.ttls: dict[str, int] = {}
        self.queue_depths: dict[str, int] = {}

    def llen(self, key: str) -> int:
        return self.queue_depths.get(key, 0)

    def eval(self, script, key_count, *arguments):
        keys, values = arguments[:key_count], arguments[key_count:]
        lock, heartbeat = keys[:2]
        task_id, *ttls = values
        if script == inference._CLAIM_LUA:
            if self.values.get(lock) != task_id or self.values.get(heartbeat) == task_id:
                return 0
            self.ttls[lock] = int(ttls[0])
            self.values[heartbeat] = task_id
            self.ttls[heartbeat] = int(ttls[1])
            return 1
        if script == perf_tracker._PUBLISH_OWNED_STATS_LUA:
            if self.values.get(lock) != task_id or self.values.get(heartbeat) != task_id:
                return 0
            payload, ttl = ttls
            self.set(keys[2], payload, ex=ttl)
            return 1
        if script == inference._RECORD_COMPLETED_WORK_LUA:
            if self.values.get(lock) != task_id or self.values.get(heartbeat) != task_id:
                return 0
            completion_key = keys[2]
            completed, observed_at, ttl = ttls
            try:
                previous = float(self.values.get(completion_key))
            except (TypeError, ValueError):
                previous = None
            if previous is not None and float(completed) <= previous <= observed_at:
                return 0
            self.set(completion_key, completed, ex=ttl)
            return 1
        if script == inference._RELEASE_LUA:
            released = 0
            for key in (lock, heartbeat):
                if self.values.get(key) == task_id:
                    self.values.pop(key)
                    self.ttls.pop(key, None)
                    released += 1
            return released
        if script == inference._RELEASE_STALLED_PENDING_LUA:
            if self.values.get(lock) != task_id:
                return 0
            if self.values.get(heartbeat) == task_id:
                return 0
            ttl = self.ttls.get(lock, -2)
            if ttl > int(ttls[0]) and ttl <= int(ttls[1]):
                self.values.pop(lock, None)
                self.ttls.pop(lock, None)
                return 1
            return 0
        raise AssertionError("unexpected Lua script")

    def get(self, key: str):
        return self.values.get(key)


    def set(self, key: str, value: str, *, ex: int, nx: bool = False):
        if nx and key in self.values:
            return False
        self.values[key] = value
        self.ttls[key] = ex
        return True


class FakeFreshnessRedis:
    def __init__(self, present: set[int], *, reports=None, fail: bool = False):
        self.present = present
        self.reports = reports or {}
        self.fail = fail
        self.commands: list[tuple[str, str]] = []
        self.transaction = None

    def pipeline(self, *, transaction: bool):
        self.transaction = transaction
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def exists(self, key: str):
        self.commands.append(("exists", key))
        return self

    def get(self, key: str):
        self.commands.append(("get", key))
        return self

    def execute(self):
        if self.fail:
            raise RuntimeError("redis unavailable")
        results = []
        for command, key in self.commands:
            camera_id = int(key.rsplit(":", 1)[-1])
            results.append(camera_id in self.present if command == "exists" else self.reports.get(camera_id))
        return results


class FakeReservationRedis:
    def __init__(self, values: dict[str, str], queue_depth: int):
        self.values = values
        self.keys = []
        self.queue_depth = queue_depth

    def mget(self, keys):
        self.keys.extend(keys)
        return [self.values.get(key) for key in keys]

    def llen(self, queue: str):
        return self.queue_depth if queue == "inference" else 0


class FakeLastRunRedis:
    def __init__(self, values: dict[int, str | bytes | None], *, samples=None):
        self.values = values
        self.samples = samples or {}
        self.keys: list[str] = []

    def pipeline(self, *, transaction: bool):
        assert transaction is False
        return self

    def get(self, key: str):
        self.keys.append(key)
        return self

    def execute(self):
        keys = self.keys
        self.keys = []
        return [
            (self.samples if key.startswith("vg:perf:") else self.values).get(int(key.rsplit(":", 1)[-1]))
            for key in keys
        ]


def test_stale_lock_sweep_rechecks_heartbeat_and_ttl_at_deletion():
    class SweepRedis(FakeRedis):
        def scan_iter(self, *, match, count):
            assert match == "vg:inference-lock:*"
            assert count == 200
            return iter(tuple(key for key in self.values if key.startswith("vg:inference-lock:")))

        def eval(self, script, key_count, lock, heartbeat, max_ttl):
            assert script == inference._SWEEP_STALE_LUA
            assert key_count == 2
            assert max_ttl == inference.SWEEP_TTL_THRESHOLD_S
            ttl = self.ttls[lock]
            if lock.endswith(":2"):
                self.values[heartbeat] = self.values[lock]
            if self.values.get(heartbeat) == self.values.get(lock) or not 0 <= ttl <= max_ttl:
                return -1
            self.values.pop(lock)
            return ttl

    redis = SweepRedis()
    keys = {
        i: inference.LOCK_KEY_FMT.format(camera_id=i) for i in range(1, 6)
    }
    redis.values = {key: "task" for key in keys.values()}
    stale_heartbeat = inference.HB_KEY_FMT.format(camera_id=3)
    redis.values[stale_heartbeat] = "previous-task"
    redis.ttls = {
        keys[1]: 0, keys[2]: 10, keys[3]: 30, keys[4]: 31, keys[5]: -1,
    }

    assert inference._sweep_stale_locks(redis) == 2
    assert keys[1] not in redis.values and keys[3] not in redis.values
    assert all(keys[i] in redis.values for i in (2, 4, 5))
    assert inference.HB_KEY_FMT.format(camera_id=2) in redis.values
    assert redis.values[stale_heartbeat] == "previous-task"


@pytest.fixture
def lease_broker():
    socket = os.environ.get("VG_FRAME_BUFFER_TEST_SOCKET")
    if socket:
        with redis.Redis(unix_socket_path=socket, decode_responses=True) as client:
            yield client
    else:
        pytest.importorskip("lupa")
        fakeredis = pytest.importorskip("fakeredis")
        with fakeredis.FakeRedis(decode_responses=True) as client:
            yield client


@pytest.mark.parametrize("mode", ["pending", "sweep"])
@pytest.mark.parametrize(("claim", "cleared"), [("previous-task", True), ("current-task", False)])
def test_lease_recovery_checks_heartbeat_ownership_atomically(lease_broker, mode, claim, cleared):
    prefix = f"vg:test:inference-recovery:{uuid4()}"
    lock = f"{prefix}:lock"
    heartbeat = f"{prefix}:heartbeat"

    try:
        if mode == "pending":
            maximum_ttl = inference.PENDING_LOCK_TTL - inference.CRITICAL_GAP_SLA_SECONDS
            lease_broker.set(lock, "current-task", ex=maximum_ttl)
            lease_broker.set(heartbeat, claim, ex=inference.HB_TTL)
            released = bool(inference._release_pending_task(
                lease_broker, lock=lock, heartbeat=heartbeat,
                task_id="current-task", max_ttl=maximum_ttl,
            ))
        else:
            maximum_ttl = inference.SWEEP_TTL_THRESHOLD_S
            lease_broker.set(lock, "current-task", ex=maximum_ttl)
            lease_broker.set(heartbeat, claim, ex=inference.HB_TTL)
            released = lease_broker.eval(inference._SWEEP_STALE_LUA, 2, lock, heartbeat, maximum_ttl) >= 0

        assert released is cleared
        assert lease_broker.mget(lock, heartbeat) == [
            None if cleared else "current-task", claim,
        ]
    finally:
        lease_broker.delete(lock, heartbeat)


def test_only_reserved_task_can_claim_and_claim_shortens_active_lease():
    r = FakeRedis()
    r.values["lock"] = "current-task"
    r.ttls["lock"] = inference.PENDING_LOCK_TTL

    assert not inference._claim_reserved_task(
        r, lock="lock", heartbeat="hb", task_id="stale-task",
    )
    assert "hb" not in r.values

    assert inference._claim_reserved_task(
        r, lock="lock", heartbeat="hb", task_id="current-task",
    )
    assert r.ttls["lock"] == inference.LOCK_TTL
    assert r.values["hb"] == "current-task"


def test_new_reservation_can_claim_over_an_old_tasks_heartbeat():
    r = FakeRedis()
    r.values.update({"lock": "new-task", "hb": "old-task"})
    r.ttls["lock"] = inference.PENDING_LOCK_TTL

    assert inference._claim_reserved_task(
        r, lock="lock", heartbeat="hb", task_id="new-task",
    )
    assert r.values["hb"] == "new-task"
    assert r.ttls["lock"] == inference.LOCK_TTL


def test_duplicate_delivery_does_not_run_inference_or_refresh_active_lease(monkeypatch):
    from app.ai import inference_worker

    camera_id = 7
    owner = "test-task"
    redis = FakeRedis()
    lock = inference.LOCK_KEY_FMT.format(camera_id=camera_id)
    heartbeat = inference.HB_KEY_FMT.format(camera_id=camera_id)
    redis.values[lock] = owner
    redis.ttls[lock] = inference.PENDING_LOCK_TTL
    monkeypatch.setattr(inference, "_redis", lambda: redis)
    task = inference.run_camera_inference
    snapshots = []

    def analyze(*_args, **_kwargs):
        if snapshots:
            return None
        redis.ttls[lock] -= 1
        redis.ttls[heartbeat] -= 1
        snapshots.append((redis.values.copy(), redis.ttls.copy()))
        task.run(camera_id, max_seconds=30)
        snapshots.append((redis.values.copy(), redis.ttls.copy()))
        return None

    run = MagicMock(side_effect=analyze)
    monkeypatch.setattr(inference_worker, "run_for_camera", run)
    task.push_request(id=owner)
    try:
        task.run(camera_id, max_seconds=30)
    finally:
        task.pop_request()

    run.assert_called_once_with(camera_id, max_seconds=30, lease=(lock, heartbeat, owner))
    assert snapshots[0] == snapshots[1]
    assert lock not in redis.values
    assert heartbeat not in redis.values


def test_stale_task_cannot_release_newer_task_keys():
    r = FakeRedis()
    r.values.update({"lock": "new-task", "hb": "new-task"})

    assert inference._release_owned_task(
        r, lock="lock", heartbeat="hb", task_id="old-task",
    ) == 0
    assert r.values == {"lock": "new-task", "hb": "new-task"}

    assert inference._release_owned_task(
        r, lock="lock", heartbeat="hb", task_id="new-task",
    ) == 2
    assert r.values == {}


@pytest.mark.parametrize("old_claim", [None, "previous-task"])
def test_repairs_overdue_critical_pending_reservation_after_sla(old_claim):
    r = FakeRedis()
    lock = inference.LOCK_KEY_FMT.format(camera_id=84)
    heartbeat = inference.HB_KEY_FMT.format(camera_id=84)
    if old_claim is not None:
        r.values[heartbeat] = old_claim
    r.values[lock] = "lost-task"
    r.ttls[lock] = (
        inference.PENDING_LOCK_TTL
        - inference.CRITICAL_GAP_SLA_SECONDS
    )

    assert inference._repair_stalled_pending_reservations(
        r, [84], {84: 100.0},
        gap_sla_seconds=inference.CRITICAL_GAP_SLA_SECONDS, now=1000.0,
    ) == 1
    assert lock not in r.values
    assert r.values.get(heartbeat) == old_claim


def test_preserves_recent_or_started_critical_reservations():
    recent = FakeRedis()
    lock = inference.LOCK_KEY_FMT.format(camera_id=84)
    recent.values[lock] = "queued-task"
    recent.ttls[lock] = (
        inference.PENDING_LOCK_TTL
        - inference.CRITICAL_GAP_SLA_SECONDS
        + 1
    )

    assert inference._repair_stalled_pending_reservations(
        recent, [84], {84: 100.0},
        gap_sla_seconds=inference.CRITICAL_GAP_SLA_SECONDS, now=1000.0,
    ) == 0
    assert recent.values[lock] == "queued-task"

    started = FakeRedis()
    heartbeat = inference.HB_KEY_FMT.format(camera_id=84)
    started.values.update({lock: "running-task", heartbeat: "running-task"})
    started.ttls[lock] = (
        inference.PENDING_LOCK_TTL
        - inference.CRITICAL_GAP_SLA_SECONDS
    )

    assert inference._repair_stalled_pending_reservations(
        started, [84], {84: 100.0},
        gap_sla_seconds=inference.CRITICAL_GAP_SLA_SECONDS, now=1000.0,
    ) == 0
    assert started.values[lock] == "running-task"


def test_preserves_pending_reservation_while_critical_camera_is_within_sla():
    r = FakeRedis()
    lock = inference.LOCK_KEY_FMT.format(camera_id=84)
    r.values[lock] = "queued-task"
    r.ttls[lock] = 1

    assert inference._repair_stalled_pending_reservations(
        r, [84], {84: 950.0},
        gap_sla_seconds=inference.CRITICAL_GAP_SLA_SECONDS, now=1000.0,
    ) == 0
    assert r.values[lock] == "queued-task"


def test_pending_reservation_outlives_full_cpu_queue_rotation():
    # At the eight-slot production default, a 101-camera fail-open queue fits
    # comfortably inside the lease, preventing duplicate reservations.
    worst_case_rotation = ((101 + 8 - 1) // 8) * inference.RUN_SECONDS
    assert inference.PENDING_LOCK_TTL >= worst_case_rotation * 2


def test_inference_queue_preserves_legacy_default_and_distributes_stably():
    assert inference._inference_queue(41, 1) == "inference"
    assert inference._inference_queue(41, 4) == "inference.1"
    assert inference._inference_queue(45, 4) == "inference.1"


def test_inference_queue_rejects_invalid_shard_count():
    import pytest

    with pytest.raises(ValueError, match="at least 1"):
        inference._inference_queue(1, 0)


def test_freshness_gate_only_schedules_cameras_with_valid_buffered_frames(monkeypatch):
    monkeypatch.setattr(inference.time, "time", lambda: 100.0)
    camera_ids = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]
    r = FakeFreshnessRedis(set(camera_ids) - {1}, reports={
        1: b'{"camera_id":1,"last_frame_at":99}',
        2: b'{"camera_id":2,"last_frame_at":99}',
        3: b'{"camera_id":2,"last_frame_at":99}',
        4: b'{"camera_id":true,"last_frame_at":99}',
        5: b'{"last_frame_at":101}',
        6: b'{"last_frame_at":69}',
        7: b'{"last_frame_at":"99"}',
        8: b'{"last_frame_at":true}',
        9: b'{malformed',
    })

    assert inference._camera_ids_with_fresh_frames(r, camera_ids) == {2, 7}
    assert r.transaction is True
    assert r.commands == [
        command for camera_id in camera_ids
        for command in [("exists", f"vg:frame:{camera_id}"), ("get", f"vg:health:{camera_id}")]
    ]


def test_freshness_check_returns_unknown_when_redis_check_fails():
    r = FakeFreshnessRedis(set(), fail=True)

    assert inference._camera_ids_with_fresh_frames(r, [3, 4]) is None


def test_freshness_check_returns_unknown_for_an_incomplete_observation(monkeypatch):
    r = FakeFreshnessRedis({3})
    monkeypatch.setattr(r, "execute", lambda: [True])

    assert inference._camera_ids_with_fresh_frames(r, [3, 4]) is None


def test_reservation_health_distinguishes_active_from_waiting_tasks():
    r = FakeReservationRedis({
        "vg:inference-lock:1": "task-one",
        "vg:inference-hb:1": "task-one",
        "vg:inference-lock:2": "pending-task",
        "vg:inference-lock:3": "replacement-task",
        "vg:inference-hb:3": "stale-task",
        "vg:inference-hb:4": "orphaned-task",
    }, queue_depth=2)

    assert inference._reservation_health(r, [1, 2, 3, 4]) == {
        "cameras_reserved": 3,
        "cameras_actively_inferencing": 1,
        "cameras_waiting_for_worker": 2,
        "inference_queue_depth": 2,
        "inference_queue_depth_by_shard": {"inference": 2},
        "inference_shards": {
            "inference": {
                "cameras": 4,
                "reserved": 3,
                "active": 1,
                "queue_depth": 2,
            },
        },
        "estimated_full_rotation_seconds": 4 * inference.RUN_SECONDS,
    }
    assert r.keys == [
        *(f"vg:inference-lock:{camera_id}" for camera_id in range(1, 5)),
        *(f"vg:inference-hb:{camera_id}" for camera_id in range(1, 5)),
    ]


def test_latency_critical_camera_gets_short_priority_slice():
    camera = SimpleNamespace(
        detection_configs=[SimpleNamespace(
            enabled=True, detection_type="intrusion",
        )],
        zones=[],
    )
    ordinary = SimpleNamespace(
        detection_configs=[SimpleNamespace(
            enabled=True, detection_type="dwell",
        )],
        zones=[],
    )

    assert inference._task_profile(camera) == (
        inference.CRITICAL_RUN_SECONDS, 0,
    )
    assert inference._task_profile(ordinary) == (inference.RUN_SECONDS, 9)


def test_unsuppressed_critical_zone_enters_fast_lane():
    camera = SimpleNamespace(
        detection_configs=[],
        zones=[SimpleNamespace(
            suppressed=False,
            detection_types_json=["person", "entry_exit"],
        )],
    )

    assert inference._camera_is_latency_critical(camera)


def test_critical_camera_cooldown_prevents_normal_work_starvation():
    now = 1000.0

    assert not inference._critical_due_from_timestamp(
        str(now - inference.CRITICAL_REQUEUE_SECONDS + 1), now=now,
    )
    assert inference._critical_due_from_timestamp(
        str(now - inference.CRITICAL_REQUEUE_SECONDS), now=now,
    )
    assert inference._critical_due_from_timestamp(None, now=now)


def test_critical_requeue_budget_preserves_non_preemptive_sla_headroom():
    assert inference._critical_gap_budget_seconds() == (
        inference.CRITICAL_REQUEUE_SECONDS
        + inference.SUPERVISOR_INTERVAL_SECONDS
        + inference.RUN_SECONDS
        + inference.CRITICAL_RUN_SECONDS
    )
    assert inference._critical_gap_headroom_seconds() >= (
        inference.CRITICAL_GAP_HEADROOM_SECONDS
    )
    assert inference._critical_gap_budget_seconds() < (
        inference.CRITICAL_GAP_SLA_SECONDS
    )


def test_supervisor_excludes_deleted_ai_enabled_cameras(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)
    monkeypatch.setattr("app.database.SessionLocal", session)
    with session() as db:
        db.add_all([
            Camera(id=camera_id, name="Test camera", brand="generic",
                   connection_type="lan_rtsp", host="127.0.0.1",
                   ai_enabled=enabled, is_deleted=deleted)
            for camera_id, enabled, deleted in (
                (1, True, False), (2, True, True), (3, False, False),
            )
        ])
        db.commit()

    redis = FakeRedis()
    monkeypatch.setattr(inference, "_redis", lambda: redis)
    monkeypatch.setattr(inference, "_sweep_stale_locks", lambda _redis: 0)
    monkeypatch.setattr(inference, "_camera_ids_with_fresh_frames", lambda _redis, ids: set(ids))
    monkeypatch.setattr(inference, "_last_run_timestamps", lambda *_args: {})
    monkeypatch.setattr(inference, "_reservation_health", lambda *_args: {})
    monkeypatch.setattr(inference, "_critical_gap_health", lambda *_args: {})
    monkeypatch.setattr(inference, "_standard_gap_health", lambda *_args: {})
    write_health = MagicMock()
    publish = MagicMock()
    monkeypatch.setattr(inference, "_write_health", write_health)
    monkeypatch.setattr(inference.run_camera_inference, "apply_async", publish)

    inference.supervise_all.run()

    assert [call.kwargs["args"] for call in publish.call_args_list] == [[1]]
    assert write_health.call_args.kwargs["cameras_total"] == 1
    assert write_health.call_args.kwargs["fresh_camera_ids"] == [1]


@pytest.mark.parametrize(("observed", "scheduled", "missing"), [
    ({1, 3, 4}, [1, 3, 4], (1, 0)),
    ({1, 2, 3, 4}, [1, 2, 3, 4], (0, 0)),
    (set(), [], (2, 2)),
    (None, [1, 2, 3, 4], None),
])
def test_supervisor_reports_missing_feed_counts_by_priority(
    monkeypatch, observed, scheduled, missing,
):
    critical_config = SimpleNamespace(
        enabled=True, detection_type=sorted(inference.CRITICAL_DETECTION_TYPES)[0],
    )
    cameras = [
        SimpleNamespace(id=camera_id, detection_configs=configs, zones=[])
        for camera_id, configs in (
            (1, [critical_config]), (2, [critical_config]), (3, []), (4, []),
        )
    ]
    session = MagicMock()
    query = session.__enter__.return_value.query.return_value
    query.options.return_value.filter.return_value.all.return_value = cameras
    redis = FakeRedis()
    publish = MagicMock()
    monkeypatch.setattr("app.database.SessionLocal", lambda: session)
    monkeypatch.setattr(inference, "_redis", lambda: redis)
    monkeypatch.setattr(inference, "_camera_ids_with_fresh_frames", lambda *_: observed)
    monkeypatch.setattr(inference, "_sweep_stale_locks", lambda *_: 0)
    monkeypatch.setattr(inference, "_last_run_timestamps", lambda *_: {})
    monkeypatch.setattr(inference, "_reservation_health", lambda *_: {})
    monkeypatch.setattr(inference, "_critical_gap_health", lambda _r, ids: {
        "critical_cameras_total": len(ids),
    })
    monkeypatch.setattr(inference, "_standard_gap_health", lambda _r, ids: {
        "standard_cameras_total": len(ids),
    })
    monkeypatch.setattr(inference.run_camera_inference, "apply_async", publish)

    inference.supervise_all.run()

    health = json.loads(redis.get(inference.HEALTH_KEY))
    assert [call.kwargs["args"][0] for call in publish.call_args_list] == scheduled
    actual = (health["critical_cameras_without_frames"], health["standard_cameras_without_frames"])
    assert actual == (missing if missing is not None else (None, None))
    assert health["cameras_fresh"] == (len(observed) if observed is not None else None)
    assert health["fresh_camera_ids"] == sorted(observed or set())
    assert health["camera_ids_without_frames"] == (
        sorted({1, 2, 3, 4} - observed) if observed is not None else None
    )
    assert health["cameras_without_frames"] == (sum(missing) if missing is not None else None)
    if observed is not None:
        assert health["critical_cameras_total"] == len(observed & {1, 2})
        assert health["standard_cameras_total"] == len(observed & {3, 4})


@pytest.mark.parametrize("publish_state", ["claimed", "finished", "failed", "claimed_then_failed"])
@pytest.mark.parametrize("lost_reservation", [False, True])
def test_supervisor_reserves_exact_task_before_publish(monkeypatch, publish_state, lost_reservation):
    redis = FakeRedis()
    lock = inference.LOCK_KEY_FMT.format(camera_id=7)
    heartbeat = inference.HB_KEY_FMT.format(camera_id=7)
    if lost_reservation:
        redis.values[lock] = "superseded-task"
        redis.ttls[lock] = inference.PENDING_LOCK_TTL - inference.STANDARD_GAP_SLA_SECONDS
    camera = SimpleNamespace(id=7, detection_configs=[], zones=[])
    session = MagicMock()
    query = session.__enter__.return_value.query.return_value
    query.options.return_value.filter.return_value.all.return_value = [camera]
    monkeypatch.setattr("app.database.SessionLocal", lambda: session)
    monkeypatch.setattr(inference, "_redis", lambda: redis)
    monkeypatch.setattr(inference, "_sweep_stale_locks", lambda _redis: 0)
    monkeypatch.setattr(inference, "_camera_ids_with_fresh_frames", lambda *_: {7})
    monkeypatch.setattr(inference, "_last_run_timestamps", lambda *_: {7: None})
    monkeypatch.setattr(inference, "_reservation_health", lambda *_: {})
    monkeypatch.setattr(inference, "_critical_gap_health", lambda *_: {})
    monkeypatch.setattr(inference, "_standard_gap_health", lambda *_: {})
    write_health = MagicMock()
    monkeypatch.setattr(inference, "_write_health", write_health)

    published: list[tuple[str, str | None]] = []

    def publish(*, task_id, **_kwargs):
        published.append((task_id, redis.get(lock)))
        if publish_state != "failed":
            assert inference._claim_reserved_task(
                redis, lock=lock, heartbeat=heartbeat, task_id=task_id,
            )
        if publish_state == "finished":
            inference._release_owned_task(redis, lock=lock, heartbeat=heartbeat, task_id=task_id)
        if publish_state in {"failed", "claimed_then_failed"}:
            raise RuntimeError("broker response failed")

    monkeypatch.setattr(inference.run_camera_inference, "apply_async", publish)

    inference.supervise_all.run()

    assert len(published) == 1
    task_id, reserved_id = published[0]
    assert task_id and task_id == reserved_id
    assert task_id != "superseded-task"
    assert write_health.call_args.kwargs["reservation_health"]["standard_reservations_repaired"] == int(
        lost_reservation
    )
    if publish_state in {"failed", "finished"}:
        assert lock not in redis.values
        assert heartbeat not in redis.values
    else:
        assert redis.get(lock) == redis.get(heartbeat) == task_id
        assert redis.ttls[lock] == inference.LOCK_TTL


def test_supervisor_publishes_critical_cameras_before_ordinary_cameras():
    def camera(camera_id: int, detection_type: str):
        return SimpleNamespace(
            id=camera_id,
            detection_configs=[SimpleNamespace(
                enabled=True, detection_type=detection_type,
            )],
            zones=[],
        )

    ordered = inference._schedule_order([
        camera(1, "dwell"),
        camera(2, "intrusion"),
        camera(3, "person"),
        camera(4, "fire"),
    ])

    assert [row.id for row in ordered] == [2, 4, 1, 3]


def test_supervisor_prioritises_oldest_and_never_started_critical_cameras():
    def camera(camera_id: int, detection_type: str):
        return SimpleNamespace(
            id=camera_id,
            detection_configs=[SimpleNamespace(
                enabled=True, detection_type=detection_type,
            )],
            zones=[],
        )

    ordered = inference._schedule_order(
        [
            camera(1, "dwell"),
            camera(2, "intrusion"),
            camera(3, "fire"),
            camera(4, "entry_exit"),
        ],
        {2: 950.0, 3: None, 4: 700.0},
    )

    assert [row.id for row in ordered] == [3, 4, 2, 1]


def test_supervisor_rotates_ordinary_cameras_oldest_first():
    def camera(camera_id: int):
        return SimpleNamespace(
            id=camera_id,
            detection_configs=[SimpleNamespace(
                enabled=True, detection_type="dwell",
            )],
            zones=[],
        )

    ordered = inference._schedule_order(
        [camera(1), camera(2), camera(3)],
        {1: 950.0, 2: None, 3: 700.0},
    )

    assert [row.id for row in ordered] == [2, 3, 1]


def test_last_run_batch_read_normalises_invalid_values_and_fails_open():
    r = FakeLastRunRedis({1: "900", 2: "invalid", 3: None})

    assert inference._last_run_timestamps(r, [1, 2, 3]) == {
        1: 900.0,
        2: None,
        3: None,
    }


@pytest.mark.parametrize("value", [b"NaN", b"Infinity", b"1e30", b"\xff", b"0"])
def test_invalid_completion_does_not_delay_scheduling(value):
    r = FakeLastRunRedis({1: b"900", 2: value})
    last_runs = inference._last_run_timestamps(r, [1, 2])
    cameras = [SimpleNamespace(id=i, detection_configs=[], zones=[]) for i in (1, 2)]

    assert last_runs == {1: 900.0, 2: None}
    assert [camera.id for camera in inference._schedule_order(cameras, last_runs)] == [2, 1]
    assert inference._critical_due_from_timestamp(value, now=1_000) is True


def test_critical_gap_health_uses_actual_starts_and_flags_never_started():
    r = FakeLastRunRedis({1: "900", 2: "600", 3: None})

    health = inference._critical_gap_health(r, [1, 2, 3], now=1000)

    assert health == {
        "critical_cameras_total": 3,
        "critical_cameras_overdue": 2,
        "critical_camera_ids_overdue": [2, 3],
        "critical_cameras_never_started": 1,
        "critical_max_gap_seconds": 400.0,
        "critical_gap_sla_seconds": inference.CRITICAL_GAP_SLA_SECONDS,
        "critical_requeue_seconds": inference.CRITICAL_REQUEUE_SECONDS,
        "critical_gap_budget_seconds": inference._critical_gap_budget_seconds(),
        "critical_gap_headroom_seconds": (
            inference._critical_gap_headroom_seconds()
        ),
    }


def test_standard_gap_health_uses_actual_starts_and_flags_never_started():
    r = FakeLastRunRedis({1: "900", 2: "50", 3: None})

    health = inference._standard_gap_health(r, [1, 2, 3], now=1000)

    assert health == {
        "standard_cameras_total": 3,
        "standard_cameras_overdue": 2,
        "standard_camera_ids_overdue": [2, 3],
        "standard_cameras_never_started": 1,
        "standard_max_gap_seconds": 950.0,
        "standard_gap_sla_seconds": inference.STANDARD_GAP_SLA_SECONDS,
    }


@pytest.mark.parametrize("tier", ["critical", "standard"])
def test_gap_health_rejects_invalid_and_future_completion_times(tier):
    r = FakeLastRunRedis({
        1: b"900", 2: b"NaN", 3: b"Infinity", 4: b"1100", 5: b"\xff", 6: b"0",
    })
    measure = getattr(inference, f"_{tier}_gap_health")

    report = measure(r, [1, 2, 3, 4, 5, 6], now=1_000)

    assert report[f"{tier}_cameras_overdue"] == 5
    assert report[f"{tier}_camera_ids_overdue"] == [2, 3, 4, 5, 6]
    assert report[f"{tier}_cameras_never_started"] == 5
    assert report[f"{tier}_max_gap_seconds"] == 100.0


@pytest.mark.parametrize(
    "condition",
    ["recent_completion", "young_reservation", "active_heartbeat", "active_ttl", "broker_backlog"],
)
def test_standard_repair_preserves_live_or_recent_reservations(condition):
    r = FakeRedis()
    camera_id = 84
    lock = inference.LOCK_KEY_FMT.format(camera_id=camera_id)
    heartbeat = inference.HB_KEY_FMT.format(camera_id=camera_id)
    sla = inference.STANDARD_GAP_SLA_SECONDS
    now = 10_000.0
    last_run = now - sla - 1
    r.values[lock] = "current-task"
    r.ttls[lock] = inference.PENDING_LOCK_TTL - sla
    if condition == "recent_completion":
        last_run = now - sla
    elif condition == "young_reservation":
        r.ttls[lock] += 1
    elif condition == "active_heartbeat":
        r.values[heartbeat] = "current-task"
    elif condition == "active_ttl":
        r.ttls[lock] = inference.LOCK_TTL
    else:
        queue = inference._inference_queue(camera_id)
        r.queue_depths[f"{queue}{inference.REDIS_PRIORITY_SEP}9"] = 1

    assert inference._repair_stalled_pending_reservations(
        r, [camera_id], {camera_id: last_run}, gap_sla_seconds=sla, now=now,
        require_empty_queue=True,
    ) == 0
    assert r.values[lock] == "current-task"


@pytest.mark.parametrize("tier", ["critical", "standard"])
def test_coverage_uses_newer_processed_frames_during_long_tasks(tier):
    r = FakeLastRunRedis(
        {1: "10", 2: None, 3: "950", 4: "10"},
        samples={
            1: json.dumps({"camera_id": 1, "window_n": 100, "ts": 960}),
            2: json.dumps({"camera_id": 2, "window_n": 1, "ts": 955}),
            3: json.dumps({"camera_id": 3, "window_n": 100, "ts": 920}),
        },
    )

    measure = getattr(inference, f"_{tier}_gap_health")
    health = measure(r, [1, 2, 3, 4], now=1000)
    assert health[f"{tier}_camera_ids_overdue"] == [4]
    assert health[f"{tier}_cameras_never_started"] == 0
    assert health[f"{tier}_max_gap_seconds"] == 990.0

    health = measure(r, [1, 2, 3], now=1000)
    assert health[f"{tier}_cameras_overdue"] == 0
    assert health[f"{tier}_max_gap_seconds"] == 50.0


@pytest.mark.parametrize("tier", ["critical", "standard"])
@pytest.mark.parametrize("sample", [
    b"\xff",
    "malformed",
    "[]",
    '{"camera_id": 1, "window_n": 0, "ts": 999}',
    '{"camera_id": 1, "window_n": true, "ts": 999}',
    '{"camera_id": 1, "window_n": 100, "ts": 1001}',
    '{"camera_id": 1, "window_n": 100, "ts": "NaN"}',
    '{"camera_id": 1, "window_n": 100, "ts": "Infinity"}',
    '{"camera_id": 1, "window_n": 100, "ts": 20}',
    '{"camera_id": 2, "window_n": 100, "ts": 999}',
    '{"camera_id": true, "window_n": 100, "ts": 999}',
    '{"window_n": 100, "ts": 999}',
])
def test_coverage_does_not_clear_gaps_with_invalid_or_stale_frames(tier, sample):
    r = FakeLastRunRedis({1: "30"}, samples={1: sample})

    measure = getattr(inference, f"_{tier}_gap_health")
    health = measure(r, [1], now=1000)

    assert health[f"{tier}_camera_ids_overdue"] == [1]
    assert health[f"{tier}_max_gap_seconds"] == 970.0


@pytest.mark.parametrize(("shutdown_flag", "exit_code"), [
    ("should_stop", 0),
    ("should_terminate", 1),
])
@pytest.mark.parametrize(("jpeg", "frame_timestamp"), [
    (None, None),
    (b"invalid jpeg", 1.0),
    (b"unverified frame time", None),
])
def test_worker_shutdown_releases_camera_lease_after_current_poll(
    monkeypatch, shutdown_flag, exit_code, jpeg, frame_timestamp,
):
    from contextlib import nullcontext

    from celery.worker import state

    from app.ai import inference_worker
    from app.ai.env_config import HardwareEnv
    from app.stream import frame_buffer

    camera_id = 7
    owner = "inference-task"
    redis = FakeRedis()
    lock = inference.LOCK_KEY_FMT.format(camera_id=camera_id)
    heartbeat = inference.HB_KEY_FMT.format(camera_id=camera_id)
    redis.values[lock] = owner
    redis.ttls[lock] = inference.PENDING_LOCK_TTL
    monkeypatch.setattr(state, "should_stop", None)
    monkeypatch.setattr(state, "should_terminate", None)
    monkeypatch.setattr(inference, "_redis", lambda: redis)
    monkeypatch.setattr(inference_worker.redis, "from_url", lambda _url: redis)
    monkeypatch.setattr(inference_worker, "_make_tracker", lambda _id: object())
    monkeypatch.setattr(inference_worker, "SessionLocal", lambda: nullcontext(None))
    monkeypatch.setattr(
        inference_worker, "_load_camera_state", lambda *_args: (object(), [], {}, ""),
    )
    monkeypatch.setattr(inference_worker.settings, "reid_enabled", False)
    monkeypatch.setattr(
        HardwareEnv, "detect", lambda: SimpleNamespace(backend="cpu", export_format="pytorch"),
    )
    monkeypatch.setattr(
        inference_worker, "time",
        SimpleNamespace(time=lambda: 1.0, sleep=lambda _: None, perf_counter=lambda: 0.0),
    )
    monkeypatch.setattr(frame_buffer, "time", inference_worker.time)

    # A second poll is a regression. Fail promptly on the unpatched loop.
    def poll_frame(_keys):
        if getattr(state, shutdown_flag) is not None:
            raise AssertionError("read another frame after worker shutdown")
        assert redis.get(lock) == redis.get(heartbeat) == owner
        setattr(state, shutdown_flag, exit_code)
        return [jpeg, json.dumps({"last_frame_at": frame_timestamp})]

    poll = MagicMock(side_effect=poll_frame)
    frame_buffer = inference_worker.FrameBuffer(SimpleNamespace(mget=poll))
    image_open = MagicMock(side_effect=ValueError("synthetic invalid JPEG"))
    monkeypatch.setattr(inference_worker.Image, "open", image_open)
    monkeypatch.setattr(
        inference_worker, "FrameBuffer",
        lambda: frame_buffer,
    )

    task = inference.run_camera_inference
    task.push_request(id=owner)
    try:
        task.run(camera_id, max_seconds=3600)
    finally:
        task.pop_request()

    poll.assert_called_once_with([f"vg:frame:{camera_id}", f"vg:health:{camera_id}"])
    assert image_open.call_count == int(frame_timestamp is not None)
    assert lock not in redis.values
    assert heartbeat not in redis.values
    assert inference.LAST_RUN_KEY_FMT.format(camera_id=camera_id) not in redis.values


def test_compose_delivers_container_stop_signal_to_inference_worker():
    from pathlib import Path

    compose = (Path(__file__).resolve().parents[2] / "docker-compose.yml").read_text(
        encoding="utf-8",
    )
    section = compose.split("\n  worker-inference:\n", 1)[1].split("\n  worker-", 1)[0]
    assert '- "exec celery -A app.tasks.celery_app worker ' in section


def test_camera_task_records_completed_frame_time_before_idle_tail(monkeypatch):
    from app.ai import inference_worker

    camera_id = 7
    owner = "test-task"
    redis = FakeRedis()
    lock = inference.LOCK_KEY_FMT.format(camera_id=camera_id)
    redis.values[lock] = owner
    redis.ttls[lock] = inference.PENDING_LOCK_TTL
    monkeypatch.setattr(inference, "_redis", lambda: redis)
    monkeypatch.setattr(inference, "time", SimpleNamespace(time=lambda: 1_100.0))
    monkeypatch.setattr(inference_worker, "run_for_camera", lambda *_args, **_kwargs: 50.25)

    task = inference.run_camera_inference
    task.push_request(id=owner)
    try:
        task.run(camera_id, max_seconds=3600)
    finally:
        task.pop_request()

    completed = redis.get(inference.LAST_RUN_KEY_FMT.format(camera_id=camera_id))
    assert float(completed) == 50.25
    health = inference._standard_gap_health(
        FakeLastRunRedis({camera_id: completed}), [camera_id], now=1_100.0,
    )
    assert health["standard_camera_ids_overdue"] == [camera_id]


@pytest.mark.parametrize(
    ("lease_state", "previous", "expected", "writes"),
    [
        ("replaced", "700", "700", False),
        ("expired", None, None, False),
        ("current", "700", "700", False),
        ("current", "1200", "500.0", True),
        ("current", "invalid", "500.0", True),
    ],
)
def test_camera_completion_keeps_ownership_and_newer_proof(
    monkeypatch, lease_state, previous, expected, writes,
):
    from app.ai import inference_worker

    camera_id = 7
    owner = "test-task"
    redis = FakeRedis()
    lock = inference.LOCK_KEY_FMT.format(camera_id=camera_id)
    heartbeat = inference.HB_KEY_FMT.format(camera_id=camera_id)
    completion = inference.LAST_RUN_KEY_FMT.format(camera_id=camera_id)
    redis.set(lock, owner, ex=inference.PENDING_LOCK_TTL)
    if previous is not None:
        redis.set(completion, previous, ex=100)

    def analyze(*_args, **_kwargs):
        if lease_state == "replaced":
            redis.set(lock, "next-task", ex=inference.LOCK_TTL)
            redis.set(heartbeat, "next-task", ex=inference.HB_TTL)
        if lease_state == "expired":
            redis.values.pop(lock)
        return 500.0

    monkeypatch.setattr(inference, "_redis", lambda: redis)
    monkeypatch.setattr(inference, "time", SimpleNamespace(time=lambda: 1000.0))
    monkeypatch.setattr(inference_worker, "run_for_camera", analyze)

    task = inference.run_camera_inference
    task.push_request(id=owner)
    try:
        task.run(camera_id, max_seconds=30)
    finally:
        task.pop_request()

    assert redis.get(completion) == expected
    if writes:
        assert redis.ttls[completion] == 24 * 60 * 60
    elif previous is not None:
        assert redis.ttls[completion] == 100
    owner_after = "next-task" if lease_state == "replaced" else None
    assert redis.get(lock) == redis.get(heartbeat) == owner_after


@pytest.mark.parametrize(
    ("lock_owner", "heartbeat_owner", "accepted"),
    [("original", "original", True), ("new", "new", False), ("original", None, False)],
)
def test_live_perf_flush_requires_current_lease(monkeypatch, lock_owner, heartbeat_owner, accepted):
    from contextlib import nullcontext

    from app import database

    camera_id = 7
    lock = inference.LOCK_KEY_FMT.format(camera_id=camera_id)
    heartbeat = inference.HB_KEY_FMT.format(camera_id=camera_id)
    key = perf_tracker.REDIS_KEY_FMT.format(camera_id=camera_id)
    redis = FakeRedis()
    tracker = perf_tracker.PerfTracker(camera_id, redis_client=redis, lease=(lock, heartbeat, "original"))
    monkeypatch.setattr(perf_tracker, "time", SimpleNamespace(time=lambda: 250.0))
    db = MagicMock()
    monkeypatch.setattr(database, "SessionLocal", lambda: nullcontext(db))
    tracker.record("total", 25.0)
    tracker.record_frame()
    prior = json.dumps({"ts": 200.0, "window_n": 1})
    redis.set(key, prior, ex=100)
    redis.set(lock, lock_owner, ex=inference.LOCK_TTL)
    if heartbeat_owner is not None:
        redis.set(heartbeat, heartbeat_owner, ex=inference.HB_TTL)

    tracker.emit_final()

    if accepted:
        assert json.loads(redis.get(key))["ts"] == 250.0
        assert redis.ttls[key] == perf_tracker.REDIS_TTL_S
    else:
        assert redis.get(key) == prior
        assert redis.ttls[key] == 100
    db.add.assert_called_once()
    db.commit.assert_called_once()


def test_inference_perf_tail_retains_last_completed_frame_time(monkeypatch):
    from contextlib import nullcontext

    from app import database

    clock = SimpleNamespace(now=50.25)
    redis = MagicMock()
    monkeypatch.setattr(perf_tracker, "time", SimpleNamespace(time=lambda: clock.now))
    monkeypatch.setattr(database, "SessionLocal", lambda: nullcontext(MagicMock()))
    perf = perf_tracker.PerfTracker(7, redis_client=redis)
    perf.record("total", 25.0)
    perf.record_frame()
    clock.now = 1_100.0
    perf.emit_final()

    payload = json.loads(redis.set.call_args.args[1])
    assert payload["ts"] == 50.25
    assert payload["window_n"] == 1
