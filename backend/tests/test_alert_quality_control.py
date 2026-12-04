from datetime import datetime, timedelta, timezone
from hashlib import sha256

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.database import Base
from app.api.alerts import _to_alert_out, alert_clip, alerts_summary, get_alert, resolve_all
from app.models import (
    Alert, AlertQualityControl, AlertReviewDecision, AssuranceCase, Camera,
    DetectionEvent, RecordingClip, Store, User, Zone,
)
from app.operations.assurance import _alert_has_retrievable_evidence, create_alert_quality_cases
from app.services.alert_feedback import record_verdict
from app.tasks.alerting import _info_notification_allowed
from app.services.alert_quality import (
    _wilson_lower_bound, apply_quality_control, pair_metrics,
    quality_scorecards, refresh_pair_control,
    set_manual_mode,
)


@pytest.fixture()
def db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


def _camera(db):
    cam = Camera(name="Junction Channel 1", site="Vivo Junction",
                 brand="dahua", connection_type="nvr_dahua",
                 host="127.0.0.1")
    db.add(cam)
    db.flush()
    return cam


def _alert(db, cam, status="new", *, clip=False, age_minutes=0):
    ev = DetectionEvent(camera_id=cam.id, detection_type="intrusion",
                        confidence=.9, bbox_json=[0, 0, 1, 1],
                        clip_path="/clip.mp4" if clip else None,
                        timestamp=datetime.now(timezone.utc)
                                  - timedelta(minutes=age_minutes))
    db.add(ev)
    db.flush()
    alert = Alert(event_id=ev.id, status=status,
                  created_at=ev.timestamp)
    db.add(alert)
    db.flush()
    return alert, ev


def test_false_rate_opens_quarantine_and_does_not_auto_recover(db):
    cam = _camera(db)
    for index in range(20):
        _alert(db, cam, "dismissed" if index < 10 else "confirmed",
               age_minutes=index)
    state = refresh_pair_control(db, cam.id, "intrusion")
    assert state.mode == "quarantined"
    assert state.last_sample_size == 20
    assert state.last_false_rate == pytest.approx(.5)

    # A later good sample does not silently re-enable notifications.
    _alert(db, cam, "confirmed")
    state = refresh_pair_control(db, cam.id, "intrusion")
    assert state.mode == "quarantined"


def test_quarantined_alert_retains_evidence_but_suppresses_escalation(db):
    cam = _camera(db)
    state = AlertQualityControl(camera_id=cam.id,
                                detection_type="intrusion",
                                mode="quarantined", reason="poor precision")
    db.add(state)
    alert, event = _alert(db, cam, clip=True)
    apply_quality_control(db, alert, event)

    assert alert.id is not None
    assert event.clip_path == "/clip.mp4"
    assert alert.review_only is True
    assert alert.notification_suppressed is True
    assert alert.training_eligible is False
    assert event.extra["quality_control"]["training_eligible"] is False

    item = _to_alert_out(alert, event, cam, None, None)
    assert item.review_only is True
    assert item.notification_suppressed is True
    assert item.quality_mode == "quarantined"
    assert item.quality_reason == "poor precision"
    assert item.clip_status == "pending"


def test_alert_without_video_surfaces_snapshot_timeline_fallback(db):
    cam = _camera(db)
    alert, event = _alert(db, cam, age_minutes=10)
    alert.snapshot_paths = ["/snapshots/one.jpg", "/snapshots/two.jpg"]
    db.flush()

    item = _to_alert_out(alert, event, cam, None, None)

    assert item.clip_url is None
    assert item.clip_status == "unavailable"
    assert item.snapshot_count == 2
    assert item.snapshot_paths == ["/snapshots/one.jpg", "/snapshots/two.jpg"]


