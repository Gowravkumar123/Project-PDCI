"use strict";

const $ = (sel) => document.querySelector(sel);
const tokenInput = $("#token");

function authHeaders() {
  return { Authorization: `Bearer ${tokenInput.value.trim()}` };
}

async function api(path) {
  const res = await fetch(path, { headers: authHeaders() });
  if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
  return res.json();
}

function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined) e.textContent = text;
  return e;
}

function badge(value) {
  const span = el("span", `badge s-${value}`, value);
  return span;
}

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
  for (const n of data.nodes) {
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
    tr.appendChild(el("td", null, (n.policy && n.policy.mode) || "—"));
    tbody.appendChild(tr);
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
    tr.appendChild(el("td", "mono", t.batch_id ? t.batch_id.slice(0, 10) : "—"));
    let detail = "—";
    if (t.error) detail = t.error;
    else if (t.result) detail = JSON.stringify(t.result);
    const d = el("td", "mono", detail.length > 60 ? detail.slice(0, 57) + "…" : detail);
    tr.appendChild(d);
    tbody.appendChild(tr);
  }
  $("#task-counts").textContent =
    Object.entries(counts).map(([k, v]) => `${k}:${v}`).join("  ");
}

async function tick() {
  const status = $("#status");
  try {
    const [summary, nodes, tasks, avail] = await Promise.all([
      api("/api/v1/cluster/summary"),
      api("/api/v1/nodes"),
      api("/api/v1/tasks?limit=100"),
      api("/api/v1/resources/available"),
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
  }
}

tokenInput.addEventListener("change", tick);
tick();
setInterval(tick, 2000);
