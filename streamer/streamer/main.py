"""Standalone streamer service.

Loop:
  - read active cameras from Postgres (re-using the backend's models)
  - reconcile the StreamManager
  - sleep

Note: the streamer image is built FROM the backend image (or shares the
same base layer) so all `app.*` modules are available on PYTHONPATH.

Resilience rules (May-2026):

  1. Run alembic upgrade head on startup — same as the api container.
     This is the only way to guarantee that newly added columns (e.g.
     `transport` from migration 0006) actually exist before we SELECT
     them. Without it, a fresh-build api container that fails its
     migration leaves the streamer SELECTing a column the DB doesn't
     have, and EVERY camera goes dark.

  2. Use raw SQL (not the ORM) to read camera rows. The ORM SELECTs
     ALL mapped columns; if any one new column hasn't migrated yet,
     the whole query 500s and nothing streams. Raw SQL with an
     explicit column list, plus a fallback if any column is missing,
     keeps us streaming the cameras we CAN read about.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import sys
import time

# Backend package is mounted/copied at /app/app in the container.
sys.path.insert(0, "/app")

from sqlalchemy import text  # noqa: E402

try:
    from app.config import settings  # type: ignore
    from app.database import SessionLocal  # type: ignore
    from app.stream import auto_transport  # type: ignore
    from app.stream.frame_buffer import FrameBuffer  # type: ignore
    from app.stream.manager import CameraSpec, StreamManager  # type: ignore
    from app.utils.crypto import decrypt  # type: ignore
    from app.utils.network import build_rtsp_url  # type: ignore
except ImportError as e:                                            # pragma: no cover
    print(f"streamer: backend modules not on PYTHONPATH ({e})", file=sys.stderr)
    raise

log = logging.getLogger("streamer")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s :: %(message)s")

# Reconcile cadence. Lower = quicker pickup of newly added cameras.
# At 40+ cameras this is still cheap — just a single SELECT.
POLL_INTERVAL_SECONDS = int(os.environ.get("STREAMER_POLL_INTERVAL", "5"))

# Horizontal scaling. Set STREAMER_SHARD_COUNT > 1 across multiple
# streamer containers and give each a distinct STREAMER_SHARD_INDEX
# (0..N-1). Each replica filters cameras with `id % count == index`,
# so every camera lands on exactly one replica with no coordination
# needed. Cheap to scale — add more containers, increase count.
#
# Defaults (count=1, index=0) preserve single-process behaviour for
# the common case (Vivo's 21-camera fleet runs fine on one streamer).
SHARD_COUNT = max(1, int(os.environ.get("STREAMER_SHARD_COUNT", "1")))
SHARD_INDEX = max(0, int(os.environ.get("STREAMER_SHARD_INDEX", "0")))
if SHARD_INDEX >= SHARD_COUNT:
    raise SystemExit(
        f"streamer: STREAMER_SHARD_INDEX={SHARD_INDEX} must be < "
        f"STREAMER_SHARD_COUNT={SHARD_COUNT}"
    )

# --- Staggered startup tuning ----------------------------------------
# At 117 cameras a single reconcile pass spawned 117 FFmpeg subprocesses
# back-to-back; CPU + network + file-descriptor saturation made the
# whole batch take 2-3 minutes (and made the first ~30 cameras lose
# their RTSP handshake under load). We now:
#   1. TCP-probe every camera in parallel (asyncio.gather) with a
#      2 s timeout — total wall time ~3 s for 117 cameras.
#   2. Cache reachability for RETRY_UNREACHABLE_SECONDS — unreachable
#      cameras skip the probe until the cache entry expires.
#   3. Spawn FFmpeg workers in batches of STARTUP_BATCH_SIZE with
#      STARTUP_BATCH_DELAY_SECONDS sleep between batches.
TCP_CHECK_TIMEOUT_SECONDS = float(os.environ.get("STREAMER_TCP_CHECK_TIMEOUT", "2.0"))
# A five-minute negative cache turned a transient restart/network burst into a
# five-minute fleet blind spot. Successful probes stay cheap; failed probes
# must be retried promptly so a recovered NVR re-enters coverage.
RETRY_UNREACHABLE_SECONDS = max(
    15, int(os.environ.get("STREAMER_RETRY_UNREACHABLE", "30")),
)
RECHECK_REACHABLE_SECONDS = max(
    RETRY_UNREACHABLE_SECONDS,
    int(os.environ.get("STREAMER_RECHECK_REACHABLE", "300")),
)
STARTUP_BATCH_SIZE        = int(os.environ.get("STREAMER_STARTUP_BATCH_SIZE", "10"))
STARTUP_BATCH_DELAY_SECONDS = float(os.environ.get("STREAMER_STARTUP_BATCH_DELAY", "2.0"))
# The streamer only needs to publish frames as fast as the inference loop can
# consume them. Per-camera values may have been tuned for a GPU deployment;
# cap them on a CPU host so dozens of FFmpeg encoders do not waste the cores
# that should be running detections. Operators can raise this with measured
# capacity after moving to GPU-backed inference.
STREAMER_MAX_FPS = max(1, int(os.environ.get(
    "STREAMER_MAX_FPS", str(settings.inference_fps_default),
)))
PREFER_SUBSTREAM_OVERRIDES = os.environ.get(
    "STREAMER_PREFER_SUBSTREAM_OVERRIDES", "true",
).strip().lower() in {"1", "true", "yes", "on"}

# camera_id -> (checked_at_epoch, reachable, probed endpoint).  The endpoint
# is part of the cache identity so a corrected port/URL is probed immediately
# instead of inheriting a five-minute negative result for the old endpoint.
_reachable_cache: dict[int, tuple[float, bool, tuple[str, int] | None]] = {}
_health_buffer = FrameBuffer()


def _effective_fps(configured_fps: int | None) -> int:
    requested = int(configured_fps or settings.inference_fps_default)
    return max(1, min(requested, STREAMER_MAX_FPS))


def _prefer_substream_override(url: str | None, brand: str | None) -> str | None:
    """Convert a known main-stream override to its equivalent substream.

    This is runtime-only: the stored, operator-tested URL remains untouched.
    Unknown vendors and URL shapes fail open to the original override.
    """
    if not url or not PREFER_SUBSTREAM_OVERRIDES:
        return url
    vendor = (brand or "").strip().lower()
    if vendor == "dahua":
        return re.sub(
            r"([?&]subtype=)0(?=&|$)", r"\g<1>1", url,
            count=1, flags=re.IGNORECASE,
        )
    if vendor in {"hik", "hikvision"}:
        return re.sub(
            r"(/Streaming/Channels/\d+)01(?=/?(?:\?|$))",
            r"\g<1>02", url, count=1, flags=re.IGNORECASE,
        )
    return url


def _run_migrations() -> None:
    """Wait for the DB schema to be at head — don't run migrations.

    HISTORY: this used to call alembic command.upgrade() so a streamer
    booting before (or alongside) the api container could self-heal a
    drifted schema. That worked at small scale, but at 117 cameras a
    pending migration (e.g. CREATE INDEX on metric_snapshots) holds
    the alembic_version row lock for many minutes. The streamer's
    upgrade() call then BLOCKS waiting for that lock — even when the
    DB is already at head — because alembic acquires the lock before
    it checks the current version. Observed: streamer frozen >20 min
    after "Will assume transactional DDL".

    The API container owns migrations; the streamer just waits up to
    `STREAMER_MIGRATION_WAIT_SECONDS` for the schema to look ready
    (an alembic_version row exists) and proceeds either way. The
    main loop's _query_active_cameras() already has a column-drop-
    and-retry fallback that handles a partially-migrated schema, so
    proceeding without waiting is safe even in the worst case.

    Set STREAMER_RUN_MIGRATIONS=1 in the env to opt back into the
    old behaviour — for ops who deploy the streamer container alone
    against a fresh DB.
    """
    if os.environ.get("STREAMER_RUN_MIGRATIONS", "0") == "1":
        _run_migrations_inline()
        return

    wait_seconds = int(os.environ.get("STREAMER_MIGRATION_WAIT_SECONDS", "30"))
    deadline = time.time() + wait_seconds
    while time.time() < deadline:
        try:
            from sqlalchemy import create_engine
            from sqlalchemy import text as _text
            eng = create_engine(settings.database_url, pool_pre_ping=True)
            with eng.connect() as conn:
                row = conn.execute(_text(
                    "SELECT version_num FROM alembic_version LIMIT 1"
                )).fetchone()
            eng.dispose()
            if row:
                log.info("streamer: schema at alembic version %s — proceeding",
                         row[0])
                return
        except Exception as e:
            # alembic_version might not exist yet (very fresh DB) —
            # keep trying for a few seconds.
            log.debug("streamer: waiting on schema (%s)", e)
        time.sleep(2)
    log.warning("streamer: schema-check timed out after %ds — proceeding anyway. "
                "The main loop will retry queries on missing columns.",
                wait_seconds)


def _run_migrations_inline() -> None:
    """The ORIGINAL behaviour, kept behind STREAMER_RUN_MIGRATIONS=1.
    Don't use in production — see _run_migrations() docstring for the
    lock-contention foot-gun at scale."""
    try:
        from alembic import command
        from alembic.config import Config
        cfg_path = "/app/alembic.ini" if os.path.exists("/app/alembic.ini") else "alembic.ini"
        if not os.path.exists(cfg_path):
            log.warning("streamer: alembic.ini not found at %s — skipping auto-migrate", cfg_path)
            return
        cfg = Config(cfg_path)
        command.upgrade(cfg, "head")
        log.info("streamer: alembic upgrade head complete")
    except Exception as e:
        log.warning("streamer: alembic upgrade skipped: %s", e)


# Columns we read off `cameras`. Any column added in a NEW migration
# must be added here AND treated as optional in desired_specs() below,
# so a missing column never kills the reconcile.
_CAMERA_COLUMNS = [
    "id", "brand", "host", "rtsp_port", "http_port",
    "username", "password_encrypted", "channel_number",
    "rtsp_url_override", "inference_fps", "ai_enabled",
    "transport", "snapshot_url_override",
    "rtsp_transport", "is_deleted",
]


def _snapshot_url_for(host: str, http_port: int, channel: int | None,
                      override: str | None) -> str:
    """Compose the HTTP-snapshot URL for a camera.

    Override beats everything; otherwise build the Dahua default:
       http://HOST:HTTP_PORT/cgi-bin/snapshot.cgi?channel=N

    Authentication is supplied separately to HttpSnapshotWorker. Keeping it
    out of the URL prevents httpx's request logger from exposing credentials.
    """
    if override:
        return override
    ch   = channel or 1
    return f"http://{host}:{http_port}/cgi-bin/snapshot.cgi?channel={ch}"


def _query_active_cameras(db) -> list[dict]:
    """Read active cameras as plain dicts using explicit raw SQL.

    Tries the full column set first. If Postgres complains about a
    missing column (operator hasn't deployed the latest migration
    yet), strips the unknown column and retries — so legacy DBs keep
    streaming. Returns dicts so we don't depend on the ORM mapping
    matching the live DB shape.
    """
    cols = list(_CAMERA_COLUMNS)
    # Shard predicate. With defaults (count=1, index=0) this is
    # `MOD(id, 1) = 0`, i.e. matches every row — no behaviour change.
    # With count=3 across 3 streamer containers, each replica picks
    # up roughly a third of the cameras.
    #
    # Uses MOD() not the `%` operator. psycopg3 (current pg driver)
    # does NOT do the psycopg2-style `%%` → `%` escaping inside
    # bound queries when SQLAlchemy passes them as text(), so the
    # operator form leaked literal `%%` characters into the SQL and
    # Postgres rejected the query with
    #   operator does not exist: integer %% smallint
    shard_where = "AND MOD(id, :shard_count) = :shard_index"
    params = {"shard_count": SHARD_COUNT, "shard_index": SHARD_INDEX}
    while True:
        active_where = "AND is_deleted IS FALSE" if "is_deleted" in cols else ""
        sql = (f"SELECT {', '.join(cols)} FROM cameras "
               f"WHERE ai_enabled = true {active_where} {shard_where}")
        try:
            rows = db.execute(text(sql), params).mappings().all()
            return [dict(r) for r in rows]
        except Exception as e:
            msg = str(e).lower()
            # Rollback the aborted transaction before retrying — otherwise
            # the next SELECT errors with "current transaction is aborted".
            try:
                db.rollback()
            except Exception:
                pass
            dropped = None
            for c in list(cols):
                if c == "id":
                    continue
                if f'column "{c}"' in msg or f'column cameras.{c}' in msg:
                    # Only an actual legacy schema can omit the deletion filter.
                    if c == "is_deleted" and (
                        getattr(getattr(e, "orig", None), "sqlstate", None) != "42703"
                    ):
                        break
                    dropped = c
                    break
            if dropped is None:
                log.exception("streamer: camera query failed (unrecoverable): %s", e)
                raise
            cols.remove(dropped)
            log.warning("streamer: DB missing column 'cameras.%s' — falling back without it. "
                        "Run 'alembic upgrade head' to restore full functionality.", dropped)


def _persist_transport(db, camera_id: int, updates: dict) -> None:
    """Write auto-negotiated transport/port back to the cameras row.

    Uses raw SQL so a missing column never blocks the persistence
    (e.g. older DBs where `transport` doesn't exist will silently no-
    op — they don't need the switch anyway).
    """
    try:
        sets = ", ".join(f"{k} = :{k}" for k in updates)
        params = {**updates, "id": camera_id}
        db.execute(text(f"UPDATE cameras SET {sets} WHERE id = :id"), params)
        db.commit()
        log.info("auto-transport: persisted %s for camera %s", updates, camera_id)
    except Exception as e:
        log.warning("auto-transport: could not persist %s for camera %s: %s",
                    updates, camera_id, e)
        try:
            db.rollback()
        except Exception:
            pass


def desired_specs() -> list[CameraSpec]:
    out: list[CameraSpec] = []
    substream_overrides = 0
    with SessionLocal() as db:
        rows = _query_active_cameras(db)
        # One-off summary of how the negotiation budget will be spent.
        # Logged at INFO once per reconcile so operators can see at a
        # glance whether a slow startup is due to many cameras
        # missing rtsp_url_override.
        n_override = sum(1 for r in rows if r.get("rtsp_url_override"))
        n_negotiate = len(rows) - n_override
        if rows:
            log.info("desired_specs: %d cameras (%d with rtsp_url_override — fast, "
                     "%d will run auto-transport)",
                     len(rows), n_override, n_negotiate)
        for r in rows:
            try:
                pw = decrypt(r.get("password_encrypted") or "")
            except Exception:
                pw = ""

            # SHORT-CIRCUIT: if the operator (or a previous probe)
            # already saved a working rtsp_url_override on this row,
            # skip auto-transport entirely. At 117 cameras the
            # negotiate cycle was burning 5+ minutes of synchronous
            # probes per cold start. Most rows already have the
            # right URL stored — there's no reason to re-probe them.
            # If the override later turns out to be wrong, the
            # FFmpegWorker's retry backoff brings the camera back to
            # this loop with the override cleared, OR the operator's
            # "Try alternate ports" button forces a re-probe via
            # /cameras/{id}/try-alternate-ports.
            stored_override = r.get("rtsp_url_override")
            override = _prefer_substream_override(
                stored_override, r.get("brand"),
            )
            if stored_override:
                log.debug("streamer: camera %s uses rtsp_url_override — skipping negotiation",
                          r.get("id"))
                substream_overrides += int(override != stored_override)
            else:
                # No override stored — auto-negotiate transport
                # BEFORE building the spec. If RTSP/554 is
                # unreachable but the Dahua snapshot CGI responds on
                # an HTTP port, switch this row to http_snapshot and
                # persist so the next reconcile picks the right
                # worker. No-op when RTSP works fine.
                try:
                    updates = auto_transport.negotiate(r, pw)
                    if updates:
                        _persist_transport(db, r["id"], updates)
                        r.update(updates)
                except Exception as e:
                    log.warning("auto-transport: negotiation failed for camera %s: %s",
                                r.get("id"), e)
            transport = (r.get("transport") or "rtsp") or "rtsp"
            rtsp_url = build_rtsp_url(
                brand=r.get("brand"),
                host=r.get("host"),
                port=r.get("rtsp_port") or 554,
                username=r.get("username"),
                password=pw,
                channel=r.get("channel_number"),
                subtype=1,             # substream — cheaper for AI inference
                override=override,
            )
            snap_url = ""
            if transport == "http_snapshot":
                snap_url = _snapshot_url_for(
                    r.get("host"), r.get("http_port") or 80,
                    r.get("channel_number"),
                    r.get("snapshot_url_override"),
                )
            out.append(CameraSpec(
                camera_id=r["id"],
                rtsp_url=rtsp_url,
                fallback_rtsp_url=(
                    stored_override if override != stored_override else ""
                ),
                fps=_effective_fps(r.get("inference_fps")),
                width=640,
                transport=transport,
                snapshot_url=snap_url,
                username=r.get("username") or "",
                password=pw,
                rtsp_transport=(r.get("rtsp_transport") or "tcp") or "tcp",
            ))
    if substream_overrides:
        log.info(
            "streamer: using runtime substreams for %d saved main-stream "
            "overrides (stored URLs unchanged)", substream_overrides,
        )
    return out


def _spec_probe_endpoint(spec: CameraSpec) -> tuple[str, int] | None:
    """Pick (host, port) to TCP-probe for a CameraSpec.

    For RTSP-transport cameras we probe the RTSP socket the worker
    will open. For http_snapshot cameras we probe the HTTP port that
    the worker will poll. snapshot_url's host/port are parsed when
    available; otherwise we fall back to the rtsp_url's netloc.
    """
    from urllib.parse import urlsplit
    try:
        if spec.transport == "http_snapshot" and spec.snapshot_url:
            u = urlsplit(spec.snapshot_url)
            if u.hostname and u.port:
                return (u.hostname, u.port)
        if spec.rtsp_url:
            u = urlsplit(spec.rtsp_url)
            if u.hostname and u.port:
                return (u.hostname, u.port)
    except ValueError:
        # An invalid URL or port belongs to this camera's preflight only.
        return None
    return None


async def _tcp_open(host: str, port: int, timeout: float) -> bool:
    """Single async TCP probe — opens socket, closes immediately."""
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=timeout,
        )
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
        return True
    except Exception:
        return False


def _reachability_cache_ttl(was_reachable: bool) -> int:
    """Keep healthy workers stable while retrying failures promptly."""
    return (
        RECHECK_REACHABLE_SECONDS if was_reachable
        else RETRY_UNREACHABLE_SECONDS
    )


async def _async_check_all(specs: list[CameraSpec]) -> dict[int, bool]:
    """Probe each socket once and share its result across camera channels."""
    camera_endpoints = {spec.camera_id: _spec_probe_endpoint(spec) for spec in specs}
    endpoints = list(dict.fromkeys(
        endpoint for endpoint in camera_endpoints.values() if endpoint is not None
    ))
    outcomes = await asyncio.gather(*(
        _tcp_open(host, port, TCP_CHECK_TIMEOUT_SECONDS) for host, port in endpoints
    ))
    reachable = dict(zip(endpoints, outcomes, strict=True))
    log.info("TCP preflight checked %d endpoints for %d camera specs", len(endpoints), len(specs))
    return {
        camera_id: endpoint is not None and reachable[endpoint]
        for camera_id, endpoint in camera_endpoints.items()
    }


def _report_tcp_preflight_failure(spec: CameraSpec) -> None:
    """Expose a rejected preflight probe on the normal health surface.

    Without this write, the worker is intentionally never spawned and Live
    View incorrectly says the streamer has not attempted the camera.  Health
    reporting is best-effort and must never interfere with reconciliation.
    """
    endpoint = _spec_probe_endpoint(spec)
    issue = (f"{endpoint[0]}:{endpoint[1]} unreachable" if endpoint
             else "invalid stream endpoint")
    try:
        _health_buffer.update_health(
            spec.camera_id,
            fps=0,
            error=(f"TCP preflight failed: {issue}; "
                   f"retrying in {RETRY_UNREACHABLE_SECONDS}s"),
        )
    except Exception as exc:  # noqa: BLE001 - telemetry must not block streams
        log.warning("camera %s: could not publish TCP preflight health: %s",
                    spec.camera_id, type(exc).__name__)


def _filter_reachable(
    specs: list[CameraSpec], *, manager: StreamManager | None = None,
) -> list[CameraSpec]:
    """Keep live workers and use TCP preflight before starting replacements."""
    if not specs:
        return []
    now = time.time()
    need_check: list[CameraSpec] = []
    reachable: list[CameraSpec] = []
    for spec in specs:
        # A second TCP connection can fail while an existing stream still works.
        # Its worker already owns retries and publishes frame health.
        if manager is not None and manager.has_running_worker(spec):
            reachable.append(spec)
            continue
        endpoint = _spec_probe_endpoint(spec)
        entry = _reachable_cache.get(spec.camera_id)
        if entry is not None:
            checked_at, was_reachable, cached_endpoint = entry
            if (
                cached_endpoint == endpoint
                and (now - checked_at) < _reachability_cache_ttl(was_reachable)
            ):
                if was_reachable and endpoint is not None:
                    reachable.append(spec)
                # Unreachable + within retry window → skip silently.
                continue
        if endpoint is None:
            _reachable_cache[spec.camera_id] = (now, False, None)
            _report_tcp_preflight_failure(spec)
            continue
        need_check.append(spec)

    if not need_check:
        return reachable

    # Run the asyncio TCP probes. We're in a sync context, so use
    # asyncio.run() — creates a fresh loop each call. Cheap; ~3 s
    # at 117 cameras with 2 s timeout.
    t0 = time.monotonic()
    try:
        results = asyncio.run(_async_check_all(need_check))
    except Exception as e:
        log.warning("TCP health check failed (%s) — treating valid endpoints as reachable",
                    type(e).__name__)
        results = {s.camera_id: True for s in need_check}
    elapsed = time.monotonic() - t0
    log.info("health check: probed %d cameras in %.2fs", len(need_check), elapsed)

    for spec in need_check:
        ok = results.get(spec.camera_id, False)
        _reachable_cache[spec.camera_id] = (
            now, ok, _spec_probe_endpoint(spec),
        )
        if ok:
            reachable.append(spec)
        else:
            _report_tcp_preflight_failure(spec)
    return reachable


def _reconcile_batched(mgr: StreamManager, specs: list[CameraSpec]) -> None:
    """Spawn FFmpeg workers in batches to avoid the CPU / network
    burst that comes from starting 117 subprocesses simultaneously.

    Calls mgr.reconcile() progressively with growing slices. Each
    intermediate call adds STARTUP_BATCH_SIZE new workers without
    stopping any (reconcile only stops workers whose camera_id is
    absent from `desired`; a strict superset never stops anyone)."""
    n = len(specs)
    if n == 0 or STARTUP_BATCH_SIZE <= 0 or n <= STARTUP_BATCH_SIZE:
        # Single shot — either nothing to do, batching disabled, or
        # the fleet fits in one batch.
        mgr.reconcile(specs)
        return
    total_batches = (n + STARTUP_BATCH_SIZE - 1) // STARTUP_BATCH_SIZE
    for i in range(0, n, STARTUP_BATCH_SIZE):
        end = min(i + STARTUP_BATCH_SIZE, n)
        batch_idx = (i // STARTUP_BATCH_SIZE) + 1
        log.info("Starting batch %d/%d (cameras %d-%d of %d)…",
                 batch_idx, total_batches, i + 1, end, n)
        mgr.reconcile(specs[:end])
        if end < n:
            time.sleep(STARTUP_BATCH_DELAY_SECONDS)


def main() -> None:
    # HTTPX logs full request URLs at INFO, including query strings.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    log.info("VivoGuard streamer starting (shard %d of %d)", SHARD_INDEX, SHARD_COUNT)
    _run_migrations()
    log.info("streamer: migrations complete — entering reconcile loop")
    mgr = StreamManager()
    log.info("streamer: polling every %ss", POLL_INTERVAL_SECONDS)
    first_pass = True
    try:
        while True:
            try:
                t0 = time.monotonic()
                specs = desired_specs()
                spec_elapsed = time.monotonic() - t0
                total = len(specs)
                if first_pass:
                    log.info("VivoGuard streamer: %d cameras configured", total)

                # TCP preflight is for worker starts. Existing workers
                # keep their frame-health and retry loops.
                reachable = _filter_reachable(specs, manager=mgr)
                offline = total - len(reachable)
                if first_pass:
                    log.info("Health check: %d reachable, %d offline (skipped)",
                             len(reachable), offline)
                    log.info("Starting RTSP streams for %d reachable cameras…",
                             len(reachable))
                    _reconcile_batched(mgr, reachable)
                    log.info("All reachable cameras streaming")
                    first_pass = False
                else:
                    log.info("streamer: %d/%d cameras eligible to stream (spec load %.2fs)",
                             len(reachable), total, spec_elapsed)
                    mgr.reconcile(reachable)
            except Exception as e:
                # Don't let one bad poll kill the loop. Sleep and retry —
                # the most common cause (migration still running) clears
                # itself within a few seconds.
                log.exception("reconcile failed: %s", e)
            time.sleep(POLL_INTERVAL_SECONDS)
    except KeyboardInterrupt:
        pass
    finally:
        mgr.stop_all()


if __name__ == "__main__":
    main()
