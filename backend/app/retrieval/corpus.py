"""Closed, local corpus. Offsets refer to unmodified pypdf page output or UTF-8 Markdown."""

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from pypdf import PdfReader

ROOT = Path(__file__).resolve().parents[3] / "data/policies"
SNAPSHOT = datetime(2026, 1, 10, 12, 30, tzinfo=UTC)
INDIA = ZoneInfo("Asia/Kolkata")
MANIFEST_VERSION = 1
PURCHASES = "Domestic Indian Visa debit purchases in INR only (POS or e-commerce)"
RBI = "Reserve Bank of India"


@dataclass(frozen=True)
class Source:
    source_id: str
    version: str
    path: str
    sha256: str
    authority: str
    issued: date | None
    effective: date
    date_basis: Literal["review", "event"]
    scope: str
    enabled: bool = True

    def applies(self, review: datetime, event: datetime | None = None) -> bool:
        """Temporal coverage only. Unknown event time cannot establish coverage."""
        if not self.enabled or review.utcoffset() is None or review > SNAPSHOT:
            return False
        when = review if self.date_basis == "review" else event
        return (when is not None and when.utcoffset() is not None and when <= review
                and when.astimezone(INDIA).date() >= self.effective)


TAT = Source("RBI/2019-20/67", "2019-09-20", "rbi/rbi_failed_transactions_tat_2019-09-20.pdf",
             "666fe280ed11486cea4e36f905318e75322ed9343a6b188008d0936f800f88f6",
             RBI, date(2019, 9, 20), date(2019, 10, 15), "event", PURCHASES)
CONDUCT = Source("RBI/DOR/2025-26/170", "2025-11-28-historical-64-66",
                 "rbi/rbi_responsible_business_conduct_2025-11-28.pdf",
                 "99329c22156d713dc258683a656843e543c53638593f7658cf9f0e2b52230336",
                 RBI, date(2025, 11, 28), date(2025, 11, 28), "event",
                 PURCHASES + ". Commercial banks, Chapter IV D paragraphs 64–66 only")
SOP = Source("DIQ-SOP-01", "1.1", "internal/disputeiq_issuer_sop_v1_1.md",
             "747dd37e898296de54e3cd6b6de47e3c844577ba406a7a3803c93da920e63b64",
             "DisputeIQ simulated issuer procedure (fictional)", None, date(2026, 1, 1), "review", PURCHASES)
SOURCES = (TAT, CONDUCT, SOP)


@dataclass(frozen=True)
class Section:
    heading: str
    locator: str
    spans: list[dict]
    search_text: str


def anchor(text: str, pattern: str) -> int:
    matches = list(re.finditer("^" + pattern, text, re.M))
    if len(matches) != 1:
        raise ValueError("Missing or ambiguous source boundary")
    return matches[0].start()


def span(text: str, page: int | None, start: int, end: int) -> dict:
    raw = text[start:end]
    if not raw.strip():
        raise ValueError("Empty source span")
    return dict(page=page, start=start, end=end, raw=raw)


def section(heading: str, locator: str, *parts: dict) -> Section:
    search = " ".join(" ".join(p["raw"].split()) for p in parts)
    if len(search.split()) < 2:
        raise ValueError("Empty section")
    return Section(heading, locator, list(parts), search)


def tat_sections(pages: dict[int, str]) -> list[Section]:
    result = []
    for page, numbers, label in [(2, range(4, 8), "Circular"), (3, range(2, 8), "Annex General Instructions")]:
        text = pages[page]
        starts = [anchor(text, rf"{n}\.\s") for n in numbers]
        ends = starts[1:] + [anchor(text, "Yours faithfully") if page == 2 else len(text)]
        for n, start, end in zip(numbers, starts, ends, strict=True):
            if page == 2 and n == 6:
                continue
            heading = f"{label} ¶{n}"
            result.append(section(heading, f"p.{page} {heading}", span(text, page, start, end)))
    text = pages[4]
    marks = [anchor(text, pattern) for pattern in (
        "b Point of Sale", "c Card Not Present", "3 Immediate Payment",
    )]
    shared = text[marks[0]:marks[1]]
    if marks != sorted(marks) or "₹" not in shared or shared.count("Auto-reversal within") != 1:
        raise ValueError("Missing shared card cells")
    result.append(section("Card purchases / POS and e-commerce", "p.4 rows 2(b)–2(c), shared cells",
                          span(text, 4, marks[0], marks[2])))
    return result


def conduct_sections(pages: dict[int, str]) -> list[Section]:
    left, right = pages[27], pages[28]
    start, middle, sub, last = [anchor(left, pattern) for pattern in
                                (r"64\.\s", r"65\.\s", r"D\.2 ", r"66\.\s")]
    continuation = anchor(right, "transaction and ")
    end = anchor(right, r"D\.3 ")
    if right[:continuation].strip() != "28" or not start < middle < sub < last:
        raise ValueError("Unexpected paragraph continuation")
    return [
        section("Chapter IV D.1 ¶64", "p.27 ¶64", span(left, 27, start, middle)),
        section("Chapter IV D.1 ¶65", "p.27 ¶65", span(left, 27, middle, sub)),
        section("Chapter IV D.2 ¶66", "pp.27–28 ¶66", span(left, 27, last, len(left)),
                span(right, 28, continuation, end)),
    ]


def sop_sections(text: str) -> list[Section]:
    headings = list(re.finditer(r"^(#+) (.+)$", text, re.M))
    expected = ["#"] + ["##", "###", "###"] * 5
    if [m[1] for m in headings] != expected or headings[0].start():
        raise ValueError("Unexpected SOP structure")
    result = []
    path = []
    for i, match in enumerate(headings):
        depth = len(match[1])
        path = path[:depth-1] + [match[2]]
        if i:
            group, child = divmod(i-1, 3)
            number = f"{group+1}." + (str(child) if child else "")
            if not match[2].startswith(number + " "):
                raise ValueError("Unexpected SOP numbering")
        end = headings[i+1].start() if i+1 < len(headings) else len(text)
        body = text[match.end():end].strip()
        if depth == 2 and not body:
            continue
        if not body:
            raise ValueError("Empty SOP provision")
        heading = " / ".join(path)
        result.append(section(heading, heading, span(text, None, match.start(), end)))
    return result


def extract(source: Source, root: Path = ROOT) -> list[Section]:
    if MANIFEST_VERSION != 1 or source not in SOURCES or not source.enabled:
        raise ValueError("Unapproved source or version")
    path = root / source.path
    if path.resolve() != root.resolve() / source.path:
        raise ValueError("Unexpected source path")
    content = path.read_bytes()
    if sha256(content).hexdigest() != source.sha256:
        raise ValueError("SHA-256 mismatch")
    if source == SOP:
        return sop_sections(content.decode("utf-8"))
    reader = PdfReader(BytesIO(content))
    pages = (2, 3, 4) if source == TAT else (27, 28)
    selected = {p: reader.pages[p-1].extract_text() for p in pages}
    return tat_sections(selected) if source == TAT else conduct_sections(selected)
