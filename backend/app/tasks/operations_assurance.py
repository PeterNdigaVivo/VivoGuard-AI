"""Scheduled deterministic assurance agents; all outputs require human review."""
import logging
import os
from pathlib import Path
import subprocess
import time
from datetime import datetime, timedelta, timezone
from tempfile import TemporaryDirectory

from app.database import SessionLocal
from app.models import AssuranceCase, GovernanceAuditLog, OperationalEvent, RiskReview
from app.operations.assurance import (
    assess_coverage, correlate_event, create_alert_quality_cases,
    create_lone_worker_cases,
)
from app.tasks.celery_app import celery_app
from app.config import settings
from app.utils.evidence_files import (
    encoded_video_duration_seconds, evidence_file_available, evidence_sha256,
    resolve_recall_sample_path, resolve_recording_source,
)

log = logging.getLogger(__name__)


def _report(name: str, started: float, findings: dict, *, status: str = "ok", gaps=None):
    from app.tasks.agents import _heartbeat, _redis, _write_report
    _heartbeat(_redis(), name)
    _write_report(name, status, findings, gaps=gaps,
                  duration_ms=int((time.time() - started) * 1000))


@celery_app.task(name="operations.coverage_assurance", ignore_result=True)
def coverage_assurance():
    started = time.time()
    with SessionLocal() as db:
        results = assess_coverage(db, persist=True)
        db.commit()
        log.info("coverage assurance: %s requirements assessed", len(results))
    failures = [result for result in results if result["status"] != "pass"]
    _report("coverage_assurance", started, {"requirements": len(results),
            "failures": len(failures)}, status="warning" if failures else "ok",
            gaps=failures or None)


@celery_app.task(name="operations.alert_quality", ignore_result=True)
def alert_quality():
    started = time.time()
    with SessionLocal() as db:
        count = create_alert_quality_cases(db)
        db.commit()
        log.info("alert quality: %s exceptions", count)
    _report("alert_quality", started, {"exceptions": count},
            status="warning" if count else "ok",
            gaps=[{"alert_quality_cases": count}] if count else None)


@celery_app.task(name="operations.lone_worker", ignore_result=True)
def lone_worker():
    started = time.time()
    with SessionLocal() as db:
        count = create_lone_worker_cases(db)
        db.commit()
        log.info("lone worker: %s review cases", count)
    _report("lone_worker", started, {"review_cases": count},
            status="warning" if count else "ok",
            gaps=[{"review_cases": count}] if count else None)


@celery_app.task(name="operations.event_fusion", ignore_result=True)
def event_fusion():
    """Recover imported events that did not complete synchronous correlation."""
    started = time.time()
    with SessionLocal() as db:
        events = (db.query(OperationalEvent)
                  .outerjoin(RiskReview, RiskReview.operational_event_id == OperationalEvent.id)
                  .filter(RiskReview.id.is_(None))
                  .order_by(OperationalEvent.occurred_at).limit(500).all())
        for event in events:
            correlate_event(db, event)
        db.commit()
        log.info("event fusion: %s pending events correlated", len(events))
    _report("event_fusion", started, {"events_correlated": len(events)})


