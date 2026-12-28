"""Opt-in comparison on the existing development-only API acceptance fixtures."""

from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
from statistics import mean, median
from time import perf_counter

from app.retrieval.corpus import SOP, extract
from app.retrieval.embedding import DIRECTORY
from app.retrieval.search import Retriever
from evaluation.benchmarks.policy import context_cost
from scripts.investigation_smoke import _engine

# Independent review checklist. Never passed into the query, ranker or model.
ACCOUNTING = {"2.1", "3.1", "3.2", "5.2"}
EXPECTED = {
    "S1": ACCOUNTING, "S2": ACCOUNTING | {"5.1"}, "S3": ACCOUNTING,
    "S4": ACCOUNTING, "S5": ACCOUNTING | {"4.1"},
    "S6": {"1.1", "1.2", "2.1", "2.2", "5.2"},
    "S7": {"1.2", "2.1", "2.2", "5.2"}, "S8": ACCOUNTING | {"5.1"},
}
CHECK = {"S1": "separate hold", "S2": "remaining excess", "S3": "separately receipted",
         "S4": "posted reversal", "S5": "posted refund", "S6": "urgently",
         "S7": "Confirm which", "S8": "Avoid a second filing"}
LIVE = ("S2", "S1", "S4", "S6", "S7", "S8")
RESULTS = Path(__file__).resolve().parents[1] / "results"


class Comparison:
    def __init__(self):
        self.engine = _engine()
        self.reader = Retriever(self.engine)
        self.entries = {}
        for item in extract(SOP):
            code = item.heading.split(" / ")[-1].split()[0]
            key = sha256(f"{SOP.source_id}@{SOP.version}/{item.heading}".encode()).hexdigest()
            self.entries[code] = (key, item.locator)
        self.samples = []
        self.live = {}
        self.last = None

    def search(self, query, method):
        start = perf_counter()
        result = self.reader.search(query, method)
        self.last = (query, result, (perf_counter() - start) * 1000)
        return result

    def observe(self, key, case, out, calls):
        scenario, index = key
        record = out.policy
        rec = record.recommendation
        assert rec.action == out.routing.action and CHECK[scenario] in rec.finding + rec.next_step
        assert rec.source == {"S6": "protective", "S7": "fallback"}.get(scenario, "validated_selection")
        required = {self.entries[code][0] for code in EXPECTED[scenario]}
        assert required <= {p.section_id for p in rec.citations}
        for p in rec.citations:
            assert (p.section_id, p.locator) == self.entries[p.code]
            assert (p.source_id, p.version, p.authority, p.sha256) == (
                SOP.source_id, SOP.version, SOP.authority, SOP.sha256)
        if not index and scenario in LIVE:
            self.live[scenario] = case.model_dump(mode="json")
        sample = dict(group=scenario, calls=len(calls), processing_ms=record.metrics.elapsed_seconds * 1000,
                      citations=len(rec.citations))
        if self.last:
            from transformers import AutoTokenizer
            if not hasattr(self, "tokenizer"):
                self.tokenizer = AutoTokenizer.from_pretrained(DIRECTORY, local_files_only=True)
            query, search, ms = self.last
            assert query == record.requirements.query
            start = perf_counter()
            baseline = self.reader.search(query, "metadata")
            sample["full_ms"] = (perf_counter() - start) * 1000
            assert baseline.eligible_parents == search.eligible_parents
            pool = {p.id: p for p in search.eligible_parents}
            top = {r.parent.id for r in search.results}
            combined = top | {p.section_id for p in record.supplied}
            mandatory = {p.section_id for p in record.supplied if p.code in record.requirements.mandatory}
            assert required <= mandatory
            sample["projected"] = len(record.supplied)
            sample["question"] = query.question
            sample.update(search_ms=ms, prompt_pieces=[
                len(self.tokenizer(json.dumps(c.kwargs, default=str), add_special_tokens=False, verbose=False)["input_ids"])
                for c in calls])
            for name, ids in (("hybrid", top), ("combined", combined),
                              ("mandatory", mandatory), ("full", set(pool))):
                sample[name] = dict(complete=required <= ids, recall=len(required & ids)/len(required),
                                    pieces=context_cost(tuple(pool[k] for k in sorted(ids)), self.tokenizer))
            self.last = None
        else:
            assert scenario in ("S6", "S7") and not calls
        self.samples.append(sample)

    def finish(self):
        self.engine.dispose()
        if len(self.samples) != 128:
            return
        assert Counter(s["group"] for s in self.samples) == {k: 16 for k in EXPECTED}
        rows = [s for s in self.samples if "search_ms" in s]
        print("C1 verified", len(self.samples), "citations", sum(s["citations"] for s in self.samples))
        for method in ("hybrid", "combined", "mandatory", "full"):
            print(method, len(rows), sum(r[method]["complete"] for r in rows),
                  mean(r[method]["recall"] for r in rows), mean(r[method]["pieces"] for r in rows))
        print("Full context read median", median(r["full_ms"] for r in rows))
        print("Distinct normalized queries", len({r["question"] for r in rows}))
        print("First search, warm median, processing median (ms)", rows[0]["search_ms"],
              median(r["search_ms"] for r in rows[1:]), median(r["processing_ms"] for r in rows[1:]))
        print("Representative input WordPieces", [next(s.get("prompt_pieces", []) for s in self.samples
                                                       if s["group"] == k) for k in LIVE])
        RESULTS.mkdir(exist_ok=True)
        (RESULTS / "policy_c1.json").write_text(json.dumps(self.samples, indent=2))
        # Only approved synthetic application inputs, kept private for the opt-in live CLI.
        inputs = json.dumps([self.live[k] for k in LIVE], sort_keys=True).encode()
        path = RESULTS / "policy_smoke_inputs.json"
        if not path.exists():
            path.touch(mode=0o600, exist_ok=False)
            path.write_bytes(inputs)
        assert path.read_bytes() == inputs
        print("Input digest", sha256(inputs).hexdigest())
