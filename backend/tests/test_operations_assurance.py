from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import os
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api import operations
from app.api.operations import (
    MissedEventIn, OperationalEventIn, _ingest_event, _verify_odoo_signature, report_missed_event,
)
from app.config import settings
from app.database import Base, get_db
from app.deps import get_current_user
from app.integrations.odoo_pos import normalise_odoo_event
from app.stream.frame_buffer import FrameBuffer
from app.models import (
    AssuranceCase, Camera, CriticalZoneRequirement, GovernanceAuditLog,
    OperationalEvent, RecordingClip, RiskReview, Store, Zone,
)
from app.operations.assurance import (
    assess_coverage, create_alert_quality_cases, create_lone_worker_cases, risk_band,
    score_operational_event, store_is_open,
)


def test_pos_score_is_transparent_and_review_only():
    score, factors = score_operational_event("no_sale", 75_000,
                                             after_hours=True, camera_evidence=False)
    assert score == 0.9
    assert risk_band(score) == "high_review"
    assert {f["signal"] for f in factors} == {
        "no_sale", "high_value_amount", "outside_business_hours", "camera_evidence_unavailable"}


def test_store_hours_are_timezone_aware():
    store = SimpleNamespace(timezone="Africa/Nairobi",
                            business_hours_json={"fri": ["09:00-20:00"]})
    assert store_is_open(store, datetime(2026, 8, 21, 10, 0, tzinfo=timezone.utc))
    assert not store_is_open(store, datetime(2026, 8, 21, 19, 0, tzinfo=timezone.utc))


def test_odoo_normaliser_minimises_payload():
    result = normalise_odoo_event({"event": "pos.refund", "id": 42, "store_id": 3,
                                   "occurred_at": "2026-08-21T10:00:00Z", "amount_total": 2500,
                                   "employee_id": "EMP-7", "customer_name": "must-not-pass"})
    assert result["event_type"] == "refund"
    assert result["source_event_id"] == "42"
    assert "customer_name" not in result["payload"]


def test_odoo_webhook_signature_and_replay_window():
    raw = b'{"event":"pos.refund","id":42}'
    timestamp = "1787306400"
    secret = "test-service-secret"
    signature = "sha256=" + hmac.new(
        secret.encode(), timestamp.encode() + b"." + raw, hashlib.sha256).hexdigest()
    now = datetime.fromtimestamp(int(timestamp), tz=timezone.utc)

    _verify_odoo_signature(raw, timestamp, signature, secret=secret,
                           max_age_seconds=300, now=now)

    with pytest.raises(HTTPException, match="invalid Odoo webhook signature"):
        _verify_odoo_signature(raw, timestamp, "sha256=wrong", secret=secret,
                               max_age_seconds=300, now=now)
    with pytest.raises(HTTPException, match="expired Odoo webhook timestamp"):
        _verify_odoo_signature(
            raw, timestamp, signature, secret=secret, max_age_seconds=300,
            now=datetime.fromtimestamp(int(timestamp) + 301, tz=timezone.utc),
        )


def test_odoo_duplicate_insert_preserves_one_review_and_audit_record():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    user = SimpleNamespace(id=None, email="service:odoo-webhook")

    with Session(engine) as db:
        store = Store(name="Synthetic intake store", country="Kenya")
        db.add(store)
        db.commit()
        body = OperationalEventIn(
            source="odoo", source_event_id="synthetic-refund-1", store_id=store.id,
            event_type="refund", occurred_at=datetime(2026, 8, 21, 10, tzinfo=timezone.utc),
            amount=100, currency="KES",
        )
        first = _ingest_event(body, db, user)

    with Session(engine) as db:
        retry = _ingest_event(body.model_copy(update={"amount": 200}), db, user)

        assert first["duplicate"] is False
        assert retry == {"id": first["id"], "duplicate": True, "risk_review_id": None}
        assert db.query(OperationalEvent).one().amount == 100
        assert db.query(RiskReview).one().id == first["risk_review_id"]
        audit = db.query(GovernanceAuditLog).one()
        assert audit.action == "operational_event.ingested"
        assert audit.entity_id == str(first["id"])


