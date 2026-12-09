"use strict";

const $ = (sel) => document.querySelector(sel);

// Auth state. In login mode we hold a signed session token; in token mode we
// read the (advanced) bearer-token box.
let loginEnabled = false;
let authToken = sessionStorage.getItem("pdci_token") || "";

function getToken() {
  return loginEnabled ? authToken : $("#token").value.trim();
}

// Known task types and their primary payload field (type, label, default).
const TASK_FIELDS = {
  echo: { key: "message", type: "text", label: "Message", def: "hello" },
  sleep: { key: "seconds", type: "number", label: "Seconds", def: 2 },
  prime_count: { key: "n", type: "number", label: "n (upper bound)", def: 1000000 },
  pdf_metadata: { key: "path", type: "text", label: "PDF path (in worker sandbox)", def: "" },
  llm_generate: { key: "prompt", type: "text", label: "Prompt", def: "Say hello in one sentence." },
  llm_embed: { key: "input", type: "text", label: "Text to embed", def: "hello world" },
};

let knownTypes = Object.keys(TASK_FIELDS);

function authHeaders(json) {
  const h = { Authorization: `Bearer ${getToken()}` };
  if (json) h["Content-Type"] = "application/json";
  return h;
}

async function apiGet(path) {
  const res = await fetch(path, { headers: authHeaders(false) });
  if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
  return res.json();
}

async function apiPost(path, body) {
  const res = await fetch(path, {
    method: "POST",
    headers: authHeaders(!!body),
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!res.ok) {
    let detail = `${res.status}`;
    try { detail = (await res.json()).detail || detail; } catch (e) {}
    throw new Error(detail);
  }
  return res.json();
}

function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined) e.textContent = text;
  return e;
}

function badge(value) { return el("span", `badge s-${value}`, value); }

function bar(pct) {
  const wrap = el("span", "bar");
  const fill = el("span");
  fill.style.width = `${Math.max(0, Math.min(100, pct))}%`;
  wrap.appendChild(fill);
  return wrap;
}

function mb(v) {
  if (v >= 1024) return `${(v / 1024).toFixed(1)} GB`;
  return `${Math.round(v)} MB`;
}

const TERMINAL = new Set(["succeeded", "failed", "cancelled"]);

// --------------------------------------------------------------------------- //
// Submit form
// --------------------------------------------------------------------------- //
function renderTypeOptions() {
  const sel = $("#f-type");
  const current = sel.value;
  sel.innerHTML = "";
  for (const t of knownTypes) {
    const o = el("option", null, t);
    o.value = t;
    sel.appendChild(o);
  }
  if (knownTypes.includes(current)) sel.value = current;
  renderDynamicField();
}

function renderDynamicField() {
  const type = $("#f-type").value;
  const spec = TASK_FIELDS[type];
  const wrap = $("#field-dynamic");
  wrap.innerHTML = "";
  if (!spec) return;
  wrap.appendChild(el("label", null, spec.label));
  const input = document.createElement("input");
  input.id = "f-payload";
  input.type = spec.type;
  input.value = spec.def;
  wrap.appendChild(input);
}

async function onSubmit(ev) {
  ev.preventDefault();
  const msg = $("#submit-msg");
  const type = $("#f-type").value;
  const spec = TASK_FIELDS[type];
  const count = Math.max(1, parseInt($("#f-count").value || "1", 10));

  const payload = {};
  if (spec) {
    const raw = $("#f-payload").value;
    payload[spec.key] = spec.type === "number" ? Number(raw) : raw;
  }
  const requirements = {
    cpu_cores: Number($("#f-cpu").value || 1),
    memory_mb: Number($("#f-mem").value || 64),
    os: "any",
  };
  const priority = parseInt($("#f-priority").value || "100", 10);
  const batchId = count > 1 ? `ui-${Date.now().toString(36)}` : null;

  try {
    msg.textContent = `submitting ${count} task(s)…`;
    for (let i = 0; i < count; i++) {
      await apiPost("/api/v1/tasks", {
        task_type: type,
        payload: count > 1 ? { ...payload, i } : payload,
        requirements,
        priority,
        max_retries: 2,
        batch_id: batchId,
        idempotency_key: batchId ? `${batchId}:${i}` : null,
      });
    }
    msg.textContent = count > 1
      ? `submitted ${count} '${type}' tasks (batch ${batchId}).`
      : `submitted 1 '${type}' task.`;
    tick();
  } catch (err) {
    msg.textContent = `submit failed: ${err.message}`;
  }
}

