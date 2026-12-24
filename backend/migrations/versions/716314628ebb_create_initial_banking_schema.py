"""create initial banking schema

Revision ID: 716314628ebb
Revises: None
Create Date: 2026-12-24 08:07:35.459907

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '716314628ebb'
down_revision: Union[str, Sequence[str], None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        'customers',
        sa.Column('customer_id', sa.Uuid(), nullable=False),
        sa.Column('full_name', sa.String(length=150), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint('customer_id', name=op.f('pk_customers')),
    )
    op.create_table(
        'merchants',
        sa.Column('merchant_id', sa.Uuid(), nullable=False),
        sa.Column('merchant_name', sa.String(length=150), nullable=False),
        sa.Column('merchant_category_code', sa.CHAR(length=4), nullable=True),
        sa.Column('country_code', sa.CHAR(length=2), nullable=False),
        sa.CheckConstraint("country_code = 'IN'", name=op.f('ck_merchants_country_code')),
        sa.PrimaryKeyConstraint('merchant_id', name=op.f('pk_merchants')),
    )
    op.create_table(
        'cards',
        sa.Column('card_id', sa.Uuid(), nullable=False),
        sa.Column('customer_id', sa.Uuid(), nullable=False),
        sa.Column('last_four', sa.CHAR(length=4), nullable=False),
        sa.Column('network', sa.String(length=20), nullable=False),
        sa.Column('card_type', sa.String(length=20), nullable=False),
        sa.Column('status', sa.String(length=20), nullable=False),
        sa.Column('issued_at', sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("card_type = 'DEBIT'", name=op.f('ck_cards_card_type')),
        sa.CheckConstraint("last_four ~ '^[0-9]{4}$'", name=op.f('ck_cards_last_four')),
        sa.CheckConstraint("network = 'VISA'", name=op.f('ck_cards_network')),
        sa.CheckConstraint("status IN ('ACTIVE', 'BLOCKED', 'EXPIRED')", name=op.f('ck_cards_status')),
        sa.ForeignKeyConstraint(
            ['customer_id'],
            ['customers.customer_id'],
            name=op.f('fk_cards_customer_id'),
            ondelete='RESTRICT',
        ),
        sa.PrimaryKeyConstraint('card_id', name=op.f('pk_cards')),
    )
    op.create_index(op.f('ix_cards_customer_id'), 'cards', ['customer_id'], unique=False)
    op.create_table(
        'transactions',
        sa.Column('transaction_id', sa.Uuid(), nullable=False),
        sa.Column('card_id', sa.Uuid(), nullable=False),
        sa.Column('merchant_id', sa.Uuid(), nullable=False),
        sa.Column('merchant_order_reference', sa.String(length=100), nullable=True),
        sa.Column('amount', sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column('currency', sa.CHAR(length=3), nullable=False),
        sa.Column('channel', sa.String(length=20), nullable=False),
        sa.Column('processing_status', sa.String(length=30), nullable=False),
        sa.Column('response_code', sa.String(length=20), nullable=True),
        sa.Column('initiated_at', sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("channel IN ('POS', 'ECOMMERCE')", name=op.f('ck_transactions_channel')),
        sa.CheckConstraint("currency = 'INR'", name=op.f('ck_transactions_currency')),
        sa.CheckConstraint(
            "processing_status IN ('INITIATED', 'APPROVED', 'DECLINED', 'FAILED', 'UNKNOWN')",
            name=op.f('ck_transactions_processing_status'),
        ),
        sa.CheckConstraint('amount > 0 AND amount < 1000000000000', name=op.f('ck_transactions_amount')),
        sa.ForeignKeyConstraint(
            ['card_id'],
            ['cards.card_id'],
            name=op.f('fk_transactions_card_id'),
            ondelete='RESTRICT',
        ),
        sa.ForeignKeyConstraint(
            ['merchant_id'],
            ['merchants.merchant_id'],
            name=op.f('fk_transactions_merchant_id'),
            ondelete='RESTRICT',
        ),
        sa.PrimaryKeyConstraint('transaction_id', name=op.f('pk_transactions')),
        sa.UniqueConstraint(
            'card_id',
            'transaction_id',
            name=op.f('uq_transactions_card_id_transaction_id'),
        ),
    )
    op.create_index(op.f('ix_transactions_card_id_initiated_at'), 'transactions', ['card_id', 'initiated_at'], unique=False)
    op.create_table(
        'authorizations',
        sa.Column('authorization_id', sa.Uuid(), nullable=False),
        sa.Column('transaction_id', sa.Uuid(), nullable=False),
        sa.Column('authorization_code', sa.String(length=30), nullable=True),
        sa.Column('amount', sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column('status', sa.String(length=30), nullable=False),
        sa.Column('authorized_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('requested_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('released_at', sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('PENDING', 'APPROVED', 'DECLINED', 'PARTIALLY_CAPTURED', 'CAPTURED', 'RELEASED', 'EXPIRED')",
            name=op.f('ck_authorizations_status'),
        ),
        sa.CheckConstraint(
            'amount > 0 AND amount < 1000000000000',
            name=op.f('ck_authorizations_amount'),
        ),
        sa.CheckConstraint(
            'authorized_at >= requested_at',
            name=op.f('ck_authorizations_approval_time'),
        ),
        sa.CheckConstraint(
            'expires_at >= COALESCE(authorized_at, requested_at)',
            name=op.f('ck_authorizations_expiry_time'),
        ),
        sa.CheckConstraint(
            'released_at >= COALESCE(authorized_at, requested_at)',
            name=op.f('ck_authorizations_release_time'),
        ),
        sa.ForeignKeyConstraint(
            ['transaction_id'],
            ['transactions.transaction_id'],
            name=op.f('fk_authorizations_transaction_id'),
            ondelete='RESTRICT',
        ),
        sa.PrimaryKeyConstraint('authorization_id', name=op.f('pk_authorizations')),
        sa.UniqueConstraint(
            'transaction_id',
            'authorization_id',
            name=op.f('uq_authorizations_transaction_id_authorization_id'),
        ),
    )
    op.create_table(
        'disputes',
        sa.Column('dispute_id', sa.Uuid(), nullable=False),
        sa.Column('transaction_id', sa.Uuid(), nullable=False),
        sa.Column('dispute_reference', sa.String(length=50), nullable=False),
        sa.Column('category', sa.String(length=30), nullable=False),
        sa.Column('disputed_amount', sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column('status', sa.String(length=30), nullable=False),
        sa.Column('opened_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('due_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('closed_at', sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("btrim(dispute_reference) <> ''", name=op.f('ck_disputes_reference')),
        sa.CheckConstraint(
            "category IN ('DUPLICATE', 'FAILED_PAYMENT', 'MISSING_REFUND')",
            name=op.f('ck_disputes_category'),
        ),
        sa.CheckConstraint(
            "status IN ('OPEN', 'UNDER_REVIEW', 'AWAITING_INFORMATION', 'RESOLVED', 'REJECTED', 'CLOSED')",
            name=op.f('ck_disputes_status'),
        ),
        sa.CheckConstraint('closed_at >= opened_at', name=op.f('ck_disputes_close_time')),
        sa.CheckConstraint(
            'disputed_amount > 0 AND disputed_amount < 1000000000000',
            name=op.f('ck_disputes_disputed_amount'),
        ),
        sa.CheckConstraint('due_at >= opened_at', name=op.f('ck_disputes_due_time')),
        sa.ForeignKeyConstraint(
            ['transaction_id'],
            ['transactions.transaction_id'],
            name=op.f('fk_disputes_transaction_id'),
            ondelete='RESTRICT',
        ),
        sa.PrimaryKeyConstraint('dispute_id', name=op.f('pk_disputes')),
        sa.UniqueConstraint('dispute_reference', name=op.f('uq_disputes_dispute_reference')),
    )
    op.create_index(op.f('ix_disputes_transaction_id'), 'disputes', ['transaction_id'], unique=False)
    op.create_table(
        'refunds',
        sa.Column('refund_id', sa.Uuid(), nullable=False),
        sa.Column('card_id', sa.Uuid(), nullable=False),
        sa.Column('transaction_id', sa.Uuid(), nullable=True),
        sa.Column('refund_reference', sa.String(length=100), nullable=True),
        sa.Column('amount', sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column('currency', sa.CHAR(length=3), nullable=False),
        sa.Column('status', sa.String(length=30), nullable=False),
        sa.Column('observed_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('initiated_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('issuer_received_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('failed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('failure_reason', sa.String(length=150), nullable=True),
        sa.CheckConstraint("currency = 'INR'", name=op.f('ck_refunds_currency')),
        sa.CheckConstraint(
            "status IN ('INITIATED', 'PROCESSING', 'ISSUER_RECEIVED', 'POSTED', 'FAILED')",
            name=op.f('ck_refunds_status'),
        ),
        sa.CheckConstraint('amount > 0 AND amount < 1000000000000', name=op.f('ck_refunds_amount')),
        sa.CheckConstraint(
            'failed_at >= COALESCE(issuer_received_at, initiated_at)',
            name=op.f('ck_refunds_failure_time'),
        ),
        sa.CheckConstraint('issuer_received_at >= initiated_at', name=op.f('ck_refunds_receipt_time')),
        sa.ForeignKeyConstraint(
            ['card_id', 'transaction_id'],
            ['transactions.card_id', 'transactions.transaction_id'],
            name=op.f('fk_refunds_card_id_transaction_id'),
            ondelete='RESTRICT',
        ),
        sa.ForeignKeyConstraint(
            ['card_id'],
            ['cards.card_id'],
            name=op.f('fk_refunds_card_id'),
            ondelete='RESTRICT',
        ),
        sa.PrimaryKeyConstraint('refund_id', name=op.f('pk_refunds')),
    )
    op.create_index(op.f('ix_refunds_card_id_refund_reference'), 'refunds', ['card_id', 'refund_reference'], unique=False)
    op.create_index(op.f('ix_refunds_transaction_id'), 'refunds', ['transaction_id'], unique=False)
    op.create_table(
        'clearing_records',
        sa.Column('clearing_id', sa.Uuid(), nullable=False),
        sa.Column('transaction_id', sa.Uuid(), nullable=False),
        sa.Column('authorization_id', sa.Uuid(), nullable=True),
        sa.Column('network_reference', sa.String(length=100), nullable=True),
        sa.Column('amount', sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column('status', sa.String(length=30), nullable=False),
        sa.Column('received_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('processed_at', sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('RECEIVED', 'ACCEPTED', 'REJECTED')",
            name=op.f('ck_clearing_records_status'),
        ),
        sa.CheckConstraint(
            'amount > 0 AND amount < 1000000000000',
            name=op.f('ck_clearing_records_amount'),
        ),
        sa.CheckConstraint(
            'processed_at >= received_at',
            name=op.f('ck_clearing_records_processing_time'),
        ),
        sa.ForeignKeyConstraint(
            ['transaction_id', 'authorization_id'],
            ['authorizations.transaction_id', 'authorizations.authorization_id'],
            name=op.f('fk_clearing_records_transaction_id_authorization_id'),
            ondelete='RESTRICT',
        ),
        sa.ForeignKeyConstraint(
            ['transaction_id'],
            ['transactions.transaction_id'],
            name=op.f('fk_clearing_records_transaction_id'),
            ondelete='RESTRICT',
        ),
        sa.PrimaryKeyConstraint('clearing_id', name=op.f('pk_clearing_records')),
        sa.UniqueConstraint(
            'transaction_id',
            'clearing_id',
            name=op.f('uq_clearing_records_transaction_id_clearing_id'),
        ),
    )
    op.create_table(
        'reversals',
        sa.Column('reversal_id', sa.Uuid(), nullable=False),
        sa.Column('transaction_id', sa.Uuid(), nullable=False),
        sa.Column('authorization_id', sa.Uuid(), nullable=True),
        sa.Column('clearing_id', sa.Uuid(), nullable=True),
        sa.Column('amount', sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column('status', sa.String(length=20), nullable=False),
        sa.Column('reason_code', sa.String(length=50), nullable=True),
        sa.Column('initiated_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('completed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('failed_at', sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('PENDING', 'COMPLETED', 'FAILED')",
            name=op.f('ck_reversals_status'),
        ),
        sa.CheckConstraint('amount > 0 AND amount < 1000000000000', name=op.f('ck_reversals_amount')),
        sa.CheckConstraint('completed_at >= initiated_at', name=op.f('ck_reversals_completion_time')),
        sa.CheckConstraint('failed_at >= initiated_at', name=op.f('ck_reversals_failure_time')),
        sa.CheckConstraint(
            'num_nonnulls(authorization_id, clearing_id) = 1',
            name=op.f('ck_reversals_target'),
        ),
        sa.ForeignKeyConstraint(
            ['transaction_id', 'authorization_id'],
            ['authorizations.transaction_id', 'authorizations.authorization_id'],
            name=op.f('fk_reversals_transaction_id_authorization_id'),
            ondelete='RESTRICT',
        ),
        sa.ForeignKeyConstraint(
            ['transaction_id', 'clearing_id'],
            ['clearing_records.transaction_id', 'clearing_records.clearing_id'],
            name=op.f('fk_reversals_transaction_id_clearing_id'),
            ondelete='RESTRICT',
        ),
        sa.ForeignKeyConstraint(
            ['transaction_id'],
            ['transactions.transaction_id'],
            name=op.f('fk_reversals_transaction_id'),
            ondelete='RESTRICT',
        ),
        sa.PrimaryKeyConstraint('reversal_id', name=op.f('pk_reversals')),
        sa.UniqueConstraint(
            'transaction_id',
            'reversal_id',
            name=op.f('uq_reversals_transaction_id_reversal_id'),
        ),
    )
    op.create_table(
        'ledger_entries',
        sa.Column('entry_id', sa.Uuid(), nullable=False),
        sa.Column('transaction_id', sa.Uuid(), nullable=True),
        sa.Column('clearing_id', sa.Uuid(), nullable=True),
        sa.Column('reversal_id', sa.Uuid(), nullable=True),
        sa.Column('refund_id', sa.Uuid(), nullable=True),
        sa.Column('direction', sa.String(length=10), nullable=False),
        sa.Column('amount', sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column('posted_at', sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "(clearing_id IS NOT NULL AND transaction_id IS NOT NULL AND direction = 'DEBIT') "
            "OR (reversal_id IS NOT NULL AND transaction_id IS NOT NULL AND direction = 'CREDIT') "
            "OR (refund_id IS NOT NULL AND transaction_id IS NULL AND direction = 'CREDIT')",
            name=op.f('ck_ledger_entries_source_direction'),
        ),
        sa.CheckConstraint(
            'amount > 0 AND amount < 1000000000000',
            name=op.f('ck_ledger_entries_amount'),
        ),
        sa.CheckConstraint(
            'num_nonnulls(clearing_id, reversal_id, refund_id) = 1',
            name=op.f('ck_ledger_entries_source'),
        ),
        sa.ForeignKeyConstraint(
            ['refund_id'],
            ['refunds.refund_id'],
            name=op.f('fk_ledger_entries_refund_id'),
            ondelete='RESTRICT',
        ),
        sa.ForeignKeyConstraint(
            ['transaction_id', 'clearing_id'],
            ['clearing_records.transaction_id', 'clearing_records.clearing_id'],
            name=op.f('fk_ledger_entries_transaction_id_clearing_id'),
            ondelete='RESTRICT',
        ),
        sa.ForeignKeyConstraint(
            ['transaction_id', 'reversal_id'],
            ['reversals.transaction_id', 'reversals.reversal_id'],
            name=op.f('fk_ledger_entries_transaction_id_reversal_id'),
            ondelete='RESTRICT',
        ),
        sa.ForeignKeyConstraint(
            ['transaction_id'],
            ['transactions.transaction_id'],
            name=op.f('fk_ledger_entries_transaction_id'),
            ondelete='RESTRICT',
        ),
        sa.PrimaryKeyConstraint('entry_id', name=op.f('pk_ledger_entries')),
    )
    op.create_index(op.f('ix_ledger_entries_refund_id'), 'ledger_entries', ['refund_id'], unique=False)
    op.create_index(op.f('ix_ledger_entries_transaction_id'), 'ledger_entries', ['transaction_id'], unique=False)
    op.execute(
        """
        GRANT SELECT ON TABLE
            public.customers, public.merchants, public.cards, public.transactions,
            public.authorizations, public.disputes, public.refunds,
            public.clearing_records, public.reversals, public.ledger_entries
        TO disputeiq_app
        """
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.execute(
        """
        REVOKE SELECT ON TABLE
            public.customers, public.merchants, public.cards, public.transactions,
            public.authorizations, public.disputes, public.refunds,
            public.clearing_records, public.reversals, public.ledger_entries
        FROM disputeiq_app
        """
    )
    op.drop_index(op.f('ix_ledger_entries_transaction_id'), table_name='ledger_entries')
    op.drop_index(op.f('ix_ledger_entries_refund_id'), table_name='ledger_entries')
    op.drop_table('ledger_entries')
    op.drop_table('reversals')
    op.drop_table('clearing_records')
    op.drop_index(op.f('ix_refunds_transaction_id'), table_name='refunds')
    op.drop_index(op.f('ix_refunds_card_id_refund_reference'), table_name='refunds')
    op.drop_table('refunds')
    op.drop_index(op.f('ix_disputes_transaction_id'), table_name='disputes')
    op.drop_table('disputes')
    op.drop_table('authorizations')
    op.drop_index(op.f('ix_transactions_card_id_initiated_at'), table_name='transactions')
    op.drop_table('transactions')
    op.drop_index(op.f('ix_cards_customer_id'), table_name='cards')
    op.drop_table('cards')
    op.drop_table('merchants')
    op.drop_table('customers')