def test_odoo_intake_still_raises_unrelated_integrity_errors():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        store = Store(name="Synthetic intake store", country="Kenya")
        db.add(store)
        db.commit()
        body = OperationalEventIn(
            source="odoo", source_event_id="synthetic-refund-1", store_id=store.id,
            event_type="refund", occurred_at=datetime(2026, 8, 21, 10, tzinfo=timezone.utc),
        )

        # An insert failure that does not have a matching key must propagate.
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "CREATE TRIGGER reject_event BEFORE INSERT ON operational_events "
                "BEGIN SELECT RAISE(ABORT, 'synthetic insert failure'); END"
            )
        with pytest.raises(IntegrityError, match="synthetic insert failure"):
            _ingest_event(body, db, SimpleNamespace(id=None, email="service:odoo-webhook"))

        assert db.query(OperationalEvent).count() == 0
        assert db.query(RiskReview).count() == 0
        assert db.query(GovernanceAuditLog).count() == 0


@pytest.mark.parametrize(("role", "persist", "expected_status"), [
    ("viewer", False, 200),
    ("viewer", True, 403),
    ("operator", True, 200),
    ("admin", True, 200),
])
def test_coverage_persistence_requires_operator_role_and_is_audited(
    monkeypatch, role, persist, expected_status,
):
    user = SimpleNamespace(id=17, role=role)
    db = Mock()
    evaluate = Mock(return_value=[{"status": "pass"}])
    monkeypatch.setattr(operations, "assess_coverage", evaluate)
    app = FastAPI()
    app.include_router(operations.router)
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db] = lambda: db

    with TestClient(app) as client:
        response = client.get("/operations/coverage", params={"persist": persist})

    assert response.status_code == expected_status
    if expected_status == 403:
        evaluate.assert_not_called()
    else:
        evaluate.assert_called_once_with(db, persist=persist)
        assert response.json()["requirements"] == 1
    if expected_status == 200 and persist:
        db.add.assert_called_once()
        audit = db.add.call_args.args[0]
        assert isinstance(audit, GovernanceAuditLog)
        assert audit.actor_user_id == user.id
        assert audit.action == "assurance.coverage_assessed"
        assert audit.details == {"coverage_requirements": 1}
        db.commit.assert_called_once_with()
    else:
        db.add.assert_not_called()
        db.commit.assert_not_called()


def test_assurance_agents_resolve_cases_when_conditions_clear():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        coverage = AssuranceCase(
            dedup_key="coverage-config:999", case_type="coverage_gap",
            severity="critical", status="open", title="Old coverage gap",
        )
        lone_worker = AssuranceCase(
            dedup_key="lone-worker:999:2026-08-21", case_type="lone_worker",
            severity="high", status="open", title="Old lone-worker review",
        )
        alert_quality = AssuranceCase(
            dedup_key="alert-quality:999:evidence_missing", case_type="alert_quality",
            severity="high", status="open", title="Old alert-quality exception",
        )
        db.add_all([coverage, lone_worker, alert_quality])
        db.commit()

        assess_coverage(db, datetime(2026, 8, 21, 12, 0, tzinfo=timezone.utc),
                        persist=True)
        create_lone_worker_cases(
            db, datetime(2026, 8, 21, 12, 0, tzinfo=timezone.utc))
        create_alert_quality_cases(
            db, datetime(2026, 8, 21, 12, 0, tzinfo=timezone.utc))

        assert coverage.status == "resolved"
        assert coverage.resolved_at is not None
        assert lone_worker.status == "resolved"
        assert lone_worker.resolved_at is not None
        assert alert_quality.status == "resolved"
        assert alert_quality.resolved_at is not None