@pytest.mark.parametrize(
    "storage",
    ["valid", "missing", "empty", "directory", "outside", "outside_link",
     "other_alert", "other_alert_link"],
)
def test_alert_feed_and_playback_agree_on_clip_availability(db, tmp_path, monkeypatch, storage):
    monkeypatch.setattr(settings, "recordings_dir", str(tmp_path))
    cam = _camera(db)
    alert, event = _alert(db, cam, age_minutes=10)
    directory = tmp_path / "alert_clips"
    directory.mkdir()
    clip = directory / f"{alert.id}.mp4"
    if storage == "valid":
        clip.write_bytes(b"test evidence")
    elif storage == "empty":
        clip.touch()
    elif storage == "directory":
        clip.mkdir()
    else:
        if storage in {"other_alert", "other_alert_link"}:
            other_alert, _ = _alert(db, cam, age_minutes=9)
            unrelated = directory / f"{other_alert.id}.mp4"
        elif storage in {"outside", "outside_link"}:
            unrelated = tmp_path / "alert_clips_sibling" / f"{alert.id}.mp4"
            unrelated.parent.mkdir()
        else:
            assert storage == "missing"
            unrelated = None
        if unrelated is not None:
            unrelated.write_bytes(b"unrelated test file")
            if storage.endswith("_link"):
                try:
                    clip.symlink_to(unrelated)
                except OSError as exc:
                    if getattr(exc, "winerror", None) == 1314:
                        pytest.skip("Windows denied symbolic-link creation")
                    raise
            else:
                clip = unrelated
    event.extra = {"alert_clip_path": str(clip)}

    item = _to_alert_out(alert, event, cam, None, None)

    if storage == "valid":
        assert item.clip_url == f"/api/alerts/{alert.id}/clip"
        assert item.clip_status == "ready"
        response = alert_clip(alert.id, db=db, _u=None)
        assert response.path == str(clip.resolve())
        assert response.media_type == "video/mp4"
        assert get_alert(alert.id, db=db, _u=None).clip_status == "ready"
    else:
        assert item.clip_url is None
        assert item.clip_status == "unavailable"
        with pytest.raises(HTTPException) as exc:
            alert_clip(alert.id, db=db, _u=None)
        assert exc.value.status_code == 404

def test_alert_details_and_playback_check_the_recorded_clip_digest(db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "recordings_dir", str(tmp_path))
    camera = _camera(db)
    alert, event = _alert(db, camera)
    directory = tmp_path / "alert_clips"
    directory.mkdir()
    clip = directory / f"{alert.id}.mp4"
    original = b"original footage"
    replacement = b"modified footage"
    assert len(original) == len(replacement)
    clip.write_bytes(original)
    event.extra = {
        "alert_clip_path": str(clip),
        "alert_clip_sha256": sha256(original).hexdigest(),
    }

    response = alert_clip(alert.id, db=db, _u=None)

    assert response.path == str(clip.resolve())
    assert response.headers["accept-ranges"] == "bytes"
    assert get_alert(alert.id, db=db, _u=None).clip_status == "ready"

    clip.write_bytes(replacement)
    # The bulk feed avoids hashing every listed video.
    assert _to_alert_out(alert, event, camera, None).clip_status == "ready"
    detail = get_alert(alert.id, db=db, _u=None)
    assert detail.clip_status == "unavailable"
    assert detail.clip_url is None
    with pytest.raises(HTTPException) as exc:
        alert_clip(alert.id, db=db, _u=None)
    assert exc.value.status_code == 404


