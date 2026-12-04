import json
import os
from contextlib import nullcontext
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
import redis

from app.stream import frame_buffer


def test_health_update_sends_only_status_fields_in_one_redis_operation(monkeypatch):
    redis_client = Mock()
    monkeypatch.setattr(frame_buffer, "time", SimpleNamespace(time=lambda: 100.0))

    frame_buffer.FrameBuffer(redis_client).update_health(7, fps=1.234)

    (_, key_count, key, camera_id, raw_patch, ttl), kwargs = redis_client.eval.call_args
    assert not kwargs
    assert (key_count, key, camera_id, ttl) == (1, "vg:health:7", 7, frame_buffer.HEALTH_TTL_SECONDS)
    assert json.loads(raw_patch) == {"fps": 1.23, "last_health_at": 100.0, "error": None}
    redis_client.get.assert_not_called()
    redis_client.set.assert_not_called()


def test_frame_and_its_metadata_are_written_in_one_transaction(monkeypatch):
    redis_client = Mock()
    pipeline = Mock()
    redis_client.pipeline.return_value = nullcontext(pipeline)
    monkeypatch.setattr(frame_buffer, "time", SimpleNamespace(time=lambda: 100.0))
    jpeg = b"synthetic JPEG"

    frame_buffer.FrameBuffer(redis_client).push_frame(7, jpeg, ttl=19)

    redis_client.pipeline.assert_called_once_with(transaction=True)
    assert pipeline.mock_calls == [
        call.set("vg:frame:7", jpeg, ex=19),
        call.set("vg:frame-meta:7", f"100.0:{sha256(jpeg).hexdigest()}", ex=19),
        call.eval(
            frame_buffer._MERGE_HEALTH_LUA, 1, "vg:health:7",
            7, '{"last_frame_at": 100.0}', frame_buffer.HEALTH_TTL_SECONDS,
        ),
        call.execute(),
    ]
    redis_client.publish.assert_called_once_with("vg:pub:frames:7", jpeg)
    redis_client.set.assert_not_called()
    redis_client.eval.assert_not_called()


@pytest.mark.parametrize(("jpeg", "timestamp", "metadata_present", "available"), [
    (b"original JPEG", b"100.0", True, True),
    (b"later legacy JPEG", b"100.0", True, False),
    (b"original JPEG", b"100.0", False, False),
    (b"original JPEG", b"NaN", True, False),
    (b"original JPEG", b"bad value", True, False),
    (b"original JPEG", b"0", True, False),
    (None, b"100.0", True, False),
])
def test_timestamped_read_requires_matching_frame_metadata(
    jpeg, timestamp, metadata_present, available,
):
    redis_client = Mock()
    metadata = timestamp + b":" + sha256(b"original JPEG").hexdigest().encode()
    redis_client.mget.return_value = [jpeg, metadata if metadata_present else None]

    result = frame_buffer.FrameBuffer(redis_client).latest_timestamped_jpeg(7)

    assert result == ((100.0, jpeg) if available else None)
    redis_client.mget.assert_called_once_with(["vg:frame:7", "vg:frame-meta:7"])
    redis_client.get.assert_not_called()


@pytest.mark.parametrize("invalid", [
    None, b"[]", b"{broken", b'{"last_frame_at":true}',
    b'{"last_frame_at":"NaN"}', b'{"last_frame_at":"Infinity"}',
    b'{"last_frame_at":"unknown"}', b'{"last_frame_at":0}',
    b'{"last_frame_at":101}', b'{"last_frame_at":69}',
    b'{"camera_id":8,"last_frame_at":99}',
    b'{"camera_id":"7","last_frame_at":99}',
    b'{"camera_id":true,"last_frame_at":99}',
])
def test_inference_timestamp_rejects_invalid_health_and_recovers(monkeypatch, invalid):
    redis_client = Mock()
    jpeg = b"synthetic raw JPEG"
    redis_client.mget.side_effect = [
        [jpeg, invalid], [jpeg, b'{"last_frame_at":"98.5"}'],
    ]
    monkeypatch.setattr(frame_buffer, "time", SimpleNamespace(time=lambda: 100.0))
    buffer = frame_buffer.FrameBuffer(redis_client)

    assert buffer.latest_inference_frame(7) is None
    assert buffer.latest_inference_frame(7) == (98.5, jpeg)
    assert redis_client.mget.call_args_list == [call(["vg:frame:7", "vg:health:7"])] * 2
    redis_client.get.assert_not_called()