@pytest.mark.parametrize(("frame_offset", "legacy_online", "passes"), [
    (0, False, True),
    (-30, False, True),
    (-31, True, False),
    (1, True, False),
    ("invalid", True, False),
    (None, True, False),
])
def test_coverage_uses_live_frame_time_instead_of_saved_camera_state(
    monkeypatch, frame_offset, legacy_online, passes,
):
    now = datetime(2026, 8, 21, 12, 0, tzinfo=timezone.utc)
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        store = Store(name="Coverage test store", country="Kenya")
        db.add(store)
        db.flush()
        camera = Camera(
            name="Camera", brand="generic", connection_type="lan_rtsp", host="127.0.0.1",
            store_id=store.id, status="online" if legacy_online else "pending",
            last_seen_at=now if legacy_online else None,
        )
        db.add(camera)
        for name in ("Entrance", "Cash point"):
            db.add(CriticalZoneRequirement(
                name=name, store_id=store.id, zone_kind="entrance",
                max_frame_age_seconds=30, requires_incident_clip=False,
            ))
        db.flush()
        rows = {}
        if frame_offset is not None:
            last_frame = (
                now.timestamp() + frame_offset if type(frame_offset) is int else frame_offset
            )
            rows[camera.id] = {"last_frame_at": last_frame, "last_health_at": now.timestamp()}
        health_many = Mock(return_value=rows)
        monkeypatch.setattr(FrameBuffer, "health_many", health_many)

        results = assess_coverage(db, now)

        assert [r["status"] for r in results] == [("pass" if passes else "critical")] * 2
        assert [r["fresh_camera_ids"] for r in results] == [[camera.id] if passes else []] * 2
        health_many.assert_called_once_with([camera.id])


def test_coverage_keeps_existing_cases_open_during_telemetry_outage(monkeypatch):
    now = datetime(2026, 8, 21, 12, 0, tzinfo=timezone.utc)
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        store = Store(name="Coverage test store", country="Kenya")
        db.add(store)
        db.flush()
        db.add(Camera(name="Camera", brand="generic", connection_type="lan_rtsp",
                      host="127.0.0.1", store_id=store.id, status="online", last_seen_at=now))
        req = CriticalZoneRequirement(name="Entrance", store_id=store.id, zone_kind="entrance")
        db.add(req)
        db.flush()
        case = AssuranceCase(
            dedup_key=f"coverage:{req.id}:insufficient_fresh_cameras", case_type="coverage_gap",
            severity="critical", status="open", title="Existing coverage issue",
        )
        db.add(case)
        db.commit()
        monkeypatch.setattr(FrameBuffer, "health_many", Mock(
            side_effect=RedisConnectionError("synthetic Redis failure"),
        ))

        [result] = assess_coverage(db, now, persist=True)

        assert result["status"] == "warning"
        assert result["issues"] == ["camera_frame_telemetry_unavailable"]
        assert result["clip_retrievable"] is False
        assert case.status == "open"
        assert db.query(AssuranceCase).count() == 1


@pytest.mark.parametrize(("source_state", "clip_ok"), [
    ("current", True),
    ("older_candidate_valid", True),
    ("expired", False),
    ("stalled", False),
    ("header_only", False),
    ("missing", False),
    ("wrong_camera_file", False),
])
def test_coverage_requires_a_current_recording_with_media(
    monkeypatch, tmp_path, source_state, clip_ok,
):
    monkeypatch.setattr(settings, "recordings_dir", str(tmp_path))
    now = datetime(2026, 8, 21, 12, 0, tzinfo=timezone.utc)
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        store = Store(name="Coverage test store", country="Kenya")
        db.add(store)
        db.flush()
        camera = Camera(name="Coverage test camera", brand="generic",
                        connection_type="lan_rtsp", host="127.0.0.1",
                        store_id=store.id, status="online", last_seen_at=now)
        db.add_all([camera, CriticalZoneRequirement(
            name="Entrance evidence", store_id=store.id, zone_kind="entrance",
        )])
        db.flush()
        window_id = "20260821_1400"
        directory = tmp_path / "clips" / window_id / str(store.id)
        directory.mkdir(parents=True)
        owner = camera.id + 1 if source_state == "wrong_camera_file" else camera.id
        path = directory / f"{owner}.mp4"
        header = b"\x00\x00\x00\x08ftyp"
        media = b"\x00\x00\x00\x0cmdatdata"
        if source_state != "missing":
            path.write_bytes(header if source_state == "header_only" else header + media)
            written_at = now - timedelta(minutes=5 if source_state == "stalled" else 0)
            os.utime(path, (written_at.timestamp(), written_at.timestamp()))
        expired = source_state == "expired"
        db.add(RecordingClip(
            camera_id=camera.id, store_id=store.id, window_id=window_id, file_path=str(path),
            started_at=now - timedelta(hours=1),
            status="completed" if expired else "recording",
            ended_at=now - timedelta(minutes=10) if expired else None,
        ))
        if source_state == "older_candidate_valid":
            incomplete = directory / f"{camera.id}_new.mp4"
            incomplete.write_bytes(header)
            os.utime(incomplete, (now.timestamp(), now.timestamp()))
            db.add(RecordingClip(
                camera_id=camera.id, store_id=store.id, window_id=window_id,
                file_path=str(incomplete), started_at=now - timedelta(minutes=1),
                status="recording",
            ))
        db.commit()

        monkeypatch.setattr(FrameBuffer, "health_many", Mock(return_value={
            camera.id: {"last_frame_at": now.timestamp()},
        }))

        [result] = assess_coverage(db, now, persist=True)

        assert result["clip_retrievable"] is clip_ok
        assert result["status"] == ("pass" if clip_ok else "warning")
        assert result["issues"] == ([] if clip_ok else ["incident_clip_unavailable"])
        assert db.query(AssuranceCase).count() == (0 if clip_ok else 1)


