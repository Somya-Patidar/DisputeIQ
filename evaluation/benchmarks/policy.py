"""Offline parent-level evaluation. A reviewer must first pin the exact approved CSV digest."""

from concurrent.futures import ProcessPoolExecutor
import csv
from dataclasses import dataclass
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
from math import ceil
from statistics import mean, median
from time import perf_counter

from app.db.session import get_engine
from app.retrieval.embedding import DIRECTORY, local_encoder
from app.retrieval.search import Method, Parent, Query, Retrieval, Retriever, _index

REVIEWED_SHA256 = "48d4247fa13c3da3d251c31cb499354e77e1c1e3661991c06c021acbc5c27fd4"
DATA = Path(__file__).with_name("policy_reviewed.csv")
METHODS: tuple[Method, ...] = ("metadata", "bm25", "dense", "rrf")


@dataclass(frozen=True)
class Case:
    id: str
    query: Query
    required: frozenset[str]
    supporting: frozenset[str]
    answerable: bool


def frozen_cases() -> list[Case]:
    if REVIEWED_SHA256 is None:
        raise ValueError("Policy evaluation awaits independent label review and freeze")
    content = DATA.read_bytes()
    if sha256(content).hexdigest() != REVIEWED_SHA256:
        raise ValueError("Evaluation file differs from reviewed version")
    cases = []
    for row in csv.DictReader(StringIO(content.decode())):
        required = frozenset(row["required_ids"].split())
        support = frozenset(row["supporting_ids"].split())
        if (row["answerable"] != str(bool(required)) or required & support
                or not row["question"].strip() or not row["justification"].strip()):
            raise ValueError("Invalid evaluation labels")
        query = Query(question=row["question"], context=json.loads(row["context"]))
        cases.append(Case(row["id"], query, required, support, bool(required)))
    if not cases or len({case.id for case in cases}) != len(cases):
        raise ValueError("Missing or duplicate questions")
    return cases


def metrics(required: frozenset[str], ranked: list[str]) -> dict[str, float]:
    if not required:
        raise ValueError("Unsupported questions have no recall denominator")
    unique = list(dict.fromkeys(ranked))[:5]
    first = next((i for i, key in enumerate(unique, 1) if key in required), None)
    return {
        **{f"recall@{k}": len(required.intersection(unique[:k])) / len(required) for k in (1, 3, 5)},
        "rr@5": 1 / first if first else 0.0,
        "complete@5": float(required.issubset(unique)),
    }


def context_cost(parents: tuple[Parent, ...], tokenizer) -> int:
    text = "\n\n".join(f"{p.attribution}\n{p.locator}\n{p.text}" for p in parents)
    if not text:
        return 0
    return len(tokenizer(text, add_special_tokens=False, truncation=False, verbose=False)["input_ids"])


def measure(retriever: Retriever, query: Query, method: Method) -> tuple[Retrieval, float]:
    start = perf_counter()
    result = retriever.search(query, method)
    return result, (perf_counter() - start) * 1000


def summarize(rows: list[dict]) -> dict:
    supported = [row for row in rows if row["answerable"]]
    unsupported = [row for row in rows if not row["answerable"]]
    multiple = [row for row in supported if len(row["required_ids"]) > 1]
    samples = sorted(t for row in rows for t in row["warm_ms"])
    mixed = [row for row in supported if row["multi_source"]]
    return {
        "answerable": len(supported), "unsupported": len(unsupported),
        "unsupported_without_candidates": sum(not row["parents"] for row in unsupported),
        "small_pool_answerable": sum(row["eligible_parents"] <= 5 for row in supported),
        "multi_section": len(multiple),
        "multi_section_complete@5": mean(r["complete@5"] for r in multiple) if multiple else None,
        "multi_source": len(mixed),
        "multi_source_complete@5": mean(r["complete@5"] for r in mixed) if mixed else None,
        "warm_samples": len(samples),
        "warm_median_ms": median(samples),
        "warm_p95_ms": samples[ceil(.95 * len(samples)) - 1],
        **{("mrr@5" if key == "rr@5" else key): mean(row[key] for row in supported) if supported else None
           for key in ("recall@1", "recall@3", "recall@5", "rr@5", "complete@5")},
    }


def evaluate_method(method: Method) -> dict:
    cases = frozen_cases()
    _index.cache_clear()
    engine = get_engine()
    retriever = Retriever(engine)
    model_ms = 0.0
    try:
        if method in ("dense", "rrf"):
            start = perf_counter()
            retriever._encoder = local_encoder()
            model_ms = (perf_counter() - start) * 1000
        # Warm every applicability pool before timing three complete passes.
        initial = [measure(retriever, case.query, method) for case in cases]
        samples: list[list[float]] = [[] for _ in cases]
        for _ in range(3):
            for case, (expected, _), times in zip(cases, initial, samples, strict=True):
                repeated, elapsed = measure(retriever, case.query, method)
                if repeated != expected:
                    raise ValueError("Unstable retrieval")
                times.append(elapsed)
    finally:
        engine.dispose()

    from transformers import AutoTokenizer

    tokenizer = AutoTokenizer.from_pretrained(DIRECTORY, local_files_only=True)
    rows = []
    for case, (result, elapsed), times in zip(cases, initial, samples, strict=True):
        pool = {p.id: p.source.authority for p in result.eligible_parents}
        parents = [r.parent.id for r in result.results]
        if not (case.required | case.supporting | set(parents)) <= pool.keys():
            raise ValueError("Ineligible result or relevance label")
        if len(set(parents)) != len(parents) or len(parents) > 5:
            raise ValueError("Invalid parent ranking")
        rows.append(dict(
            id=case.id, answerable=case.answerable, parents=parents, status=result.status,
            required_ids=sorted(case.required),
            first_relevant_rank=next((i for i, k in enumerate(parents, 1) if k in case.required), None),
            missing_ids=sorted(case.required.difference(parents)),
            eligible_parents=len(pool), eligible_children=result.eligible_children,
            pool_ids=sorted(pool),
            child_ranks=[[(m.child.id, m.lexical_rank, m.dense_rank) for m in r.matches]
                         for r in result.results],
            trivial_pool_at_5=len(pool) <= 5,
            all_parent_wordpieces=context_cost(result.eligible_parents, tokenizer),
            retrieved_wordpieces=context_cost(tuple(r.parent for r in result.results), tokenizer),
            multi_source=len({pool[key] for key in case.required}) > 1,
            initial_ms=elapsed, warm_ms=times,
            **(metrics(case.required, parents) if case.answerable else {"recall@5": None, "complete@5": None}),
        ))
    return dict(benchmark_sha256=REVIEWED_SHA256, first_load_ms=model_ms + initial[0][1],
                model_init_ms=model_ms, summary=summarize(rows), queries=rows)


def evaluate() -> dict:
    frozen_cases()
    pools = {}
    report = {}
    for method in METHODS:
        # Serial fresh processes keep model imports and connection pools independent.
        with ProcessPoolExecutor(max_workers=1, max_tasks_per_child=1) as worker:
            run = worker.submit(evaluate_method, method).result()
        for row in run["queries"]:
            pool = row["pool_ids"], row["eligible_children"]
            if pools.setdefault(row["id"], pool) != pool:
                raise ValueError("Inconsistent applicability pool")
        report[method] = run
    return report


if __name__ == "__main__":
    print(json.dumps(evaluate(), indent=2))
