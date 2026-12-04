import asyncio
import logging
from unittest.mock import Mock

import httpx
import pytest
from psycopg.errors import InsufficientPrivilege, UndefinedColumn
from sqlalchemy import create_engine, text
from sqlalchemy.exc import ProgrammingError

from streamer.streamer import main as streamer_main


def test_streamer_suppresses_httpx_request_urls(monkeypatch, caplog) -> None:
    client_log = logging.getLogger("httpx")
    caplog.set_level(logging.INFO, logger="httpx")
    caplog.set_level(logging.INFO)
    manager = Mock()

    def startup():
        transport = httpx.MockTransport(lambda request: httpx.Response(200))
        with httpx.Client(transport=transport) as client:
            client.get("https://camera.invalid/snapshot?token=synthetic-query-marker")
        client_log.warning("synthetic transport warning")
        streamer_main.log.warning("synthetic camera diagnostic")

    def interrupt():
        raise KeyboardInterrupt

    monkeypatch.setattr(streamer_main, "_run_migrations", startup)
    monkeypatch.setattr(streamer_main, "StreamManager", lambda: manager)
    monkeypatch.setattr(streamer_main, "desired_specs", interrupt)

    streamer_main.main()

    assert "synthetic-query-marker" not in caplog.text
    assert "synthetic transport warning" in caplog.text
    assert "synthetic camera diagnostic" in caplog.text
    manager.stop_all.assert_called_once()


def test_snapshot_url_keeps_credentials_out_of_httpx_request_url():
    url = streamer_main._snapshot_url_for(
        "camera.example.invalid",
        8080,
        3,
        None,
    )

    assert url == (
        "http://camera.example.invalid:8080/cgi-bin/snapshot.cgi?channel=3"
    )
    assert "@" not in url


def test_effective_fps_caps_gpu_tuned_camera_on_cpu(monkeypatch) -> None:
    monkeypatch.setattr(streamer_main, "STREAMER_MAX_FPS", 3)

    assert streamer_main._effective_fps(5) == 3
    assert streamer_main._effective_fps(1) == 1
    assert streamer_main._effective_fps(None) >= 1


def test_saved_dahua_mainstream_is_rewritten_to_substream(monkeypatch) -> None:
    monkeypatch.setattr(streamer_main, "PREFER_SUBSTREAM_OVERRIDES", True)

    assert streamer_main._prefer_substream_override(
        "rtsp://operator:secret@example.test/cam/realmonitor?channel=4&subtype=0",
        "dahua",
    ) == (
        "rtsp://operator:secret@example.test/cam/realmonitor?channel=4&subtype=1"
    )


def test_saved_hikvision_mainstream_is_rewritten_to_substream(monkeypatch) -> None:
    monkeypatch.setattr(streamer_main, "PREFER_SUBSTREAM_OVERRIDES", True)

    assert streamer_main._prefer_substream_override(
        "rtsp://operator:secret@example.test/Streaming/Channels/1201",
        "hikvision",
    ) == "rtsp://operator:secret@example.test/Streaming/Channels/1202"


def test_unknown_override_shape_is_preserved(monkeypatch) -> None:
    monkeypatch.setattr(streamer_main, "PREFER_SUBSTREAM_OVERRIDES", True)
    url = "rtsp://example.test/custom/main"

    assert streamer_main._prefer_substream_override(url, "generic") == url


def test_camera_query_excludes_soft_deleted_cameras_even_when_ai_enabled(monkeypatch):
    monkeypatch.setattr(streamer_main, "SHARD_COUNT", 2)
    monkeypatch.setattr(streamer_main, "SHARD_INDEX", 1)
    columns = [column for column in streamer_main._CAMERA_COLUMNS if column != "is_deleted"]
    engine = create_engine("sqlite://")
    with engine.begin() as db:
        db.execute(text(f"CREATE TABLE cameras ({', '.join(columns)}, is_deleted BOOLEAN)"))
        db.execute(text(
            "INSERT INTO cameras (id, ai_enabled, is_deleted) VALUES "
            "(1, true, false), (3, true, true), (5, false, false), (7, false, true), "
            "(8, true, false)"
        ))

        assert [row["id"] for row in streamer_main._query_active_cameras(db)] == [1]


