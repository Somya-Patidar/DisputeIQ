"""Parent-level policy retrieval. Candidates never establish applicability or entitlement."""

from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
import json
import math
import re
from typing import Literal
import unicodedata

from pydantic import AwareDatetime, BaseModel, StrictBool
from rank_bm25 import BM25Okapi
from sqlalchemy import Connection, Engine, select

from app.db.models import PolicyChunk, PolicyCitation, PolicyDocument, PolicySection
from app.retrieval.corpus import CONDUCT, MANIFEST_VERSION, SNAPSHOT, SOP, SOURCES, TAT, Source
from app.retrieval.embedding import MODEL, PREPROCESSING, REVISION, local_encoder
from app.retrieval.storage import vector
from migrations.database import APP, verify_identity

Method = Literal["metadata", "bm25", "dense", "rrf"]
QUERY_PREFIX = "Represent this sentence for searching relevant passages: "


# Unranked M4.1 inventory, keyed by the entire approved source version.
# Detect missing sections, partial imports and stale child/locator mappings.
INVENTORY = {
    TAT: "2591290261d7d94d5840c93ee5cf52e86eba00173a61d02a3ee592f2229c2561",
    CONDUCT: "67336bccbf0f215bfd20ceccd7099c2441b503a9dfc7eca8d4907c14d206b3fc",
    SOP: "31e31009bd8a451e3d49b1a69baf623dd2618c83edee2f11517d0ab1dc22a96e",
}


class Applicability(BaseModel, frozen=True, extra="forbid"):
    """Facts supplied by the trusted caller, never inferred from a question."""

    review_at: AwareDatetime
    event_at: AwareDatetime | None = None
    domestic: StrictBool | None = None
    network: str | None = None
    card_type: str | None = None
    currency: str | None = None
    channel: str | None = None
    purchase: StrictBool | None = None
    commercial_bank: StrictBool | None = None

    def eligible(self) -> tuple[Source, ...]:
        if (not self.domestic or not self.purchase or self.network != "VISA"
                or self.card_type != "DEBIT" or self.currency != "INR"
                or self.channel not in ("POS", "ECOMMERCE")
                or self.event_at is not None and self.event_at > self.review_at):
            return ()
        return tuple(s for s in SOURCES if s.applies(self.review_at, self.event_at)
                     and (s != CONDUCT or self.commercial_bank is True))


class Query(BaseModel, frozen=True, extra="forbid"):
    question: str
    context: Applicability


@dataclass(frozen=True)
class Span:
    page: int | None
    start: int
    end: int


@dataclass(frozen=True)
class Parent:
    id: str
    source: Source
    heading: str
    text: str
    locator: str
    attribution: str
    spans: tuple[Span, ...]


@dataclass(frozen=True)
class Child:
    id: str
    parent: Parent
    text: str


@dataclass(frozen=True)
class Match:
    child: Child
    score: float
    lexical_rank: int | None
    dense_rank: int | None


@dataclass(frozen=True)
class Result:
    parent: Parent
    score: float
    matches: tuple[Match, ...]


@dataclass(frozen=True)
class Retrieval:
    method: Method
    results: tuple[Result, ...]
    eligible_parents: tuple[Parent, ...]
    eligible_children: int
    status: Literal["empty_query", "outside_scope", "no_matches", "candidates"]


def tokens(text: str) -> list[str]:
    text = unicodedata.normalize("NFKC", text).casefold()
    text = re.sub(r"\bt\s*\+\s*(?=\d)", "t+", text)
    text = re.sub(r"(?:¶|§|\bparagraph\b|\bpara\b\.?)\s*(?=\d)", "", text)
    return re.findall(r"\bt\+\d+|\d+\([a-z]\)|\w+(?:[./-]\w+)*|₹", text)


@lru_cache(maxsize=16)
def _index(documents: tuple[tuple[str, str], ...]) -> BM25Okapi:
    return BM25Okapi([tokens(text) for _, text in documents])


def lexical(children: tuple[Child, ...], words: list[str], limit: int = 10) -> list[tuple[str, float]]:
    if not children or not words:
        return []
    documents = tuple((c.id, f"{c.parent.heading} {c.parent.locator} {c.text}") for c in children)
    index = _index(documents)
    scores = index.get_scores(words)
    terms = set(words)
    hits = [(c.id, float(scores[i])) for i, c in enumerate(children)
            if not terms.isdisjoint(index.doc_freqs[i])]
    return sorted(hits, key=lambda hit: (-hit[1], hit[0]))[:limit]


def rank(children: tuple[Child, ...], method: Method, bm25: list[tuple[str, float]],
         dense: list[tuple[str, float]], limit: int = 5) -> tuple[Result, ...]:
    """Score children first. Only a parent's best child determines its position."""
    lexical_ranks = {key: i for i, (key, _) in enumerate(bm25, 1)}
    dense_ranks = {key: i for i, (key, _) in enumerate(dense, 1)}
    if method == "metadata":
        return tuple(Result(p, 0.0, ()) for p in sorted({c.parent for c in children}, key=lambda p: p.id)[:limit])
    if method == "rrf":
        scores = {key: sum(1 / (60 + ranks[key]) for ranks in (lexical_ranks, dense_ranks) if key in ranks)
                  for key in lexical_ranks.keys() | dense_ranks.keys()}
    else:
        scores = dict(bm25 if method == "bm25" else dense)
    by_id = {c.id: c for c in children}
    grouped: dict[str, list[Match]] = {}
    for key in sorted(scores, key=lambda k: (-scores[k], k)):
        child = by_id[key]
        grouped.setdefault(child.parent.id, []).append(
            Match(child, scores[key], lexical_ranks.get(key), dense_ranks.get(key))
        )
    return tuple(Result(hits[0].child.parent, hits[0].score, tuple(hits))
                 for hits in list(grouped.values())[:limit])


