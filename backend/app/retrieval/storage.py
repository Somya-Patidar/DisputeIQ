"""Build the corpus outside PostgreSQL. Write only complete, immutable versions."""

from dataclasses import dataclass
from hashlib import sha256
from math import isfinite
from struct import pack, unpack

from sqlalchemy import Connection, insert, select

from app.db.models import PolicyChunk, PolicyCitation, PolicyDocument, PolicySection
from app.retrieval.corpus import MANIFEST_VERSION, SNAPSHOT, Section, Source
from app.retrieval.embedding import MODEL, PREPROCESSING, REVISION, split
from migrations.database import MIGRATOR, DatabaseGuardError, verify_identity
from migrations.schema import M5_REVISION, APPROVAL_REVISION, ACTION_REVISION, POLICY_REVISION, check_test_schema


@dataclass
class Document:
    metadata: dict
    sections: list[dict]
    citations: list[dict]
    chunks: list[dict]


def vector(values) -> list[float]:
    """Validate after the same float32 conversion used by pgvector."""
    if len(values) != 384:
        raise ValueError("Wrong embedding dimension")
    try:
        result = list(unpack("384f", pack("384f", *values)))
    except OverflowError:
        raise ValueError("Embedding exceeds float32") from None
    if not all(map(isfinite, result)) or not any(result):
        raise ValueError("Nonfinite or zero embedding")
    return result


def prepare(source: Source, sections: list[Section], encoder) -> Document:
    if not source.enabled or not sections:
        raise ValueError("Unavailable document")
    doc_id = f"{source.source_id}@{source.version}"
    metadata = {key: getattr(source, key) for key in (
        "source_id", "version", "authority", "sha256", "issued", "effective", "date_basis", "scope",
    )}
    doc = Document(dict(metadata, id=doc_id, reviewed_through=SNAPSHOT,
                        manifest_version=MANIFEST_VERSION), [], [], [])
    for item in sections:
        key = sha256(f"{doc_id}/{item.heading}".encode()).hexdigest()
        doc.sections.append(dict(id=key, document_id=doc_id, heading=item.heading, search_text=item.search_text))
        doc.citations.append(dict(section_id=key, locator=item.locator, spans=item.spans,
                                  attribution=f"{source.authority} · {source.source_id} · {source.version}"))
        for i, (child, count) in enumerate(split(item.search_text, encoder.tokenizer)):
            doc.chunks.append(dict(id=f"{key}:{i}", section_id=key, position=i, search_text=child,
                                   token_count=count, model=MODEL, model_revision=REVISION,
                                   preprocessing=PREPROCESSING))
    vectors = encoder.encode([c["search_text"] for c in doc.chunks], normalize_embeddings=True,
                             show_progress_bar=False)
    for chunk, values in zip(doc.chunks, vectors, strict=True):
        chunk["embedding"] = vector(values)
    return doc


def store(db: Connection, documents: list[Document], *, test: bool) -> int:
    """Caller owns the guarded transaction. Serialize competing imports and detect drift."""
    verify_identity(db, MIGRATOR, test=test)
    if db.exec_driver_sql("SELECT host(inet_server_addr()), inet_server_port()").one() != ("127.0.0.1", 5432):
        raise DatabaseGuardError("Only local ingestion is permitted")
    check_test_schema(db, downgrade=False)
    revision = db.exec_driver_sql("SELECT version_num FROM public.alembic_version").scalar_one()
    if revision not in (POLICY_REVISION, ACTION_REVISION, M5_REVISION, APPROVAL_REVISION):
        raise DatabaseGuardError("Expected the reviewed policy revision")
    added = 0
    for doc in documents:
        key = doc.metadata["id"]
        sections = select(PolicySection.id).where(PolicySection.document_id == key)
        groups = (
            (PolicyDocument, [doc.metadata], PolicyDocument.id == key),
            (PolicySection, doc.sections, PolicySection.document_id == key),
            (PolicyCitation, doc.citations, PolicyCitation.section_id.in_(sections)),
            (PolicyChunk, doc.chunks, PolicyChunk.section_id.in_(sections)),
        )
        if db.scalar(select(PolicyDocument.id).where(PolicyDocument.id == key)):
            for model, rows, condition in groups:
                actual = [dict(r) for r in db.execute(select(model.__table__).where(condition)).mappings()]
                if model is PolicyChunk:
                    # PostgreSQL returns the shortest decimal form of each float32.
                    for row in actual:
                        row["embedding"] = vector(row["embedding"])
                pk, = model.__table__.primary_key
                if {r[pk.name]: dict(r) for r in actual} != {r[pk.name]: r for r in rows}:
                    raise ValueError("Existing immutable policy version differs")
            continue
        for model, rows, _ in groups:
            db.execute(insert(model.__table__), rows)
        added += 1
    return added
