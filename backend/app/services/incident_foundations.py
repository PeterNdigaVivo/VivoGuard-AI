"""Feature-off incident/evidence/outbox shadow projection."""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.models import Alert, Camera, DetectionEvent, RecordingClip, Zone
from app.models.incident import (
    DeliveryOutbox, EvidenceManifest, Incident, IncidentMember,
    IncidentTransition,
)
from app.utils.evidence_files import clip_event_time, opening_recording_store_id, recording_source_at


VALID_EVALUATION_TRANSITIONS = {
    "provisional": {"verified", "downgraded", "retracted", "expired"},
    "downgraded": {"verified", "retracted", "expired"},
    # Late evidence can correct a closed incident, but history is never erased.
    "verified": {"downgraded", "retracted"},
    "retracted": {"verified", "downgraded"},
    "expired": {"verified", "downgraded", "retracted"},
}


def _sha256_file(path: str | None) -> str | None:
    """Hash readable evidence with at least one byte."""
    if not path:
        return None
    target = Path(path)
    digest = hashlib.sha256()
    try:
        if not target.is_file():
            return None
        with target.open("rb") as fh:
            first_chunk = fh.read(1024 * 1024)
            if not first_chunk:
                return None
            digest.update(first_chunk)
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


def _clip_fingerprint(
    event: DetectionEvent | None, path: str | None, *, previous: str | None = None,
) -> tuple[str | None, bool]:
    """Verify the file against the recorder digest and any prior fingerprint."""
    extra = (event.extra or {}) if event is not None else {}
    recorded = extra.get("alert_clip_sha256") if path and path == extra.get("alert_clip_path") else None
    if recorded is not None:
        if not isinstance(recorded, str) or re.fullmatch(r"[0-9a-fA-F]{64}", recorded) is None:
            return previous, False
        recorded = recorded.lower()

    observed = _sha256_file(path)
    fingerprint = previous or recorded or observed
    available = observed is not None and observed == fingerprint and recorded in (None, observed)
    return fingerprint, available


def event_idempotency_key(event_id: int) -> str:
    """Stable source key created where the event already has a durable ID."""
    return f"detection-event:{int(event_id)}:v1"


def _severity(event: DetectionEvent) -> str:
    priority = str((event.extra or {}).get("priority") or "").lower()
    if priority in {"critical", "high", "medium", "low", "info", "positive"}:
        return priority
    return "info"


def entrance_camera_ids_by_store(db: Session, store_ids: set[int]) -> dict[int, set[int]]:
    """Return entry/exit cameras for the requested stores in one query."""
    if not store_ids:
        return {}
    zones = (
        db.query(Camera.store_id, Zone.camera_id, Zone.detection_types_json)
        .join(Camera, Camera.id == Zone.camera_id)
        .filter(Camera.store_id.in_(store_ids))
        .all()
    )
    entrances: dict[int, set[int]] = {}
    for store_id, camera_id, tags in zones:
        if "entry_exit" in (tags or []):
            entrances.setdefault(store_id, set()).add(camera_id)
    return entrances


def entrance_camera_ids(db: Session, store_id: int) -> set[int]:
    """Return cameras configured with an entry/exit zone in this store."""
    return entrance_camera_ids_by_store(db, {store_id}).get(store_id, set())


def alert_clip_source_missing(
    db: Session, event: DetectionEvent, *, camera_store_id: int | None,
) -> bool | None:
    """Check candidate recording rows for a clip anchored to this event."""
    event_at = clip_event_time(event)
    if event_at is None:
        return None
    candidates = db.query(RecordingClip.id).filter(recording_source_at(event_at))
    if candidates.filter(RecordingClip.camera_id == event.camera_id).first() is not None:
        return False
    if event.detection_type == "shop_open_close":
        store_id = opening_recording_store_id(event, camera_store_id)
        if store_id is not None:
            entrances = entrance_camera_ids(db, store_id)
            if entrances and event.camera_id not in entrances:
                return candidates.filter(
                    RecordingClip.camera_id.in_(entrances),
                    or_(RecordingClip.store_id == store_id, RecordingClip.store_id.is_(None)),
                ).first() is None
    return True


