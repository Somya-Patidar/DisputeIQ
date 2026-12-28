"""Store versioned local policy sections, citation spans and CPU embeddings."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from pgvector.sqlalchemy import Vector

revision = "e493a27b19df"
down_revision = "bad661726a74"
branch_labels = None
depends_on = None

TABLES = ("policy_documents", "policy_sections", "policy_chunks", "policy_citations")


def upgrade() -> None:
    op.create_table('policy_documents',
        sa.Column('id', sa.String(), nullable=False),
        sa.Column('source_id', sa.String(), nullable=False),
        sa.Column('version', sa.String(), nullable=False),
        sa.Column('authority', sa.String(), nullable=False),
        sa.Column('sha256', sa.String(), nullable=False),
        sa.Column('issued', sa.Date(), nullable=True),
        sa.Column('effective', sa.Date(), nullable=False),
        sa.Column('reviewed_through', sa.DateTime(timezone=True), nullable=False),
        sa.Column('date_basis', sa.String(), nullable=False),
        sa.Column('scope', sa.String(), nullable=False),
        sa.Column('manifest_version', sa.Integer(), nullable=False),
        sa.CheckConstraint("date_basis IN ('event', 'review')", name=op.f('ck_policy_documents_basis')),
        sa.CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'", name=op.f('ck_policy_documents_digest')),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_policy_documents')),
        sa.UniqueConstraint('source_id', 'version', name=op.f('uq_policy_documents_source_id_version'))
    )
    op.create_table('policy_sections',
        sa.Column('id', sa.String(), nullable=False),
        sa.Column('document_id', sa.String(), nullable=False),
        sa.Column('heading', sa.String(), nullable=False),
        sa.Column('search_text', sa.String(), nullable=False),
        sa.ForeignKeyConstraint(['document_id'], ['policy_documents.id'], name=op.f('fk_policy_sections_document_id'), ondelete='RESTRICT'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_policy_sections')),
        sa.UniqueConstraint('document_id', 'heading', name=op.f('uq_policy_sections_document_id_heading'))
    )
    op.create_table('policy_chunks',
        sa.Column('id', sa.String(), nullable=False),
        sa.Column('section_id', sa.String(), nullable=False),
        sa.Column('position', sa.Integer(), nullable=False),
        sa.Column('search_text', sa.String(), nullable=False),
        sa.Column('token_count', sa.Integer(), nullable=False),
        sa.Column('model', sa.String(), nullable=False),
        sa.Column('model_revision', sa.String(), nullable=False),
        sa.Column('preprocessing', sa.String(), nullable=False),
        sa.Column('embedding', Vector(dim=384), nullable=False),
        sa.CheckConstraint('position >= 0 AND token_count BETWEEN 1 AND 350', name=op.f('ck_policy_chunks_bounds')),
        sa.CheckConstraint('vector_norm(embedding) > 0', name=op.f('ck_policy_chunks_nonzero')),
        sa.ForeignKeyConstraint(['section_id'], ['policy_sections.id'], name=op.f('fk_policy_chunks_section_id'), ondelete='RESTRICT'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_policy_chunks')),
        sa.UniqueConstraint('section_id', 'position', name=op.f('uq_policy_chunks_section_id_position'))
    )
    op.create_table('policy_citations',
        sa.Column('section_id', sa.String(), nullable=False),
        sa.Column('attribution', sa.String(), nullable=False),
        sa.Column('locator', sa.String(), nullable=False),
        sa.Column('spans', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.ForeignKeyConstraint(['section_id'], ['policy_sections.id'], name=op.f('fk_policy_citations_section_id'), ondelete='RESTRICT'),
        sa.PrimaryKeyConstraint('section_id', name=op.f('pk_policy_citations'))
    )
    for name in TABLES:
        op.execute(f"GRANT SELECT ON public.{name} TO disputeiq_app")


def downgrade() -> None:
    for name in reversed(TABLES):
        op.drop_table(name)
