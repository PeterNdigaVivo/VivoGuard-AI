from io import BytesIO
from unittest.mock import Mock

import httpx
import pytest
from PIL import Image
from redis.exceptions import ConnectionError as RedisConnectionError

from app.stream.auto_transport import _try_snapshot
from app.stream.http_snapshot_worker import HttpSnapshotWorker


JPEG = b"\xff\xd8\xffsynthetic\xff\xd9"
DIGEST_CHALLENGE = 'Digest realm="synthetic", nonce="test-nonce", qop="auth"'


@pytest.mark.parametrize(("fallback_status", "fallback_body", "error"), [
    (403, b"rejected", "HTTP 403"),
    (200, b"<html>login</html>", "response not a JPEG"),
    (200, JPEG[:-2], "incomplete JPEG response"),
])
def test_failed_basic_fallback_does_not_block_later_digest_recovery(
    fallback_status, fallback_body, error,
):
    schemes = []
    digest_ready = False

    def endpoint(request):
        scheme = request.headers.get("Authorization", "").partition(" ")[0]
        schemes.append(scheme)
        if scheme == "Digest" and digest_ready:
            return httpx.Response(200, content=JPEG)
        if scheme == "Basic":
            return httpx.Response(fallback_status, content=fallback_body)
        return httpx.Response(401, headers={"WWW-Authenticate": DIGEST_CHALLENGE})

    worker = HttpSnapshotWorker(
        7, "https://camera.invalid/snapshot",
        username="test-user", password="test-password", buffer=Mock(),
    )
    with httpx.Client(transport=httpx.MockTransport(endpoint)) as client:
        worker._client = client
        with pytest.raises(RuntimeError, match=error):
            worker._get_jpeg()
        digest_ready = True
        assert worker._get_jpeg() == JPEG

    assert schemes == ["", "Digest", "Basic", "Digest"]


def test_successful_basic_fallback_is_reused_on_next_snapshot():
    schemes = []

    def endpoint(request):
        scheme = request.headers.get("Authorization", "").partition(" ")[0]
        schemes.append(scheme)
        if scheme == "Basic":
            return httpx.Response(200, content=JPEG)
        return httpx.Response(401, headers={"WWW-Authenticate": 'Basic realm="synthetic"'})

    worker = HttpSnapshotWorker(
        8, "https://camera.invalid/snapshot",
        username="test-user", password="test-password", buffer=Mock(),
    )
    with httpx.Client(transport=httpx.MockTransport(endpoint)) as client:
        worker._client = client
        assert worker._get_jpeg() == JPEG
        assert worker._get_jpeg() == JPEG

    assert schemes == ["", "Basic", "Basic"]


@pytest.mark.parametrize("consumer", ["worker", "probe"])
@pytest.mark.parametrize(("initial", "redirect", "allowed"), [
    ("https://camera.invalid/snapshot", "/capture", True),
    ("http://camera.invalid/snapshot", "https://camera.invalid/capture", True),
    ("https://camera.invalid/snapshot", "https://other.invalid/capture", False),
    ("https://camera.invalid/snapshot", "http://camera.invalid/capture", False),
    ("https://camera.invalid/snapshot", "https://camera.invalid:8443/capture", False),
    ("https://camera.invalid/snapshot", "https://synthetic@camera.invalid/capture", False),
])
def test_snapshot_clients_keep_redirects_on_the_camera_endpoint(
    monkeypatch, consumer, initial, redirect, allowed,
):
    requests = []

    def endpoint(request):
        requests.append(request.url)
        if len(requests) == 1:
            return httpx.Response(302, headers={"Location": redirect})
        return httpx.Response(200, content=JPEG)

    client_type = httpx.Client
    monkeypatch.setattr(
        httpx, "Client",
        lambda **kwargs: client_type(transport=httpx.MockTransport(endpoint), **kwargs),
    )
    if consumer == "probe":
        result, reason = _try_snapshot(initial, "test-user", "test-password")
        assert result is allowed
        if not allowed:
            assert "Unsafe snapshot redirect" in reason
            assert "synthetic" not in reason
    else:
        worker = HttpSnapshotWorker(
            9, initial, username="test-user", password="test-password", buffer=Mock(),
        )
        try:
            if allowed:
                assert worker._get_jpeg() == JPEG
            else:
                with pytest.raises(RuntimeError, match="Unsafe snapshot redirect"):
                    worker._get_jpeg()
        finally:
            worker.stop()

    assert len(requests) == (2 if allowed else 1)
    assert all(request.host == "camera.invalid" for request in requests)


