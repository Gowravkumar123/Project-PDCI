"""Remote GPU / model-serving backend (blueprint section 10).

A worker on a GPU machine runs a model server locally (Ollama by default, or any
OpenAI-compatible server such as vLLM or llama.cpp) and PDCI exposes it to the
cluster as typed tasks: ``llm_generate``, ``llm_embed``, ``llm_models``.

Security model is preserved: these are *typed* jobs, not arbitrary code. The
model server is contacted on the worker's own machine; the controller never holds
model weights and payloads are not logged. The complete model runs on one host
and is accessed over the LAN - no model-layer splitting (per the blueprint).

Configuration comes from the ``PDCI_WORKER_MODEL_*`` env vars (read here directly
so the settings are available inside the process-pool children too).
"""

from __future__ import annotations

import os
import platform
import time

import httpx


def _cfg() -> dict:
    return {
        "backend": os.environ.get("PDCI_WORKER_MODEL_BACKEND", "ollama").strip().lower(),
        "url": os.environ.get("PDCI_WORKER_MODEL_BACKEND_URL", "http://127.0.0.1:11434").rstrip("/"),
        "api_key": os.environ.get("PDCI_WORKER_MODEL_API_KEY", ""),
        "default_model": os.environ.get("PDCI_WORKER_MODEL_DEFAULT", ""),
        "timeout": float(os.environ.get("PDCI_WORKER_MODEL_TIMEOUT_S", "120")),
    }


def _headers(cfg: dict) -> dict:
    h = {}
    if cfg["api_key"]:
        h["Authorization"] = f"Bearer {cfg['api_key']}"
    return h


def generate(payload: dict) -> dict:
    """Text completion. payload: {prompt, model?, max_tokens?, temperature?, system?}."""
    cfg = _cfg()
    model = (payload.get("model") or cfg["default_model"]).strip()
    prompt = payload.get("prompt", "")
    if not model:
        raise ValueError("no model given and PDCI_WORKER_MODEL_DEFAULT is not set")
    if not prompt:
        raise ValueError("payload.prompt is required")
    max_tokens = int(payload.get("max_tokens", 512))
    temperature = float(payload.get("temperature", 0.7))
    system = payload.get("system")

    t0 = time.time()
    if cfg["backend"] == "ollama":
        body = {
            "model": model,
            "prompt": prompt,
            "stream": False,
            "options": {"temperature": temperature, "num_predict": max_tokens},
        }
        if system:
            body["system"] = system
        r = httpx.post(f"{cfg['url']}/api/generate", json=body, timeout=cfg["timeout"], headers=_headers(cfg))
        r.raise_for_status()
        data = r.json()
        text = data.get("response", "")
        usage = {
            "prompt_tokens": data.get("prompt_eval_count"),
            "completion_tokens": data.get("eval_count"),
        }
    else:  # OpenAI-compatible (vLLM, llama.cpp server, ...)
        messages = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
        r = httpx.post(
            f"{cfg['url']}/chat/completions",
            json={"model": model, "messages": messages, "max_tokens": max_tokens, "temperature": temperature},
            timeout=cfg["timeout"],
            headers=_headers(cfg),
        )
        r.raise_for_status()
        data = r.json()
        text = data["choices"][0]["message"]["content"]
        usage = data.get("usage", {})

    return {
        "model": model,
        "response": text,
        "backend": cfg["backend"],
        "usage": usage,
        "elapsed_ms": round((time.time() - t0) * 1000, 1),
        "host": platform.node(),
    }


def embed(payload: dict) -> dict:
    """Embeddings. payload: {input|text, model?}. Returns the vector + its size."""
    cfg = _cfg()
    model = (payload.get("model") or cfg["default_model"]).strip()
    text = payload.get("input", payload.get("text", ""))
    if not model:
        raise ValueError("no model given and PDCI_WORKER_MODEL_DEFAULT is not set")
    if not text:
        raise ValueError("payload.input (or text) is required")

    t0 = time.time()
    if cfg["backend"] == "ollama":
        r = httpx.post(
            f"{cfg['url']}/api/embeddings",
            json={"model": model, "prompt": text},
            timeout=cfg["timeout"],
            headers=_headers(cfg),
        )
        r.raise_for_status()
        vector = r.json().get("embedding", [])
    else:
        r = httpx.post(
            f"{cfg['url']}/embeddings",
            json={"model": model, "input": text},
            timeout=cfg["timeout"],
            headers=_headers(cfg),
        )
        r.raise_for_status()
        vector = r.json()["data"][0]["embedding"]

    return {
        "model": model,
        "dims": len(vector),
        "embedding": vector,
        "backend": cfg["backend"],
        "elapsed_ms": round((time.time() - t0) * 1000, 1),
        "host": platform.node(),
    }


def list_models(payload: dict | None = None) -> dict:
    """List models the local backend can serve."""
    cfg = _cfg()
    if cfg["backend"] == "ollama":
        r = httpx.get(f"{cfg['url']}/api/tags", timeout=cfg["timeout"], headers=_headers(cfg))
        r.raise_for_status()
        models = [m.get("name") for m in r.json().get("models", [])]
    else:
        r = httpx.get(f"{cfg['url']}/models", timeout=cfg["timeout"], headers=_headers(cfg))
        r.raise_for_status()
        models = [m.get("id") for m in r.json().get("data", [])]
    return {"backend": cfg["backend"], "models": models, "host": platform.node()}
