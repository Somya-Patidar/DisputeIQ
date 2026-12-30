"""Bounded local preview. Raw text and uploaded bytes never leave the parser."""
import hashlib
import io
import json
import logging
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from pydantic import BaseModel

MAX_BYTES = 2 * 1024 * 1024
MAX_PAGES = 5


class Preview(BaseModel):
    sha256: str
    pages: list[dict[str, str]]


def preview(data: bytes) -> Preview:
    if len(data) > MAX_BYTES or not data.startswith(b"%PDF-") or not data.rstrip().endswith(b"%%EOF"):
        raise ValueError
    try:
        result = subprocess.run(
            [sys.executable, "-I", str(Path(__file__).resolve())], input=data, env={},
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=6, check=True,
        )
        return Preview(sha256=hashlib.sha256(data).hexdigest(), pages=json.loads(result.stdout))
    except (OSError, subprocess.SubprocessError, ValueError):
        raise ValueError from None


_LABELS = {
    "merchant": "merchant_name", "merchant name": "merchant_name", "order reference": "order_reference",
    "order id": "order_reference", "amount": "amount", "purchase amount": "amount",
    "refund amount": "refund_amount", "refund reference": "refund_reference",
    "issued at": "timestamp", "observed at": "timestamp", "timestamp": "timestamp",
    "status": "status",
}


def _fields(text: str) -> dict[str, str]:
    fields: dict[str, set[str]] = {}
    for line in text.splitlines():
        label, _, value = line.partition(":")
        key = _LABELS.get(label.strip().lower())
        value = value.strip()
        if not key or not value or len(value) > 100 or re.search(
            r"(?i)\b(pin|cvv2?|cvc2?|otp|passcode|password|secret|token|bearer|api.?key|card|instructions?|ignore|system)\b|(?:\d[ .-]?){12}", value
        ):
            continue
        if key in ("amount", "refund_amount"):
            value = re.sub(r"^(INR|₹)\s*", "", value, flags=re.I)
            if not re.fullmatch(r"\d{1,12}(?:\.\d{1,2})?", value):
                continue
        elif key == "timestamp":
            if not re.fullmatch(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d(:\d\d)?(?:Z|[+-]\d\d:\d\d| IST)", value):
                continue
            try:
                datetime.fromisoformat(value.replace(" IST", "+05:30"))
            except ValueError:
                continue
        elif key == "status":
            if value.lower() not in ("refund approved", "refund promised", "refund initiated",
                                     "payment confirmed", "confirmation not received", "confirmation unknown",
                                     "returned", "cancelled", "fulfilment failed"):
                continue
            value = value.lower().replace(" ", "_")
        elif key == "merchant_name":
            if not re.fullmatch(r"[\w &.'-]+", value):
                continue
        elif not re.fullmatch(r"[\w./-]+", value):
            continue
        fields.setdefault(key, set()).add(value)
    return {k: next(iter(v)) for k, v in fields.items() if len(v) == 1}


if __name__ == "__main__":
    import resource

    resource.setrlimit(resource.RLIMIT_AS, (384 << 20, 384 << 20))
    resource.setrlimit(resource.RLIMIT_CPU, (3, 4))
    logging.disable(logging.CRITICAL)
    from pypdf import PdfReader

    pdf = PdfReader(io.BytesIO(sys.stdin.buffer.read(MAX_BYTES + 1)), strict=True)
    if pdf.is_encrypted or not 1 <= len(pdf.pages) <= MAX_PAGES:
        sys.exit(1)
    pages = [_fields(page.extract_text() or "") for page in pdf.pages]
    if not any(pages):
        sys.exit(1)
    print(json.dumps(pages))
