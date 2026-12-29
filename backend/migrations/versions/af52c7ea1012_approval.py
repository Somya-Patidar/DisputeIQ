"""Bound operational transitions and persistent approval checkpoints."""

from alembic import op

revision = "af52c7ea1012"
down_revision = "7be19f04c2ad"
branch_labels = None
depends_on = None


def _audit_constraint(*, recovery: bool) -> None:
    events = "'proposed','approved','rejected','executed','invalidated','failed'"
    if recovery:
        events += ",'recovered'"
    op.execute("ALTER TABLE public.action_audit_events DROP CONSTRAINT ck_action_audit_events_event")
    op.execute("ALTER TABLE public.action_audit_events ADD CONSTRAINT ck_action_audit_events_event "
               f"CHECK (event IN ({events}))")


def upgrade() -> None:
    _audit_constraint(recovery=True)
    op.execute("ALTER FUNCTION public.claim_registered_payments() SET search_path = pg_catalog, public, pg_temp")
    # No general runtime UPDATE, decision, registration or payment-claim privileges.
    op.execute("""
    CREATE FUNCTION public.advance_registration(
        proposal uuid, expected integer, employee uuid, target text
    ) RETURNS void LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, public, pg_temp AS $$
    DECLARE prior text;
    BEGIN
        SELECT p.status INTO STRICT prior FROM public.action_proposals p
        JOIN public.investigations i ON i.id = p.investigation_id
          AND i.customer_id = p.customer_id AND i.employee_id = p.employee_id
        WHERE p.id = proposal AND p.version = expected AND p.employee_id = employee
          AND employee = '436b20fe-9121-4d81-9878-a148655060fc'::uuid
        FOR UPDATE OF p;
        IF target = 'lock' THEN RETURN;
        ELSIF target = 'recovered' THEN
            INSERT INTO public.action_audit_events(id, action_id, employee_id, event)
            SELECT gen_random_uuid(), proposal, employee, target
            WHERE NOT EXISTS (SELECT FROM public.action_audit_events WHERE action_id = proposal AND event = target);
            RETURN;
        ELSIF prior = 'pending' AND target IN ('approved', 'rejected') THEN
            INSERT INTO public.action_decisions(action_id, employee_id, decision)
            VALUES (proposal, employee, target);
        ELSIF prior = 'approved' AND target = 'executed' THEN
            INSERT INTO public.dispute_registrations(action_id, reference)
            VALUES (proposal, gen_random_uuid());
        ELSIF prior IN ('pending', 'approved') AND target IN ('invalidated', 'failed') THEN
            NULL;
        ELSE
            RAISE EXCEPTION 'Invalid action transition' USING ERRCODE = '23514';
        END IF;
        UPDATE public.action_proposals SET status = target WHERE id = proposal;
        INSERT INTO public.action_audit_events(id, action_id, employee_id, event)
        VALUES (gen_random_uuid(), proposal, employee, target);
    END $$;
    """)
    op.execute("REVOKE ALL ON FUNCTION public.advance_registration(uuid,integer,uuid,text) FROM PUBLIC")
    op.execute("GRANT EXECUTE ON FUNCTION public.advance_registration(uuid,integer,uuid,text) TO disputeiq_app")
    # Frozen PostgresSaver 3.3.1 setup, using transactional indexes on new tables.
    op.execute("""CREATE TABLE checkpoint_migrations (
    v INTEGER PRIMARY KEY
);""")
    op.execute("""CREATE TABLE checkpoints (
    thread_id TEXT NOT NULL,
    checkpoint_ns TEXT NOT NULL DEFAULT '',
    checkpoint_id TEXT NOT NULL,
    parent_checkpoint_id TEXT,
    type TEXT,
    checkpoint JSONB NOT NULL,
    metadata JSONB NOT NULL DEFAULT '{}',
    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
);""")
    op.execute("""CREATE TABLE checkpoint_blobs (
    thread_id TEXT NOT NULL,
    checkpoint_ns TEXT NOT NULL DEFAULT '',
    channel TEXT NOT NULL,
    version TEXT NOT NULL,
    type TEXT NOT NULL,
    blob BYTEA,
    PRIMARY KEY (thread_id, checkpoint_ns, channel, version)
);""")
    op.execute("""CREATE TABLE checkpoint_writes (
    thread_id TEXT NOT NULL,
    checkpoint_ns TEXT NOT NULL DEFAULT '',
    checkpoint_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    idx INTEGER NOT NULL,
    channel TEXT NOT NULL,
    type TEXT,
    blob BYTEA NOT NULL,
    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx)
);""")
    op.execute("""ALTER TABLE checkpoint_blobs ALTER COLUMN blob DROP not null;""")
    op.execute("""CREATE INDEX checkpoints_thread_id_idx ON checkpoints(thread_id);""")
    op.execute("""CREATE INDEX checkpoint_blobs_thread_id_idx ON checkpoint_blobs(thread_id);""")
    op.execute("""CREATE INDEX checkpoint_writes_thread_id_idx ON checkpoint_writes(thread_id);""")
    op.execute("""ALTER TABLE checkpoint_writes ADD COLUMN task_path TEXT NOT NULL DEFAULT '';""")
    op.execute("INSERT INTO checkpoint_migrations SELECT generate_series(0,9)")
    op.execute("GRANT SELECT, INSERT, UPDATE (checkpoint, metadata) ON checkpoints TO disputeiq_app")
    op.execute("GRANT SELECT, INSERT, UPDATE (channel, type, blob) ON checkpoint_writes TO disputeiq_app")
    op.execute("GRANT SELECT, INSERT ON checkpoint_blobs TO disputeiq_app")


def downgrade() -> None:
    _audit_constraint(recovery=False)
    op.execute("ALTER FUNCTION public.claim_registered_payments() SET search_path = pg_catalog, public")
    op.execute("DROP FUNCTION public.advance_registration(uuid,integer,uuid,text)")
    for table in ("checkpoint_writes", "checkpoint_blobs", "checkpoints", "checkpoint_migrations"):
        op.drop_table(table)