def test_snapshot_retries_incomplete_jpeg_without_publishing_it(monkeypatch, caplog):
    buffer = Mock()
    worker = HttpSnapshotWorker(9, "https://camera.invalid/snapshot", buffer=buffer)
    padded_jpeg = JPEG + b"\x00 \r\n"
    responses = iter([JPEG[:-2], padded_jpeg])

    def endpoint(_request):
        return httpx.Response(200, content=next(responses))

    def finish_after_frame(*_args):
        worker._stop_event.set()

    buffer.push_frame.side_effect = finish_after_frame
    monkeypatch.setattr(worker.backoff, "fail", lambda: 0)
    with httpx.Client(transport=httpx.MockTransport(endpoint)) as client:
        worker._client = client
        worker.run()

    buffer.push_frame.assert_called_once_with(9, padded_jpeg)
    buffer.update_health.assert_any_call(9, fps=0, error="HTTP snapshot: incomplete JPEG response")
    assert "synthetic" not in caplog.text


def test_snapshot_accepts_decodable_jpeg_with_camera_trailer():
    with BytesIO() as stream:
        Image.new("RGB", (8, 8)).save(stream, "JPEG")
        framed = stream.getvalue() + b"camera trailer"
    worker = HttpSnapshotWorker(9, "https://camera.invalid/snapshot", buffer=Mock())

    transport = httpx.MockTransport(lambda _request: httpx.Response(200, content=framed))
    with httpx.Client(transport=transport) as client:
        worker._client = client
        assert worker._get_jpeg() == framed


def test_snapshot_rejects_embedded_marker_without_decodable_image():
    frame = JPEG + b"incomplete image"
    worker = HttpSnapshotWorker(9, "https://camera.invalid/snapshot", buffer=Mock())
    transport = httpx.MockTransport(lambda _request: httpx.Response(200, content=frame))

    with httpx.Client(transport=transport) as client:
        worker._client = client
        with pytest.raises(RuntimeError, match="incomplete JPEG response"):
            worker._get_jpeg()

@pytest.mark.parametrize("status", [400, 403])
def test_http_error_body_stays_out_of_camera_diagnostics(status, caplog):
    buffer = Mock()
    worker = HttpSnapshotWorker(9, "https://camera.invalid/snapshot", buffer=buffer)
    body = "synthetic-session-detail"

    def stop_after_error(_camera_id, *, fps, error=None):
        if error and error.startswith("HTTP snapshot:"):
            worker._stop_event.set()

    buffer.update_health.side_effect = stop_after_error
    transport = httpx.MockTransport(lambda _request: httpx.Response(status, text=body))
    with httpx.Client(transport=transport) as client:
        worker._client = client
        worker.run()

    assert f"HTTP snapshot failed: HTTP {status}" in caplog.text
    assert body not in caplog.text
    buffer.update_health.assert_called_with(9, fps=0, error=f"HTTP snapshot: HTTP {status}")


@pytest.mark.parametrize("timeout", [httpx.ConnectTimeout, httpx.ReadTimeout])
def test_http_timeout_reports_phase_without_exception_details(timeout, caplog):
    buffer = Mock()
    worker = HttpSnapshotWorker(9, "https://camera.invalid/snapshot", buffer=buffer)
    private_detail = "synthetic-network-detail"

    def stop_after_error(_camera_id, *, fps, error=None):
        if error and error.startswith("HTTP snapshot:"):
            worker._stop_event.set()

    def endpoint(request):
        raise timeout(private_detail, request=request)

    buffer.update_health.side_effect = stop_after_error
    with httpx.Client(transport=httpx.MockTransport(endpoint)) as client:
        worker._client = client
        worker.run()

    error = f"{timeout.__name__}: timed out"
    assert f"HTTP snapshot failed: {error}" in caplog.text
    assert private_detail not in caplog.text
    buffer.update_health.assert_called_with(9, fps=0, error=f"HTTP snapshot: {error}")