def test_camera_query_supports_legacy_schema_without_soft_delete(monkeypatch):
    monkeypatch.setattr(streamer_main, "SHARD_COUNT", 1)
    monkeypatch.setattr(streamer_main, "SHARD_INDEX", 0)
    db = Mock()
    result = Mock()
    result.mappings.return_value.all.return_value = [{"id": 1, "ai_enabled": True}]
    missing = UndefinedColumn('column "is_deleted" does not exist')
    db.execute.side_effect = [ProgrammingError(None, None, missing), result]

    assert streamer_main._query_active_cameras(db) == [{"id": 1, "ai_enabled": True}]

    first, second = [str(call.args[0]) for call in db.execute.call_args_list]
    assert "is_deleted" in first
    assert "is_deleted" not in second
    assert "WHERE ai_enabled = true" in second
    db.rollback.assert_called_once_with()


def test_camera_query_does_not_skip_soft_delete_filter_on_permission_error():
    db = Mock()
    denied = InsufficientPrivilege('permission denied for column "is_deleted"')
    db.execute.side_effect = ProgrammingError(None, None, denied)

    with pytest.raises(ProgrammingError):
        streamer_main._query_active_cameras(db)

    db.execute.assert_called_once()


class _HealthBuffer:
    def __init__(self):
        self.updates = []

    def update_health(self, camera_id, *, fps, error):
        self.updates.append({"camera_id": camera_id, "fps": fps,
                             "error": error})


def test_failed_tcp_preflight_is_visible_in_camera_health(monkeypatch) -> None:
    health = _HealthBuffer()

    async def unreachable(_specs):
        return {262: False}

    monkeypatch.setattr(streamer_main, "_health_buffer", health)
    monkeypatch.setattr(streamer_main, "_async_check_all", unreachable)
    monkeypatch.setattr(streamer_main, "RETRY_UNREACHABLE_SECONDS", 300)
    streamer_main._reachable_cache.clear()
    spec = streamer_main.CameraSpec(
        camera_id=262,
        rtsp_url="rtsp://operator:secret@camera.example.invalid:554/live",
    )

    assert streamer_main._filter_reachable([spec]) == []
    assert health.updates == [{
        "camera_id": 262,
        "fps": 0,
        "error": (
            "TCP preflight failed: camera.example.invalid:554 unreachable; "
            "retrying in 300s"
        ),
    }]


@pytest.mark.parametrize(("snapshot_url", "expected_endpoint"), [
    ("http://snapshot.invalid/capture", ("snapshot.invalid", 80)),
    ("https://snapshot.invalid/capture", ("snapshot.invalid", 443)),
    ("https://snapshot.invalid:8443/capture", ("snapshot.invalid", 8443)),
    ("http://[2001:db8::10]/capture", ("2001:db8::10", 80)),
    ("http://snapshot.invalid:0/capture", None),
    ("rtsp://snapshot.invalid:554/capture", None),
    ("/capture", None),
    ("", None),
])
def test_snapshot_preflight_uses_the_url_that_the_worker_polls(
    monkeypatch, snapshot_url, expected_endpoint,
):
    spec = streamer_main.CameraSpec(
        camera_id=7, rtsp_url="rtsp://other.invalid:554/stream",
        transport="http_snapshot", snapshot_url=snapshot_url,
    )
    attempts = []
    health = _HealthBuffer()

    async def probe(host, port, _timeout):
        attempts.append((host, port))
        return (host, port) == expected_endpoint

    monkeypatch.setattr(streamer_main, "_tcp_open", probe)
    monkeypatch.setattr(streamer_main, "_health_buffer", health)
    monkeypatch.setattr(streamer_main, "_reachable_cache", {})

    eligible = streamer_main._filter_reachable([spec])

    if expected_endpoint is None:
        assert eligible == []
        assert attempts == []
        assert "invalid stream endpoint" in health.updates[0]["error"]
    else:
        assert eligible == [spec]
        assert attempts == [expected_endpoint]
        assert health.updates == []


