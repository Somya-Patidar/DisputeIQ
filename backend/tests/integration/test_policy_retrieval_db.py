"""Read committed synthetic policy rows through the restricted role on disputeiq_test."""

from dataclasses import replace
from hashlib import sha256
import json
from unittest.mock import Mock

import pytest
from sqlalchemy import delete, event

from app.db.models import PolicyChunk, PolicyCitation, PolicyDocument, PolicySection
from app.retrieval import search
from app.retrieval.corpus import SNAPSHOT, SOP, section, span
from app.retrieval.storage import prepare, store
from migrations.database import APP, MIGRATOR, guarded_connection, verify_identity
from migrations.schema import check_test_schema

pytestmark = [pytest.mark.integration, pytest.mark.banking]


@pytest.fixture
def isolated(monkeypatch):
    source = replace(SOP, source_id="Synthetic", version="sample", sha256="1"*64)
    monkeypatch.setattr(search, "SOURCES", (source,))
    encoder = Mock()
    encoder.tokenizer.side_effect = lambda text, **kw: {
        "input_ids": [1, 2, 3], "offset_mapping": [(0, len(text))],
    }
    encoder.tokenizer.num_special_tokens_to_add.return_value = 2
    encoder.encode.return_value = [[x, y]+[0.0]*382 for x, y in [(0, 1), (1, 0), (-1, 0)]]
    items = [section(title, title, span(body, 1, 0, len(body))) for title, body in (
        ("Violet", "alpha words"), ("Amber", "bravo phrase"), ("Gold", "charlie term"))]
    doc = prepare(source, items, encoder)
    entries = sorted((row["id"], item.search_text, item.locator, [(1, 0, len(item.search_text))])
                     for row, item in zip(doc.chunks, items, strict=True))
    monkeypatch.setattr(search, "INVENTORY", {source: sha256(json.dumps(entries).encode()).hexdigest()})
    with guarded_connection(APP, test=True) as reader:
        engine = reader.engine
    with guarded_connection(MIGRATOR, test=True) as owner:
        check_test_schema(owner, downgrade=True)
        store(owner, [doc], test=True)
        owner.commit()
        try:
            yield search.Retriever(engine, test=True), doc
        finally:
            engine.dispose()
            verify_identity(owner, MIGRATOR, test=True)
            for model, rows in ((PolicyChunk, doc.chunks), (PolicyCitation, doc.citations),
                                (PolicySection, doc.sections), (PolicyDocument, [doc.metadata])):
                pk, = model.__table__.primary_key
                assert owner.execute(delete(model).where(pk.in_([r[pk.name] for r in rows]))).rowcount == len(rows)
            owner.commit()
            verify_identity(owner, MIGRATOR, test=True)
            check_test_schema(owner, downgrade=True)


def test_methods(isolated, monkeypatch):
    service, doc = isolated
    context = search.Applicability(review_at=SNAPSHOT, domestic=True, channel="POS", purchase=True,
                                   network="VISA", card_type="DEBIT", currency="INR")
    query = search.Query(question="alpha", context=context)
    monkeypatch.setattr(service, "encode", lambda question: [1.0]+[0.0]*383)
    reads = []

    @event.listens_for(service.engine, "begin")
    def transaction(conn):
        assert conn.exec_driver_sql("SHOW transaction_read_only").scalar_one() == "on"
        assert conn.exec_driver_sql("SELECT current_user").scalar_one() == APP
        reads.append(True)

    results = {method: service.search(query, method) for method in ("bm25", "dense", "rrf", "metadata")}
    assert len(reads) == 4
    assert len({r.eligible_parents for r in results.values()}) == 1
    dense = results["dense"].results
    assert [r.parent.heading for r in dense] == ["Amber", "Violet", "Gold"]
    assert [r.score for r in dense] == pytest.approx([1, 0, -1])
    hit, = results["bm25"].results
    assert hit.parent.text == "alpha words" and hit.parent.locator == "Violet"
    assert hit.parent.spans == (search.Span(1, 0, 11),)
    assert hit.parent.source.version == "sample" and "fictional" in hit.parent.attribution
    assert results["rrf"].results[0].parent == hit.parent
    assert hit.matches[0].child.id == doc.chunks[0]["id"]
    assert service.search(search.Query(question="absent", context=context), "bm25").status == "no_matches"
    with monkeypatch.context() as changed:
        changed.setattr(search, "INVENTORY", {})
        with pytest.raises(ValueError, match="inventory"):
            service.search(query, "metadata")
    monkeypatch.setattr(search, "REVISION", "incompatible")
    with pytest.raises(ValueError, match="incompatible"):
        service.search(query, "bm25")