def catalog(db: Connection, sources: tuple[Source, ...]) -> tuple[Child, ...]:
    """Check installed versions and rebuild provenance in the same snapshot as cosine search."""
    expected = {f"{s.source_id}@{s.version}": s for s in sources}
    d, p, c, loc = (model.__table__ for model in (PolicyDocument, PolicySection, PolicyChunk, PolicyCitation))
    rows = db.execute(select(d, p.c.id.label("parent"), p.c.heading, p.c.search_text.label("body"),
        loc.c.locator, loc.c.spans, loc.c.attribution, c.c.id.label("child"), c.c.position,
        c.c.search_text.label("fragment"), c.c.model, c.c.model_revision, c.c.preprocessing)
        .select_from(d.outerjoin(p).outerjoin(loc).outerjoin(c, p.c.id == c.c.section_id))
        .where(d.c.id.in_(expected)).order_by(p.c.id, c.c.position)).mappings()
    children = []
    seen = set()
    positions: dict[str, int] = {}
    for row in rows:
        source = expected[row.id]
        fields = ("source_id", "version", "authority", "sha256", "scope", "date_basis", "effective", "issued")
        if (any(row[field] != getattr(source, field) for field in fields)
                or row.manifest_version != MANIFEST_VERSION or row.reviewed_through != SNAPSHOT
                or (row.model, row.model_revision, row.preprocessing) != (MODEL, REVISION, PREPROCESSING)):
            raise ValueError("Missing or incompatible policy corpus")
        key = sha256(f"{row.id}/{row.heading}".encode()).hexdigest()
        pos = positions.get(key, 0)
        if (row.parent != key or row.child != f"{key}:{pos}" or row.position != pos
                or not row.locator or not row.spans or not row.fragment or row.fragment not in row.body
                or row.attribution != f"{source.authority} · {source.source_id} · {source.version}"
                or row.body != " ".join(" ".join(s["raw"].split()) for s in row.spans)):
            raise ValueError("Inconsistent policy citation or child")
        spans = tuple(Span(s["page"], s["start"], s["end"]) for s in row.spans)
        parent = Parent(key, source, row.heading, row.body, row.locator, row.attribution, spans)
        children.append(Child(row.child, parent, row.fragment))
        positions[key] = pos + 1
        seen.add(row.id)
    if seen != expected.keys():
        raise ValueError("Missing policy version")
    for source in sources:
        entries = [(c.id, c.text, c.parent.locator, [(s.page, s.start, s.end) for s in c.parent.spans])
                   for c in children if c.parent.source == source]
        if sha256(json.dumps(entries).encode()).hexdigest() != INVENTORY.get(source):
            raise ValueError("Policy inventory differs from approved version")
    return tuple(children)


def dense_candidates(db: Connection, children: tuple[Child, ...], embedding: list[float],
                     limit: int = 10) -> list[tuple[str, float]]:
    distance = PolicyChunk.embedding.cosine_distance(embedding)
    rows = db.execute(select(PolicyChunk.id, distance).where(PolicyChunk.id.in_([c.id for c in children]))
                      .order_by(distance, PolicyChunk.id.collate("C")).limit(limit))
    hits = [(key, 1.0 - dist) for key, dist in rows]
    if any(not math.isfinite(score) for _, score in hits):
        raise ValueError("Invalid cosine similarity")
    return hits


class Retriever:
    def __init__(self, engine: Engine, *, test: bool = False):
        self.engine = engine
        self.test = test
        self._encoder = None

    def encode(self, question: str) -> list[float]:
        if self._encoder is None:
            self._encoder = local_encoder()
        text = QUERY_PREFIX + question
        if len(self._encoder.tokenizer(text, truncation=False)["input_ids"]) > self._encoder.max_seq_length:
            raise ValueError("Query exceeds BGE token limit")
        return vector(self._encoder.encode([text], normalize_embeddings=True, show_progress_bar=False)[0])

    def search(self, query: Query, method: Method = "rrf") -> Retrieval:
        if method not in ("metadata", "bm25", "dense", "rrf"):
            raise ValueError("Unknown retrieval method")
        words = tokens(query.question)
        if not words:
            return Retrieval(method, (), (), 0, "empty_query")
        sources = query.context.eligible()
        if not sources:
            return Retrieval(method, (), (), 0, "outside_scope")
        embedding = self.encode(query.question.strip()) if method in ("dense", "rrf") else None
        with self.engine.connect() as db:
            db.execution_options(isolation_level="REPEATABLE READ", postgresql_readonly=True)
            with db.begin():
                verify_identity(db, APP, test=self.test)
                children = catalog(db, sources)
                dense = dense_candidates(db, children, embedding) if embedding is not None else []
        bm25 = lexical(children, words) if method in ("bm25", "rrf") else []
        results = rank(children, method, bm25, dense)
        parents = tuple(dict.fromkeys(c.parent for c in children))
        return Retrieval(method, results, parents, len(children), "candidates" if results else "no_matches")
