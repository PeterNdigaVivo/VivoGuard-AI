from unittest.mock import AsyncMock, Mock
from urllib.parse import urlsplit

from app.connectors import rtsp
from app.stream import auto_transport


def _camera(*, transport: str = "auto") -> dict:
    return {
        "host": "camera.example.test",
        "rtsp_port": 554,
        "http_port": 80,
        "transport": transport,
        "username": "operator",
        "channel_number": 2,
        "brand": "dahua",
    }


def test_legacy_auto_transport_negotiates_working_snapshot(monkeypatch) -> None:
    auto_transport._PROBED.clear()
    monkeypatch.setattr(
        auto_transport,
        "_tcp_reachable",
        lambda _host, port, timeout=2.0: port == 80,
    )
    monkeypatch.setattr(
        auto_transport,
        "probe_rtsp_tunnel",
        lambda **_kwargs: {"working_port": None, "attempts": []},
    )
    monkeypatch.setattr(
        auto_transport,
        "_try_snapshot",
        lambda url, _username, _password: (
            "cgi-bin/snapshot.cgi" in url and "channel=2" in url,
            "JPEG ok",
        ),
    )

    assert auto_transport.negotiate(_camera(), "secret") == {
        "transport": "http_snapshot",
    }


def test_explicit_snapshot_transport_is_not_renegotiated(monkeypatch) -> None:
    auto_transport._PROBED.clear()
    called = False

    def tcp_probe(*_args, **_kwargs):
        nonlocal called
        called = True
        return False

    monkeypatch.setattr(auto_transport, "_tcp_reachable", tcp_probe)

    assert auto_transport.negotiate(
        _camera(transport="http_snapshot"), "secret",
    ) is None
    assert not called


def test_tunnel_probe_skips_closed_ports_and_keeps_candidate_order(monkeypatch):
    tcp = Mock(side_effect=lambda _host, port: port in {7000, 8080})
    probe = AsyncMock(side_effect=[(False, "synthetic media failure"), (True, None)])
    monkeypatch.setattr(auto_transport, "_tcp_reachable", tcp)
    monkeypatch.setattr(rtsp, "probe_rtsp", probe)

    outcome = auto_transport.probe_rtsp_tunnel(
        brand="dahua", host="camera.invalid", username="", password="",
        ports=(554, 7000, 8080, 8554),
    )

    assert [call.args[1] for call in tcp.call_args_list] == [554, 7000, 8080]
    assert [urlsplit(call.args[0]).port for call in probe.await_args_list] == [7000, 8080]
    assert all(call.kwargs["rtsp_transport"] == "http" for call in probe.await_args_list)
    assert outcome["working_port"] == 8080
    assert [attempt["port"] for attempt in outcome["attempts"]] == [554, 7000, 8080]
    assert [attempt["ok"] for attempt in outcome["attempts"]] == [False, False, True]
    assert outcome["attempts"][0]["reason"] == "TCP unreachable"


def test_tunnel_probe_does_not_spawn_ffprobe_when_all_ports_are_closed(monkeypatch):
    tcp = Mock(return_value=False)
    probe = AsyncMock(return_value=(False, "synthetic failure"))
    monkeypatch.setattr(auto_transport, "_tcp_reachable", tcp)
    monkeypatch.setattr(rtsp, "probe_rtsp", probe)

    outcome = auto_transport.probe_rtsp_tunnel(
        brand="dahua", host="camera.invalid", username="", password="", ports=(80, 7000),
    )

    assert tcp.call_count == 2
    probe.assert_not_awaited()
    assert outcome["working_port"] is None
    assert [attempt["reason"] for attempt in outcome["attempts"]] == [
        "TCP unreachable", "TCP unreachable",
    ]
