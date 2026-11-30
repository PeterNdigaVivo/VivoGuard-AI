"""Stream manager worker lifecycle regressions."""
from unittest.mock import Mock

import pytest

from app.stream.ffmpeg_worker import FFmpegWorker
from app.stream.http_snapshot_worker import HttpSnapshotWorker
from app.stream.manager import CameraSpec, StreamManager


@pytest.mark.parametrize(
    ("transport", "worker_class"),
    [("rtsp", FFmpegWorker), ("http_snapshot", HttpSnapshotWorker)],
)
def test_reconcile_replaces_finished_worker(monkeypatch, transport, worker_class):
    monkeypatch.setattr(worker_class, "run", lambda self: None)
    manager = StreamManager(buffer=object())
    spec = CameraSpec(
        camera_id=1, rtsp_url="rtsp://example.test/stream",
        transport=transport, snapshot_url="http://example.test/snapshot",
    )

    try:
        manager.reconcile([spec])
        finished = manager.workers[spec.camera_id]
        assert isinstance(finished, worker_class)
        finished.join(timeout=2)
        assert not finished.is_alive()

        manager.reconcile([spec])
        replacement = manager.workers[spec.camera_id]
        assert isinstance(replacement, worker_class)
        assert replacement is not finished
        replacement.join(timeout=2)
        assert not replacement.is_alive()
    finally:
        manager.stop_all()


@pytest.mark.parametrize("failure_stage", ["construct", "start"])
@pytest.mark.parametrize("health_unavailable", [False, True])
def test_reconcile_starts_other_workers_after_one_startup_error(
    monkeypatch, caplog, failure_stage, health_unavailable,
):
    buffer = Mock()
    if health_unavailable:
        buffer.update_health.side_effect = OSError("synthetic Redis diagnostic")
    manager = StreamManager(buffer=buffer)
    failed = CameraSpec(1, "rtsp://failed.invalid/stream")
    healthy = CameraSpec(2, "rtsp://healthy.invalid/stream")
    error = RuntimeError("synthetic private startup detail")
    bad_worker = Mock()
    bad_worker.start.side_effect = error
    good_worker = Mock()
    recovered_worker = Mock()
    failed_attempts = 0

    def spawn(spec):
        nonlocal failed_attempts
        if spec == healthy:
            return good_worker
        failed_attempts += 1
        if failed_attempts > 1:
            return recovered_worker
        if failure_stage == "construct":
            raise error
        return bad_worker

    monkeypatch.setattr(manager, "_spawn_worker", spawn)

    manager.reconcile([failed, healthy])

    assert manager.workers == {2: good_worker}
    assert manager.specs == {2: healthy}
    good_worker.start.assert_called_once_with()
    buffer.update_health.assert_called_once_with(
        1, fps=0, error="Stream worker startup failed (RuntimeError)",
    )
    assert "synthetic private startup detail" not in caplog.text
    assert "synthetic Redis diagnostic" not in caplog.text

    manager.reconcile([failed, healthy])

    assert manager.workers == {1: recovered_worker, 2: good_worker}
    assert manager.specs == {1: failed, 2: healthy}
    recovered_worker.start.assert_called_once_with()
    good_worker.start.assert_called_once_with()


def test_reconcile_drops_stopped_worker_when_replacement_cannot_start(monkeypatch):
    manager = StreamManager(buffer=Mock())
    previous = CameraSpec(1, "rtsp://camera.invalid/old")
    replacement = CameraSpec(1, "rtsp://camera.invalid/new")
    old_worker = Mock()
    manager.workers[1] = old_worker
    manager.specs[1] = previous
    new_worker = Mock()
    new_worker.start.side_effect = RuntimeError("synthetic thread startup failure")
    monkeypatch.setattr(manager, "_spawn_worker", lambda _spec: new_worker)

    manager.reconcile([replacement])

    old_worker.stop.assert_called_once_with()
    assert manager.workers == {}
    assert manager.specs == {}