@pytest.mark.parametrize(
    ("rule", "opened_at", "clip_at", "available"),
    [
        ("shop_opened_via_occupancy", "2026-12-04T09:00:00+03:00", "2026-12-04T06:00:00Z", True),
        ("shop_opened_late", "2026-12-04T09:00:00+03:00", "2026-12-04T06:12:00Z", False),
        ("shop_opened_inferred", "2026-12-04T09:00:00+03:00", None, False),
        ("shop_opened", "2026-12-04T09:00:00+03:00", "2026-12-04T06:00:00", False),
        ("shop_opened", "2026-12-04T09:00:00", "2026-12-04T06:00:00Z", False),
        ("shop_opened", "2026-12-04T10:00:00+03:00", "2026-12-04T07:00:00Z", False),
        ("shop_opened", None, None, True),
        ("shop_closed", "2026-12-04T09:00:00+03:00", None, True),
    ],
)
def test_alert_review_requires_clip_timing_to_match_opening_observation(
    db, tmp_path, monkeypatch, rule, opened_at, clip_at, available,
):
    monkeypatch.setattr(settings, "recordings_dir", str(tmp_path))
    camera = _camera(db)
    alert, event = _alert(db, camera, age_minutes=10)
    event.detection_type = "shop_open_close"
    event.timestamp = datetime(2026, 12, 4, 6, 12, tzinfo=timezone.utc)
    directory = tmp_path / "alert_clips"
    directory.mkdir()
    clip = directory / f"{alert.id}.mp4"
    footage = b"test footage"
    clip.write_bytes(footage)
    event.extra = {
        "rule": rule,
        "alert_clip_path": str(clip),
        "alert_clip_sha256": sha256(footage).hexdigest(),
    }
    if opened_at is not None:
        event.extra["opened_at_iso"] = opened_at
    if clip_at is not None:
        event.extra["alert_clip_event_timestamp"] = clip_at
    db.flush()

    if available:
        assert alert_clip(alert.id, db=db, _u=None).path == str(clip.resolve())
    else:
        with pytest.raises(HTTPException) as exc:
            alert_clip(alert.id, db=db, _u=None)
        assert exc.value.status_code == 404

    expected_status = "ready" if available else "unavailable"
    assert _to_alert_out(alert, event, camera, None).clip_status == expected_status
    assert get_alert(alert.id, db=db, _u=None).clip_status == expected_status
    assert _alert_has_retrievable_evidence(alert, event) is available
    assert clip.read_bytes() == footage


@pytest.mark.parametrize(("source", "missing"), [
    ("none", True),
    ("covering", False),
    ("later", True),
    ("empty", True),
    ("pruned", True),
])
def test_alert_detail_identifies_missing_source_recording(db, source, missing):
    camera = _camera(db)
    alert, event = _alert(db, camera)
    if source != "none":
        db.add(RecordingClip(
            camera_id=camera.id, window_id="synthetic-window",
            file_path="clip.mp4" if source != "pruned" else None,
            started_at=event.timestamp + timedelta(seconds=1 if source == "later" else -1),
            file_size_mb=0 if source == "empty" else 1,
            status="deleted" if source == "pruned" else "completed",
        ))
        db.flush()

    detail = get_alert(alert.id, db=db, _u=None)

    assert detail.clip_source_missing is missing
    assert detail.clip_status == "pending"
    assert _to_alert_out(alert, event, camera, None).clip_source_missing is None


@pytest.mark.parametrize(("source_time", "wrong_store", "missing"), [
    ("observed", False, False),
    ("observed", True, True),
    ("saved", False, True),
])
def test_alert_detail_uses_opening_observation_for_source_recording(db, source_time, wrong_store, missing):
    store = Store(name="Synthetic Store", country="Kenya", timezone="Africa/Nairobi")
    db.add(store)
    db.flush()
    camera = _camera(db)
    entrance = _camera(db)
    camera.store_id = entrance.store_id = store.id
    db.add(Zone(
        camera_id=entrance.id, name="Synthetic Door", polygon_coords_json=[],
        detection_types_json=["entry_exit"],
    ))
    alert, event = _alert(db, camera)
    observed = event.timestamp - timedelta(minutes=10)
    event.detection_type = "shop_open_close"
    event.extra = {"rule": "shop_opened_inferred", "opened_at_iso": observed.isoformat()}
    source_at = observed if source_time == "observed" else event.timestamp
    db.add(RecordingClip(
        camera_id=entrance.id, store_id=store.id + int(wrong_store),
        window_id="synthetic-window", file_path="clip.mp4",
        started_at=source_at - timedelta(minutes=1), ended_at=source_at + timedelta(minutes=1),
        file_size_mb=1, status="completed",
    ))
    db.flush()

    assert get_alert(alert.id, db=db, _u=None).clip_source_missing is missing


