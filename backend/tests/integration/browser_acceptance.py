"""Opt-in browser checks. Run explicitly as documented in README.md."""

import json
import os
import socket
import subprocess
import threading
import time
from base64 import b64encode
from pathlib import Path
from unittest.mock import Mock

import pytest
import uvicorn

from app.db.session import get_engine
from app.main import app
from app.retrieval.corpus import SOURCES
from app.retrieval.recommend import PROVISIONS
from app.retrieval.search import Parent, Retrieval
from test_investigation_api import (
    TestCheckoutEvidence as Checkout, development, provider, runtime, snapshot,
)
from test_pdf import document

pytestmark = [pytest.mark.integration, pytest.mark.banking]
FRONTEND = Path(__file__).resolve().parents[3] / "frontend"
CASES = [f"{family}{n}" for family, count in (("S", 8), ("F", 8), ("R", 9)) for n in range(1, count + 1)]


@pytest.fixture
def policy_search():
    parents = tuple(Parent(p.section_id, source, p.locator, "Synthetic", p.locator, p.authority, ())
                    for p in PROVISIONS.values() for source in SOURCES if source.source_id == p.source_id)
    search = Mock()
    search.search.return_value = Retrieval("rrf", (), parents, len(parents), "no_matches")
    return search


@pytest.fixture
def api(runtime, provider, monkeypatch):
    # The guarded fixture owns committed synthetic data and verifies cleanup.
    # Stop serving before either provider patches or the DB override can be removed.
    monkeypatch.setitem(app.dependency_overrides, get_engine, lambda: runtime)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, ws="none", access_log=False, log_level="error"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            for _ in range(200):
                if server.started:
                    break
                time.sleep(0.025)
            assert server.started
            yield f"http://127.0.0.1:{sock.getsockname()[1]}"
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            assert not thread.is_alive()


def exercise(api, development, code):
    data = {"case": code, "complaint": development[0].complaint.model_dump(mode="json")}
    if code == "merge":
        pdf = document(["Order ID: SHOP-283", "Observed at: 2026-01-09T07:00:00Z", "Status: Payment confirmed"])
        data["pdf"] = b64encode(pdf).decode()
    env = {key: os.environ[key] for key in ("PATH", "HOME", "NODE_PATH", "CHROMIUM_PATH",
                                           "PLAYWRIGHT_BROWSERS_PATH") if key in os.environ}
    subprocess.run(["node", "tests/browser-acceptance.mjs"], cwd=FRONTEND, input=json.dumps(data),
                   text=True, check=True, timeout=60, env={**env, "DISPUTEIQ_API_TARGET": api})


@pytest.mark.parametrize("development", [(code, 0, True) for code in CASES], indirect=True, ids=CASES)
def test_workspace(api, development, request):
    exercise(api, development, request.node.callspec.params["development"][0])


class TestContinuation:
    development = Checkout.development

    @pytest.mark.parametrize("development", [(9, True, None, (), "none")], indirect=True)
    def test_review_and_continue(self, api, development):
        exercise(api, development, "merge")
