"""create investigations

Revision ID: bad661726a74
Revises: 716314628ebb
Create Date: 2026-12-27 11:15:49.843002

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 'bad661726a74'
down_revision: Union[str, Sequence[str], None] = '716314628ebb'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        'investigations',
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('customer_id', sa.Uuid(), nullable=False),
        sa.Column('employee_id', sa.Uuid(), nullable=False),
        sa.Column('effective_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True),
                  server_default=sa.text('clock_timestamp()'), nullable=False),
        sa.Column('completed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('execution_status', sa.String(), server_default='running', nullable=False),
        sa.Column('complaint', postgresql.JSONB(none_as_null=True), nullable=False),
        sa.Column('net_deduction', sa.Numeric(), nullable=True),
        sa.Column('outstanding_excess', sa.Numeric(), nullable=True),
        sa.Column('outcome', postgresql.JSONB(none_as_null=True), nullable=True),
        sa.Column('failure_code', sa.String(), nullable=True),
        sa.CheckConstraint("jsonb_typeof(complaint) = 'object'",
                           name=op.f('ck_investigations_complaint_object')),
        sa.CheckConstraint("jsonb_typeof(outcome) = 'object'",
                           name=op.f('ck_investigations_outcome_object')),
        sa.CheckConstraint('completed_at >= created_at', name=op.f('ck_investigations_completion_time')),
        sa.CheckConstraint(
            "net_deduction > '-Infinity' AND net_deduction < 'Infinity' "
            "AND scale(net_deduction) <= 2", name=op.f('ck_investigations_net_deduction'),
        ),
        sa.CheckConstraint(
            "outstanding_excess >= 0 AND outstanding_excess < 'Infinity' "
            "AND scale(outstanding_excess) <= 2", name=op.f('ck_investigations_outstanding_excess'),
        ),
        sa.CheckConstraint(
            "(execution_status = 'running' AND completed_at IS NULL AND outcome IS NULL "
            "AND net_deduction IS NULL AND outstanding_excess IS NULL AND failure_code IS NULL) OR "
            "(execution_status = 'completed' AND completed_at IS NOT NULL AND outcome IS NOT NULL "
            "AND failure_code IS NULL) OR "
            "(execution_status = 'failed' AND completed_at IS NOT NULL AND outcome IS NULL "
            "AND net_deduction IS NULL AND outstanding_excess IS NULL "
            "AND failure_code IS NOT NULL AND failure_code ~ '[^[:space:]]')",
            name=op.f('ck_investigations_lifecycle'),
        ),
        sa.ForeignKeyConstraint(['customer_id'], ['customers.customer_id'],
                                name=op.f('fk_investigations_customer_id'), ondelete='RESTRICT'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_investigations')),
    )
    op.execute("""
        GRANT SELECT,
              INSERT (id, customer_id, employee_id, effective_at, complaint),
              UPDATE (execution_status, completed_at, net_deduction, outstanding_excess, outcome, failure_code)
        ON TABLE public.investigations TO disputeiq_app
    """)


def downgrade() -> None:
    """Downgrade schema."""
    op.execute("""
        REVOKE SELECT,
               INSERT (id, customer_id, employee_id, effective_at, complaint),
               UPDATE (execution_status, completed_at, net_deduction, outstanding_excess, outcome, failure_code)
        ON TABLE public.investigations FROM disputeiq_app
    """)
    op.drop_table('investigations')