def clip_eligibility(
    db: Session, event: DetectionEvent, *, store_id: int | None = None,
) -> tuple[bool | None, str | None]:
    """Return whether an incident clip was expected for this event.

    Recording rows are retained after their files are pruned, so they are a
    durable denominator: an alert is eligible when a recording window covered
    its event timestamp, independently of whether extraction has completed or
    retention has since removed the file.  Store-open events may use another
    entrance camera in the same store, matching the recorder's extraction
    policy.
    """
    clip_path = event.clip_path or (event.extra or {}).get("alert_clip_path")
    if clip_path and Path(clip_path).is_file():
        return True, None
    if event.timestamp is None:
        return False, "event_timestamp_missing"

    event_at = clip_event_time(event)
    if event_at is None:
        return None, "event_timestamp_invalid"
    q = db.query(RecordingClip.id).filter(
        RecordingClip.started_at <= event_at,
        or_(RecordingClip.ended_at.is_(None), RecordingClip.ended_at >= event_at),
        or_(RecordingClip.file_size_mb.is_(None), RecordingClip.file_size_mb > 0),
    )
    if q.filter(RecordingClip.camera_id == event.camera_id).first() is not None:
        return True, None
    store_id = opening_recording_store_id(event, store_id)
    if event.detection_type == "shop_open_close" and store_id is not None:
        entrances = entrance_camera_ids(db, store_id)
        if entrances and event.camera_id not in entrances:
            alternate = q.filter(
                RecordingClip.camera_id.in_(entrances),
                or_(RecordingClip.store_id == store_id, RecordingClip.store_id.is_(None)),
            ).first()
            if alternate is not None:
                return True, None
    return False, "no_recording_coverage"


def record_alert_foundations(
    db: Session,
    alert: Alert,
    event: DetectionEvent,
    *,
    store_id: int | None,
    queue_delivery: bool = False,
) -> Incident:
    """Idempotently create the additive projection for one persisted alert.

    The caller owns the transaction.  Production callers wrap this in a
    savepoint so projection failures cannot poison baseline alert persistence.
    """
    key = event_idempotency_key(event.id)
    existing_member = (
        db.query(IncidentMember)
        .filter(IncidentMember.idempotency_key == key)
        .one_or_none()
    )
    if existing_member is not None:
        return db.get(Incident, existing_member.incident_id)

    incident = Incident(
        incident_key=f"alert:{alert.id}",
        camera_id=event.camera_id,
        store_id=store_id,
        detection_type=event.detection_type,
        severity=_severity(event),
        evaluation_state="provisional",
    )
    db.add(incident)
    db.flush()

    db.add(IncidentMember(
        incident_id=incident.id,
        alert_id=alert.id,
        event_id=event.id,
        source_event_uuid=str(uuid4()),
        idempotency_key=key,
    ))
    db.add(IncidentTransition(
        incident_id=incident.id,
        from_state=None,
        to_state="provisional",
        actor_type="system",
        reason_code="source_alert_persisted",
        evidence_json={"alert_id": alert.id, "event_id": event.id},
    ))

    clip_path = event.clip_path or (event.extra or {}).get("alert_clip_path")
    eligible, ineligible_reason = clip_eligibility(
        db, event, store_id=store_id,
    )
    snapshot_sha256 = _sha256_file(event.thumbnail_path)
    clip_sha256, clip_available = _clip_fingerprint(event, clip_path)
    db.add(EvidenceManifest(
        alert_id=alert.id,
        snapshot_path=event.thumbnail_path,
        clip_path=clip_path,
        filmstrip_paths_json=alert.snapshot_paths,
        clip_eligible=eligible,
        clip_available=clip_available,
        ineligible_reason=ineligible_reason,
        snapshot_sha256=snapshot_sha256,
        clip_sha256=clip_sha256,
    ))

    if queue_delivery and not alert.notification_suppressed:
        db.add(DeliveryOutbox(
            idempotency_key=f"{key}:baseline-realtime",
            incident_id=incident.id,
            alert_id=alert.id,
            channel="baseline_realtime",
            destination_ref="configured_baseline_destinations",
            payload_version="1.0",
            payload_json={
                "alert_id": alert.id,
                "event_id": event.id,
                "camera_id": event.camera_id,
                "detection_type": event.detection_type,
                "severity": incident.severity,
            },
        ))
    db.flush()
    return incident


def transition_incident(
    db: Session,
    incident: Incident,
    *,
    to_state: str,
    actor_type: str,
    reason_code: str,
    actor_id: str | None = None,
    evidence: dict | None = None,
) -> IncidentTransition:
    """Apply a validated evaluation transition with append-only history."""
    allowed = VALID_EVALUATION_TRANSITIONS.get(incident.evaluation_state, set())
    if to_state not in allowed:
        raise ValueError(
            f"invalid incident transition {incident.evaluation_state!r} -> {to_state!r}")
    previous = incident.evaluation_state
    incident.evaluation_state = to_state
    incident.version += 1
    row = IncidentTransition(
        incident_id=incident.id,
        from_state=previous,
        to_state=to_state,
        actor_type=actor_type,
        actor_id=actor_id,
        reason_code=reason_code,
        evidence_json=evidence,
    )
    db.add(row)
    db.flush()
    return row