def test_reachability_cache_retries_failures_before_healthy_endpoints(
    monkeypatch,
) -> None:
    monkeypatch.setattr(streamer_main, "RETRY_UNREACHABLE_SECONDS", 30)
    monkeypatch.setattr(streamer_main, "RECHECK_REACHABLE_SECONDS", 300)

    assert streamer_main._reachability_cache_ttl(False) == 30
    assert streamer_main._reachability_cache_ttl(True) == 300


def test_health_write_failure_does_not_block_reconciliation(monkeypatch) -> None:
    class BrokenHealthBuffer:
        def update_health(self, *_args, **_kwargs):
            raise RuntimeError("redis unavailable")

    async def unreachable(_specs):
        return {262: False}

    monkeypatch.setattr(streamer_main, "_health_buffer", BrokenHealthBuffer())
    monkeypatch.setattr(streamer_main, "_async_check_all", unreachable)
    streamer_main._reachable_cache.clear()

    assert streamer_main._filter_reachable([
        streamer_main.CameraSpec(
            camera_id=262,
            rtsp_url="rtsp://camera.example.invalid:554/live",
        ),
    ]) == []


def test_endpoint_change_invalidates_negative_reachability_cache(monkeypatch) -> None:
    calls = []

    async def check(specs):
        calls.append([streamer_main._spec_probe_endpoint(spec) for spec in specs])
        return {spec.camera_id: False for spec in specs}

    monkeypatch.setattr(streamer_main, "_async_check_all", check)
    streamer_main._reachable_cache.clear()
    old = streamer_main.CameraSpec(
        camera_id=163, rtsp_url="rtsp://camera.example.invalid:554/live",
    )
    corrected = streamer_main.CameraSpec(
        camera_id=163, rtsp_url="rtsp://camera.example.invalid:8080/live",
    )

    assert streamer_main._filter_reachable([old]) == []
    assert streamer_main._filter_reachable([corrected]) == []
    assert calls == [
        [("camera.example.invalid", 554)],
        [("camera.example.invalid", 8080)],
    ]


@pytest.mark.parametrize(("alive", "endpoint_changed", "retained"), [
    (True, False, True),
    (False, False, False),
    (True, True, False),
])
def test_preflight_preserves_existing_worker_only_for_unchanged_live_specs(
    monkeypatch, alive, endpoint_changed, retained,
):
    original = streamer_main.CameraSpec(
        camera_id=42, rtsp_url="rtsp://camera.example.invalid:554/live",
    )
    desired = streamer_main.CameraSpec(
        camera_id=42,
        rtsp_url="rtsp://camera.example.invalid:8554/live" if endpoint_changed else original.rtsp_url,
    )
    manager = streamer_main.StreamManager(buffer=object())
    worker = Mock()
    worker.is_alive.return_value = alive

    def stop():
        worker.is_alive.return_value = False

    worker.stop.side_effect = stop
    manager.specs[original.camera_id] = original
    manager.workers[original.camera_id] = worker
    probed = []

    async def failed_probe(specs):
        probed.extend(specs)
        return {spec.camera_id: False for spec in specs}

    health = _HealthBuffer()
    monkeypatch.setattr(streamer_main, "_health_buffer", health)
    monkeypatch.setattr(streamer_main, "_reachable_cache", {})
    monkeypatch.setattr(streamer_main, "_async_check_all", failed_probe)

    eligible = streamer_main._filter_reachable([desired], manager=manager)
    manager.reconcile(eligible)

    if retained:
        assert eligible == [original]
        assert manager.workers[original.camera_id] is worker
        assert probed == []
        assert health.updates == []
        worker.stop.assert_not_called()
    else:
        assert eligible == []
        assert probed == [desired]
        assert len(health.updates) == 1
        assert original.camera_id not in manager.workers
        worker.stop.assert_called_once()


