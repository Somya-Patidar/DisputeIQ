"""One short, serialized graph drive per request. Business commits survive checkpoint loss."""

from typing import TypedDict
from uuid import UUID

from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from sqlalchemy import Engine, text

from app.actions import business
from app.actions.contracts import Action, Conflict, Decision, Unavailable


class State(TypedDict):
    proposal: str
    version: int


def _drive(engine: Engine, action: Action, recovery: bool) -> None:
    thread = f"registration:{action.id}:{action.version}"
    config = {"configurable": {"thread_id": thread}, "recursion_limit": 5}
    identity = State(proposal=str(action.id), version=action.version)

    def employee(state: State) -> State:
        if state != identity:
            raise Unavailable
        interrupt(identity)
        return state

    def apply(state: State) -> State:
        if state != identity:
            raise Unavailable
        # Resume is a wake-up signal only. The locked business record controls execution.
        business.execute(engine, action.id, action.version)
        return state

    builder = StateGraph(State)
    builder.add_node("employee", employee)
    builder.add_node("register", apply)
    builder.add_edge(START, "employee")
    builder.add_edge("employee", "register")
    builder.add_edge("register", END)
    with engine.begin() as db:
        db.execute(text("SELECT pg_advisory_xact_lock(53, hashtext(:thread))"), {"thread": thread})
        latest = business.current(db, action.investigation_id)
        if not latest or (latest.id, latest.version) != (action.id, action.version):
            raise Conflict
        saver = PostgresSaver(db.connection.driver_connection)
        graph = builder.compile(checkpointer=saver)
        snapshot = graph.get_state(config)
        repair = not snapshot.values or (snapshot.next and latest.status != "pending")
        if not snapshot.values:
            graph.invoke(identity, config, durability="sync")
            snapshot = graph.get_state(config)
        if snapshot.values != identity:
            raise Unavailable
        if latest.status == "pending":
            if not snapshot.interrupts:
                raise Unavailable
        elif snapshot.interrupts:
            graph.invoke(Command(resume=True), config, durability="sync")
        elif snapshot.next:
            graph.invoke(None, config, durability="sync")
        if recovery and repair:
            business.recovered(db, latest)


def advance(engine: Engine, action: Action | None, *, recovery: bool = False) -> Action | None:
    if action is None:
        return None
    try:
        _drive(engine, action, recovery)
    except Conflict:
        raise
    except Exception:
        # A checkpoint or commit acknowledgment can fail after the receipt is durable.
        with engine.connect() as db:
            saved = business.current(db, action.investigation_id)
        if saved and saved.id == action.id and saved.status in ("executed", "rejected", "invalidated", "failed"):
            return saved
        raise Unavailable from None
    with engine.connect() as db:
        result = business.current(db, action.investigation_id)
    if not result or result.id != action.id or result.status == "approved":
        raise Unavailable
    return result


def run(engine: Engine, key: UUID) -> Action | None:
    return advance(engine, business.initialize(engine, key), recovery=True)


def decision(engine: Engine, key: UUID, body: Decision) -> Action:
    saved = business.decide(engine, key, body)
    result = advance(engine, saved)
    if not result or result.status == "invalidated":
        raise Conflict
    return result
