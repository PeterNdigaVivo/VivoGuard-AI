from datetime import timedelta, timezone
from hashlib import sha256

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.models import (
    Alert, Camera, DeliveryOutbox, DetectionEvent, EvidenceManifest, Incident,
    IncidentMember, IncidentTransition, RecordingClip, Store, Zone,
)
from app.services.incident_foundations import (
    acknowledge_incident, backfill_evidence_hashes, event_idempotency_key,
    record_alert_foundations, resolve_incident, sync_evidence_manifest,
    transition_incident,
)


def _session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _alert(db, *, suppressed=False):
    store = Store(name="Test Store", country="Kenya", timezone="Africa/Nairobi")
    db.add(store); db.flush()
    camera = Camera(
        name="Camera 1", brand="generic", connection_type="lan_rtsp",
        host="127.0.0.1", store_id=store.id,
    )
    db.add(camera); db.flush()
    event = DetectionEvent(
        camera_id=camera.id, detection_type="intrusion", confidence=0.9,
        bbox_json=[0.1, 0.1, 0.5, 0.9],
        extra={"priority": "high"}, thumbnail_path="/tmp/frame.jpg",
    )
    db.add(event); db.flush()
    alert = Alert(
        event_id=event.id, status="new",
        notification_suppressed=suppressed,
    )
    db.add(alert); db.flush()
    return store, alert, event


def test_projection_is_idempotent_and_append_only_at_creation():
    db = _session()
    store, alert, event = _alert(db)

    first = record_alert_foundations(
        db, alert, event, store_id=store.id, queue_delivery=True)
    second = record_alert_foundations(
        db, alert, event, store_id=store.id, queue_delivery=True)
    db.commit()

    assert first.id == second.id
    assert db.query(Incident).count() == 1
    assert db.query(IncidentMember).count() == 1
    assert db.query(IncidentTransition).count() == 1
    assert db.query(EvidenceManifest).count() == 1
    assert db.query(DeliveryOutbox).count() == 1
    assert first.evaluation_state == "provisional"
    assert first.severity == "high"
    assert db.query(IncidentMember).one().idempotency_key == event_idempotency_key(event.id)


def test_suppressed_alert_never_enters_delivery_outbox():
    db = _session()
    store, alert, event = _alert(db, suppressed=True)
    record_alert_foundations(
        db, alert, event, store_id=store.id, queue_delivery=True)
    db.commit()

    assert db.query(Incident).count() == 1
    assert db.query(DeliveryOutbox).count() == 0


def test_clip_sync_uses_one_canonical_manifest(tmp_path):
    db = _session()
    store, alert, event = _alert(db)
    record_alert_foundations(db, alert, event, store_id=store.id)
    clip = tmp_path / "alert.mp4"
    clip.write_bytes(b"bound incident evidence")
    event.extra = {**(event.extra or {}), "alert_clip_path": str(clip)}

    assert sync_evidence_manifest(db, alert, event) is True
    db.commit()
    manifest = db.query(EvidenceManifest).one()
    assert manifest.clip_path == str(clip)
    assert manifest.clip_eligible is True
    assert manifest.clip_available is True
    assert manifest.ineligible_reason is None
    assert len(manifest.clip_sha256) == 64


@pytest.mark.parametrize("replacement", [b"different evidence", None])
def test_clip_sync_preserves_fingerprint_at_existing_path(tmp_path, replacement):
    with _session() as db:
        store, alert, event = _alert(db)
        clip = tmp_path / "recorded.mp4"
        original = b"original evidence"
        clip.write_bytes(original)
        event.extra = {**event.extra, "alert_clip_path": str(clip)}
        record_alert_foundations(db, alert, event, store_id=store.id)
        manifest = db.query(EvidenceManifest).one()
        expected = manifest.clip_sha256
        assert expected is not None
        assert manifest.clip_available is True

        if replacement is None:
            clip.unlink()
        else:
            clip.write_bytes(replacement)
        assert sync_evidence_manifest(db, alert, event) is True
        assert manifest.clip_sha256 == expected
        assert manifest.clip_available is False
        assert manifest.clip_eligible is True

        clip.write_bytes(original)
        assert sync_evidence_manifest(db, alert, event) is True
        assert manifest.clip_available is True
        assert manifest.clip_sha256 == expected