@celery_app.task(name="operations.extract_recall_sample", ignore_result=True)
def extract_recall_sample(case_id: int):
    """Extract one bounded blind-review clip from a retained recording."""
    from app.models import RecordingClip
    with SessionLocal() as db:
        # Redeliveries must see the first extraction's committed state before
        # they can write to the same output path.
        case = db.get(AssuranceCase, case_id, with_for_update=True)
        if not case or case.case_type != "recall_sample" or case.status != "pending_evidence":
            return
        evidence = dict(case.evidence or {})
        if evidence.get("extraction_status") != "queued":
            return
        clip = db.get(RecordingClip, evidence.get("recording_clip_id"))
        source = resolve_recording_source(clip, recordings_dir=settings.recordings_dir)
        out = resolve_recall_sample_path(case.id, recordings_dir=settings.recordings_dir)
        if (
            source is None or not evidence_file_available(str(source)) or out is None
            or clip.camera_id != case.camera_id or clip.store_id != case.store_id
            or clip.status not in {"recording", "completed"}
        ):
            evidence["extraction_status"] = "source_unavailable"
            case.evidence = evidence
            case.status = "evidence_unavailable"
            db.commit()
            return
        out.parent.mkdir(parents=True, exist_ok=True)
        duration_seconds = int(evidence["duration_seconds"])
        try:
            with TemporaryDirectory(dir=out.parent, prefix=f".{case.id}-") as staging:
                temp = Path(staging) / out.name
                cmd = [
                    "ffmpeg", "-nostdin", "-loglevel", "error", "-y",
                    "-ss", str(int(evidence["offset_seconds"])), "-i", str(source),
                    "-t", str(duration_seconds),
                    "-c:v", "libx264", "-preset", "veryfast", "-an",
                    "-movflags", "+faststart", str(temp),
                ]
                completed = subprocess.run(
                    cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=180, check=False,
                )
                clip_bytes = temp.stat().st_size if temp.is_file() else 0
                if completed.returncode != 0 or not clip_bytes:
                    raise RuntimeError(f"ffmpeg exited {completed.returncode}")
                video_duration = encoded_video_duration_seconds(temp)
                # Allow one second for frame rounding at the end of the clip.
                if video_duration is None or video_duration + 1 < duration_seconds:
                    raise RuntimeError("encoded video did not cover the requested sample window")
                clip_sha256 = evidence_sha256(temp)
                os.replace(temp, out)
            evidence["extraction_status"] = "ready"
            evidence["clip_bytes"] = clip_bytes
            evidence["clip_sha256"] = clip_sha256
            case.evidence = evidence
            case.status = "pending_primary_review"
            db.add(GovernanceAuditLog(
                action="recall_sample.extracted", entity_type="assurance_case",
                entity_id=str(case.id), details={"clip_bytes": clip_bytes, "clip_sha256": clip_sha256},
            ))
        except Exception as exc:
            evidence["extraction_status"] = "failed"
            evidence["extraction_error"] = str(exc)[:128]
            case.evidence = evidence
            case.status = "evidence_unavailable"
            log.warning("recall sample extraction failed case=%s: %s", case.id, exc)
        db.commit()


@celery_app.task(name="operations.retention", ignore_result=True)
def retention():
    """Delete only closed/reviewed records after documented retention windows."""
    now = datetime.now(timezone.utc)
    with SessionLocal() as db:
        resolved_cases = (db.query(AssuranceCase)
                          .filter(AssuranceCase.resolved_at < now - timedelta(days=365))
                          .delete(synchronize_session=False))
        reviewed_events = (db.query(OperationalEvent)
                           .filter(OperationalEvent.received_at < now - timedelta(days=365),
                                   OperationalEvent.id.in_(db.query(RiskReview.operational_event_id)
                                                          .filter(RiskReview.reviewed_at.is_not(None))))
                           .delete(synchronize_session=False))
        audit_rows = (db.query(GovernanceAuditLog)
                      .filter(GovernanceAuditLog.created_at < now - timedelta(days=730))
                      .delete(synchronize_session=False))
        db.commit()
        log.info("operations retention: cases=%s events=%s audit=%s",
                 resolved_cases, reviewed_events, audit_rows)
    # Validation clips contain ordinary CCTV footage and have a much shorter
    # purpose-limited retention than their audit records.
    clip_root = Path(settings.recordings_dir) / "recall_samples"
    cutoff = now - timedelta(days=7)
    with SessionLocal() as db:
        expired = (db.query(AssuranceCase.id)
                   .filter(AssuranceCase.case_type == "recall_sample",
                           AssuranceCase.reviewed_at < cutoff).all())
    for (case_id,) in expired:
        try:
            (clip_root / f"{case_id}.mp4").unlink(missing_ok=True)
        except OSError:
            log.warning("failed to prune recall sample clip case=%s", case_id)