def test_operational_summary_separates_quarantined_evidence(db):
    cam = _camera(db)
    operational, _ = _alert(db, cam)
    calibration, _ = _alert(db, cam)
    calibration.review_only = True
    calibration.notification_suppressed = True
    db.flush()

    summary = alerts_summary.__wrapped__(db=db, _u=None, store_id=None)

    assert summary["today_count"] == 2
    assert summary["operational_today_count"] == 1
    assert summary["calibration_today"] == 1
    assert summary["urgent"] == 1
    assert summary["critical_today"] == 1
    assert summary["unread_urgent"] == 1


def test_resolve_all_never_closes_quarantined_review_evidence(db):
    cam = _camera(db)
    operational, _ = _alert(db, cam)
    calibration, _ = _alert(db, cam)
    calibration.review_only = True
    calibration.notification_suppressed = True
    user = User(email="operator@example.test", password_hash="not-used",
                role="operator")
    db.add(user)
    db.commit()

    result = resolve_all(db=db, user=user, store_id=None,
                         since=None, until=None)

    db.refresh(operational)
    db.refresh(calibration)
    assert result == {"resolved": 1}
    assert operational.status == "confirmed"
    assert calibration.status == "new"


def test_release_is_evidence_gated_but_force_is_attributed(db):
    cam = _camera(db)
    state = AlertQualityControl(
        camera_id=cam.id, detection_type="intrusion", mode="quarantined",
        reviewed_count_at_quarantine=0, reason="poor precision")
    db.add(state)
    for _ in range(5):
        _alert(db, cam, "confirmed")
    with pytest.raises(ValueError, match="20 post-quarantine"):
        set_manual_mode(db, cam.id, "intrusion", "active",
                        reason="walkthrough looked good", actor="admin@vivo")
    released = set_manual_mode(
        db, cam.id, "intrusion", "active",
        reason="Emergency admin release after physical acceptance test",
        actor="admin@vivo", force=True)
    assert released.mode == "active"
    assert released.source == "manual"
    assert released.changed_by == "admin@vivo"


def test_scorecard_is_honest_about_precision_recall_and_agreement(db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "recordings_dir", str(tmp_path))
    cam = _camera(db)
    alert, event = _alert(db, cam, "confirmed")
    clip = tmp_path / "alert_clips" / f"{alert.id}.mp4"
    clip.parent.mkdir()
    clip.write_bytes(b"test evidence")
    event.extra = {"alert_clip_path": str(clip)}
    _alert(db, cam, "dismissed")
    _alert(db, cam, "new")
    cards = quality_scorecards(db)
    card = cards[0]
    assert card["true_alerts"] == 1
    assert card["false_alerts"] == 1
    assert card["unreviewed_alerts"] == 1
    assert card["reviewed_sample_size"] == 2
    assert card["precision"] == pytest.approx(.5)
    assert card["precision_lower_bound_95"] < card["precision"]
    assert card["target_99_evidence_met"] is False
    assert card["recall"] is None
    assert "missed events" in card["recall_limitation"]
    assert card["incident_clips_available"] == 1
    assert card["clip_eligible_alerts"] == 1
    assert card["clip_ineligible_alerts"] == 2
    assert card["clip_eligibility_unknown"] == 0
    assert card["clip_availability_rate"] == 1.0
    assert "checksums" in card["clip_availability_limitation"]
    assert card["reviewer_agreement"] is None


def test_scorecard_counts_legacy_alert_owned_clip_without_a_digest(db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "recordings_dir", str(tmp_path))
    cam = _camera(db)
    alert, event = _alert(db, cam, "confirmed")
    clip = tmp_path / "alert_clips" / f"{alert.id}.mp4"
    clip.parent.mkdir()
    clip.write_bytes(b"test evidence")
    event.extra = {"alert_clip_path": str(clip)}
    db.commit()

    card = quality_scorecards(db)[0]
    assert card["incident_clips_available"] == 1
    assert card["clip_eligible_alerts"] == 1
    assert card["clip_availability_rate"] == 1.0


