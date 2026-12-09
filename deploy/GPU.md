# Remote GPU / model serving

Run a model on a GPU machine and call it from anywhere on the cluster — as typed
PDCI tasks, so the scheduler, auth, revocation and audit all still apply
(blueprint §10). The whole model runs on one host and is accessed over the LAN;
no model-layer splitting.

## How it works

The GPU machine runs a local model server (Ollama, or any OpenAI-compatible
server such as vLLM or llama.cpp). Its PDCI worker, started with
`PDCI_WORKER_ENABLE_LLM=true`, advertises three task types and proxies them to
that local server:

| Task type | Payload | Returns |
|---|---|---|
| `llm_generate` | `{prompt, model?, system?, max_tokens?, temperature?}` | `{response, model, usage, elapsed_ms}` |
| `llm_embed` | `{input, model?}` | `{embedding, dims, model}` |
| `llm_models` | — | `{models: [...]}` |

Only workers that advertise these types receive LLM tasks, so a CPU-only node is
never asked to run one.

## 1. Set up the GPU host

**Option A — Ollama (simplest):**
```bash
# install Ollama (https://ollama.com), then pull a model:
ollama pull llama3
# Ollama serves on http://127.0.0.1:11434 by default
```

**Option B — vLLM / OpenAI-compatible server:**
```bash
pip install vllm
python -m vllm.entrypoints.openai.api_server --model mistralai/Mistral-7B-Instruct-v0.2
# serves an OpenAI-compatible API on http://127.0.0.1:8000/v1
```

## 2. Start the PDCI worker on the GPU host

Point it at your controller and enable the model backend:

```bash
# Ollama:
PDCI_WORKER_CONTROLLER_URL=http://CONTROLLER:8080
PDCI_WORKER_ENROLLMENT_TOKEN=<join secret>
PDCI_WORKER_ALLOW_GPU=true
PDCI_WORKER_ENABLE_LLM=true
PDCI_WORKER_MODEL_BACKEND=ollama
PDCI_WORKER_MODEL_BACKEND_URL=http://127.0.0.1:11434
PDCI_WORKER_MODEL_DEFAULT=llama3
python -m pdci.worker.main
```

For vLLM, set instead:
```bash
PDCI_WORKER_MODEL_BACKEND=openai
PDCI_WORKER_MODEL_BACKEND_URL=http://127.0.0.1:8000/v1
PDCI_WORKER_MODEL_DEFAULT=mistralai/Mistral-7B-Instruct-v0.2
# PDCI_WORKER_MODEL_API_KEY=...   # only if your server requires one
```

The worker now shows `llm_generate`, `llm_embed`, `llm_models` in its
capabilities on the dashboard / `GET /nodes`.

## 3. Call the model

**Synchronous convenience endpoint** (submits + waits):
```bash
curl -X POST -H "Authorization: Bearer $PDCI_AUTH_TOKEN" -H "Content-Type: application/json" \
  -d '{"prompt":"Explain PDCI in one sentence.","require_gpu":true,"timeout_s":120}' \
  http://CONTROLLER:8080/api/v1/ai/generate
# -> {"task_id":"...","state":"succeeded","node":"gpuhost-...","result":{"response":"..."}}
```

If no GPU/model worker is available it returns **504** with a `task_id` you can
poll later via `GET /tasks/{id}`.

**Fire-and-forget** (same as any task — good for batches):
```bash
curl -X POST -H "Authorization: Bearer $PDCI_AUTH_TOKEN" -H "Content-Type: application/json" \
  -d '{"task_type":"llm_generate","payload":{"prompt":"hello"},"requirements":{"requires_gpu":true}}' \
  http://CONTROLLER:8080/api/v1/tasks
```

Or from the dashboard: pick `llm_generate`, type a prompt, Submit.

## Security notes

- LLM jobs are **typed tasks**, not arbitrary code; the model server is only ever
  contacted on the worker's own machine (`127.0.0.1`).
- Prompts/results travel as task payloads (stored in the controller DB like any
  task) and are **not** written to logs. Treat the controller DB as sensitive.
- `require_gpu` is gated by the owner's `PDCI_WORKER_ALLOW_GPU`, so a machine only
  runs GPU work when its owner allows it.