// --------------------------------------------------------------------------- //
// Actions
// --------------------------------------------------------------------------- //
async function pauseResume(nodeId, action) {
  try {
    await apiPost(`/api/v1/workers/${encodeURIComponent(nodeId)}/${action}`, null);
    $("#submit-msg").textContent = `${action} queued for ${nodeId}`;
    tick();
  } catch (err) {
    $("#submit-msg").textContent = `${action} failed: ${err.message}`;
  }
}

async function cancelTask(taskId) {
  try {
    await apiPost(`/api/v1/tasks/${taskId}/cancel`, null);
    tick();
  } catch (err) {
    $("#submit-msg").textContent = `cancel failed: ${err.message}`;
  }
}

// --------------------------------------------------------------------------- //
// Rendering
// --------------------------------------------------------------------------- //
function renderKpis(summary, avail) {
  const kpis = $("#kpis");
  kpis.innerHTML = "";
  const items = [
    ["Nodes online", `${summary.nodes_online} / ${summary.nodes_total}`],
    ["Total CPU cores", summary.total_cpu_logical],
    ["Cluster RAM", mb(summary.total_ram_mb)],
    ["Available cores", avail ? avail.total.cpu_cores.toFixed(1) : "—"],
    ["GPUs", summary.total_gpus],
    ["Tasks running", summary.tasks_by_state.running || 0],
    ["Queued", summary.tasks_by_state.queued || 0],
    ["Succeeded", summary.tasks_by_state.succeeded || 0],
  ];
  for (const [label, value] of items) {
    const card = el("div", "kpi");
    card.appendChild(el("div", "label", label));
    card.appendChild(el("div", "value", String(value)));
    kpis.appendChild(card);
  }
}

function renderNodes(data) {
  const tbody = $("#nodes tbody");
  tbody.innerHTML = "";
  const caps = new Set();
  for (const n of data.nodes) {
    (n.capabilities || []).forEach((c) => caps.add(c));
    const tr = el("tr");
    tr.appendChild(el("td", "mono", n.node_id));
    tr.appendChild(el("td", null, n.os));
    const st = el("td"); st.appendChild(badge(n.status)); tr.appendChild(st);

    const cpu = el("td");
    cpu.appendChild(bar(n.cpu_percent));
    cpu.appendChild(document.createTextNode(`${n.cpu_percent}% · ${n.cpu_logical}c`));
    tr.appendChild(cpu);

    const ramPct = n.total_ram_mb ? (1 - n.available_ram_mb / n.total_ram_mb) * 100 : 0;
    const ram = el("td");
    ram.appendChild(bar(ramPct));
    ram.appendChild(document.createTextNode(`${mb(n.available_ram_mb)} / ${mb(n.total_ram_mb)}`));
    tr.appendChild(ram);

    tr.appendChild(el("td", null, n.gpus.length ? n.gpus.map((g) => g.name).join(", ") : "—"));
    tr.appendChild(el("td", null, n.on_ac_power ? "AC" : "battery"));
    tr.appendChild(el("td", "mono", n.available_to_cluster.cpu_cores.toFixed(2)));
    const mode = (n.policy && n.policy.mode) || "—";
    tr.appendChild(el("td", null, mode));

    const act = el("td");
    const paused = mode === "paused";
    const btn = el("button", "btn-sm", paused ? "Resume" : "Pause");
    btn.onclick = () => pauseResume(n.node_id, paused ? "resume" : "pause");
    act.appendChild(btn);
    tr.appendChild(act);

    tbody.appendChild(tr);
  }
  // Keep the task-type dropdown in sync with what workers can actually run.
  if (caps.size) {
    const merged = Array.from(new Set([...Object.keys(TASK_FIELDS), ...caps]));
    if (merged.join() !== knownTypes.join()) {
      knownTypes = merged;
      renderTypeOptions();
    }
  }
}

