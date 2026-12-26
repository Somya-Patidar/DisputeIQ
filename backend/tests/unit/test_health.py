import os
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.config import LLMSettings, Settings


def test_health(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "environ", {})
    with (
        patch.object(Settings, "__init__", side_effect=AssertionError("DB config")),
        patch.object(LLMSettings, "__init__", side_effect=AssertionError("LLM config")),
        patch("socket.socket.connect", side_effect=AssertionError("Network access")),
    ):
        from app.main import app

        with TestClient(app) as client:
            response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert response.headers["content-type"] == "application/json"
