from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.api.operations import (
    RecallSampleBatchIn, RecallSampleReviewIn, generate_recall_samples,
    list_cases, recall_sample_clip, review_recall_sample,
)
from app.database import Base
from app.models import (
    Alert, AssuranceCase, Camera, DetectionEvent, GovernanceAuditLog, RecordingClip, Store, User,
)
from app.services.alert_quality import quality_scorecards
from app.tasks.operations_assurance import extract_recall_sample


def _base(db: Session):
    store = Store(name="Recall Store", country="Kenya")
    users = [
        User(email=f"reviewer-{index}@example.test", password_hash="x",
             role="operator") for index in range(1, 4)
    ]
    camera = Camera(name="Recall Camera", site="Recall Store", brand="dahua",
                    connection_type="nvr_dahua", host="127.0.0.1",
                    status="online", ai_enabled=True)
    db.add_all([store, *users]); db.flush()
    camera.store_id = store.id
    db.add(camera); db.flush()
    return store, camera, users


def _sample(db: Session, camera: Camera, *, started: datetime,
            status: str = "pending_primary_review") -> AssuranceCase:
    case = AssuranceCase(
        dedup_key=f"recall-test:{camera.id}:{started.isoformat()}",
        case_type="recall_sample", severity="medium", status=status,
        store_id=camera.store_id, camera_id=camera.id,
        title="Blind random-footage recall sample",
        evidence={"extraction_status": "ready",
                  "sample_started_at": started.isoformat(),
                  "duration_seconds": 30},
        training_status="not_training_evidence_pending_review",
    )
    db.add(case); db.commit()
    return case


def test_generate_recall_batch_is_reproducible_and_queues_extraction(
    tmp_path, monkeypatch,
):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        store, camera, users = _base(db)
        monkeypatch.setattr("app.api.operations.settings.recordings_dir", str(tmp_path))
        window = "20261202_1400"
        source_dir = tmp_path / "clips" / window / str(store.id)
        source_dir.mkdir(parents=True)
        recording = source_dir / f"{camera.id}.mp4"
        recording.write_bytes(b"retained-video-placeholder")
        started = datetime.now(timezone.utc) - timedelta(minutes=10)
        db.add(RecordingClip(
            camera_id=camera.id, store_id=store.id, window_id=window,
            file_path=str(recording), started_at=started,
            ended_at=started + timedelta(minutes=5), status="completed",
        ))
        db.commit()
        queued: list[int] = []
        monkeypatch.setattr(
            "app.tasks.operations_assurance.extract_recall_sample.delay",
            lambda case_id: queued.append(case_id),
        )
        probe = Mock(return_value=300)
        monkeypatch.setattr("app.api.operations._media_duration_seconds", probe)
        other_camera_file = source_dir / f"{camera.id + 1}.mp4"
        other_camera_file.write_bytes(b"wrong camera")
        db.add(RecordingClip(
            camera_id=camera.id, store_id=store.id, window_id=window,
            file_path=str(other_camera_file), started_at=started,
            ended_at=started + timedelta(minutes=5), status="completed",
        ))
        db.commit()

        result = generate_recall_samples(
            RecallSampleBatchIn(sample_count=1, duration_seconds=30,
                                seed="repeatable-campaign"),
            db=db, user=users[0],
        )

        case = db.get(AssuranceCase, result["case_ids"][0])
        assert result["created"] == 1
        assert queued == [case.id]
        assert case.evidence["seed_hash"] == result["seed_hash"]
        assert str(recording) not in str(case.evidence)
        assert probe.call_args.args[0] == str(recording)
        assert case.status == "pending_evidence"
        assert case.store_id == store.id
        assert case.camera_id == camera.id

        repeated = generate_recall_samples(
            RecallSampleBatchIn(sample_count=1, duration_seconds=30,
                                seed="repeatable-campaign"),
            db=db, user=users[0],
        )
        assert repeated["created"] == 0
        assert repeated["reused"] == 1
        assert repeated["case_ids"] == [case.id]

        case.status = "evidence_unavailable"
        second_recording = source_dir / f"{camera.id}_retry.mp4"
        second_recording.write_bytes(b"second-retained-video-placeholder")
        db.add(RecordingClip(
            camera_id=camera.id, store_id=store.id, window_id=window,
            file_path=str(second_recording), started_at=started - timedelta(minutes=5),
            ended_at=started, status="completed",
        ))
        db.commit()

        replacement = generate_recall_samples(
            RecallSampleBatchIn(sample_count=1, duration_seconds=30,
                                seed="repeatable-campaign"),
            db=db, user=users[0],
        )
        assert replacement["created"] == 1
        assert replacement["case_ids"] != [case.id]