@pytest.mark.parametrize("lifecycle", ["create", "sync", "backfill"])
def test_manifest_preserves_original_recorder_digest(tmp_path, lifecycle):
    with _session() as db:
        store, alert, event = _alert(db)
        clip = tmp_path / "recorded.mp4"
        original = b"original recorder clip"
        expected = sha256(original).hexdigest()
        clip.write_bytes(b"replacement clip")

        if lifecycle != "create":
            record_alert_foundations(db, alert, event, store_id=store.id)
        event.extra = {
            **event.extra,
            "alert_clip_path": str(clip),
            "alert_clip_sha256": expected,
        }

        if lifecycle == "create":
            record_alert_foundations(db, alert, event, store_id=store.id)
        elif lifecycle == "sync":
            assert sync_evidence_manifest(db, alert, event) is True
        else:
            legacy = db.query(EvidenceManifest).one()
            legacy.clip_path = str(clip)
            legacy.clip_available = True
            assert backfill_evidence_hashes(db)["clips_unavailable"] == 1

        manifest = db.query(EvidenceManifest).one()
        assert manifest.clip_sha256 == expected
        assert manifest.clip_available is False

        clip.write_bytes(original)
        assert sync_evidence_manifest(db, alert, event) is True
        assert manifest.clip_available is True
        assert manifest.clip_sha256 == expected


def test_manifest_uses_recorder_digest_only_for_its_clip(tmp_path):
    with _session() as db:
        store, alert, event = _alert(db)
        primary = tmp_path / "primary.mp4"
        primary.write_bytes(b"primary evidence")
        event.clip_path = str(primary)
        event.extra = {
            **event.extra,
            "alert_clip_path": str(tmp_path / "alternate.mp4"),
            "alert_clip_sha256": sha256(b"alternate evidence").hexdigest(),
        }

        record_alert_foundations(db, alert, event, store_id=store.id)

        manifest = db.query(EvidenceManifest).one()
        assert manifest.clip_available is True
        assert manifest.clip_sha256 == sha256(b"primary evidence").hexdigest()


def test_manifest_marks_missing_clip_path_unavailable():
    db = _session()
    store, alert, event = _alert(db)
    event.extra = {**(event.extra or {}), "alert_clip_path": "/missing/clip.mp4"}

    record_alert_foundations(db, alert, event, store_id=store.id)
    manifest = db.query(EvidenceManifest).one()

    assert manifest.clip_path == "/missing/clip.mp4"
    assert manifest.clip_available is False
    assert manifest.clip_sha256 is None


def test_empty_evidence_stays_unavailable_until_populated(tmp_path):
    with _session() as db:
        store, alert, event = _alert(db)
        clip = tmp_path / "empty.mp4"
        snapshot = tmp_path / "empty.jpg"
        clip.touch()
        snapshot.touch()
        event.extra = {**event.extra, "alert_clip_path": str(clip)}
        event.thumbnail_path = str(snapshot)

        record_alert_foundations(db, alert, event, store_id=store.id)
        manifest = db.query(EvidenceManifest).one()

        assert manifest.clip_eligible is True
        assert manifest.clip_available is False
        assert manifest.clip_sha256 is None
        assert manifest.snapshot_sha256 is None

        clip.write_bytes(b"recorded clip")
        snapshot.write_bytes(b"recorded snapshot")
        assert sync_evidence_manifest(db, alert, event) is True
        assert manifest.clip_available is True
        assert len(manifest.clip_sha256) == 64
        assert len(manifest.snapshot_sha256) == 64


def test_legacy_evidence_backfill_hashes_present_and_closes_missing(tmp_path):
    db = _session()
    present = tmp_path / "present.mp4"
    present.write_bytes(b"legacy evidence")
    empty = tmp_path / "empty.mp4"
    empty.touch()
    rows = [
        EvidenceManifest(alert_id=1, clip_path=str(present), clip_available=True),
        EvidenceManifest(alert_id=2, clip_path=str(tmp_path / "gone.mp4"),
                         clip_available=True),
        EvidenceManifest(alert_id=3, clip_path=str(empty), clip_available=True),
    ]
    # These isolated rows deliberately omit Alert FKs; SQLite does not enforce
    # them in this in-memory unit test and the service only needs manifests.
    db.add_all(rows); db.flush()

    result = backfill_evidence_hashes(db)

    assert result == {
        "processed": 3, "clips_hashed": 1, "clips_unavailable": 2,
        "snapshots_hashed": 0,
    }
    assert rows[0].clip_available is True
    assert len(rows[0].clip_sha256) == 64
    assert rows[1].clip_available is False
    assert rows[1].clip_sha256 is None
    assert rows[2].clip_available is False
    assert rows[2].clip_sha256 is None
    assert backfill_evidence_hashes(db)["processed"] == 0


def test_recording_window_sets_honest_clip_eligibility_before_extraction():
    db = _session()
    store, alert, event = _alert(db)
    db.add(RecordingClip(
        camera_id=event.camera_id, store_id=store.id, window_id="test-window",
        file_path="/tmp/window.mp4", started_at=event.timestamp,
        status="recording",
    ))
    db.flush()

    record_alert_foundations(db, alert, event, store_id=store.id)
    manifest = db.query(EvidenceManifest).one()

    assert manifest.clip_eligible is True
    assert manifest.clip_available is False
    assert manifest.ineligible_reason is None


