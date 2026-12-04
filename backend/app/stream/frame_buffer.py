"""Redis-backed frame buffer.

Per-camera storage layout:
  vg:frame:{camera_id}        — latest JPEG (TTL 30s); used by snapshot endpoints
  vg:frame-meta:{camera_id}   — timestamp and digest of that JPEG, same TTL
  vg:health:{camera_id}       — JSON with fps + last_health_at + last_frame_at + error
  channel: vg:pub:frames:{id} — pub/sub stream of JPEG bytes for live MJPEG

The streamer service writes; the API + inference worker read.

Two semantically distinct timestamps in `health`:
  - `last_health_at`  : when the streamer last wrote ANY status (kept alive
                        across long retry backoffs).
  - `last_frame_at`   : when an actual decoded JPEG last hit Redis (the
                        signal for `is_streaming`). Status writes that
                        report errors do NOT update this.
"""
from __future__ import annotations
import json
import math
import time
from hashlib import sha256
from typing import Optional

import redis

from app.config import settings


# 24h TTL on the health key so that "Connection refused" stays visible
# on the Live View tile across long exponential-backoff waits between
# retries. Was 120s, which expired between attempts once the backoff
# crossed 2 minutes — operator saw "Streamer not yet attempting" again.
HEALTH_TTL_SECONDS = 86400
FRAME_TTL_SECONDS = 30


_MERGE_HEALTH_LUA = """
local current = {}
local raw = redis.call('GET', KEYS[1])
if raw and string.match(raw, '^%s*{') then
    local ok, decoded = pcall(cjson.decode, raw)
    if ok then
        current = decoded
    end
end
current.camera_id = tonumber(ARGV[1])
for name, value in pairs(cjson.decode(ARGV[2])) do
    current[name] = value
end
return redis.call('SET', KEYS[1], cjson.encode(current), 'EX', ARGV[3])
"""


def _redis() -> redis.Redis:
    return redis.from_url(settings.redis_url, decode_responses=False)


def current_frame_timestamp(health: object, *, now: float) -> float | None:
    """Validate the timestamp of the last actual frame in a health record."""
    value = health.get("last_frame_at") if isinstance(health, dict) else None
    if isinstance(value, bool):
        return None
    try:
        timestamp = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return timestamp if 0 < timestamp <= now else None


def inference_frame_timestamp(raw_health: bytes | str | None, camera_id: int, *,
                              now: float) -> float | None:
    """Validate the timestamp and camera binding of a buffered inference frame."""
    try:
        health = json.loads(raw_health)
    except (TypeError, ValueError):
        return None
    if not isinstance(health, dict):
        return None
    # Older streamers did not send camera_id. A supplied ID must match its key.
    if "camera_id" in health and (
        type(health["camera_id"]) is not int or health["camera_id"] != camera_id
    ):
        return None
    timestamp = current_frame_timestamp(health, now=now)
    if timestamp is None or now - timestamp > FRAME_TTL_SECONDS:
        return None
    return timestamp


def fresh_buffered_frame_camera_ids(r: redis.Redis, camera_ids: list[int]) -> set[int]:
    """Read frame presence and validated freshness together without loading image bytes."""
    if not camera_ids:
        return set()
    with r.pipeline(transaction=True) as pipe:
        for camera_id in camera_ids:
            pipe.exists(f"vg:frame:{camera_id}")
            pipe.get(f"vg:health:{camera_id}")
        samples = pipe.execute()
    if len(samples) != 2 * len(camera_ids):
        raise ValueError("incomplete Redis frame observations")

    observed_at = time.time()
    return {
        camera_id
        for camera_id, exists, raw_health in zip(camera_ids, samples[::2], samples[1::2])
        if exists and inference_frame_timestamp(raw_health, camera_id, now=observed_at) is not None
    }