@pytest.mark.parametrize("source", ["another_alert", "outside", "legacy_column", "wrong_event_time"])
def test_scorecard_retains_unplayable_references_only_in_denominator(db, tmp_path, monkeypatch, source):
    monkeypatch.setattr(settings, "recordings_dir", str(tmp_path))
    cam = _camera(db)
    alert, event = _alert(db, cam, "confirmed")
    clip_dir = tmp_path / "alert_clips"
    clip_dir.mkdir()
    clip = clip_dir / f"{alert.id}.mp4"
    if source == "another_alert":
        clip = clip_dir / f"{alert.id + 1}.mp4"
    elif source == "outside":
        clip = tmp_path / clip.name
    clip.write_bytes(b"test evidence")
    if source == "legacy_column":
        event.clip_path = str(clip)
    else:
        event.extra = {"alert_clip_path": str(clip)}
    if source == "wrong_event_time":
        event.detection_type = "shop_open_close"
        event.extra = {
            **event.extra,
            "rule": "shop_opened_late",
            "opened_at_iso": (event.timestamp - timedelta(minutes=5)).isoformat(),
            "alert_clip_event_timestamp": event.timestamp.isoformat(),
        }
    db.commit()

    assert get_alert(alert.id, db=db, _u=None).clip_url is None
    card = quality_scorecards(db)[0]
    assert card["incident_clips_available"] == 0
    assert card["clip_eligible_alerts"] == 1
    assert card["clip_availability_rate"] == 0.0


@pytest.mark.parametrize("storage", ["missing", "empty", "directory"])
def test_unusable_clip_reference_stays_in_denominator(db, tmp_path, monkeypatch, storage):
    monkeypatch.setattr(settings, "recordings_dir", str(tmp_path))
    cam = _camera(db)
    alert, event = _alert(db, cam, "confirmed")
    clip = tmp_path / "alert_clips" / f"{alert.id}.mp4"
    clip.parent.mkdir()
    if storage == "empty":
        clip.touch()
    elif storage == "directory":
        clip.mkdir()
    event.extra = {"alert_clip_path": str(clip)}
    db.commit()

    card = quality_scorecards(db)[0]

    assert card["incident_clips_available"] == 0
    assert card["clip_eligible_alerts"] == 1
    assert card["clip_availability_rate"] == 0.0


def test_scorecard_excludes_alert_without_recording_from_clip_sla(db):
    cam = _camera(db)
    _alert(db, cam, "confirmed")

    card = quality_scorecards(db)[0]

    assert card["incident_clips_available"] == 0
    assert card["clip_eligible_alerts"] == 0
    assert card["clip_ineligible_alerts"] == 1
    assert card["clip_eligibility_unknown"] == 0
    assert card["clip_availability_rate"] is None


def test_scorecard_uses_retained_recording_as_legacy_clip_denominator(db):
    cam = _camera(db)
    _alert_row, event = _alert(db, cam, "confirmed")
    db.add(RecordingClip(
        camera_id=cam.id, store_id=cam.store_id,
        window_id="legacy-test", file_path=None,
        started_at=event.timestamp - timedelta(seconds=30),
        ended_at=event.timestamp + timedelta(seconds=30),
        status="deleted",
    ))
    db.commit()

    card = quality_scorecards(db)[0]

    assert card["incident_clips_available"] == 0
    assert card["clip_eligible_alerts"] == 1
    assert card["clip_ineligible_alerts"] == 0
    assert card["clip_availability_rate"] == 0.0