@pytest.mark.parametrize(("zone_tag", "store_offset", "expected"), [
    ("counter", 0, False),
    ("entry_exit", 0, True),
    ("entry_exit", None, True),
    ("entry_exit", 1, False),
])
def test_store_open_eligibility_requires_a_same_store_entrance_for_alternate_camera(
    zone_tag, store_offset, expected,
):
    with _session() as db:
        store, alert, event = _alert(db)
        event.detection_type = "shop_open_close"
        source = Camera(
            name="Synthetic source", brand="generic", connection_type="lan_rtsp",
            host="camera.invalid", store_id=store.id,
        )
        db.add(source)
        db.flush()
        db.add_all([
            Zone(
                camera_id=source.id, name="Synthetic zone",
                polygon_coords_json=[], detection_types_json=[zone_tag],
            ),
            RecordingClip(
                camera_id=source.id, window_id="retained-window",
                store_id=None if store_offset is None else store.id + store_offset,
                started_at=event.timestamp, ended_at=event.timestamp, status="deleted",
            ),
        ])
        db.flush()

        record_alert_foundations(db, alert, event, store_id=store.id)
        manifest = db.query(EvidenceManifest).one()
        assert manifest.clip_eligible is expected
        assert manifest.clip_available is False
        assert manifest.ineligible_reason == (None if expected else "no_recording_coverage")


@pytest.mark.parametrize(("coverage", "size", "eligible"), [
    ("observed", 1, True),
    ("saved", 1, False),
    ("observed", 0, False),
    ("invalid_observation", 1, None),
])
def test_opening_manifest_checks_coverage_at_actual_observation(coverage, size, eligible):
    with _session() as db:
        store, alert, event = _alert(db)
        saved = event.timestamp.replace(tzinfo=timezone.utc)
        observed = saved - timedelta(minutes=20)
        event.detection_type = "shop_open_close"
        event.extra = {
            "rule": "shop_opened_late",
            "opened_at_iso": "unreadable" if coverage == "invalid_observation" else observed.isoformat(),
        }
        at = observed if coverage == "observed" else saved
        db.add(RecordingClip(
            camera_id=event.camera_id, window_id="historical-window", status="deleted",
            started_at=at - timedelta(minutes=1), ended_at=at + timedelta(minutes=1),
            file_size_mb=size,
        ))
        db.flush()

        record_alert_foundations(db, alert, event, store_id=store.id)
        manifest = db.query(EvidenceManifest).one()

        assert manifest.clip_eligible is eligible
        if eligible is None:
            assert manifest.ineligible_reason == "event_timestamp_invalid"
        else:
            assert manifest.ineligible_reason == (None if eligible else "no_recording_coverage")


def test_alert_without_recording_is_excluded_from_clip_sla_denominator():
    db = _session()
    store, alert, event = _alert(db)
    record_alert_foundations(db, alert, event, store_id=store.id)
    manifest = db.query(EvidenceManifest).one()

    assert manifest.clip_eligible is False
    assert manifest.clip_available is False
    assert manifest.ineligible_reason == "no_recording_coverage"


def test_evaluation_and_operational_states_are_independent():
    db = _session()
    store, alert, event = _alert(db)
    incident = record_alert_foundations(db, alert, event, store_id=store.id)

    transition_incident(
        db, incident, to_state="verified", actor_type="reviewer",
        actor_id="reviewer-1", reason_code="evidence_confirmed",
    )
    acknowledge_incident(
        db, incident, actor_id="operator-1", reason_code="operator_reviewing",
    )
    resolve_incident(
        db, incident, actor_id="operator-1", reason_code="response_complete",
    )
    db.commit()

    assert incident.evaluation_state == "verified"
    assert incident.acknowledged_at is not None
    assert incident.resolved_at is not None
    assert incident.version == 4
    assert [r.to_state for r in db.query(IncidentTransition).order_by(IncidentTransition.id)] == [
        "provisional", "verified", "acknowledged", "resolved",
    ]


def test_invalid_transition_and_resolve_before_ack_are_rejected():
    db = _session()
    store, alert, event = _alert(db)
    incident = record_alert_foundations(db, alert, event, store_id=store.id)

    try:
        transition_incident(
            db, incident, to_state="provisional", actor_type="system",
            reason_code="invalid",
        )
        raise AssertionError("invalid transition was accepted")
    except ValueError:
        pass
    try:
        resolve_incident(
            db, incident, actor_id="operator-1", reason_code="too_early",
        )
        raise AssertionError("resolution before acknowledgement was accepted")
    except ValueError:
        pass
