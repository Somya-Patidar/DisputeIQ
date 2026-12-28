"""Append-only policy corpus. One section owns one precise citation and its children."""

from datetime import date, datetime

from pgvector.sqlalchemy import Vector
from sqlalchemy import CheckConstraint, ForeignKey, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class PolicyDocument(Base):
    __tablename__ = "policy_documents"
    __table_args__ = (
        UniqueConstraint("source_id", "version"),
        CheckConstraint("date_basis IN ('event', 'review')", name="basis"),
        CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'", name="digest"),
    )

    id: Mapped[str] = mapped_column(primary_key=True)
    source_id: Mapped[str]
    version: Mapped[str]
    authority: Mapped[str]
    sha256: Mapped[str]
    issued: Mapped[date | None]
    effective: Mapped[date]
    reviewed_through: Mapped[datetime]
    date_basis: Mapped[str]
    scope: Mapped[str]
    manifest_version: Mapped[int]


class PolicySection(Base):
    __tablename__ = "policy_sections"
    __table_args__ = (UniqueConstraint("document_id", "heading"),)

    id: Mapped[str] = mapped_column(primary_key=True)
    document_id: Mapped[str] = mapped_column(ForeignKey("policy_documents.id", ondelete="RESTRICT"))
    heading: Mapped[str]
    search_text: Mapped[str]


class PolicyCitation(Base):
    __tablename__ = "policy_citations"

    section_id: Mapped[str] = mapped_column(ForeignKey("policy_sections.id", ondelete="RESTRICT"), primary_key=True)
    attribution: Mapped[str]
    locator: Mapped[str]
    spans: Mapped[list[dict]] = mapped_column(JSONB)


class PolicyChunk(Base):
    __tablename__ = "policy_chunks"
    __table_args__ = (
        UniqueConstraint("section_id", "position"),
        CheckConstraint("position >= 0 AND token_count BETWEEN 1 AND 350", name="bounds"),
        CheckConstraint("vector_norm(embedding) > 0", name="nonzero"),
    )

    id: Mapped[str] = mapped_column(primary_key=True)
    section_id: Mapped[str] = mapped_column(ForeignKey("policy_sections.id", ondelete="RESTRICT"))
    position: Mapped[int]
    search_text: Mapped[str]
    token_count: Mapped[int]
    model: Mapped[str]
    model_revision: Mapped[str]
    preprocessing: Mapped[str]
    embedding: Mapped[list[float]] = mapped_column(Vector(384))