@pytest.mark.parametrize("cached", [False, True])
@pytest.mark.parametrize("transport", ["rtsp", "http_snapshot"])
def test_invalid_endpoint_does_not_abort_other_camera_preflights(
    monkeypatch, caplog, cached, transport,
):
    invalid_url = "rtsp://operator:synthetic-private@broken.invalid:bad-port/live"
    bad = streamer_main.CameraSpec(
        camera_id=1,
        rtsp_url=invalid_url if transport == "rtsp" else "rtsp://broken.invalid:554/live",
        transport=transport,
        snapshot_url=invalid_url.replace("rtsp://", "http://") if transport == "http_snapshot" else "",
    )
    good = streamer_main.CameraSpec(2, "rtsp://camera.invalid:554/live")
    health = _HealthBuffer()
    attempts = []
    cache = {1: (1000.0, True, ("broken.invalid", 554))} if cached else {}
    monkeypatch.setattr(streamer_main, "_health_buffer", health)
    monkeypatch.setattr(streamer_main, "_reachable_cache", cache)
    monkeypatch.setattr(streamer_main.time, "time", lambda: 1001.0)

    async def check(host, port, _timeout):
        attempts.append((host, port))
        return True

    monkeypatch.setattr(streamer_main, "_tcp_open", check)

    assert streamer_main._filter_reachable([bad, good]) == [good]
    assert attempts == [("camera.invalid", 554)]
    assert cache[1] == (1001.0, False, None)
    assert len(health.updates) == 1
    error = health.updates[0]["error"]
    assert health.updates[0]["camera_id"] == 1
    assert "invalid stream endpoint" in error
    assert "synthetic-private" not in error
    assert "synthetic-private" not in caplog.text

    fixed = streamer_main.CameraSpec(1, "rtsp://fixed.invalid:554/live")
    assert streamer_main._filter_reachable([fixed, good]) == [good, fixed]
    assert attempts == [("camera.invalid", 554), ("fixed.invalid", 554)]


def test_invalid_endpoint_is_not_admitted_by_batch_probe_fallback(monkeypatch):
    bad = streamer_main.CameraSpec(1, "rtsp://broken.invalid:70000/live")
    good = streamer_main.CameraSpec(2, "rtsp://camera.invalid:554/live")
    monkeypatch.setattr(streamer_main, "_health_buffer", _HealthBuffer())
    monkeypatch.setattr(streamer_main, "_reachable_cache", {})

    probed = []

    async def broken_probe(specs):
        probed.extend(specs)
        raise RuntimeError("synthetic probe infrastructure failure")

    monkeypatch.setattr(streamer_main, "_async_check_all", broken_probe)

    assert streamer_main._filter_reachable([bad, good]) == [good]
    assert probed == [good]


def test_tcp_preflight_checks_each_unique_endpoint_once(monkeypatch):
    spec = streamer_main.CameraSpec
    cameras = [
        spec(camera_id=1, rtsp_url="rtsp://nvr.example.invalid:554/channel/1"),
        spec(camera_id=2, rtsp_url="rtsp://nvr.example.invalid:554/channel/2"),
        spec(camera_id=3, rtsp_url="", transport="http_snapshot",
             snapshot_url="http://nvr.example.invalid:8080/snapshot?channel=1"),
        spec(camera_id=4, rtsp_url="rtsp://other.example.invalid:554/channel/1"),
        spec(camera_id=5, rtsp_url=""),
        spec(camera_id=6, rtsp_url="", transport="http_snapshot",
             snapshot_url="http://nvr.example.invalid:8080/snapshot?channel=2"),
    ]
    attempts = []

    async def check(host, port, timeout):
        assert timeout == streamer_main.TCP_CHECK_TIMEOUT_SECONDS
        attempts.append((host, port))
        return port == 554

    monkeypatch.setattr(streamer_main, "_tcp_open", check)

    assert asyncio.run(streamer_main._async_check_all(cameras)) == {
        1: True, 2: True, 3: False, 4: True, 5: False, 6: False,
    }
    assert sorted(attempts) == [
        ("nvr.example.invalid", 554),
        ("nvr.example.invalid", 8080),
        ("other.example.invalid", 554),
    ]
