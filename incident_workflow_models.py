"""Product-only models sharing the canonical incident database."""

from sqlalchemy import CheckConstraint, Column, DateTime, ForeignKey, Integer, LargeBinary, String, Text

from incident_store import Base


class AnalysisRun(Base):
    __tablename__ = "incident_analysis_runs"
    id = Column(String(36), primary_key=True)
    incident_id = Column(String(36), ForeignKey("incidents.id"), nullable=False, index=True)
    revision = Column(Integer, nullable=False)
    engine = Column(String(32), nullable=False)
    model = Column(String(200), nullable=False)
    result = Column(Text)
    error_code = Column(String(48))
    error_message = Column(String(400))
    created_at = Column(DateTime(timezone=True), nullable=False)


class FilingDeadline(Base):
    __tablename__ = "incident_filing_deadlines"
    incident_id = Column(String(36), ForeignKey("incidents.id"), primary_key=True)
    review_id = Column(String(36), ForeignKey("incident_reviews.id"), nullable=False)
    determined_at = Column(DateTime(timezone=True), nullable=False)
    due_at = Column(DateTime(timezone=True), nullable=False)
    basis = Column(String(32), nullable=False)


class DraftVersion(Base):
    __tablename__ = "disclosure_versions"
    draft_id = Column(String(36), ForeignKey("disclosure_drafts.id"), primary_key=True)
    review_id = Column(String(36), ForeignKey("incident_reviews.id"), nullable=False)
    parent_id = Column(String(36), ForeignKey("disclosure_versions.draft_id"))
    revision = Column(Integer, nullable=False)
    actor = Column(Text, nullable=False)
    kind = Column(String(16), nullable=False)
    engine = Column(String(32), nullable=False)
    model = Column(String(200))
    source_material = Column(Text)
    form_data = Column(Text)
    form_pdf = Column(LargeBinary)
    reason = Column(Text)
    reviewed_by = Column(Text)
    reviewed_at = Column(DateTime(timezone=True))
    review_note = Column(Text)


class DraftGeneration(Base):
    __tablename__ = "disclosure_generation_attempts"
    review_id = Column(String(36), ForeignKey("incident_reviews.id"), primary_key=True)
    attempt_id = Column(String(36), nullable=False)
    status = Column(String(16), nullable=False)
    lease_until = Column(DateTime(timezone=True), nullable=False)
    error_code = Column(String(48))
    error_message = Column(String(400))
    __table_args__ = (
        CheckConstraint("status IN ('RUNNING','FAILED','COMPLETED','SUPERSEDED')",
                        name="ck_disclosure_generation_status"),
    )