@pytest.mark.parametrize(("camera_kind", "coverage_at", "expected"), [
    ("entrance", "observed", True),
    ("entrance", "before_cutoff", True),
    ("entrance_legacy_store", "observed", True),
    ("event_camera", "observed", True),
    ("entrance", "saved", False),
    ("other_same_store", "both", False),
    ("stale_store_ownership", "both", False),
    ("declared_store_conflict", "both", False),
    ("anchor_is_entrance", "both", False),
    ("empty_entrance", "both", False),
    ("entrance", "invalid_observation", None),
])
def test_opening_clip_sla_requires_recording_at_the_observed_time(
    db, camera_kind, coverage_at, expected,
):
    now = datetime.now(timezone.utc)
    store = Store(name="Synthetic Store", country="Kenya", timezone="Africa/Nairobi")
    db.add(store)
    db.flush()
    camera = _camera(db)
    source = camera if camera_kind == "event_camera" else _camera(db)
    camera.store_id = source.store_id = store.id
    if camera_kind != "event_camera":
        db.add(Zone(
            camera_id=source.id, name="Synthetic Area", polygon_coords_json=[],
            detection_types_json=["counter" if camera_kind == "other_same_store" else "entry_exit"],
        ))
    if camera_kind == "anchor_is_entrance":
        db.add(Zone(
            camera_id=camera.id, name="Synthetic Anchor", polygon_coords_json=[],
            detection_types_json=["entry_exit"],
        ))
    _, event = _alert(db, camera, "confirmed")
    # Opening observation is before the report's alert cutoff, while the
    # delayed alert itself is inside the report.
    observed = now - timedelta(minutes=5, days=int(coverage_at == "before_cutoff"))
    event.detection_type = "shop_open_close"
    event.extra = {
        "rule": "shop_opened_inferred",
        "opened_at_iso": (
            observed.replace(tzinfo=None).isoformat()
            if coverage_at == "invalid_observation" else observed.isoformat()
        ),
    }
    if camera_kind == "declared_store_conflict":
        event.extra["store_id"] = store.id + 1
    started = event.timestamp if coverage_at == "saved" else observed
    ended = event.timestamp if coverage_at == "both" else started
    db.add(RecordingClip(
        camera_id=source.id, window_id="legacy-window", status="deleted",
        store_id=(None if camera_kind == "entrance_legacy_store"
                  else store.id + int(camera_kind == "stale_store_ownership")),
        started_at=started - timedelta(minutes=1),
        ended_at=ended + timedelta(minutes=1),
        file_size_mb=0 if camera_kind == "empty_entrance" else 1,
    ))
    db.flush()

    card = quality_scorecards(db, days=1)[0]
    assert card["incident_clips_available"] == 0
    assert card["clip_eligible_alerts"] == int(expected is True)
    assert card["clip_ineligible_alerts"] == int(expected is False)
    assert card["clip_eligibility_unknown"] == int(expected is None)
    assert card["clip_availability_rate"] == (0.0 if expected is True else None)


def test_threshold_crossing_verdict_is_not_sent_to_training(db, monkeypatch):
    cam = _camera(db)
    for index in range(19):
        _alert(db, cam, "dismissed" if index < 9 else "confirmed",
               age_minutes=index + 1)
    current, _ = _alert(db, cam)
    user = User(email="reviewer@vivo", password_hash="x", role="operator")
    db.add(user)
    db.commit()
    called = []
    monkeypatch.setattr("app.training.feedback_loop.mark_dismissed",
                        lambda *_args: called.append(True))

    record_verdict(db, current.id, "dismiss", user)
    db.refresh(current)
    assert current.review_only is True
    assert current.notification_suppressed is True
    assert current.training_eligible is False
    assert called == []
    decisions = db.query(AlertReviewDecision).filter_by(alert_id=current.id).all()
    assert [(row.reviewer_id, row.verdict) for row in decisions] == [
        (user.id, "dismissed")]


def test_scorecard_measures_latest_distinct_reviewer_disagreement(db):
    cam = _camera(db)
    alert, _ = _alert(db, cam, "confirmed", clip=True)
    first = User(email="first@vivo", password_hash="x", role="operator")
    second = User(email="second@vivo", password_hash="x", role="operator")
    db.add_all([first, second])
    db.flush()
    # History remains append-only. The first reviewer's latest position is
    # dismissed, which disagrees with the second reviewer's confirmation.
    db.add_all([
        AlertReviewDecision(alert_id=alert.id, reviewer_id=first.id,
                            verdict="confirmed"),
        AlertReviewDecision(alert_id=alert.id, reviewer_id=first.id,
                            verdict="dismissed"),
        AlertReviewDecision(alert_id=alert.id, reviewer_id=second.id,
                            verdict="confirmed"),
    ])
    db.commit()
    card = quality_scorecards(db)[0]
    assert card["multi_reviewer_alerts"] == 1
    assert card["reviewer_agreement"] == 0
    assert card["reviewer_agreement_count"] == 0
    assert card["reviewer_disagreement_count"] == 1
    assert db.query(AlertReviewDecision).count() == 3