class FrameBuffer:
    def __init__(self, r: redis.Redis | None = None):
        self.r = r or _redis()

    # ----- write path (streamer) -----
    def push_frame(self, camera_id: int, jpeg: bytes, *, ttl: int = FRAME_TTL_SECONDS) -> None:
        frame_at = time.time()
        metadata = f"{frame_at}:{sha256(jpeg).hexdigest()}"
        with self.r.pipeline(transaction=True) as pipe:
            pipe.set(f"vg:frame:{camera_id}", jpeg, ex=ttl)
            pipe.set(f"vg:frame-meta:{camera_id}", metadata, ex=ttl)
            self._merge_health(pipe, camera_id, {"last_frame_at": frame_at})
            pipe.execute()
        try:
            self.r.publish(f"vg:pub:frames:{camera_id}", jpeg)
        except Exception:
            pass

    def update_health(self, camera_id: int, *, fps: float,
                      error: Optional[str] = None) -> None:
        """Status write. Updates last_health_at but NOT last_frame_at —
        the latter is only bumped by push_frame() so `is_streaming`
        means 'a real JPEG arrived recently'."""
        self._merge_health(self.r, camera_id, {
            "fps": round(fps, 2),
            "last_health_at": time.time(),
            "error": error,
        })

    @staticmethod
    def _merge_health(client: redis.Redis | redis.client.Pipeline, camera_id: int, patch: dict) -> None:
        """Atomically merge frame and status fields written by separate callers."""
        client.eval(
            _MERGE_HEALTH_LUA, 1, f"vg:health:{camera_id}",
            camera_id, json.dumps(patch), HEALTH_TTL_SECONDS,
        )

    # ----- read path (api / inference) -----
    def latest_jpeg(self, camera_id: int, *,
                    prefer_overlay: bool = True) -> bytes | None:
        """Return the latest JPEG. When `prefer_overlay` is True (the
        default for the snapshot / Live View paths) we serve the
        annotated `vg:frame_overlay:{id}` frame when one is fresh —
        that's where the QueueDetector writes the numbered-box + flow-
        line overlay — falling back to the raw `vg:frame:{id}` the
        streamer publishes. Pass prefer_overlay=False for the raw frame."""
        if prefer_overlay:
            overlay = self.r.get(f"vg:frame_overlay:{camera_id}".encode())
            if overlay:
                return overlay
        return self.r.get(f"vg:frame:{camera_id}".encode())

    def latest_timestamped_jpeg(self, camera_id: int) -> tuple[float, bytes] | None:
        """Return the raw JPEG and its own timestamp for evidence capture."""
        jpeg, metadata = self.r.mget([
            f"vg:frame:{camera_id}", f"vg:frame-meta:{camera_id}",
        ])
        if not jpeg or not metadata:
            return None
        try:
            timestamp, digest = metadata.split(b":", 1)
            frame_at = float(timestamp)
        except (TypeError, ValueError):
            return None
        # An older streamer can still write JPEGs without updating metadata
        # during rollback. Verify the exact bytes before trusting the timestamp.
        if (not math.isfinite(frame_at) or frame_at <= 0
                or sha256(jpeg).hexdigest().encode() != digest):
            return None
        return frame_at, jpeg

    def health(self, camera_id: int) -> dict | None:
        raw = self.r.get(f"vg:health:{camera_id}")
        return json.loads(raw) if raw else None

    def latest_inference_frame(self, camera_id: int) -> tuple[float, bytes] | None:
        """Read the raw frame and its health timestamp in one Redis snapshot."""
        jpeg, raw_health = self.r.mget([
            f"vg:frame:{camera_id}", f"vg:health:{camera_id}",
        ])
        if not jpeg:
            return None
        timestamp = inference_frame_timestamp(raw_health, camera_id, now=time.time())
        return (timestamp, jpeg) if timestamp is not None else None

    def health_many(self, camera_ids: list[int]) -> dict[int, dict]:
        """Return valid camera health objects in one batch."""
        return {
            cid: health for cid, health in self.health_samples(camera_ids).items()
            if health is not None
        }

    def health_samples(self, camera_ids: list[int]) -> dict[int, dict | None]:
        """Read camera health in one batch, preserving invalid records as None."""
        if not camera_ids:
            return {}
        raws = self.r.mget([f"vg:health:{cid}" for cid in camera_ids])
        out: dict[int, dict | None] = {}
        for cid, raw in zip(camera_ids, raws):
            if raw is None:
                continue
            try:
                health = json.loads(raw)
            except (ValueError, TypeError):
                health = None
            out[cid] = health if isinstance(health, dict) else None
        return out

    def subscribe(self, camera_id: int):
        ps = self.r.pubsub()
        ps.subscribe(f"vg:pub:frames:{camera_id}")
        return ps
