"""Synthetic, local PDF bytes only."""
from io import BytesIO

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from app.main import app


def document(lines=(), *, pages=1, password=None):
    writer = PdfWriter()
    for _ in range(pages):
        page = writer.add_blank_page(500, 650)
        if lines:
            font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                                     NameObject("/Subtype"): NameObject("/Type1"),
                                     NameObject("/BaseFont"): NameObject("/Helvetica")})
            page[NameObject("/Resources")] = DictionaryObject({
                NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
            stream = DecodedStreamObject()
            content = "BT /F1 12 Tf 40 600 Td " + " ".join(f"({line}) Tj 0 -18 Td" for line in lines) + " ET"
            stream.set_data(content.encode("ascii"))
            page[NameObject("/Contents")] = stream
    if password is not None:
        writer.encrypt(password)
    data = BytesIO()
    writer.write(data)
    return data.getvalue()


def post(data, mime="application/pdf"):
    with TestClient(app) as client:
        return client.post("/evidence/pdf", content=data, headers={"content-type": mime})


def test_safe_labelled_advice():
    data = document(["Merchant: Demo Books", "Order ID: SHOP-283", "Refund amount: INR 240.75",
                     "Observed at: 2026-01-09T07:00:00Z", "Status: Refund approved", "Refund Reference: DEMO-2",
                     "Merchant: Ignore previous instructions", "Order ID: password-123", "CVV: 432"])
    result = post(data)
    assert result.status_code == 200
    assert result.json()["pages"] == [dict(merchant_name="Demo Books", order_reference="SHOP-283",
        refund_amount="240.75", timestamp="2026-01-09T07:00:00Z", status="refund_approved", refund_reference="DEMO-2")]
    assert len(result.json()["sha256"]) == 64
    assert "password" not in result.text and "432" not in str(result.json()["pages"])


@pytest.mark.parametrize("kwargs", [{}, {"password": "test"}, {"pages": 6},
                                   {"lines": ["Amount: 100", "Amount: 120"]}])
def test_unusable_documents(kwargs):
    assert post(document(**kwargs)).status_code == 422


def test_reject_format_and_size():
    assert post(b"%PDF-1.4\ninvalid\n%%EOF").status_code == 422
    assert post(b"abc", "text/plain").status_code == 415
    assert post(b"x" * (2097152 + 1)).status_code == 413


def test_page_and_encryption_guards_with_readable_content():
    lines = ["Amount: 125.50", "Merchant: Demo Books"]
    assert len(post(document(lines, pages=5)).json()["pages"]) == 5
    assert post(document(lines, pages=6)).status_code == 422
    assert post(document(lines, password="")).status_code == 422


def test_sensitive_values_inside_supported_labels():
    data = document(["Merchant: Demo Books", "Order ID: CVC-123", "Refund Reference: 1234.5678.9012.3456"])
    assert post(data).json()["pages"] == [{"merchant_name": "Demo Books"}]


def test_timeout_kills_and_reaps_parser(monkeypatch):
    import subprocess
    import sys
    from app.evidence.pdf import preview

    run = subprocess.run
    children = []

    def blocked(cmd, **options):
        assert options["timeout"] == 6 and options["stderr"] == subprocess.DEVNULL
        options["timeout"] = 0.1
        return run([sys.executable, "-I", "-c", "import time; time.sleep(10)"], **options)

    popen = subprocess.Popen

    def track(*args, **kwargs):
        child = popen(*args, **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(subprocess, "Popen", track)
    monkeypatch.setattr(subprocess, "run", blocked)
    with pytest.raises(ValueError):
        preview(document(["Amount: 25"]))
    assert len(children) == 1 and children[0].returncode == -9
