"""Append-only incident evidence revisions and audit events.

Rows are only inserted. A correction is a new evidence row that supersedes an
earlier one; the earlier row is never changed. The synthetic test reset is the
only code path that deletes these rows. "Append-only" is enforced application
behavior, not protection against a database owner.
"""

from datetime import datetime, timezone
from hashlib import sha256
from json import dumps
from uuid import uuid4

from sqlalchemy import (
    Column, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, func, select,
)
from sqlalchemy.orm import Session

from incident_store import Base

IMPORTER_ACTOR = "team102-importer"


class EvidenceRow(Base):
    """One evidence item; ``revision`` is the incident's evidence revision after it."""
    __tablename__ = "incident_evidence"
    __table_args__ = (
        UniqueConstraint("incident_id", "revision", name="uq_incident_evidence_revision"),
        # A row can be superseded once, so only the latest version is correctable.
        UniqueConstraint("supersedes_id", name="uq_incident_evidence_supersedes"),
    )
    id = Column(String(36), primary_key=True)
    incident_id = Column(String(36), ForeignKey("incidents.id"), nullable=False)
    revision = Column(Integer, nullable=False)
    kind = Column(String(20), nullable=False)  # submitted_log | source_report | note
    content = Column(Text, nullable=False)
    content_sha256 = Column(String(64), nullable=False)
    source_snapshot_id = Column(String(36), nullable=True)  # logical link, no FK
    supersedes_id = Column(String(36), ForeignKey("incident_evidence.id"), nullable=True)
    reason = Column(Text, nullable=True)
    submitted_by = Column(Text, nullable=True)
    submitted_at = Column(DateTime(timezone=True), nullable=False)


class AuditEventRow(Base):
    """One persisted write. ``detail`` is small JSON, never raw evidence text."""
    __tablename__ = "audit_events"
    id = Column(String(36), primary_key=True)
    recorded_at = Column(DateTime(timezone=True), nullable=False)
    action = Column(String(40), nullable=False)
    incident_id = Column(String(36), nullable=True, index=True)  # no FK: reset/system events
    entity_id = Column(String(36), nullable=True)
    actor = Column(Text, nullable=True)
    detail = Column(Text, nullable=False)


def current_revision(session: Session, incident_id: str) -> int:
    return session.scalar(
        select(func.coalesce(func.max(EvidenceRow.revision), 0))
        .where(EvidenceRow.incident_id == incident_id)
    )


def successor_id(session: Session, evidence_id: str) -> str | None:
    return session.scalar(select(EvidenceRow.id).where(EvidenceRow.supersedes_id == evidence_id))


def add_evidence(session: Session, incident_id: str, content: str, *, kind=None, supersedes=None,
                 reason=None, source_snapshot_id=None, actor=None, submitted_at=None):
    """Stage the next evidence revision in the caller's transaction.

    Flushes so a concurrent revision or supersession surfaces here as an
    IntegrityError; the caller rolls back.
    """
    row = EvidenceRow(
        id=str(uuid4()), incident_id=incident_id,
        revision=current_revision(session, incident_id) + 1,
        kind=kind or (supersedes.kind if supersedes is not None else "note"),
        content=content, content_sha256=sha256(content.encode("utf-8")).hexdigest(),
        source_snapshot_id=source_snapshot_id,
        supersedes_id=None if supersedes is None else supersedes.id,
        reason=reason, submitted_by=actor,
        submitted_at=submitted_at or datetime.now(timezone.utc),
    )
    session.add(row)
    session.flush()
    return row


def record_event(session: Session, action: str, incident_id=None, *, entity_id=None, actor=None, **detail):
    """Stage an audit event so it commits or rolls back with the change it describes."""
    session.add(AuditEventRow(
        id=str(uuid4()), recorded_at=datetime.now(timezone.utc), action=action,
        incident_id=incident_id, entity_id=entity_id, actor=actor,
        detail=dumps(detail, sort_keys=True),
    ))
