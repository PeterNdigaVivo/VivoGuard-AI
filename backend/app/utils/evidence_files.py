"""Shared checks for local evidence files."""
from __future__ import annotations

import hashlib
import math
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from stat import S_ISREG
from typing import TYPE_CHECKING

from sqlalchemy import and_, or_

if TYPE_CHECKING:
    from app.models import DetectionEvent


RECORDING_WINDOW_ID = re.compile(r"[0-9]{8}_[0-9]{4}")


def evidence_sha256(path: Path) -> str:
    """Hash local evidence using bounded reads."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def evidence_digest_matches(path: Path, expected_sha256: object) -> bool:
    """Check a recorded digest, allowing legacy evidence with no stored digest."""
    if expected_sha256 is None:
        return True
    if not isinstance(expected_sha256, str) or len(expected_sha256) != 64:
        return False
    try:
        return evidence_sha256(path) == expected_sha256.lower()
    except OSError:
        return False


def evidence_file_available(path: object) -> bool:
    if not isinstance(path, str) or not path:
        return False
    try:
        info = Path(path).stat()
    except (OSError, ValueError):
        return False
    return S_ISREG(info.st_mode) and info.st_size > 0


def resolve_alert_clip_path(
    path: object, *, alert_id: int, recordings_dir: str,
) -> Path | None:
    """Match this alert's recorder path, even if the file is already gone."""
    if not isinstance(path, str) or not path:
        return None
    try:
        directory = (Path(recordings_dir) / "alert_clips").resolve()
        resolved = Path(path).resolve()
    except (OSError, ValueError, RuntimeError):
        return None
    return resolved if resolved == directory / f"{alert_id}.mp4" else None


def _observed_opening_timestamp(event: DetectionEvent) -> object:
    extra = event.extra or {}
    opened_at = extra.get("opened_at_iso")
    if opened_at is not None and event.detection_type == "shop_open_close" and extra.get("rule") in (
        "shop_opened", "shop_opened_late", "shop_opened_inferred", "shop_opened_via_occupancy",
    ):
        return opened_at
    return None


def _parse_aware_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.astimezone(timezone.utc) if parsed.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def clip_event_time(event: DetectionEvent) -> datetime | None:
    """Resolve the clip anchor, using the observed time for deferred openings."""
    if event.timestamp is None:
        return None
    saved_at = (
        event.timestamp.replace(tzinfo=timezone.utc) if event.timestamp.tzinfo is None
        else event.timestamp.astimezone(timezone.utc)
    )
    opened_at = _observed_opening_timestamp(event)
    if opened_at is None:
        return saved_at
    observed = _parse_aware_timestamp(opened_at)
    return observed if observed is not None and observed <= saved_at else None


def recording_source_at(event_timestamp):
    """Exclude known unusable source rows before applying candidate limits."""
    from app.models import RecordingClip

    return and_(
        RecordingClip.status.in_(("recording", "completed")),
        RecordingClip.file_path.is_not(None),
        RecordingClip.file_path != "",
        # Older rows and sources with a transient stat failure have unknown
        # size and still need the existing filesystem verification.
        or_(RecordingClip.file_size_mb.is_(None), RecordingClip.file_size_mb > 0),
        RecordingClip.started_at <= event_timestamp,
        or_(RecordingClip.ended_at.is_(None), RecordingClip.ended_at >= event_timestamp),
    )


def opening_recording_store_id(event: DetectionEvent, camera_store_id: int | None) -> int | None:
    """Use the camera's store when it agrees with any declared opening store."""
    declared_store_id = (event.extra or {}).get("store_id")
    if declared_store_id is not None and str(declared_store_id) != str(camera_store_id):
        return None
    return camera_store_id


def alert_clip_file(
    event: DetectionEvent | None, *, alert_id: int, recordings_dir: str,
    verify_digest: bool = True,
) -> Path | None:
    """Resolve playable evidence and verify its recorded timing and digest."""
    if event is None:
        return None
    extra = event.extra or {}
    if _observed_opening_timestamp(event) is not None:
        event_at = clip_event_time(event)
        if event_at is None or _parse_aware_timestamp(extra.get("alert_clip_event_timestamp")) != event_at:
            return None
    resolved = resolve_alert_clip_path(
        extra.get("alert_clip_path"), alert_id=alert_id, recordings_dir=recordings_dir,
    )
    expected_sha256 = extra.get("alert_clip_sha256") if verify_digest else None
    if resolved is None or not evidence_file_available(str(resolved)):
        return None
    return resolved if evidence_digest_matches(resolved, expected_sha256) else None


def resolve_recording_source(clip, *, recordings_dir: str) -> Path | None:
    """Resolve a recorder file in the window and store owned by its source row."""
    if not clip or not clip.file_path or not RECORDING_WINDOW_ID.fullmatch(clip.window_id or ""):
        return None
    try:
        directory = Path(recordings_dir).resolve() / "clips" / clip.window_id / str(clip.store_id or 0)
        recorded_path = Path(clip.file_path)
        source = recorded_path.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return None
    # Earlier recorders used the camera ID alone or added their own attempt
    # suffix. All recorder filenames start with the ID and end in .mp4.
    if (
        source != directory / recorded_path.name or source.suffix != ".mp4"
        or source.stem.partition("_")[0] != str(clip.camera_id)
    ):
        return None
    return source


def resolve_recall_sample_path(case_id: int, *, recordings_dir: str) -> Path | None:
    """Resolve a sample's own path for publication or playback."""
    try:
        expected = Path(recordings_dir).resolve() / "recall_samples" / f"{case_id}.mp4"
        return expected if expected.resolve() == expected else None
    except (OSError, ValueError, RuntimeError):
        return None


def alert_snapshot_file(
    path: object, *, recordings_dir: str, filmstrip_alert_id: int | None = None,
) -> Path | None:
    """Resolve a thumbnail or an alert-indexed filmstrip from evidence storage."""
    if not isinstance(path, str) or not path:
        return None
    try:
        root = Path(recordings_dir).resolve()
        resolved = Path(path).resolve(strict=True)
        parts = resolved.relative_to(root).parts
    except (OSError, ValueError, RuntimeError):
        return None
    if resolved.suffix.lower() not in {".jpg", ".jpeg"}:
        return None

    if filmstrip_alert_id is None:
        matches = len(parts) >= 2 and parts[0] == "snapshots"
    else:
        # The checkout recorder and store filmstrips use different layouts,
        # but both put indexed evidence inside the owning alert's directory.
        matches = len(parts) == 4 and parts[2] == str(filmstrip_alert_id) and (
            parts[:2] == ("checkout_snaps", "alerts")
            or (parts[0] in {"alert_snaps", "after_hours_snaps"} and parts[1].isdigit())
        )
    return resolved if matches and evidence_file_available(str(resolved)) else None


def encoded_video_duration_seconds(path: Path) -> float | None:
    """Measure the output video stream independently of any audio track."""
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10,
    )
    if result.returncode:
        return None
    try:
        duration = float(result.stdout.strip())
    except ValueError:
        return None
    return duration if math.isfinite(duration) and duration > 0 else None
