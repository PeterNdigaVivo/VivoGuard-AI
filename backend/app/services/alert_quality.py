"""Fail-safe quality controls for unreliable camera/detector pairs."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from math import sqrt

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.config import settings
from app.models import (
    Alert, AlertQualityControl, AlertReviewDecision, AssuranceCase, Camera,
    DetectionEvent, EvidenceManifest, RecordingClip, Store,
)
from app.services.incident_foundations import entrance_camera_ids_by_store
from app.utils.evidence_files import alert_clip_file, clip_event_time, opening_recording_store_id

MIN_REVIEWED_SAMPLES = 20
ROLLING_SAMPLE_SIZE = 50
QUARANTINE_FALSE_RATE = 0.50
RECOVERY_FALSE_RATE = 0.20
RECOVERY_SAMPLES = 20
CONTROLLED_MODES = {"active", "review_only", "quarantined"}
TARGET_PRECISION = 0.99
TARGET_MIN_REVIEWED = 300
TARGET_MIN_RECALL_EVENTS = 300
ONE_SIDED_95_Z = 1.6448536269514722


def _wilson_lower_bound(successes: int, total: int) -> float | None:
    """One-sided 95% Wilson lower bound for reviewed precision."""
    if total <= 0:
        return None
    proportion = successes / total
    z2 = ONE_SIDED_95_Z ** 2
    denominator = 1 + z2 / total
    centre = proportion + z2 / (2 * total)
    margin = ONE_SIDED_95_Z * sqrt(
        (proportion * (1 - proportion) + z2 / (4 * total)) / total)
    return max(0.0, (centre - margin) / denominator)


def _reviewed_pair(db: Session, camera_id: int, detection_type: str,
                   *, limit: int = ROLLING_SAMPLE_SIZE) -> list[tuple[Alert, str]]:
    rows = (db.query(Alert, AlertReviewDecision)
              .join(DetectionEvent, Alert.event_id == DetectionEvent.id)
              .outerjoin(AlertReviewDecision,
                         AlertReviewDecision.alert_id == Alert.id)
              .filter(DetectionEvent.camera_id == camera_id,
                      DetectionEvent.detection_type == detection_type,
                      or_(Alert.status.in_(("confirmed", "dismissed")),
                          AlertReviewDecision.id.is_not(None)))
              .order_by(Alert.created_at.desc(), Alert.id.desc(),
                        AlertReviewDecision.created_at,
                        AlertReviewDecision.id).all())
    # Alert.status is mutable lifecycle state (for example `resolved`). The
    # latest append-only decision remains the authoritative human verdict.
    alerts: dict[int, Alert] = {}
    verdicts: dict[int, str] = {}
    order: list[int] = []
    for alert, decision in rows:
        if alert.id not in alerts:
            alerts[alert.id] = alert
            order.append(alert.id)
        if decision is not None:
            verdicts[alert.id] = decision.verdict
    reviewed = []
    for alert_id in order:
        alert = alerts[alert_id]
        verdict = verdicts.get(alert_id, alert.status)
        if verdict in {"confirmed", "dismissed"}:
            reviewed.append((alert, verdict))
        if len(reviewed) >= limit:
            break
    return reviewed


def pair_metrics(db: Session, camera_id: int, detection_type: str) -> dict:
    reviewed = _reviewed_pair(db, camera_id, detection_type)
    false_count = sum(verdict == "dismissed" for _alert, verdict in reviewed)
    sample = len(reviewed)
    return {
        "sample_size": sample,
        "true_alerts": sample - false_count,
        "false_alerts": false_count,
        "false_rate": (false_count / sample) if sample else None,
    }


def refresh_pair_control(db: Session, camera_id: int,
                         detection_type: str) -> AlertQualityControl | None:
    """Open the automatic circuit breaker when reviewed evidence is poor.

    Recovery is deliberately never automatic.  A human must review at least
    ``RECOVERY_SAMPLES`` newer decisions and explicitly release the pair.
    """
    metrics = pair_metrics(db, camera_id, detection_type)
    state = (db.query(AlertQualityControl)
               .filter(AlertQualityControl.camera_id == camera_id,
                       AlertQualityControl.detection_type == detection_type)
               .first())
    if state:
        state.last_sample_size = metrics["sample_size"]
        state.last_false_rate = metrics["false_rate"]
    if (metrics["sample_size"] >= MIN_REVIEWED_SAMPLES
            and metrics["false_rate"] is not None
            and metrics["false_rate"] >= QUARANTINE_FALSE_RATE
            and (state is None or state.mode == "active")):
        if state is None:
            state = AlertQualityControl(camera_id=camera_id,
                                        detection_type=detection_type)
            db.add(state)
        state.mode = "quarantined"
        state.source = "automatic"
        state.reason = (f"rolling false-alert rate {metrics['false_rate']:.1%} "
                        f"across {metrics['sample_size']} reviewed alerts")
        state.changed_by = "system:alert-quality"
        state.changed_at = datetime.now(timezone.utc)
        state.quarantined_at = state.changed_at
        state.reviewed_count_at_quarantine = metrics["sample_size"]
        state.last_sample_size = metrics["sample_size"]
        state.last_false_rate = metrics["false_rate"]
    return state


def set_manual_mode(db: Session, camera_id: int, detection_type: str,
                    mode: str, *, reason: str, actor: str,
                    force: bool = False) -> AlertQualityControl:
    if mode not in CONTROLLED_MODES:
        raise ValueError(f"unsupported quality-control mode: {mode}")
    if not reason.strip():
        raise ValueError("a documented reason is required")
    metrics = pair_metrics(db, camera_id, detection_type)
    state = (db.query(AlertQualityControl)
               .filter(AlertQualityControl.camera_id == camera_id,
                       AlertQualityControl.detection_type == detection_type)
               .first())
    if state is None:
        state = AlertQualityControl(camera_id=camera_id,
                                    detection_type=detection_type)
        db.add(state)
    if mode == "active" and state.mode == "quarantined" and not force:
        reviewed_since = 0
        if state.quarantined_at is not None:
            decision_ids = {row[0] for row in (db.query(
                AlertReviewDecision.alert_id)
                .join(Alert, Alert.id == AlertReviewDecision.alert_id)
                .join(DetectionEvent, Alert.event_id == DetectionEvent.id)
                .filter(DetectionEvent.camera_id == camera_id,
                        DetectionEvent.detection_type == detection_type,
                        AlertReviewDecision.created_at > state.quarantined_at)
                .distinct().all())}
            legacy_ids = {row[0] for row in (db.query(Alert.id)
                .join(DetectionEvent, Alert.event_id == DetectionEvent.id)
                .filter(DetectionEvent.camera_id == camera_id,
                        DetectionEvent.detection_type == detection_type,
                        Alert.status.in_(("confirmed", "dismissed")),
                        Alert.created_at > state.quarantined_at).all())}
            reviewed_since = len(decision_ids | legacy_ids)
        recovered = (reviewed_since >= RECOVERY_SAMPLES
                     and metrics["false_rate"] is not None
                     and metrics["false_rate"] <= RECOVERY_FALSE_RATE)
        if not recovered:
            raise ValueError(
                "release requires 20 post-quarantine reviews and a rolling "
                "false-alert rate at or below 20%; force requires an explicit reason")
    state.mode = mode
    state.source = "manual"
    state.reason = reason.strip()
    state.changed_by = actor
    state.changed_at = datetime.now(timezone.utc)
    if mode == "quarantined":
        state.quarantined_at = state.changed_at
        state.reviewed_count_at_quarantine = metrics["sample_size"]
    state.last_sample_size = metrics["sample_size"]
    state.last_false_rate = metrics["false_rate"]
    return state


def apply_quality_control(db: Session, alert: Alert,
                          event: DetectionEvent) -> AlertQualityControl | None:
    state = (db.query(AlertQualityControl)
               .filter(AlertQualityControl.camera_id == event.camera_id,
                       AlertQualityControl.detection_type == event.detection_type)
               .first())
    if state and state.mode in {"review_only", "quarantined"}:
        alert.review_only = True
        alert.notification_suppressed = True
        alert.training_eligible = False
        extra = dict(event.extra or {})
        extra["quality_control"] = {
            "mode": state.mode,
            "reason": state.reason,
            "training_eligible": False,
            "notification_suppressed": True,
        }
        event.extra = extra
    return state


def alert_is_publishable(db: Session, *, alert_id: int, event_id: int) -> bool:
    """Check the alert and its evidence binding after the frame transaction commits."""
    return (
        db.query(Alert.id)
        .filter(
            Alert.id == alert_id,
            Alert.event_id == event_id,
            Alert.notification_suppressed.is_(False),
        )
        .scalar() is not None
    )


def quality_scorecards(db: Session, *, days: int = 7) -> list[dict]:
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=days)
    rows = (db.query(Alert, DetectionEvent, Camera, Store)
              .join(DetectionEvent, Alert.event_id == DetectionEvent.id)
              .join(Camera, DetectionEvent.camera_id == Camera.id)
              .outerjoin(Store, Camera.store_id == Store.id)
              .filter(Alert.created_at >= cutoff,
                      DetectionEvent.detection_type != "positive_operational").all())
    groups: dict[tuple, list] = defaultdict(list)
    for alert, event, camera, store in rows:
        groups[(camera.store_id, store.name if store else camera.site,
                camera.id, camera.name, event.detection_type)].append((alert, event))
    recall_evidence: dict[tuple, dict[str, int]] = defaultdict(
        lambda: {"windows": 0, "true_positives": 0, "false_negatives": 0})
    recall_rows = (db.query(AssuranceCase, Camera, Store)
                   .join(Camera, Camera.id == AssuranceCase.camera_id)
                   .outerjoin(Store, Store.id == Camera.store_id)
                   .filter(AssuranceCase.case_type == "recall_sample",
                           AssuranceCase.reviewed_at >= cutoff,
                           AssuranceCase.status == "resolved").all())
    for case_row, camera, store in recall_rows:
        final_label = (case_row.label_json or {}).get("final_event_label")
        key = (camera.store_id, store.name if store else camera.site,
               camera.id, camera.name, final_label)
        if final_label:
            groups.setdefault(key, [])
            recall_evidence[key]["windows"] += 1
            if case_row.root_cause == "recall_true_positive":
                recall_evidence[key]["true_positives"] += 1
            elif case_row.root_cause == "recall_false_negative":
                recall_evidence[key]["false_negatives"] += 1
    alert_ids = [alert.id for alert, *_rest in rows]
    decisions = (db.query(AlertReviewDecision)
                   .filter(AlertReviewDecision.alert_id.in_(alert_ids))
                   .order_by(AlertReviewDecision.created_at,
                             AlertReviewDecision.id).all()) if alert_ids else []
    manifests = {
        row.alert_id: row
        for row in (db.query(EvidenceManifest)
                    .filter(EvidenceManifest.alert_id.in_(alert_ids)).all())
    } if alert_ids else {}
    # Keep historical source rows for alerts without stored eligibility.
    event_times = {
        event.id: event_at
        for _, event, _, _ in rows
        if (event_at := clip_event_time(event)) is not None
    }
    entrances_by_store = entrance_camera_ids_by_store(db, {
        camera.store_id for _, event, camera, _ in rows
        if event.detection_type == "shop_open_close" and camera.store_id is not None
    })
    entrance_store_by_camera = {
        camera_id: store_id
        for store_id, entrances in entrances_by_store.items()
        for camera_id in entrances
    }
    source_camera_ids = {event.camera_id for _, event, _, _ in rows} | set(entrance_store_by_camera)
    recordings = (
        db.query(RecordingClip).filter(
            RecordingClip.camera_id.in_(source_camera_ids),
            RecordingClip.started_at <= min(now, max(event_times.values())),
            or_(RecordingClip.ended_at.is_(None), RecordingClip.ended_at >= min(event_times.values())),
            or_(RecordingClip.file_size_mb.is_(None), RecordingClip.file_size_mb > 0),
        ).all()
        if event_times else []
    )
    recording_intervals_by_camera: dict[int, list[tuple[datetime, datetime | None]]] = defaultdict(list)
    entrance_intervals_by_store: dict[int, list[tuple[datetime, datetime | None]]] = defaultdict(list)
    for recording in recordings:
        started = (recording.started_at.replace(tzinfo=timezone.utc)
                   if recording.started_at.tzinfo is None
                   else recording.started_at)
        ended = recording.ended_at
        if ended is not None and ended.tzinfo is None:
            ended = ended.replace(tzinfo=timezone.utc)
        interval = (started, ended)
        recording_intervals_by_camera[recording.camera_id].append(interval)
        entrance_store = entrance_store_by_camera.get(recording.camera_id)
        if entrance_store is not None and recording.store_id in (None, entrance_store):
            entrance_intervals_by_store[entrance_store].append(interval)
    # Append-only history; the latest decision from each reviewer is their
    # current position for agreement measurement.
    latest_by_alert_reviewer = {}
    latest_decision_by_alert = {}
    for decision in decisions:
        latest_by_alert_reviewer[(decision.alert_id,
                                  decision.reviewer_id)] = decision.verdict
        latest_decision_by_alert[decision.alert_id] = decision.verdict
    cards = []
    for key, samples in groups.items():
        verdicts = {
            alert.id: latest_decision_by_alert.get(alert.id, alert.status)
            for alert, _event in samples
        }
        confirmed = sum(verdict == "confirmed" for verdict in verdicts.values())
        dismissed = sum(verdict == "dismissed" for verdict in verdicts.values())
        unreviewed = len(samples) - confirmed - dismissed
        reviewed = confirmed + dismissed
        lower_bound = _wilson_lower_bound(confirmed, reviewed)
        precision_gate = bool(
            reviewed >= TARGET_MIN_REVIEWED
            and lower_bound is not None
            and lower_bound >= TARGET_PRECISION)
        clips = 0
        clip_eligible = 0
        clip_ineligible = 0
        clip_unknown = 0
        for alert, event in samples:
            references = (event.clip_path, (event.extra or {}).get("alert_clip_path"))
            manifest = manifests.get(alert.id)
            eligibility = manifest.clip_eligible if manifest else None
            # Referenced evidence stays in the SLA denominator even when
            # its file is gone or the alert player cannot use it.
            if any(isinstance(path, str) and path for path in references):
                eligibility = True
                if alert_clip_file(
                    event, alert_id=alert.id, recordings_dir=settings.recordings_dir,
                    verify_digest=False,
                ) is not None:
                    clips += 1
            elif eligibility is None and (event_at := event_times.get(event.id)) is not None:
                intervals = recording_intervals_by_camera[event.camera_id]
                if event.detection_type == "shop_open_close":
                    opening_store = opening_recording_store_id(event, key[0])
                    if (
                        opening_store is not None
                        and event.camera_id not in entrances_by_store.get(opening_store, ())
                    ):
                        intervals = intervals + entrance_intervals_by_store[opening_store]
                covered = any(
                    started <= event_at and (ended is None or ended >= event_at)
                    for started, ended in intervals
                )
                eligibility = covered
            if eligibility is True:
                clip_eligible += 1
            elif eligibility is False:
                clip_ineligible += 1
            else:
                clip_unknown += 1
        multi_review = []
        for alert, _event in samples:
            reviewer_verdicts = [
                verdict for (alert_id, _reviewer), verdict
                in latest_by_alert_reviewer.items()
                if alert_id == alert.id
            ]
            if len(reviewer_verdicts) >= 2:
                multi_review.append(len(set(reviewer_verdicts)) == 1)
        agreements = sum(multi_review)
        disagreements = len(multi_review) - agreements
        recall_counts = recall_evidence[key]
        recall_events = (recall_counts["true_positives"]
                         + recall_counts["false_negatives"])
        measured_recall = (recall_counts["true_positives"] / recall_events
                           if recall_events else None)
        recall_lower_bound = _wilson_lower_bound(
            recall_counts["true_positives"], recall_events)
        recall_gate = bool(
            recall_events >= TARGET_MIN_RECALL_EVENTS
            and recall_lower_bound is not None
            and recall_lower_bound >= TARGET_PRECISION)
        state = (db.query(AlertQualityControl)
                   .filter(AlertQualityControl.camera_id == key[2],
                           AlertQualityControl.detection_type == key[4]).first())
        cards.append({
            "store_id": key[0], "store_name": key[1],
            "camera_id": key[2], "camera_name": key[3],
            "detection_type": key[4], "total_alerts": len(samples),
            "true_alerts": confirmed, "false_alerts": dismissed,
            "unreviewed_alerts": unreviewed, "reviewed_sample_size": reviewed,
            "precision": (confirmed / reviewed) if reviewed else None,
            "precision_lower_bound_95": lower_bound,
            "target_precision": TARGET_PRECISION,
            "target_minimum_reviewed": TARGET_MIN_REVIEWED,
            "target_99_precision_evidence_met": precision_gate,
            "target_99_evidence_met": precision_gate and recall_gate,
            "recall": measured_recall,
            "recall_lower_bound_95": recall_lower_bound,
            "target_minimum_recall_events": TARGET_MIN_RECALL_EVENTS,
            "target_99_recall_evidence_met": recall_gate,
            "recall_target_event_windows": recall_counts["windows"],
            "recall_true_positive_events": recall_counts["true_positives"],
            "recall_false_negative_events": recall_counts["false_negatives"],
            "recall_limitation": (
                None if measured_recall is not None else
                "Requires independently double-reviewed random footage containing target events and missed events; alerts alone cannot measure recall."),
            "incident_clips_available": clips,
            "clip_eligible_alerts": clip_eligible,
            "clip_ineligible_alerts": clip_ineligible,
            "clip_eligibility_unknown": clip_unknown,
            "clip_availability_rate": (
                clips / clip_eligible if clip_eligible else None),
            "clip_availability_limitation": (
                "The scorecard checks alert ownership, event timing and file presence. "
                "Playback verifies recorded checksums."
                + (" Alerts with unknown clip eligibility are excluded from the evidence-SLA denominator."
                   if clip_unknown else "")
            ),
            "multi_reviewer_alerts": len(multi_review),
            "reviewer_agreement": (agreements / len(multi_review)
                                   if multi_review else None),
            "reviewer_agreement_count": agreements,
            "reviewer_disagreement_count": disagreements,
            "reviewer_agreement_limitation": (
                None if multi_review else
                "No alerts in this slice have decisions from at least two distinct reviewers."),
            "quality_mode": state.mode if state else "active",
            "notification_suppressed": bool(state and state.mode != "active"),
        })
    return sorted(cards, key=lambda c: (c["store_name"] or "", c["camera_id"],
                                        c["detection_type"]))
