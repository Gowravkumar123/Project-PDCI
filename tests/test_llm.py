"""Remote GPU / model serving: backend client + /ai/generate routing."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from pdci.config import ControllerSettings
from pdci.controller import db
from pdci.controller.app import create_app
from pdci.worker import llm


class _FakeResp:
    def __init__(self, data):
        self._data = data

    def json(self):
        return self._data

    def raise_for_status(self):
        return None


def test_generate_ollama(monkeypatch):
    monkeypatch.setenv("PDCI_WORKER_MODEL_BACKEND", "ollama")
    monkeypatch.setenv("PDCI_WORKER_MODEL_DEFAULT", "llama3")
    captured = {}

    def fake_post(url, json=None, timeout=None, headers=None):
        captured["url"] = url
        captured["json"] = json
        return _FakeResp({"response": "hi there", "prompt_eval_count": 5, "eval_count": 3})

    monkeypatch.setattr(llm.httpx, "post", fake_post)
    out = llm.generate({"prompt": "hello", "max_tokens": 16})
    assert out["response"] == "hi there"
    assert out["model"] == "llama3"
    assert out["backend"] == "ollama"
    assert out["usage"]["completion_tokens"] == 3
    assert captured["url"].endswith("/api/generate")
    assert captured["json"]["options"]["num_predict"] == 16


def test_generate_openai_compatible(monkeypatch):
    monkeypatch.setenv("PDCI_WORKER_MODEL_BACKEND", "openai")
    monkeypatch.setenv("PDCI_WORKER_MODEL_BACKEND_URL", "http://127.0.0.1:8000/v1")
    monkeypatch.setenv("PDCI_WORKER_MODEL_API_KEY", "secret")
    captured = {}

    def fake_post(url, json=None, timeout=None, headers=None):
        captured["url"] = url
        captured["headers"] = headers
        return _FakeResp({"choices": [{"message": {"content": "yo"}}], "usage": {"total_tokens": 7}})

    monkeypatch.setattr(llm.httpx, "post", fake_post)
    out = llm.generate({"prompt": "hi", "model": "mixtral"})
    assert out["response"] == "yo"
    assert out["model"] == "mixtral"
    assert captured["url"].endswith("/chat/completions")
    assert captured["headers"]["Authorization"] == "Bearer secret"


def test_embed_ollama(monkeypatch):
    monkeypatch.setenv("PDCI_WORKER_MODEL_BACKEND", "ollama")

    def fake_post(url, json=None, timeout=None, headers=None):
        return _FakeResp({"embedding": [0.1, 0.2, 0.3, 0.4]})

    monkeypatch.setattr(llm.httpx, "post", fake_post)
    out = llm.embed({"input": "hello", "model": "nomic-embed-text"})
    assert out["dims"] == 4 and out["embedding"][0] == 0.1


def test_list_models_ollama(monkeypatch):
    monkeypatch.setenv("PDCI_WORKER_MODEL_BACKEND", "ollama")

    def fake_get(url, timeout=None, headers=None):
        return _FakeResp({"models": [{"name": "llama3"}, {"name": "mistral"}]})

    monkeypatch.setattr(llm.httpx, "get", fake_get)
    out = llm.list_models({})
    assert out["models"] == ["llama3", "mistral"]


def test_generate_requires_model(monkeypatch):
    monkeypatch.delenv("PDCI_WORKER_MODEL_DEFAULT", raising=False)
    monkeypatch.setenv("PDCI_WORKER_MODEL_BACKEND", "ollama")
    with pytest.raises(ValueError):
        llm.generate({"prompt": "hi"})  # no model and no default


def test_llm_handlers_registered_only_when_enabled(monkeypatch):
    import importlib
    from pdci.worker import handlers

    monkeypatch.setenv("PDCI_WORKER_ENABLE_LLM", "true")
    importlib.reload(handlers)
    try:
        assert "llm_generate" in handlers.registered_handlers()
        assert "llm_embed" in handlers.registered_handlers()
    finally:
        monkeypatch.delenv("PDCI_WORKER_ENABLE_LLM", raising=False)
        importlib.reload(handlers)  # restore default (no llm) for other tests
    assert "llm_generate" not in handlers.registered_handlers()


def test_ai_generate_times_out_without_worker(tmp_path):
    settings = ControllerSettings(
        database_url=f"sqlite:///{tmp_path / 'ai.db'}",
        auth_token="admin-secret",
    )
    db.reset_engine()
    client = TestClient(create_app(settings))  # no lifespan => scheduler idle, task stays queued
    r = client.post(
        "/api/v1/ai/generate",
        json={"prompt": "hello", "timeout_s": 1},
        headers={"Authorization": "Bearer admin-secret"},
    )
    assert r.status_code == 504
    assert r.json()["detail"]["task_id"]
