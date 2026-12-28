"""Rollback-only synthetic corpus under the existing isolated database guards."""

from dataclasses import replace
from unittest.mock import Mock

import pytest
from alembic.util import CommandError
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from app.db.models import PolicyChunk, PolicyCitation, PolicyDocument, PolicySection
from app.retrieval.corpus import SOP, section, span
from app.retrieval.storage import prepare, store
from migrations.database import APP, MIGRATOR, guarded_connection
from migrations.schema import check_test_schema

pytestmark = [pytest.mark.integration, pytest.mark.banking]


def sample(version):
    encoder = Mock()
    encoder.tokenizer.return_value = {"offset_mapping": [(0, 4), (5, 10)], "input_ids": [1, 2, 3, 4]}
    encoder.tokenizer.num_special_tokens_to_add.return_value = 2
    encoder.encode.return_value = [[0.123456789] + [0.0]*383]
    source = replace(SOP, source_id="TEST", version=version, sha256="a"*64)
    item = section("1.1", "Group / 1.1", span("Test words", None, 0, 10))
    return prepare(source, [item], encoder)


def test_storage():
    with guarded_connection(MIGRATOR, test=True) as db:
        check_test_schema(db, downgrade=True)
        original, malformed = sample("1"), sample("2")
        malformed.chunks[0]["embedding"] = [0.0]*384
        with pytest.raises(IntegrityError), db.begin_nested():
            store(db, [original, malformed], test=True)
        assert db.scalar(select(PolicyDocument.id)) is None
        assert store(db, [original], test=True) == 1
        assert store(db, [sample("1")], test=True) == 0
        assert store(db, [sample("2")], test=True) == 1
        with pytest.raises(CommandError, match="populated"):
            check_test_schema(db, downgrade=True)
        changed = sample("1")
        changed.sections[0]["search_text"] = "Modified"
        with pytest.raises(ValueError, match="immutable"):
            store(db, [changed], test=True)
        row = db.execute(select(
            PolicyDocument.version, PolicySection.search_text, PolicyCitation.attribution,
            PolicyCitation.locator, PolicyChunk.embedding.cosine_distance(original.chunks[0]["embedding"]),
        ).select_from(PolicyChunk).join(PolicySection).join(PolicyDocument)
            .join(PolicyCitation, PolicyCitation.section_id == PolicySection.id)
            .where(PolicyChunk.id == original.chunks[0]["id"])).one()
        assert row == ("1", "Test words", "DisputeIQ simulated issuer procedure (fictional) · TEST · 1",
                       "Group / 1.1", pytest.approx(0.0, abs=1e-6))
    with guarded_connection(APP, test=True) as db:
        for name in ("policy_documents", "policy_sections", "policy_chunks", "policy_citations"):
            assert db.execute(text("""
                SELECT has_table_privilege(:name, 'SELECT'),
                       has_table_privilege(:name, 'INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER'),
                       has_any_column_privilege(:name, 'INSERT,UPDATE,REFERENCES')
            """), {"name": name}).one() == (True, False, False)
            assert db.exec_driver_sql(f"SELECT 1 FROM public.{name} LIMIT 1").first() is None
