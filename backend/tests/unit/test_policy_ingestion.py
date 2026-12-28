"""Original synthetic passages. No document, model or database prerequisites."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
import re

import pytest

from app.retrieval.corpus import (
    CONDUCT, SNAPSHOT, SOP, TAT, conduct_sections, extract, sop_sections, tat_sections,
)
from app.retrieval.embedding import split
from app.retrieval.storage import vector


def test_boundaries():
    pages = {
        2: "4. Synthetic first\n5. Synthetic next\n6. excluded\n7. Synthetic last\nYours faithfully",
        3: "\n".join(f"{n}. test instruction" for n in range(1, 8)),
        4: ("a excluded\nb Point of Sale example\nAuto-reversal within sample\n₹ example\n"
            "c Card Not Present example\n3 Immediate Payment excluded\nAuto-reversal within other"),
    }
    items = tat_sections(pages)
    assert len(items) == 10 and all("excluded" not in s.search_text for s in items)
    assert items[3].search_text.startswith("2.") and items[8].search_text.startswith("7.")
    cards = items[-1]
    assert cards.search_text == "b Point of Sale example Auto-reversal within sample ₹ example c Card Not Present example"
    assert cards.spans[0]["raw"].endswith("example\n")
    for marker in ("c Card Not Present", "₹", "Auto-reversal within", "3 Immediate Payment"):
        with pytest.raises(ValueError):
            tat_sections({**pages, 4: pages[4].replace(marker, "")})


def test_continuation():
    pages = {27: "27\n64. Alpha\n65. Bravo\nD.2 Reporting\n66. First part\n",
             28: "28\ntransaction and second part\nD.3 Excluded\n67. Excluded"}
    item = conduct_sections(pages)[-1]
    assert item.search_text == "66. First part transaction and second part"
    assert [p["page"] for p in item.spans] == [27, 28]
    for part in item.spans:
        assert pages[part["page"]][part["start"]:part["end"]] == part["raw"]
    with pytest.raises(ValueError):
        conduct_sections({**pages, 28: pages[28].replace("D.3", "D.4")})


def test_sop_paths():
    text = "# Example\nScope\n" + "".join(
        f"## {n}. Group\n### {n}.1 Start\nCheck\n### {n}.2 End\nFinish\n" for n in range(1, 6)
    )
    assert sop_sections(text)[-1].locator == "Example / 5. Group / 5.2 End"
    for changed in ("", text.replace("4.1", "5.1"), text.replace("Finish", "")):
        with pytest.raises(ValueError):
            sop_sections(changed)


def test_missing_or_changed(tmp_path):
    with pytest.raises(FileNotFoundError):
        extract(SOP, tmp_path)
    path = tmp_path / SOP.path
    path.parent.mkdir()
    path.write_text("different")
    with pytest.raises(ValueError, match="SHA-256"):
        extract(SOP, tmp_path)
    with pytest.raises(ValueError, match="version"):
        extract(replace(SOP, version="1.0"), tmp_path)


def test_date_basis():
    midnight = datetime(2025, 12, 31, 18, 30, tzinfo=UTC)
    assert SOP.applies(midnight) and not SOP.applies(midnight - timedelta(seconds=1))
    for rule in TAT, CONDUCT:
        assert not rule.applies(SNAPSHOT)
        assert not rule.applies(SNAPSHOT, datetime(2019, 10, 14, tzinfo=UTC))
        assert rule.applies(SNAPSHOT, midnight)
        assert not rule.applies(midnight, SNAPSHOT)
        assert not rule.applies(SNAPSHOT + timedelta(seconds=1), midnight)


class Tokens:
    def __call__(self, text, **kwargs):
        assert kwargs["truncation"] is False
        offsets = [m.span() for m in re.finditer(r"\S+", text)]
        return {"offset_mapping": offsets, "input_ids": range(len(offsets)+2)}

    def num_special_tokens_to_add(self, pair):
        return 2


def test_split():
    text = " ".join(map(str, range(600)))
    chunks = split(text, Tokens())
    assert chunks == split(text, Tokens())
    assert [count for _, count in chunks] == [322, 322]
    assert chunks[0][0].split()[-40:] == chunks[1][0].split()[:40]
    assert split("short provision", Tokens()) == [("short provision", 4)]


@pytest.mark.parametrize("values", [[1]*383, [0]*384, [float("inf")]*384, [float("nan")]*384, [1e-100]*384])
def test_bad_embedding(values):
    with pytest.raises(ValueError):
        vector(values)


def test_manifest_version_and_symlink(tmp_path, monkeypatch):
    from app.retrieval import corpus

    path = tmp_path / SOP.path
    path.parent.mkdir()
    path.symlink_to(tmp_path / "draft.md")
    with pytest.raises(ValueError, match="path"):
        extract(SOP, tmp_path)
    monkeypatch.setattr(corpus, "MANIFEST_VERSION", 99)
    with pytest.raises(ValueError, match="version"):
        extract(SOP, tmp_path)


def test_no_remote_fallback(tmp_path, monkeypatch):
    from app.retrieval import embedding

    monkeypatch.setattr(embedding, "DIRECTORY", tmp_path)
    with pytest.raises(FileNotFoundError):
        embedding.local_encoder()