def test_double_reviewed_random_sample_matches_existing_alert(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        _store, camera, users = _base(db)
        started = datetime.now(timezone.utc) - timedelta(minutes=2)
        case = _sample(db, camera, started=started)
        event = DetectionEvent(
            camera_id=camera.id, detection_type="intrusion", confidence=.9,
            bbox_json=[0, 0, 1, 1], timestamp=started + timedelta(seconds=10),
        )
        db.add(event); db.flush(); db.add(Alert(event_id=event.id)); db.commit()
        body = RecallSampleReviewIn(
            outcome="target_event", event_label="intrusion",
            rationale="A person crosses the protected stockroom boundary.",
        )

        case_id = case.id
        load_case = Mock(wraps=db.get)
        monkeypatch.setattr(db, "get", load_case)
        first = review_recall_sample(case_id, body, db=db, user=users[0])
        second = review_recall_sample(case_id, body, db=db, user=users[1])

        assert load_case.call_args_list == [
            call(AssuranceCase, case_id, populate_existing=True, with_for_update=True),
            call(AssuranceCase, case_id, populate_existing=True, with_for_update=True),
        ]
        assert first["result"] == "pending_independent_review"
        assert second["result"] == "recall_true_positive"
        assert case.status == "resolved"
        assert case.evidence["matched_alert_id"] is not None
        assert db.query(AssuranceCase).filter_by(case_type="missed_event").count() == 0


@pytest.mark.parametrize(
    "reported_duration", [b"30.0", b"12.0", b"NaN", b""],
    ids=["full_video", "short_video", "invalid_duration", "no_video"],
)
def test_recall_extraction_writes_only_to_bounded_review_directory(
    tmp_path, monkeypatch, reported_duration,
):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    recordings = tmp_path / "recordings"
    recordings.mkdir()
    monkeypatch.setattr("app.tasks.operations_assurance.settings.recordings_dir",
                        str(recordings))
    with Session(engine) as db:
        store, camera, _users = _base(db)
        window = "20261202_1400"
        source = recordings / "clips" / window / str(store.id) / f"{camera.id}_attempt.mp4"
        source.parent.mkdir(parents=True)
        source.write_bytes(b"source")
        clip = RecordingClip(
            camera_id=camera.id, store_id=store.id, window_id=window,
            file_path=str(source), started_at=datetime.now(timezone.utc),
            status="recording",
        )
        db.add(clip); db.flush()
        case = AssuranceCase(
            dedup_key="recall-extract", case_type="recall_sample",
            severity="medium", status="pending_evidence", store_id=store.id,
            camera_id=camera.id, title="Recall sample",
            evidence={"recording_clip_id": clip.id, "offset_seconds": 5,
                      "duration_seconds": 30, "extraction_status": "queued"},
        )
        db.add(case); db.commit(); case_id = case.id

    encodes = []

    def fake_run(command, **_kwargs):
        if command[0] == "ffprobe":
            assert command[command.index("-select_streams") + 1] == "v:0"
            return SimpleNamespace(returncode=0, stdout=reported_duration)
        encodes.append(command)
        output = command[-1]
        Path(output).write_bytes(b"bounded-sample")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr("app.tasks.operations_assurance.subprocess.run", fake_run)
    monkeypatch.setattr("app.tasks.operations_assurance.SessionLocal",
                        lambda: Session(engine))
    extract_recall_sample.run(case_id)

    published = recordings / "recall_samples" / f"{case_id}.mp4"
    with Session(engine) as db:
        case = db.get(AssuranceCase, case_id)
        if reported_duration != b"30.0":
            assert case.evidence["extraction_status"] == "failed"
            assert case.status == "evidence_unavailable"
            assert db.query(GovernanceAuditLog).filter_by(action="recall_sample.extracted").count() == 0
            assert not published.exists()
            assert not list(published.parent.iterdir())
            return
        assert case.evidence["extraction_status"] == "ready"
        assert case.status == "pending_primary_review"
        digest = sha256(b"bounded-sample").hexdigest()
        assert case.evidence["clip_sha256"] == digest
        audit = db.query(GovernanceAuditLog).filter_by(action="recall_sample.extracted").one()
        assert audit.details["clip_sha256"] == digest
        assert recall_sample_clip(case_id, db=db, _user=None).path == published
    assert published.read_bytes() == b"bounded-sample"

    extract_recall_sample.run(case_id)
    with Session(engine) as db:
        case = db.get(AssuranceCase, case_id)
        assert case.status == "pending_primary_review"
        case.status = "resolved"
        case.label_json = {"reviews": [{"outcome": "no_target_event"}]}
        db.commit()

    extract_recall_sample.run(case_id)
    with Session(engine) as db:
        case = db.get(AssuranceCase, case_id)
        assert case.status == "resolved"
        assert case.label_json == {"reviews": [{"outcome": "no_target_event"}]}
        assert case.evidence["extraction_status"] == "ready"
        assert db.query(GovernanceAuditLog).filter_by(action="recall_sample.extracted").count() == 1
    assert len(encodes) == 1
    assert published.read_bytes() == b"bounded-sample"


@pytest.mark.parametrize("mismatch", ["file_name", "case_camera", "case_store"])
def test_recall_extraction_rejects_unbound_recording(tmp_path, monkeypatch, mismatch):
    monkeypatch.setattr("app.tasks.operations_assurance.settings.recordings_dir", str(tmp_path))
    window = "20261202_1400"
    source = tmp_path / "clips" / window / "3" / ("8.mp4" if mismatch == "file_name" else "7.mp4")
    source.parent.mkdir(parents=True)
    source.write_bytes(b"synthetic recorded footage")
    recording = SimpleNamespace(
        id=1, window_id=window, camera_id=7, store_id=3, file_path=str(source),
        status="completed",
    )
    case = SimpleNamespace(
        id=11, status="pending_evidence", case_type="recall_sample",
        camera_id=8 if mismatch == "case_camera" else 7,
        store_id=4 if mismatch == "case_store" else 3,
        evidence={"recording_clip_id": recording.id, "extraction_status": "queued"},
    )
    db = Mock()
    db.get.side_effect = [case, recording]
    monkeypatch.setattr("app.tasks.operations_assurance.SessionLocal", lambda: nullcontext(db))
    encode = Mock()
    monkeypatch.setattr("app.tasks.operations_assurance.subprocess.run", encode)

    extract_recall_sample.run(case.id)

    encode.assert_not_called()
    db.commit.assert_called_once_with()
    assert case.evidence["extraction_status"] == "source_unavailable"
    assert case.status == "evidence_unavailable"


@pytest.mark.parametrize("scenario", ["legacy", "verified", "changed", "invalid_digest", "alias"])
def test_recall_playback_requires_its_own_intact_clip(tmp_path, monkeypatch, scenario):
    monkeypatch.setattr("app.api.operations.settings.recordings_dir", str(tmp_path))
    directory = tmp_path / "recall_samples"
    directory.mkdir()
    clip = directory / "11.mp4"
    original = b"original sample"
    if scenario == "alias":
        other = directory / "12.mp4"
        other.write_bytes(original)
        try:
            clip.symlink_to(other)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                pytest.skip("Windows denied symbolic-link creation")
            raise
    else:
        clip.write_bytes(b"modified sample" if scenario == "changed" else original)
    evidence = {"extraction_status": "ready"}
    if scenario != "legacy":
        evidence["clip_sha256"] = "invalid" if scenario == "invalid_digest" else sha256(original).hexdigest()
    db = Mock()
    db.get.return_value = SimpleNamespace(id=11, case_type="recall_sample", evidence=evidence)

    if scenario in {"legacy", "verified"}:
        assert recall_sample_clip(11, db=db, _user=None).path == clip
    else:
        with pytest.raises(HTTPException) as exc:
            recall_sample_clip(11, db=db, _user=None)
        assert exc.value.status_code == 404


def test_verified_random_sample_creates_missed_event_without_training():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        _store, camera, users = _base(db)
        case = _sample(db, camera, started=datetime.now(timezone.utc))
        body = RecallSampleReviewIn(
            outcome="target_event", event_label="fall",
            rationale="A person falls and remains on the floor in view.",
        )
        review_recall_sample(case.id, body, db=db, user=users[0])
        result = review_recall_sample(case.id, body, db=db, user=users[1])

        missed = db.query(AssuranceCase).filter_by(case_type="missed_event").one()
        assert result["result"] == "recall_false_negative"
        assert result["training_eligible"] is False
        assert missed.training_status == "blocked_pending_visual_annotation"
        assert missed.label_json["independently_verified"] is True


def test_recall_disagreement_requires_third_distinct_reviewer():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        _store, camera, users = _base(db)
        case = _sample(db, camera, started=datetime.now(timezone.utc))
        target = RecallSampleReviewIn(
            outcome="target_event", event_label="intrusion",
            rationale="Movement crosses the protected boundary in the clip.",
        )
        empty = RecallSampleReviewIn(
            outcome="no_target_event",
            rationale="Only ordinary customer passage is visible in the clip.",
        )
        review_recall_sample(case.id, target, db=db, user=users[0])
        disagreement = review_recall_sample(case.id, empty, db=db, user=users[1])
        db.refresh(case)
        assert case.status == "pending_adjudication"
        assert len(case.status) <= 24
        with pytest.raises(HTTPException, match="distinct reviewer"):
            review_recall_sample(case.id, empty, db=db, user=users[1])
        final = review_recall_sample(case.id, empty, db=db, user=users[2])

        assert disagreement["result"] == "reviewer_disagreement"
        assert final["result"] == "recall_no_target_event"
        assert len(case.label_json["reviews"]) == 3


def test_recall_case_listing_hides_prior_blind_review():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        _store, camera, users = _base(db)
        case = _sample(db, camera, started=datetime.now(timezone.utc))
        review_recall_sample(
            case.id,
            RecallSampleReviewIn(
                outcome="target_event", event_label="intrusion",
                rationale="A person crosses the protected line in view.",
            ),
            db=db, user=users[0],
        )

        rows = list_cases(case_type="recall_sample", limit=100, db=db,
                          _user=users[1])

        listed = next(row for row in rows if row["id"] == case.id)
        assert listed["label_json"] == {"review_count": 1}
        assert listed["review_eligible"] is True
        serialized = str(listed)
        assert "target_event" not in serialized
        assert "protected line" not in serialized
        assert "reviewer_id" not in listed["label_json"]

        primary_rows = list_cases(case_type="recall_sample", limit=100, db=db,
                                  _user=users[0])
        primary_view = next(row for row in primary_rows if row["id"] == case.id)
        assert primary_view["review_eligible"] is False


def test_scorecard_recall_uses_only_independent_random_footage_events():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        store, camera, _users = _base(db)
        now = datetime.now(timezone.utc)
        for suffix, root_cause in (("tp", "recall_true_positive"),
                                   ("fn", "recall_false_negative")):
            db.add(AssuranceCase(
                dedup_key=f"recall-score:{suffix}", case_type="recall_sample",
                severity="medium", status="resolved", store_id=store.id,
                camera_id=camera.id, title="Recall evidence",
                root_cause=root_cause, reviewed_at=now, resolved_at=now,
                label_json={"final_outcome": "target_event",
                            "final_event_label": "intrusion"},
            ))
        db.commit()

        card = quality_scorecards(db)[0]
        assert card["detection_type"] == "intrusion"
        assert card["recall"] == .5
        assert card["recall_lower_bound_95"] < card["recall"]
        assert card["target_99_recall_evidence_met"] is False
        assert card["target_99_evidence_met"] is False
        assert card["recall_true_positive_events"] == 1
        assert card["recall_false_negative_events"] == 1