def test_missed_event_rejects_camera_from_another_store():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        first = Store(name="First", country="Kenya")
        second = Store(name="Second", country="Kenya")
        db.add_all([first, second])
        db.flush()
        camera = Camera(
            name="Second Channel 1", site="Second", brand="dahua",
            connection_type="nvr_dahua", host="127.0.0.1",
            store_id=second.id,
        )
        db.add(camera)
        db.commit()

        body = MissedEventIn(
            source_ref="manual-test-1", store_id=first.id,
            camera_id=camera.id,
            occurred_at=datetime.now(timezone.utc),
            report_text="A person entered the protected stockroom.",
            label="intrusion",
        )
        with pytest.raises(HTTPException, match="does not belong") as exc:
            report_missed_event(
                body, db=db,
                user=SimpleNamespace(id=1, email="reviewer@example.test"),
            )

        assert exc.value.status_code == 422
        assert db.query(AssuranceCase).count() == 0


def test_missed_event_without_identified_camera_stays_pending_investigation():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        store = Store(name="Unmapped Incident Store", country="Kenya")
        db.add(store)
        db.commit()

        result = report_missed_event(
            MissedEventIn(
                source_ref="manual-test-unmapped", store_id=store.id,
                occurred_at=datetime.now(timezone.utc),
                report_text="A stockroom incident had no corresponding alert.",
                label="stockroom_access",
            ),
            db=db,
            user=SimpleNamespace(id=1, email="reviewer@example.test"),
        )

        assert result["root_cause"] == "camera_unconfirmed"
        assert result["training_status"] == (
            "blocked_pending_camera_identification"
        )
        case = db.get(AssuranceCase, result["case_id"])
        assert case.camera_id is None
        assert case.root_cause == "camera_unconfirmed"


def test_missed_event_with_evidence_ignores_stale_current_camera_status():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        store = Store(name="Evidence Store", country="Kenya")
        db.add(store)
        db.flush()
        camera = Camera(
            name="Evidence Camera", site="Evidence Store", brand="dahua",
            connection_type="nvr_dahua", host="127.0.0.1",
            status="offline", store_id=store.id,
        )
        camera.zones.append(Zone(
            name="Entrance", shape="polygon",
            polygon_coords_json=[[0, 0], [1, 0], [1, 1]],
            detection_types_json=["shutter"],
        ))
        db.add(camera)
        db.commit()

        result = report_missed_event(
            MissedEventIn(
                source_ref="evidence-backed-historical-miss",
                store_id=store.id,
                camera_id=camera.id,
                occurred_at=datetime.now(timezone.utc),
                report_text="A retained frame shows a missed shutter event.",
                label="shutter",
                evidence_path="/data/recordings/missed-events/frame.jpg",
            ),
            db=db,
            user=SimpleNamespace(id=1, email="reviewer@example.test"),
        )

        assert result["root_cause"] == "detector_false_negative"
        assert result["training_status"] == (
            "sample_created_pending_bbox_verification"
        )
