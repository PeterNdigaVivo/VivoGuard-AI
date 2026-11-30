"""Lifecycle and argument handling for RTSP media diagnostics."""
import asyncio
import sys
from unittest.mock import AsyncMock, Mock

import pytest

from app.connectors import rtsp


def test_media_command_preserves_literal_arguments():
    value = "snapshot path with spaces, 'quotes' and &"
    argv = [sys.executable, "-c", "import sys; print(sys.argv[1])", value]

    code, output, error = asyncio.run(rtsp._run(argv, timeout=5))

    assert (code, output.strip(), error) == (0, value, "")


@pytest.mark.parametrize("outcome", ["timeout", "cancelled"])
def test_media_child_is_killed_and_reaped_when_interrupted(monkeypatch, outcome):
    async def run():
        started = asyncio.Event()
        killed = asyncio.Event()
        child = Mock(returncode=None)

        async def communicate():
            started.set()
            await killed.wait()
            child.returncode = -9
            return b"", b""

        child.communicate = AsyncMock(side_effect=communicate)
        child.kill.side_effect = killed.set
        create = AsyncMock(return_value=child)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", create)
        monkeypatch.setattr(asyncio, "create_subprocess_shell", AsyncMock(return_value=child))
        command = ["ffprobe", "-i", "synthetic input"]
        task = asyncio.create_task(
            rtsp._run(command, timeout=0.02 if outcome == "timeout" else 10),
        )
        await started.wait()
        if outcome == "cancelled":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            assert await task == (124, "", "timeout")

        create.assert_awaited_once_with(
            *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        child.kill.assert_called_once_with()
        child.communicate.assert_awaited_once_with()
        assert child.returncode == -9

    asyncio.run(run())
