"""Keep the existing ownership and posting checks for reviewed duplicate outcomes."""

from alembic import op

revision = "b62caf1106b2"
down_revision = "af52c7ea1012"

_FUNCTION = """
        CREATE OR REPLACE FUNCTION public.check_proposal_scope() RETURNS trigger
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
                  AND __VERSION__ AND i.outstanding_excess = NEW.amount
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
"""
_V4 = "i.outcome->>'version' = 'v4'"


def upgrade() -> None:
    version = f"""({_V4} OR (i.outcome->>'version' = 'v5'
                  AND i.outcome->>'kind' = 'duplicate'
                  AND i.outcome #>> '{{reconciliation,reasons,0}}' = 'duplicate_debit'
                  AND i.outcome #>> '{{routing,action}}' = 'financial_review'
                  AND i.outcome #>> '{{policy,recommendation,source}}' = 'validated_selection'))"""
    op.execute(_FUNCTION.replace("__VERSION__", version))


def downgrade() -> None:
    op.execute(_FUNCTION.replace("__VERSION__", _V4))
