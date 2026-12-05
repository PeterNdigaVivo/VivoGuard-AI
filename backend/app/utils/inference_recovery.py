"""Check inference and recording heartbeats before reporting deployment recovery."""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
from collections.abc import Callable


INFERENCE_HEARTBEAT_MAX_AGE_SECONDS = 120


def _heartbeat_age(health: dict, now: float) -> float | None:
    try:
        age = now - float(health["last_run_ts"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    return age if math.isfinite(age) else None


def current_recording_heartbeat(raw: str | bytes | None, *, now: float) -> dict | None:
    """Decode the recorder heartbeat within its 180-second lifetime."""
    try:
        health = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(health, dict) or isinstance(health.get("last_run_ts"), bool):
        return None
    age = _heartbeat_age(health, now)
    return health if age is not None and 0 <= age < min(180, now) else None


def baseline_fresh_minimum(health: object, *, now: float, configured: int) -> int | None:
    """Raise the recovery floor to the current verified fresh-feed count."""
    if not isinstance(health, dict) or isinstance(health.get("last_run_ts"), bool):
        return None
    age = _heartbeat_age(health, now)
    if age is None or not 0 <= age <= INFERENCE_HEARTBEAT_MAX_AGE_SECONDS:
        return None
    total = health.get("cameras_total")
    fresh = health.get("cameras_fresh")
    if type(total) is not int or type(fresh) is not int or not 0 <= fresh <= total:
        return None
    return max(configured, fresh)


def inference_recovered(
    health: object, *, now: float, after: int | None = None, min_fresh: int = 0,
) -> bool:
    if not isinstance(health, dict):
        return False
    age = _heartbeat_age(health, now)
    if age is None or not 0 <= age <= INFERENCE_HEARTBEAT_MAX_AGE_SECONDS:
        return False

    # The deployment cutoff has whole-second precision. Wait for the next second.
    if after is not None and int(float(health["last_run_ts"])) <= after:
        return False
    total = health.get("cameras_total")
    fresh = health.get("cameras_fresh")
    active = health.get("cameras_actively_inferencing")
    overdue = health.get("critical_cameras_overdue")
    if any(type(count) is not int or count < 0 for count in (total, fresh, active, overdue)):
        return False
    if overdue != 0 or fresh < min_fresh:
        return False
    if after is not None:
        # A new supervisor must prove the ordinary-camera SLA recovered too.
        standard_overdue = health.get("standard_cameras_overdue")
        if type(standard_overdue) is not int or standard_overdue != 0 or active > fresh:
            return False
    if total == 0:
        return fresh == 0 and active == 0
    return 0 < fresh <= total and 0 < active <= total


def recording_recovery_error(
    health: object, *, now: float, after: int | None, min_recording: int = 0,
) -> str | None:
    if not isinstance(health, dict):
        return "recording heartbeat unavailable or unreadable"
    age = _heartbeat_age(health, now)
    if isinstance(health.get("last_run_ts"), bool) or age is None or not 0 <= age < 120:
        return "recording heartbeat expired or has an invalid timestamp"
    if after is not None and int(float(health["last_run_ts"])) <= after:
        return "recording heartbeat predates the release cutoff"
    window_active = health.get("window_active")
    expected = health.get("cameras_expected")
    recording = health.get("cameras_recording")
    if (
        type(window_active) is not bool
        or type(expected) is not int
        or type(recording) is not int
        or not 0 <= recording <= expected
    ):
        return "invalid recording coverage"
    if not window_active:
        if recording:
            return "recording count is inconsistent with an inactive window"
        return "recording window is inactive but a recovery minimum is set" if min_recording else None
    if after is not None and expected and not recording:
        return f"no cameras recording in an active window ({recording}/{expected})"
    if recording < min_recording:
        return f"recording coverage {recording}/{expected} is below {min_recording}"
    return None


def baseline_recording_minimum(health: object, *, now: float, configured: int) -> int | None:
    """Preserve validated recording coverage even when it is already degraded."""
    if not isinstance(health, dict) or recording_recovery_error(health, now=now, after=None):
        return None
    return max(configured, health["cameras_recording"])


def _configured_recording_recovery_error(after: int, *, min_recording: int = 0) -> str | None:
    import redis

    from app.config import settings

    if not settings.recording_enabled:
        return "recording is disabled but a recovery minimum is set" if min_recording else None
    try:
        with redis.Redis.from_url(
            settings.redis_url, socket_timeout=3, socket_connect_timeout=3,
        ) as broker:
            health = json.loads(broker.get("vg:recording:health"))
    except redis.RedisError:
        return "could not read recording data from Redis"
    except (TypeError, ValueError):
        return "recording heartbeat unavailable or unreadable"
    return recording_recovery_error(
        health, now=time.time(), after=after, min_recording=min_recording,
    )


def recovery_summary(health: dict, *, now: float) -> dict:
    """Return only aggregate measurements suitable for deployment logs."""
    age = _heartbeat_age(health, now)
    summary = {"heartbeat_age_seconds": round(age, 1) if age is not None else None}
    for field in (
        "cameras_total", "cameras_fresh", "cameras_actively_inferencing",
        "critical_cameras_overdue", "standard_cameras_overdue", "inference_queue_depth",
    ):
        count = health.get(field)
        summary[field] = count if type(count) is int and count >= 0 else None
    return summary


def read_release_sample(
    broker, *, queue_names: list[str], after: int, min_fresh: int,
    min_recording: int, max_queue: int, now: float | None = None,
    on_rejection: Callable[[str], None] | None = None,
) -> tuple[float, int, int, int, int, int] | None:
    """Check current broker depth alongside fresh, authoritative coverage."""
    from app.tasks.inference import REDIS_PRIORITY_SEP

    def reject(reason: str) -> None:
        if on_rejection is not None:
            on_rejection(reason)

    if not queue_names:
        return reject("no inference queues configured")
    # Read all priority lists and both heartbeats in one Redis transaction.
    # The heartbeat's queue count was taken during batch dispatch and can
    # outlive the work it measured. Retain it beside the live count for logs.
    with broker.pipeline(transaction=True) as pipe:
        pipe.mget("vg:recording:health", "vg:inference:health")
        for queue in queue_names:
            pipe.llen(queue)
            for priority in range(1, 10):
                pipe.llen(f"{queue}{REDIS_PRIORITY_SEP}{priority}")
        heartbeats, *depths = pipe.execute()

    observed_at = time.time() if now is None else now
    try:
        recording, inference = (json.loads(raw) for raw in heartbeats)
    except (TypeError, ValueError):
        return reject("recording or inference heartbeat unavailable or unreadable")
    if not inference_recovered(inference, now=observed_at):
        return reject("inference heartbeat invalid or critical coverage overdue")
    inference_age = _heartbeat_age(inference, observed_at)
    if inference_age is None or not 0 <= inference_age < 90:
        return reject("inference heartbeat expired")
    stamp = float(inference["last_run_ts"])
    if stamp <= after:
        return reject("inference heartbeat predates the release cutoff")
    recording_error = recording_recovery_error(
        recording, now=observed_at, after=after, min_recording=min_recording,
    )
    if recording_error is not None:
        return reject(recording_error)

    fresh = inference["cameras_fresh"]
    active = inference["cameras_actively_inferencing"]
    recording_count = recording["cameras_recording"]
    standard_overdue = inference.get("standard_cameras_overdue")
    dispatch_depth = inference.get("inference_queue_depth")
    counts = (standard_overdue, dispatch_depth, *depths)
    if len(depths) != 10 * len(queue_names) or any(
        type(count) is not int or count < 0 for count in counts
    ):
        return reject("invalid scheduling or broker counts")
    live_depth = sum(depths)
    if fresh < min_fresh:
        return reject(f"fresh camera coverage {fresh} is below {min_fresh}")
    if not 0 < active <= fresh:
        return reject("active inference count is inconsistent with fresh camera coverage")
    if standard_overdue != 0:
        return reject(f"standard cameras overdue: {standard_overdue}")
    if live_depth > max_queue:
        return reject(f"live inference broker depth {live_depth} exceeds {max_queue}")
    return stamp, fresh, recording_count, active, live_depth, dispatch_depth


def _read_configured_release_sample(
    limits: list[int], *, on_rejection: Callable[[str], None] | None = None,
) -> tuple[float, int, int, int, int, int] | None:
    import redis

    from app.config import settings
    from app.tasks.inference import _inference_queue_names

    after, min_fresh, min_recording, max_queue = limits
    if min(limits) < 0:
        if on_rejection is not None:
            on_rejection("release thresholds must be nonnegative")
        return None
    try:
        with redis.Redis.from_url(
            settings.redis_url, socket_timeout=3, socket_connect_timeout=3,
        ) as broker:
            return read_release_sample(
                broker, queue_names=_inference_queue_names(), after=after,
                min_fresh=min_fresh, min_recording=min_recording, max_queue=max_queue,
                on_rejection=on_rejection,
            )
    except redis.RedisError:
        if on_rejection is not None:
            on_rejection("could not read release data from Redis")
        return None


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--summary", action="store_true")
    mode.add_argument("--baseline-fresh-minimum", action="store_true",
                      help="print the greater of current fresh coverage and the configured minimum")
    mode.add_argument("--baseline-recording-minimum", action="store_true",
                      help="print the greater of current recording coverage and the configured minimum")
    mode.add_argument("--after", type=int, metavar="UNIX_SECONDS",
                      help="require a heartbeat written after service recreation")
    mode.add_argument(
        "--release-sample", nargs=4, type=int,
        metavar=("AFTER", "MIN_FRESH", "MIN_RECORDING", "MAX_QUEUE"),
    )
    mode.add_argument("--recording-after", type=int, metavar="UNIX_SECONDS",
                      help="require recorder recovery after service recreation")
    parser.add_argument("--explain", action="store_true",
                        help="print the reason a release sample or recorder check failed")
    parser.add_argument(
        "--minimum-cameras", type=int,
        help="minimum fresh feeds for inference checks or active recordings for --recording-after",
    )
    args = parser.parse_args()
    if args.minimum_cameras is not None and (
        args.minimum_cameras < 0
        or not (
            args.baseline_fresh_minimum or args.baseline_recording_minimum
            or args.after is not None or args.recording_after is not None
        )
    ):
        parser.error("--minimum-cameras requires a nonnegative count and a coverage check")
    minimum = args.minimum_cameras or 0
    if args.explain and args.release_sample is None and args.recording_after is None:
        parser.error("--explain requires --release-sample or --recording-after")
    if args.recording_after is not None:
        error = _configured_recording_recovery_error(
            args.recording_after, min_recording=minimum,
        )
        if error and args.explain:
            print(error, file=sys.stderr)
        sys.exit(1 if error else 0)
    if args.release_sample is not None:
        def report_rejection(reason: str) -> None:
            print(reason, file=sys.stderr)

        sample = _read_configured_release_sample(
            args.release_sample, on_rejection=report_rejection if args.explain else None,
        )
        if sample is None:
            sys.exit(1)
        print(*sample)
        sys.exit(0)
    if args.baseline_recording_minimum:
        from app.config import settings

        if not settings.recording_enabled:
            if minimum:
                sys.exit(1)
            print(0)
            sys.exit(0)
    try:
        heartbeat = json.load(sys.stdin)
    except (ValueError, OSError):
        sys.exit(1)
    now = time.time()
    if args.baseline_fresh_minimum or args.baseline_recording_minimum:
        baseline = baseline_recording_minimum if args.baseline_recording_minimum else baseline_fresh_minimum
        floor = baseline(heartbeat, now=now, configured=minimum)
        if floor is None:
            sys.exit(1)
        print(floor)
    elif args.summary:
        if not isinstance(heartbeat, dict):
            sys.exit(1)
        print("latest inference health: " + json.dumps(recovery_summary(heartbeat, now=now)))
    else:
        recovered = inference_recovered(
            heartbeat, now=now, after=args.after, min_fresh=minimum,
        )
        sys.exit(0 if recovered else 1)