def test_resolving_alert_does_not_erase_append_only_human_verdict(db):
    cam = _camera(db)
    alert, _event = _alert(db, cam, "resolved", clip=True)
    reviewer = User(email="reviewer@vivo", password_hash="x", role="operator")
    db.add(reviewer)
    db.flush()
    db.add(AlertReviewDecision(
        alert_id=alert.id, reviewer_id=reviewer.id, verdict="confirmed"))
    db.commit()

    card = quality_scorecards(db)[0]
    metrics = pair_metrics(db, cam.id, "intrusion")

    assert card["true_alerts"] == 1
    assert card["reviewed_sample_size"] == 1
    assert metrics["true_alerts"] == 1
    assert metrics["sample_size"] == 1


def test_99_percent_gate_requires_sample_size_and_confidence():
    assert _wilson_lower_bound(299, 300) < .99
    assert _wilson_lower_bound(300, 300) >= .99


def test_overdue_review_only_critical_alert_opens_accountable_case(db):
    cam = _camera(db)
    alert, event = _alert(db, cam, age_minutes=10)
    alert.review_only = True
    alert.training_eligible = False
    alert.notification_suppressed = True
    event.extra = {"quality_control": {"mode": "quarantined"}}
    db.commit()

    count = create_alert_quality_cases(db, now=datetime.now(timezone.utc))
    assert count == 1
    case = db.query(AssuranceCase).one()
    assert case.severity == "critical"
    assert "review SLA" in case.title
    assert case.evidence["accountable_owner"] == "Loss Prevention Operations"
    assert case.evidence["quality_mode"] == "quarantined"
    assert "quality_controlled_review_sla_breached" in case.evidence["issues"]
    create_alert_quality_cases(db, now=datetime.now(timezone.utc))
    assert db.query(AssuranceCase).count() == 1


def test_routine_info_update_has_no_incident_sla_case(db):
    cam = _camera(db)
    alert, event = _alert(db, cam, age_minutes=120)
    event.detection_type = "shop_open_close"
    event.extra = {"rule": "shop_daily_summary", "priority": "info"}
    db.commit()

    assert create_alert_quality_cases(
        db, now=datetime.now(timezone.utc),
    ) == 0
    assert db.query(AssuranceCase).count() == 0
    assert alert.status == "new"


def test_infrastructure_fault_needs_ack_but_not_cctv_evidence(db):
    cam = _camera(db)
    _alert_row, event = _alert(db, cam, age_minutes=31)
    event.detection_type = "system_health"
    event.extra = {"cls": "inference_capacity_fault", "priority": "high"}
    db.commit()

    assert create_alert_quality_cases(
        db, now=datetime.now(timezone.utc),
    ) == 1
    case = db.query(AssuranceCase).one()
    assert case.evidence["issues"] == ["acknowledgement_sla_breached"]


def test_historical_backlog_counts_only_actionable_alerts(db):
    cam = _camera(db)
    routine_alert, routine_event = _alert(db, cam, age_minutes=8 * 24 * 60)
    routine_event.detection_type = "sales_floor_insight"
    routine_event.extra = {"rule": "baseline", "priority": "info"}
    actionable_alert, actionable_event = _alert(
        db, cam, age_minutes=8 * 24 * 60,
    )
    actionable_event.extra = {"priority": "high"}
    db.commit()

    assert create_alert_quality_cases(
        db, now=datetime.now(timezone.utc),
    ) == 1
    backlog = db.query(AssuranceCase).one()
    assert backlog.dedup_key == "alert-quality:historical-backlog"
    assert backlog.evidence["unresolved_actionable_alerts"] == 1
    assert routine_alert.status == actionable_alert.status == "new"


