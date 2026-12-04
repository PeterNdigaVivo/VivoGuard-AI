"""Redact camera credentials before text reaches logs, Redis, or APIs."""
from __future__ import annotations

import re
from typing import Any

import httpx


_URL_USERINFO = re.compile(
    r"(?P<scheme>\b(?:rtsp|rtsps|http|https)://)[^/@\s]+@",
    re.IGNORECASE,
)
_QUERY_CREDENTIAL = re.compile(
    r"(?P<prefix>[?&](?:password|passwd|pwd|username|user|token)=)[^&\s]+",
    re.IGNORECASE,
)


def redact_stream_credentials(value: str | None) -> str:
    """Return diagnostic text with URL userinfo and credential params hidden."""
    text = "" if value is None else str(value)
    text = _URL_USERINFO.sub(r"\g<scheme>****:****@", text)
    return _QUERY_CREDENTIAL.sub(r"\g<prefix>****", text)


def strip_stream_userinfo(value: str | None) -> str:
    """Remove URL userinfo when authentication is supplied separately."""
    text = "" if value is None else str(value)
    return _URL_USERINFO.sub(r"\g<scheme>", text)


def reject_unsafe_snapshot_redirect(response: httpx.Response) -> None:
    """Keep snapshot redirects on the camera origin or a same-host HTTPS upgrade."""
    if not response.has_redirect_location:
        return
    source = response.request.url
    try:
        target = source.join(response.headers["Location"])
    except (httpx.InvalidURL, ValueError):
        raise RuntimeError("Unsafe snapshot redirect") from None

    same_origin = source.scheme == target.scheme and source.port == target.port
    https_upgrade = source.scheme == "http" and target.scheme == "https"
    if target.host != source.host or target.userinfo or not (same_origin or https_upgrade):
        raise RuntimeError("Unsafe snapshot redirect")


def redact_stream_structure(value: Any) -> Any:
    """Recursively redact diagnostic structures before they become observable."""
    if isinstance(value, str):
        return redact_stream_credentials(value)
    if isinstance(value, dict):
        return {key: redact_stream_structure(item) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_stream_structure(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_stream_structure(item) for item in value)
    return value