def acknowledge_incident(
    db: Session, incident: Incident, *, actor_id: str, reason_code: str,
) -> IncidentTransition:
    """Acknowledge without overwriting the evaluation verdict."""
    if incident.acknowledged_at is not None:
        raise ValueError("incident is already acknowledged")
    incident.acknowledged_at = datetime.now(timezone.utc)
    incident.version += 1
    row = IncidentTransition(
        incident_id=incident.id,
        from_state=incident.evaluation_state,
        to_state="acknowledged",
        actor_type="operator",
        actor_id=actor_id,
        reason_code=reason_code,
    )
    db.add(row); db.flush()
    return row


def resolve_incident(
    db: Session, incident: Incident, *, actor_id: str, reason_code: str,
) -> IncidentTransition:
    """Resolve operationally while retaining the evaluation state."""
    if incident.resolved_at is not None:
        raise ValueError("incident is already resolved")
    if incident.acknowledged_at is None:
        raise ValueError("incident must be acknowledged before resolution")
    incident.resolved_at = datetime.now(timezone.utc)
    incident.version += 1
    row = IncidentTransition(
        incident_id=incident.id,
        from_state=incident.evaluation_state,
        to_state="resolved",
        actor_type="operator",
        actor_id=actor_id,
        reason_code=reason_code,
    )
    db.add(row); db.flush()
    return row


def sync_evidence_manifest(db: Session, alert: Alert, event: DetectionEvent) -> bool:
    """Update a shadow manifest when asynchronous clip extraction finishes."""
    row = (
        db.query(EvidenceManifest)
        .filter(EvidenceManifest.alert_id == alert.id)
        .one_or_none()
    )
    if row is None:
        return False
    clip_path = event.clip_path or (event.extra or {}).get("alert_clip_path")
    previous = row.clip_sha256 if row.clip_path == clip_path else None
    row.clip_sha256, row.clip_available = _clip_fingerprint(
        event, clip_path, previous=previous,
    )
    row.snapshot_path = event.thumbnail_path
    row.clip_path = clip_path
    row.filmstrip_paths_json = alert.snapshot_paths
    row.snapshot_sha256 = _sha256_file(event.thumbnail_path)
    if row.clip_available:
        row.clip_eligible = True
        row.ineligible_reason = None
    elif row.clip_eligible is None:
        store_id = db.query(Camera.store_id).filter(
            Camera.id == event.camera_id).scalar()
        row.clip_eligible, row.ineligible_reason = clip_eligibility(
            db, event, store_id=store_id,
        )
    return True


def backfill_evidence_hashes(db: Session, *, limit: int = 100) -> dict[str, int]:
    """Verify a bounded batch of legacy manifests that claimed clip access.

    Rows with missing, empty, or mismatched files are marked unavailable.
    Recorder digests take precedence over newly observed bytes. The
    `clip_available` filter prevents repeated attempts on unavailable files.
    The caller owns the transaction.
    """
    rows = (db.query(EvidenceManifest, DetectionEvent)
              .outerjoin(Alert, Alert.id == EvidenceManifest.alert_id)
              .outerjoin(DetectionEvent, DetectionEvent.id == Alert.event_id)
              .filter(EvidenceManifest.clip_available.is_(True),
                      EvidenceManifest.clip_sha256.is_(None))
              .order_by(EvidenceManifest.id)
              .limit(max(1, min(int(limit), 500)))
              .all())
    hashed = 0
    unavailable = 0
    snapshots_hashed = 0
    for row, event in rows:
        row.clip_sha256, row.clip_available = _clip_fingerprint(event, row.clip_path)
        if row.clip_available:
            hashed += 1
        else:
            unavailable += 1
        if row.snapshot_sha256 is None:
            snapshot_digest = _sha256_file(row.snapshot_path)
            if snapshot_digest is not None:
                row.snapshot_sha256 = snapshot_digest
                snapshots_hashed += 1
    db.flush()
    return {
        "processed": len(rows),
        "clips_hashed": hashed,
        "clips_unavailable": unavailable,
        "snapshots_hashed": snapshots_hashed,
    }
