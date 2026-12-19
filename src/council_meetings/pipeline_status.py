"""Bounded operational status, deliberately independent of logs and document contents."""

import fcntl
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path

from sqlalchemy.orm import Session

from council_meetings.models import PipelineStage


class Stage(StrEnum):
    SCRAPE = "scrape"
    SUMMARY = "summary"


class Outcome(StrEnum):
    NEVER_RUN = "never_run"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    UNCONFIGURED = "unconfigured"


class ErrorClass(StrEnum):
    SOURCE_FETCH = "source_fetch"
    DOCUMENT_INGEST = "document_ingest"
    SCRAPE_INTERNAL = "scrape_internal"
    SUMMARY_CONFIGURATION = "summary_configuration"
    SUMMARY_SOURCE = "summary_source"
    PROVIDER_ERROR = "provider_error"
    PROVIDER_REFUSAL = "provider_refusal"
    SUMMARY_INTERNAL = "summary_internal"


@contextmanager
def pipeline_writer(db: Session) -> Iterator[None]:
    """Serialize writers that share the file-backed SQLite database and PDF store."""
    database = db.get_bind().engine.url.database
    if not database or database == ":memory:":
        yield
        return
    path = Path(database).resolve()
    # Keep the lock file in place: deleting it can let waiters lock different inodes.
    with path.with_name(path.name + ".pipeline.lock").open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        yield


def begin_stage(db: Session, stage: Stage) -> PipelineStage:
    row = db.get(PipelineStage, stage)
    if row is None:
        row = PipelineStage(stage=stage)
        db.add(row)
    row.last_attempt_at = datetime.now(UTC)
    row.status = Outcome.RUNNING
    db.commit()
    return row


def finish_stage(
    db: Session,
    row: PipelineStage,
    error: ErrorClass | None = None,
    *,
    eligible_pending: int | None = None,
) -> None:
    now = datetime.now(UTC)
    if error is None:
        row.status = Outcome.SUCCEEDED
        row.last_success_at = now
    else:
        row.status = (
            Outcome.UNCONFIGURED if error == ErrorClass.SUMMARY_CONFIGURATION else Outcome.FAILED
        )
        row.last_error_class = error
        row.last_error_at = now
    if eligible_pending is not None:
        row.eligible_pending = eligible_pending
    db.commit()


def _utc_iso(value: datetime | None) -> str | None:
    # SQLite returns naive timestamps; stage writers always use UTC.
    return value.replace(tzinfo=UTC).isoformat() if value is not None else None


def stage_status(db: Session, stage: Stage) -> dict[str, str | int | None]:
    row = db.get(PipelineStage, stage)
    return {
        "status": row.status if row else Outcome.NEVER_RUN,
        "last_attempt_at": _utc_iso(row.last_attempt_at if row else None),
        "last_success_at": _utc_iso(row.last_success_at if row else None),
        "last_error_at": _utc_iso(row.last_error_at if row else None),
        "last_error_class": row.last_error_class if row else None,
        "eligible_pending": row.eligible_pending if row else None,
    }
