"""Registre additif de justificatifs LR02. Aucun remplissage rétroactif."""
from datetime import date, datetime
from sqlalchemy import CheckConstraint, Date, DateTime, ForeignKey, JSON, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column
from app.db.base import Base
from app.services.fiscal_evidence import Evidence

class FiscalEvidence(Base):
    __tablename__ = "fiscal_evidence"
    __table_args__ = (
        CheckConstraint("valid_from <= valid_to", name="valid_dates"),
        CheckConstraint("subject_id > 0", name="positive_subject"),
        UniqueConstraint("company_id", "kind", "subject_id", "valid_from", "valid_to", "reference", "sha256", name="uq_fiscal_evidence_document"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(32))
    subject_id: Mapped[int] = mapped_column()
    valid_from: Mapped[date] = mapped_column(Date)
    valid_to: Mapped[date] = mapped_column(Date)
    reference: Mapped[str] = mapped_column(String(250))
    sha256: Mapped[str] = mapped_column(String(64))
    recorded_by: Mapped[int] = mapped_column(ForeignKey("users.id"))
    legal_reference: Mapped[str] = mapped_column(String(250))
    payload: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    def as_evidence(self):
        return Evidence(self.company_id, self.kind, self.subject_id, self.valid_from,
                        self.valid_to, self.reference, self.sha256, self.recorded_by,
                        self.legal_reference, self.payload).validate()