function renderTasks(data) {
  const tbody = $("#tasks tbody");
  tbody.innerHTML = "";
  const counts = {};
  for (const t of data.tasks) {
    counts[t.state] = (counts[t.state] || 0) + 1;
    const tr = el("tr");
    tr.appendChild(el("td", "mono", t.task_id.slice(0, 8)));
    tr.appendChild(el("td", null, t.task_type));
    const st = el("td"); st.appendChild(badge(t.state)); tr.appendChild(st);
    tr.appendChild(el("td", "mono", t.assigned_node_id || "—"));
    tr.appendChild(el("td", null, `${t.attempts}/${t.max_retries}`));
    tr.appendChild(el("td", "mono", t.batch_id ? t.batch_id.slice(0, 12) : "—"));
    let detail = "—";
    if (t.error) detail = t.error;
    else if (t.result) detail = JSON.stringify(t.result);
    tr.appendChild(el("td", "mono", detail.length > 50 ? detail.slice(0, 47) + "…" : detail));

    const act = el("td");
    if (!TERMINAL.has(t.state)) {
      const btn = el("button", "btn-sm btn-danger", "Cancel");
      btn.onclick = () => cancelTask(t.task_id);
      act.appendChild(btn);
    }
    tr.appendChild(act);
    tbody.appendChild(tr);
  }
  $("#task-counts").textContent =
    Object.entries(counts).map(([k, v]) => `${k}:${v}`).join("  ");
}

async function tick() {
  const status = $("#status");
  try {
    const [summary, nodes, tasks, avail] = await Promise.all([
      apiGet("/api/v1/cluster/summary"),
      apiGet("/api/v1/nodes"),
      apiGet("/api/v1/tasks?limit=100"),
      apiGet("/api/v1/resources/available"),
    ]);
    renderKpis(summary, avail);
    renderNodes(nodes);
    renderTasks(tasks);
    status.textContent = "connected";
    status.className = "status ok";
    $("#updated").textContent = `updated ${new Date().toLocaleTimeString()}`;
  } catch (err) {
    status.textContent = `error: ${err.message}`;
    status.className = "status bad";
    if (loginEnabled && /\b401\b/.test(err.message)) logout();
  }
}

// --------------------------------------------------------------------------- //
// Auth: login overlay (admin login) or token box (single-machine / dev)
// --------------------------------------------------------------------------- //
let timer = null;
function startTicking() { tick(); if (!timer) timer = setInterval(tick, 2000); }
function stopTicking() { if (timer) { clearInterval(timer); timer = null; } }

function onAuthed() {
  $("#login-overlay").hidden = true;
  if (loginEnabled) {
    $("#whoami").hidden = false;
    $("#whoami").textContent = "signed in";
    $("#logout-btn").hidden = false;
  }
  startTicking();
}

function showLogin() {
  stopTicking();
  $("#login-overlay").hidden = false;
  $("#login-user").focus();
}

function logout() {
  authToken = "";
  sessionStorage.removeItem("pdci_token");
  $("#whoami").hidden = true;
  $("#logout-btn").hidden = true;
  showLogin();
}

async function validateSession() {
  try {
    const res = await fetch("/api/v1/auth/me", { headers: authHeaders(false) });
    return res.ok;
  } catch (e) { return false; }
}

async function doLogin(ev) {
  ev.preventDefault();
  const msg = $("#login-msg");
  msg.textContent = "signing in…";
  try {
    const res = await fetch("/api/v1/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        username: $("#login-user").value,
        password: $("#login-pass").value,
      }),
    });
    if (!res.ok) {
      let d = "invalid credentials";
      try { d = (await res.json()).detail || d; } catch (e) {}
      throw new Error(d);
    }
    const data = await res.json();
    authToken = data.token;
    sessionStorage.setItem("pdci_token", authToken);
    $("#login-pass").value = "";
    msg.textContent = "";
    onAuthed();
  } catch (err) {
    msg.textContent = err.message;
  }
}

async function initAuth() {
  try {
    const cfg = await (await fetch("/api/v1/auth/config")).json();
    loginEnabled = !!cfg.login_enabled;
  } catch (e) {
    loginEnabled = false;
  }

  if (loginEnabled) {
    $("#token-box").hidden = true;
    if (authToken && (await validateSession())) {
      onAuthed();
    } else {
      authToken = "";
      sessionStorage.removeItem("pdci_token");
      showLogin();
    }
  } else {
    $("#token-box").hidden = false;
    $("#token").addEventListener("change", tick);
    onAuthed();
  }
}

// Wire up
renderTypeOptions();
$("#f-type").addEventListener("change", renderDynamicField);
$("#submit-form").addEventListener("submit", onSubmit);
$("#login-form").addEventListener("submit", doLogin);
$("#logout-btn").addEventListener("click", logout);
initAuth();
