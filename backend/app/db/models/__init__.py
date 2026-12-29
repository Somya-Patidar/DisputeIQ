"""Register application mappings and define the banking dataset boundary."""

from types import MappingProxyType

from sqlalchemy.schema import sort_tables

from .actions import ActionAuditEvent, ActionDecision, ActionProposal, DisputeRegistration, RegisteredPayment
from .disputes import Dispute
from .investigations import Investigation
from .master import Card, Customer, Merchant
from .payments import Authorization, ClearingRecord, Transaction
from .policies import PolicyChunk, PolicyCitation, PolicyDocument, PolicySection
from .reconciliation import LedgerEntry, Refund, Reversal

# Preserve the original registration order used by the generator's shuffle stream.
BANKING_MODELS = (
    Dispute, Customer, Card, Merchant, Transaction, Authorization, ClearingRecord,
    Reversal, Refund, LedgerEntry,
)
BANKING_TABLES = MappingProxyType({model.__tablename__: model.__table__ for model in BANKING_MODELS})
# Match MetaData.sorted_tables' name ordering for independent tables.
SORTED_BANKING_TABLES = tuple(sort_tables(sorted(BANKING_TABLES.values(), key=lambda t: t.name)))

__all__ = [
    "ActionAuditEvent", "ActionDecision", "ActionProposal", "DisputeRegistration", "RegisteredPayment",
    "PolicyChunk", "PolicyCitation", "PolicyDocument", "PolicySection",
    "Authorization",
    "Card",
    "ClearingRecord",
    "Customer",
    "Dispute",
    "Investigation",
    "LedgerEntry",
    "Merchant",
    "Refund",
    "Reversal",
    "Transaction",
]