def test_inference_accepts_current_metadata_from_that_camera(monkeypatch):
    redis_client = Mock()
    jpeg = b"synthetic raw JPEG"
    redis_client.mget.return_value = [jpeg, b'{"camera_id":7,"last_frame_at":70}']
    monkeypatch.setattr(frame_buffer, "time", SimpleNamespace(time=lambda: 100.0))

    assert frame_buffer.FrameBuffer(redis_client).latest_inference_frame(7) == (70.0, jpeg)


def test_health_many_skips_non_object_rows_and_keeps_camera_ids_aligned():
    redis_client = Mock()
    redis_client.mget.return_value = [
        b'{"last_frame_at": 98.5}', b'[1]', b'true', b'"unknown"', b'42',
        b'null', b'{bad', b'\xff', None, b'{}', b'{"fps": 2}',
    ]
    camera_ids = list(range(21, 32))

    assert frame_buffer.FrameBuffer(redis_client).health_many(camera_ids) == {
        21: {"last_frame_at": 98.5}, 30: {}, 31: {"fps": 2},
    }
    redis_client.mget.assert_called_once_with([f"vg:health:{cid}" for cid in camera_ids])


def test_health_samples_preserve_invalid_rows_without_fabricating_missing_records():
    redis_client = Mock()
    redis_client.mget.return_value = [
        None, b"{}", b"", b'{"last_frame_at": 98.5}', b"null", b"[]", b"{bad", b"\xff",
    ]
    camera_ids = list(range(1, 9))

    samples = frame_buffer.FrameBuffer(redis_client).health_samples(camera_ids)

    assert samples == {
        2: {}, 3: None, 4: {"last_frame_at": 98.5},
        5: None, 6: None, 7: None, 8: None,
    }
    redis_client.mget.assert_called_once_with([f"vg:health:{cid}" for cid in camera_ids])


@pytest.fixture
def isolated_redis():
    socket = os.environ.get("VG_FRAME_BUFFER_TEST_SOCKET")
    if not socket:
        pytest.skip("isolated Redis test socket not configured")
    with redis.Redis(unix_socket_path=socket) as client:
        yield client


def test_status_update_preserves_frame_published_during_update(isolated_redis, monkeypatch):
    camera_id = 907
    health_key = f"vg:health:{camera_id}"
    isolated_redis.set(health_key, json.dumps({
        "camera_id": camera_id, "last_frame_at": 50.0, "fps": 0.5, "error": "old status",
    }))
    clock = SimpleNamespace(now=90.0)
    monkeypatch.setattr(frame_buffer, "time", SimpleNamespace(time=lambda: clock.now))
    writer = frame_buffer.FrameBuffer(isolated_redis)
    reader = Mock(wraps=isolated_redis)

    def publish_new_frame():
        clock.now = 100.0
        writer.push_frame(camera_id, b"synthetic-jpeg")

    def legacy_read(key):
        raw = isolated_redis.get(key)
        publish_new_frame()
        return raw

    def atomic_merge(*args):
        publish_new_frame()
        return isolated_redis.eval(*args)

    # Insert a frame after a client-side read, or just before an atomic merge.
    reader.get.side_effect = legacy_read
    reader.eval.side_effect = atomic_merge
    frame_buffer.FrameBuffer(reader).update_health(camera_id, fps=1.2)

    assert writer.health(camera_id) == {
        "camera_id": camera_id,
        "last_frame_at": 100.0,
        "last_health_at": 90.0,
        "fps": 1.2,
        "error": None,
    }
    assert writer.latest_jpeg(camera_id, prefer_overlay=False) == b"synthetic-jpeg"
    assert writer.latest_timestamped_jpeg(camera_id) == (100.0, b"synthetic-jpeg")
    assert writer.latest_inference_frame(camera_id) == (100.0, b"synthetic-jpeg")
    assert 0 < isolated_redis.ttl(health_key) <= frame_buffer.HEALTH_TTL_SECONDS


@pytest.mark.parametrize("legacy_health", [b"[]", b"null", b"{broken"])
def test_status_only_repairs_invalid_health_without_claiming_frame(
    isolated_redis, monkeypatch, legacy_health,
):
    camera_id = 908
    isolated_redis.set(f"vg:health:{camera_id}", legacy_health)
    monkeypatch.setattr(frame_buffer, "time", SimpleNamespace(time=lambda: 90.0))
    writer = frame_buffer.FrameBuffer(isolated_redis)

    writer.update_health(camera_id, fps=0.0, error="synthetic offline")

    assert writer.health(camera_id) == {
        "camera_id": camera_id, "last_health_at": 90.0, "fps": 0.0, "error": "synthetic offline",
    }