@pytest.mark.parametrize(
    ("delay", "position", "expected"), [(5, 0.625, 6.25), (299, 1, 300), (300, 0, 298), (300, 1, 300)],
)
def test_snapshot_retries_are_spread_within_the_backoff_limit(monkeypatch, delay, position, expected):
    clock = [100.0]
    waits = []
    worker = HttpSnapshotWorker(10, "https://camera.invalid/snapshot", buffer=Mock())
    worker.backoff.current = delay
    worker.backoff.maximum = 300
    attempts = []

    def get_jpeg():
        attempts.append(clock[0])
        if len(attempts) == 2:
            worker.stop()
        raise httpx.ReadTimeout("synthetic timeout")

    def wait(seconds):
        waits.append(seconds)
        clock[0] += seconds
        return worker._stop_event.is_set()

    monkeypatch.setattr(
        "app.stream.http_snapshot_worker.time",
        Mock(time=lambda: clock[0], monotonic=lambda: clock[0]),
    )
    monkeypatch.setattr("random.uniform", lambda low, high: low + (high - low) * position)
    monkeypatch.setattr(worker, "_get_jpeg", get_jpeg)
    monkeypatch.setattr(worker._stop_event, "wait", wait)

    worker.run()

    assert attempts == [100.0, 100.0 + expected]
    assert sum(waits) == expected
    assert all(0 < wait <= 5 for wait in waits)


@pytest.mark.parametrize("outcome", ["frame", "timeout"])
def test_stopped_snapshot_worker_discards_in_flight_result(outcome):
    buffer = Mock()
    worker = HttpSnapshotWorker(11, "https://camera.invalid/snapshot", buffer=buffer)

    def endpoint(request):
        worker.stop()
        if outcome == "timeout":
            raise httpx.ReadTimeout("synthetic timeout", request=request)
        return httpx.Response(200, content=JPEG)

    with httpx.Client(transport=httpx.MockTransport(endpoint)) as client:
        worker._client = client
        worker.run()
        assert client.is_closed

    buffer.push_frame.assert_not_called()
    buffer.update_health.assert_called_once_with(11, fps=0, error="Starting HTTP snapshot poller…")


def test_snapshot_keeps_polling_after_redis_errors(monkeypatch):
    buffer = Mock()
    buffer.push_frame.side_effect = [RedisConnectionError("frame write failed"), None, None]
    buffer.update_health.side_effect = [
        RedisConnectionError("startup status failed"),
        RedisConnectionError("FPS status failed"),
        None,
    ]
    worker = HttpSnapshotWorker(11, "https://camera.invalid/snapshot", buffer=buffer)
    client = Mock()
    client.get.return_value = httpx.Response(200, content=JPEG)
    worker._client = client
    wait = Mock(side_effect=[False, False, True])
    camera_backoff = Mock()
    monkeypatch.setattr(worker._stop_event, "wait", wait)
    monkeypatch.setattr(worker.backoff, "fail", camera_backoff)
    monkeypatch.setattr(
        "app.stream.http_snapshot_worker.time",
        Mock(time=Mock(side_effect=[100.0, 106.0, 112.0])),
    )

    worker.run()

    assert client.get.call_count == 3
    assert [call.args for call in wait.call_args_list] == [(0.5,)] * 3
    assert buffer.push_frame.call_count == 3
    buffer.update_health.assert_called_with(11, fps=1 / 6, error=None)
    camera_backoff.assert_not_called()
    client.close.assert_called_once_with()


def test_snapshot_retries_a_camera_error_when_redis_health_is_unavailable(monkeypatch):
    buffer = Mock()
    buffer.update_health.side_effect = RedisConnectionError("status write failed")
    worker = HttpSnapshotWorker(11, "https://camera.invalid/snapshot", buffer=buffer)
    fetch = Mock(side_effect=[httpx.ReadTimeout("synthetic camera timeout"), JPEG])
    monkeypatch.setattr(worker, "_get_jpeg", fetch)
    monkeypatch.setattr(worker.backoff, "fail", lambda: 5)
    clock = [100.0]
    waits = []

    def wait(seconds):
        waits.append(seconds)
        clock[0] += seconds
        return seconds == 0.5

    monkeypatch.setattr(worker._stop_event, "wait", wait)
    monkeypatch.setattr(
        "app.stream.http_snapshot_worker.time",
        Mock(time=lambda: clock[0], monotonic=lambda: clock[0]),
    )

    worker.run()

    assert fetch.call_count == 2
    assert waits == [5, 0.5]
    buffer.push_frame.assert_called_once_with(11, JPEG)


def test_snapshot_worker_closes_client_when_polling_exits(monkeypatch):
    buffer = Mock()
    worker = HttpSnapshotWorker(11, "https://camera.invalid/snapshot", buffer=buffer)
    client = Mock()
    client.get.return_value = httpx.Response(200, content=JPEG)
    monkeypatch.setattr("app.stream.http_snapshot_worker.httpx.Client", lambda **_kwargs: client)

    def finish_after_poll(*_args):
        worker._stop_event.set()

    buffer.push_frame.side_effect = finish_after_poll
    worker.run()

    buffer.push_frame.assert_called_once_with(11, JPEG)
    client.close.assert_called_once_with()
    assert worker._client is None