def test_verified_recorder_clip_clears_missing_evidence_case(db, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "recordings_dir", str(tmp_path))
    cam = _camera(db)
    alert, event = _alert(db, cam, age_minutes=1)
    now = datetime.now(timezone.utc)

    assert create_alert_quality_cases(db, now=now) == 1
    case = db.query(AssuranceCase).one()
    assert case.evidence["issues"] == ["evidence_missing"]
    assert case.status == "open"

    clip = tmp_path / "alert_clips" / f"{alert.id}.mp4"
    clip.parent.mkdir()
    verified_bytes = b"verified recording"
    clip.write_bytes(b"unexpected recording")
    event.extra = {
        "alert_clip_path": str(clip),
        "alert_clip_sha256": sha256(verified_bytes).hexdigest(),
    }
    db.commit()

    assert create_alert_quality_cases(db, now=now) == 1
    assert case.status == "open"

    clip.write_bytes(verified_bytes)
    assert create_alert_quality_cases(db, now=now) == 0
    db.flush()
    db.refresh(case)
    assert case.status == "resolved"
    assert case.resolved_at is not None
    assert alert.status == "new"


@pytest.mark.parametrize(("kind", "playable"), [
    ("thumbnail", True),
    ("empty_thumbnail", False),
    ("filmstrip", True),
    ("other_alert_filmstrip", False),
    ("legacy_clip", True),
    ("other_alert_clip", False),
    ("clip_column_only", False),
])
def test_quality_cases_require_playable_alert_evidence(db, monkeypatch, tmp_path, kind, playable):
    monkeypatch.setattr(settings, "recordings_dir", str(tmp_path))
    alert, event = _alert(db, _camera(db), age_minutes=1)

    if kind.endswith("thumbnail"):
        path = tmp_path / "snapshots" / "event.jpg"
        event.thumbnail_path = str(path)
    elif kind.endswith("filmstrip"):
        owner = alert.id if kind == "filmstrip" else alert.id + 1
        path = tmp_path / "alert_snaps" / "1" / str(owner) / "frame.jpg"
        alert.snapshot_paths = [str(path)]
    else:
        owner = alert.id + 1 if kind == "other_alert_clip" else alert.id
        path = tmp_path / "alert_clips" / f"{owner}.mp4"
        if kind == "clip_column_only":
            event.clip_path = str(path)
        else:
            event.extra = {"alert_clip_path": str(path)}

    path.parent.mkdir(parents=True)
    path.write_bytes(b"" if kind == "empty_thumbnail" else b"synthetic evidence")
    db.commit()

    count = create_alert_quality_cases(db, now=datetime.now(timezone.utc))

    assert count == (0 if playable else 1)
    if not playable:
        assert db.query(AssuranceCase).one().evidence["issues"] == ["evidence_missing"]
    assert alert.status == "new"


def test_direct_task_notification_obeys_persisted_quality_decision():
    class Event:
        extra = {"quality_control": {"notification_suppressed": True}}

    assert _info_notification_allowed(Event()) is False


def test_live_publish_gate_rejects_a_rolled_back_alert(db):
    from app.services.alert_quality import alert_is_publishable

    camera = _camera(db)
    db.commit()
    alert, event = _alert(db, camera)
    alert_id, event_id = alert.id, event.id
    db.rollback()

    assert not alert_is_publishable(db, alert_id=alert_id, event_id=event_id)


def test_live_publish_gate_requires_matching_evidence_and_unsuppressed_notification(db):
    from app.services.alert_quality import alert_is_publishable

    camera = _camera(db)
    alert, event = _alert(db, camera)
    _, other_event = _alert(db, camera)
    db.commit()

    assert alert_is_publishable(db, alert_id=alert.id, event_id=event.id)
    assert not alert_is_publishable(db, alert_id=alert.id, event_id=other_event.id)

    alert.notification_suppressed = True
    db.commit()
    assert not alert_is_publishable(db, alert_id=alert.id, event_id=event.id)
