"""Independent synthetic questions only."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from app.retrieval import search
from app.retrieval.corpus import CONDUCT, SNAPSHOT, SOP, TAT
from app.retrieval.search import Applicability, Child, Parent, Query, Retriever, lexical, rank, tokens
from evaluation.benchmarks import policy

CTX = Applicability(review_at=SNAPSHOT, event_at=SNAPSHOT, domestic=True, network="VISA",
                    currency="INR", channel="POS", purchase=True, card_type="DEBIT", commercial_bank=True)


def test_time_filters():
    start = datetime(2019, 10, 14, 18, 30, tzinfo=UTC)
    before = timedelta(microseconds=1)
    assert CTX.eligible() == (TAT, CONDUCT, SOP)
    assert CTX.model_copy(update={"event_at": None}).eligible() == (SOP,)
    assert CTX.model_copy(update={"event_at": start-before}).eligible() == (SOP,)
    assert CTX.model_copy(update={"event_at": start}).eligible() == (TAT, SOP)
    conduct = datetime(2025, 11, 27, 18, 30, tzinfo=UTC)
    assert CTX.model_copy(update={"event_at": conduct-before}).eligible() == (TAT, SOP)
    assert CTX.model_copy(update={"event_at": conduct}).eligible() == (TAT, CONDUCT, SOP)
    review = datetime(2025, 12, 31, 18, 30, tzinfo=UTC)
    assert CTX.model_copy(update={"review_at": review-before, "event_at": start}).eligible() == (TAT,)
    assert CTX.model_copy(update={"review_at": review, "event_at": start}).eligible() == (TAT, SOP)
    assert CTX.model_copy(update={"commercial_bank": None}).eligible() == (TAT, SOP)


@pytest.mark.parametrize("change", [
    {"purchase": None}, {"currency": "EUR"}, {"card_type": "CREDIT"}, {"network": None},
    {"channel": "ATM"}, {"domestic": False}, {"event_at": SNAPSHOT+timedelta(seconds=1)},
    {"review_at": SNAPSHOT+timedelta(seconds=1)},
])
def test_unsupported(change):
    query = Query(question="Synthetic", context=CTX.model_copy(update=change))
    result = Retriever(Mock()).search(query)
    assert result.status == "outside_scope" and not result.results


def test_empty_and_forbidden_fields():
    assert Retriever(Mock()).search(Query(question="  ? ", context=CTX)).status == "empty_query"
    with pytest.raises(ValidationError):
        Query(question="text", context=CTX, required_ids=["x"])
    with pytest.raises(ValidationError):
        Applicability(review_at="2026-01-02T10:00")


def child(key, text):
    parent = Parent(key[0], SOP, "Guide", "Synthetic", "Chapter", "Issuer", ())
    return Child(key, parent, text)


def test_terms_and_cache():
    assert tokens("T + 5 §4.2 ¶66 2(b) ₹400 DIQ-SOP-01 RBI/2019-20/67") == [
        "t+5", "4.2", "66", "2(b)", "₹", "400", "diq-sop-01", "rbi/2019-20/67"]
    assert tokens("PARAGRAPH 66") == tokens("¶66")
    items = tuple(child(k, word) for k, word in zip("dbace", ["xray", "zulu", "zulu", "delta", "echo"]))
    search._index.cache_clear()
    assert [k for k, _ in lexical(items, ["zulu"])] == ["a", "b"]
    assert lexical(items, ["missing"]) == []
    assert search._index.cache_info().hits == 1
    changed = (replace(items[0], text="missing"), *items[1:])
    assert lexical(changed, ["missing"])[0][0] == "d"
    assert search._index.cache_info().misses == 2
    assert lexical((), ["missing"]) == []


def test_fuse_before_grouping():
    children = tuple(child(key, "sample") for key in ["b0", "a0", "a1", "c0"])
    result = rank(children, "rrf", [("b0", 9), ("a0", 3), ("a1", 2)],
                  [("a0", .9), ("a1", .8), ("c0", .7)])
    assert [r.parent.id for r in result] == ["a", "b", "c"]
    assert result[0].score == pytest.approx(1/62 + 1/61)
    assert result[0].matches[1].score == pytest.approx(1/63 + 1/62)
    assert result[0].matches[0].lexical_rank == 2
    assert result[1].score == pytest.approx(1/61) and result[1].matches[0].dense_rank is None
    assert result[2].score == pytest.approx(1/63)
    tie = rank(children, "rrf", [("b0", 10)], [("a0", .1)])
    assert [r.parent.id for r in tie] == ["a", "b"]
    assert [r.parent.id for r in rank(children, "metadata", [], [])] == ["a", "b", "c"]
    assert not rank(children, "rrf", [], [])


def test_encoder(monkeypatch):
    encoder = Mock(max_seq_length=5)
    encoder.tokenizer.return_value = {"input_ids": [1, 2]}
    encoder.encode.return_value = [[1.0]+[0.0]*383]
    loader = Mock(return_value=encoder)
    monkeypatch.setattr(search, "local_encoder", loader)
    service = Retriever(Mock())
    service.encode("sample")
    encoder.encode.assert_called_once_with([search.QUERY_PREFIX+"sample"], normalize_embeddings=True,
                                           show_progress_bar=False)
    encoder.tokenizer.return_value = {"input_ids": [1]*6}
    with pytest.raises(ValueError):
        service.encode("too long")
    loader.assert_called_once()
    monkeypatch.setattr(search, "local_encoder", Mock(side_effect=FileNotFoundError))
    with pytest.raises(FileNotFoundError):
        Retriever(Mock()).search(Query(question="sample", context=CTX), "dense")


def test_metrics():
    result = policy.metrics(frozenset({"b", "d"}), ["a", "a", "b", "c", "d"])
    assert result == {"recall@1": 0, "recall@3": .5, "recall@5": 1, "rr@5": .5, "complete@5": 1}
    assert policy.metrics(frozenset({"x"}), [])["rr@5"] == 0
    with pytest.raises(ValueError):
        policy.metrics(frozenset(), ["b"])
    summary = policy.summarize([
        dict(result, answerable=True, multi_source=True, eligible_parents=4, required_ids=["b", "d"], warm_ms=[8, 10]),
        dict(answerable=False, parents=["a"], warm_ms=[2, 4]),
    ])
    assert summary["mrr@5"] == .5 and summary["multi_source_complete@5"] == 1
    assert summary["unsupported"] == 1 and summary["unsupported_without_candidates"] == 0
    assert summary["warm_median_ms"] == 6 and summary["warm_p95_ms"] == 10
    assert summary["multi_section_complete@5"] == 1 and summary["small_pool_answerable"] == 1


def test_freeze_guard(monkeypatch, tmp_path):
    monkeypatch.setattr(policy, "DATA", tmp_path/"synthetic.csv")
    monkeypatch.setattr(policy, "REVIEWED_SHA256", None)
    with pytest.raises(ValueError, match="freeze"):
        policy.frozen_cases()
    policy.DATA.write_text("edited")
    monkeypatch.setattr(policy, "REVIEWED_SHA256", "0"*64)
    with pytest.raises(ValueError, match="differs"):
        policy.frozen_cases()


def test_synthetic_report(monkeypatch):
    cases = [
        policy.Case("sample-1", Query(question="Clover", context=CTX), frozenset({"a"}), frozenset(), True),
        policy.Case("sample-2", Query(question="Cedar", context=CTX), frozenset(), frozenset(), False),
    ]
    monkeypatch.setattr(policy, "frozen_cases", lambda: cases)
    monkeypatch.setattr(policy, "get_engine", Mock())
    monkeypatch.setattr(policy, "local_encoder", Mock())
    tokenizer = Mock(return_value={"input_ids": [1, 2, 3]})
    monkeypatch.setattr("transformers.AutoTokenizer.from_pretrained", Mock(return_value=tokenizer))

    def synthetic(self, query, method):
        item = child("a0", "sample")
        result = search.Result(item.parent, .5, ())
        return search.Retrieval(method, (result,), (item.parent,), 1, "candidates")

    monkeypatch.setattr(Retriever, "search", synthetic)
    report = {method: policy.evaluate_method(method) for method in policy.METHODS}
    assert set(report) == {"metadata", "bm25", "dense", "rrf"}
    for run in report.values():
        assert run["summary"]["mrr@5"] == 1 and run["summary"]["unsupported"] == 1
        assert run["queries"][0]["all_parent_wordpieces"] == 3
        assert run["first_load_ms"] >= 0
        assert run["queries"][0]["retrieved_wordpieces"] == 3
        assert run["queries"][0]["first_relevant_rank"] == 1
        assert run["queries"][1]["complete@5"] is None
        assert run["summary"]["warm_samples"] == 6


def test_authority_and_optional_evidence(monkeypatch):
    query = Query(question="Synthetic", context=CTX)
    case = policy.Case("sample", query, frozenset({"a", "b"}), frozenset({"c"}), True)
    monkeypatch.setattr(policy, "frozen_cases", lambda: [case])
    monkeypatch.setattr(policy, "get_engine", Mock())
    tokenizer = Mock(return_value={"input_ids": [1]})
    monkeypatch.setattr("transformers.AutoTokenizer.from_pretrained", Mock(return_value=tokenizer))
    parents = tuple(replace(child(key, "text").parent, source=source)
                    for key, source in zip("abc", (TAT, CONDUCT, SOP), strict=True))
    matches = tuple(search.Result(parents[i], 1, ()) for i in (2, 0))
    retrieve = Mock(return_value=search.Retrieval("metadata", matches, parents, 3, "candidates"))
    monkeypatch.setattr(Retriever, "search", retrieve)
    run = policy.evaluate_method("metadata")
    assert retrieve.call_count == 4
    retrieve.assert_called_with(query, "metadata")
    assert run["summary"]["multi_source"] == 0
    assert run["summary"]["multi_section_complete@5"] == 0
    row, = run["queries"]
    assert row["first_relevant_rank"] == 2 and row["missing_ids"] == ["b"]
    assert row["recall@5"] == .5


def test_mandatory_union_respects_authority_and_rank():
    from app.retrieval.guidance import PROVISIONS, Requirements, merge

    def provision(code):
        p = PROVISIONS[code]
        return Parent(p.section_id, CONDUCT if code == "66" else SOP, "", "sample", p.locator, p.authority, ())

    codes = ("1.1", "2.1", "3.1", "3.2", "5.1", "5.2", "66")
    req = Requirements(query=Query(question="Card", context=CTX), mandatory=codes,
                       missing=(), finding="example", next_step="review")
    parents = tuple(provision(k) for k in (*codes, "1.2"))
    ranked = tuple(search.Result(parents[i], .1, ()) for i in (3, 7, 1, 2, 4))
    result = search.Retrieval("rrf", ranked, parents, 8, "candidates")
    ids, items = merge(req, result)
    assert len(set(items)) == len(items) == 8
    assert ids == tuple(item.section_id for item in items[:5])
    assert items[-1].authority == "Reserve Bank of India"
    for change in ({"event_at": None}, {"commercial_bank": False}, {"network": None}):
        context = CTX.model_copy(update=change)
        with pytest.raises(ValueError, match="Missing mandatory"):
            merge(req.model_copy(update={"query": Query(question="Card", context=context)}), result)
