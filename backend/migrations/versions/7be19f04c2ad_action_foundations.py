"""Immutable duplicate registration proposals and operational storage."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "7be19f04c2ad"
down_revision = "e493a27b19df"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table('action_proposals',
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('investigation_id', sa.Uuid(), nullable=False),
        sa.Column('customer_id', sa.Uuid(), nullable=False),
        sa.Column('employee_id', sa.Uuid(), nullable=False),
        sa.Column('version', sa.Integer(), nullable=False),
        sa.Column('kind', sa.String(), nullable=False),
        sa.Column('amount', sa.Numeric(), nullable=False),
        sa.Column('currency', sa.String(), nullable=False),
        sa.Column('transaction_id', sa.Uuid(), nullable=False),
        sa.Column('related_transaction_id', sa.Uuid(), nullable=True),
        sa.Column('debit_a', sa.Uuid(), nullable=False),
        sa.Column('debit_b', sa.Uuid(), nullable=False),
        sa.Column('evidence_digest', sa.String(), nullable=False),
        sa.Column('policy_refs', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('clock_timestamp()'), nullable=False),
        sa.Column('status', sa.String(), server_default=sa.text("'pending'"), nullable=False),
        sa.CheckConstraint("evidence_digest ~ '^[0-9a-f]{64}$'", name=op.f('ck_action_proposals_digest')),
        sa.CheckConstraint("jsonb_typeof(policy_refs) = 'array' AND jsonb_array_length(policy_refs) > 0", name=op.f('ck_action_proposals_policy')),
        sa.CheckConstraint("kind = 'register_duplicate' AND currency = 'INR'", name=op.f('ck_action_proposals_operation')),
        sa.CheckConstraint("status IN ('pending','approved','rejected','executed','invalidated','failed')", name=op.f('ck_action_proposals_status')),
        sa.CheckConstraint('amount > 0 AND amount < 1000000000000 AND scale(amount) <= 2', name=op.f('ck_action_proposals_amount')),
        sa.CheckConstraint('debit_a < debit_b', name=op.f('ck_action_proposals_canonical_debits')),
        sa.CheckConstraint('related_transaction_id IS NULL OR transaction_id < related_transaction_id', name=op.f('ck_action_proposals_canonical_attempts')),
        sa.CheckConstraint('version > 0', name=op.f('ck_action_proposals_version')),
        sa.ForeignKeyConstraint(['customer_id'], ['customers.customer_id'], name=op.f('fk_action_proposals_customer_id')),
        sa.ForeignKeyConstraint(['debit_a'], ['ledger_entries.entry_id'], name=op.f('fk_action_proposals_debit_a')),
        sa.ForeignKeyConstraint(['debit_b'], ['ledger_entries.entry_id'], name=op.f('fk_action_proposals_debit_b')),
        sa.ForeignKeyConstraint(['investigation_id'], ['investigations.id'], name=op.f('fk_action_proposals_investigation_id')),
        sa.ForeignKeyConstraint(['related_transaction_id'], ['transactions.transaction_id'], name=op.f('fk_action_proposals_related_transaction_id')),
        sa.ForeignKeyConstraint(['transaction_id'], ['transactions.transaction_id'], name=op.f('fk_action_proposals_transaction_id')),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_action_proposals')),
        sa.UniqueConstraint('id', 'employee_id', name=op.f('uq_action_proposals_id_employee_id')),
        sa.UniqueConstraint('investigation_id', 'evidence_digest', name=op.f('uq_action_proposals_investigation_id_evidence_digest')),
        sa.UniqueConstraint('investigation_id', 'version', name=op.f('uq_action_proposals_investigation_id_version'))
    )
    op.create_index('ix_action_proposals_current', 'action_proposals', ['investigation_id'], unique=True, postgresql_where=sa.text("status <> 'invalidated'"))
    op.create_table('action_audit_events',
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('action_id', sa.Uuid(), nullable=False),
        sa.Column('employee_id', sa.Uuid(), nullable=False),
        sa.Column('event', sa.String(), server_default=sa.text("'proposed'"), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('clock_timestamp()'), nullable=False),
        sa.CheckConstraint("event IN ('proposed','approved','rejected','executed','invalidated','failed')", name=op.f('ck_action_audit_events_event')),
        sa.ForeignKeyConstraint(['action_id', 'employee_id'], ['action_proposals.id', 'action_proposals.employee_id'], name=op.f('fk_action_audit_events_action_id_employee_id')),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_action_audit_events'))
    )
    op.create_index(op.f('ix_action_audit_events_action_id_created_at'), 'action_audit_events', ['action_id', 'created_at'], unique=False)
    op.create_table('action_decisions',
        sa.Column('action_id', sa.Uuid(), nullable=False),
        sa.Column('employee_id', sa.Uuid(), nullable=False),
        sa.Column('decision', sa.String(), nullable=False),
        sa.Column('decided_at', sa.DateTime(timezone=True), server_default=sa.text('clock_timestamp()'), nullable=False),
        sa.CheckConstraint("decision IN ('approved','rejected')", name=op.f('ck_action_decisions_decision')),
        sa.ForeignKeyConstraint(['action_id', 'employee_id'], ['action_proposals.id', 'action_proposals.employee_id'], name=op.f('fk_action_decisions_action_id_employee_id')),
        sa.PrimaryKeyConstraint('action_id', name=op.f('pk_action_decisions')),
        sa.UniqueConstraint('action_id', 'decision', name=op.f('uq_action_decisions_action_id_decision'))
    )
    op.create_table('dispute_registrations',
        sa.Column('action_id', sa.Uuid(), nullable=False),
        sa.Column('decision', sa.String(), server_default=sa.text("'approved'"), nullable=False),
        sa.Column('reference', sa.Uuid(), nullable=False),
        sa.Column('registered_at', sa.DateTime(timezone=True), server_default=sa.text('clock_timestamp()'), nullable=False),
        sa.CheckConstraint("decision = 'approved'", name=op.f('ck_dispute_registrations_approved')),
        sa.ForeignKeyConstraint(['action_id', 'decision'], ['action_decisions.action_id', 'action_decisions.decision'], name=op.f('fk_dispute_registrations_action_id_decision')),
        sa.PrimaryKeyConstraint('action_id', name=op.f('pk_dispute_registrations')),
        sa.UniqueConstraint('reference', name=op.f('uq_dispute_registrations_reference'))
    )
    op.create_table('registered_payments',
        sa.Column('transaction_id', sa.Uuid(), nullable=False),
        sa.Column('action_id', sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(['action_id'], ['dispute_registrations.action_id'], name=op.f('fk_registered_payments_action_id')),
        sa.ForeignKeyConstraint(['transaction_id'], ['transactions.transaction_id'], name=op.f('fk_registered_payments_transaction_id')),
        sa.PrimaryKeyConstraint('transaction_id', name=op.f('pk_registered_payments'))
    )
    op.create_index(op.f('ix_registered_payments_action_id'), 'registered_payments', ['action_id'], unique=False)

    # No new keys or privileges on the frozen banking tables. Check both joins here
    # because the existing foreign keys cannot express cross-table customer ownership.
    op.execute("""
        CREATE FUNCTION public.check_proposal_scope() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
        BEGIN
            IF TG_OP = 'UPDATE' THEN
                IF (to_jsonb(NEW) - 'status') IS DISTINCT FROM (to_jsonb(OLD) - 'status') THEN
                    RAISE EXCEPTION 'Immutable proposal' USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END IF;
            IF NOT EXISTS (
                SELECT 1 FROM investigations i
                JOIN cards c ON c.customer_id = i.customer_id
                JOIN transactions t ON t.card_id = c.card_id
                JOIN ledger_entries e ON e.transaction_id = t.transaction_id
                WHERE i.id = NEW.investigation_id AND i.customer_id = NEW.customer_id
                  AND i.employee_id = NEW.employee_id AND i.execution_status = 'completed'
                  AND i.outcome->>'version' = 'v4' AND i.outstanding_excess = NEW.amount
                  AND i.complaint->>'payment_recognition' = 'recognized'
                  AND e.entry_id IN (NEW.debit_a, NEW.debit_b)
                  AND (i.outcome #> '{reconciliation,entry_ids}') ? e.entry_id::text
                  AND e.direction = 'DEBIT' AND e.amount = NEW.amount AND e.posted_at <= i.effective_at
                  AND t.transaction_id IN (NEW.transaction_id, NEW.related_transaction_id)
                HAVING count(*) = 2 AND count(DISTINCT t.transaction_id) =
                    CASE WHEN NEW.related_transaction_id IS NULL THEN 1 ELSE 2 END
            ) THEN
                RAISE EXCEPTION 'Invalid proposal scope' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER proposal_scope BEFORE INSERT OR UPDATE ON public.action_proposals
        FOR EACH ROW EXECUTE FUNCTION public.check_proposal_scope()
    """)
    # Atomically claim every attempt, including the second leg of a paired purchase.
    # A competing registration sharing even one attempt fails its entire INSERT.
    op.execute("""
        CREATE FUNCTION public.claim_registered_payments() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
        BEGIN
            INSERT INTO registered_payments (transaction_id, action_id)
            SELECT attempt, p.id FROM action_proposals p
            CROSS JOIN LATERAL unnest(ARRAY[p.transaction_id, p.related_transaction_id]) AS attempt
            WHERE p.id = NEW.action_id AND p.status = 'approved' AND attempt IS NOT NULL
            ORDER BY attempt;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Registration requires approved action' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER registration_scope AFTER INSERT ON public.dispute_registrations
        FOR EACH ROW EXECUTE FUNCTION public.claim_registered_payments()
    """)
    # M5.1 can propose and record its audit event only. Decision and execution
    # privileges are deliberately deferred until their handlers exist.
    op.execute("""
        GRANT SELECT, INSERT (id, investigation_id, customer_id, employee_id, version, kind,
            amount, currency, transaction_id, related_transaction_id, debit_a, debit_b,
            evidence_digest, policy_refs) ON public.action_proposals TO disputeiq_app
    """)
    op.execute("""
        GRANT SELECT, INSERT (id, action_id, employee_id) ON public.action_audit_events TO disputeiq_app
    """)
    op.execute("""
        GRANT SELECT ON public.action_decisions, public.dispute_registrations,
            public.registered_payments TO disputeiq_app
    """)


def downgrade() -> None:
    op.drop_index(op.f('ix_registered_payments_action_id'), table_name='registered_payments')
    op.drop_table('registered_payments')
    op.drop_table('dispute_registrations')
    op.drop_table('action_decisions')
    op.drop_index(op.f('ix_action_audit_events_action_id_created_at'), table_name='action_audit_events')
    op.drop_table('action_audit_events')
    op.drop_index('ix_action_proposals_current', table_name='action_proposals', postgresql_where=sa.text("status <> 'invalidated'"))
    op.drop_table('action_proposals')
    op.execute("DROP FUNCTION public.claim_registered_payments()")
    op.execute("DROP FUNCTION public.check_proposal_scope()")
