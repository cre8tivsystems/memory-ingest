"use strict";
// memory-ingest web UI. Plain JavaScript, no build step. All data from the server is
// inserted with textContent, never innerHTML, because memories are model output.

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") node.className = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else if (k === "dataset") Object.assign(node.dataset, v);
    else node.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat()) {
    if (c === null || c === undefined || c === false) continue;
    node.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return node;
}

async function api(path, { method = "GET", body } = {}) {
  const opts = { method, headers: { "X-Requested-With": "memory-ingest" } };
  if (body !== undefined) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  const res = await fetch(path, opts);
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || `${res.status} ${res.statusText}`);
  return data;
}

let toastTimer;
function toast(msg, error = false) {
  const t = $("#toast");
  t.textContent = msg;
  t.className = error ? "error" : "";
  t.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (t.hidden = true), error ? 7000 : 3500);
}

const state = { meta: null, page: { offset: 0, limit: 50, total: 0 }, selected: new Set(), job: null, editing: null };

// ------------------------------------------------------------------ tabs

function showTab(name) {
  if (!$(`#tab-${name}`)) name = "run";
  for (const b of $$("nav [role=tab]")) b.setAttribute("aria-selected", String(b.dataset.tab === name));
  for (const s of $$("main > section")) s.hidden = s.id !== `tab-${name}`;
  if (location.hash !== `#${name}`) history.replaceState(null, "", `#${name}`);
  ({ run: loadSources, review: loadReview, load: loadLoadTab, settings: loadSettings, history: loadHistory })[name]?.();
}
$$("nav [role=tab]").forEach((b) => b.addEventListener("click", () => showTab(b.dataset.tab)));
window.addEventListener("hashchange", () => showTab(location.hash.slice(1)));

// ------------------------------------------------------------------ run tab

async function loadSources() {
  const sel = $("#source-path");
  const keep = sel.value;
  try {
    const data = await api("/api/sources");
    $("#import-dir").textContent = data.import_dir;
    sel.replaceChildren();
    const usable = data.entries.filter((e) => e.type);
    if (!usable.length) {
      sel.append(el("option", { value: "" }, data.error || "No exports found: put one in the import folder"));
      $("#source-preview").replaceChildren();
      return;
    }
    for (const e of usable) {
      const name = e.path === "." ? "(the import folder itself)" : e.path;
      sel.append(el("option", { value: e.path }, `${name}  ·  ${state.meta.sources[e.type] || e.type}`));
    }
    if ([...sel.options].some((o) => o.value === keep)) sel.value = keep;
    previewSource();
  } catch (e) {
    toast(e.message, true);
  }
}

async function previewSource() {
  const box = $("#source-preview");
  const path = $("#source-path").value;
  if (!path) return box.replaceChildren();
  box.replaceChildren(el("span", { class: "muted" }, "Reading the export…"));
  try {
    const p = await api(`/api/sources/preview?path=${encodeURIComponent(path)}&source_type=${$("#source-type").value}`);
    const stat = (n, label) => el("div", {}, el("strong", {}, n.toLocaleString()), label);
    box.replaceChildren(
      el("div", { class: "stats" },
        stat(p.conversations, "conversations"),
        stat(p.conversations - p.already_processed, "not yet processed"),
        stat(p.model_calls, "model calls for all"),
        stat(p.notes, "saved memories")),
      el("p", { class: "muted small" }, `${p.description}${p.first ? `, ${p.first} to ${p.last}` : ""}`));
  } catch (e) {
    box.replaceChildren(el("span", { class: "check-result bad" }, e.message));
  }
}
$("#source-path").addEventListener("change", previewSource);
$("#source-type").addEventListener("change", previewSource);
$("#source-refresh").addEventListener("click", loadSources);

async function startExtract(sample) {
  const body = {
    path: $("#source-path").value,
    source_type: $("#source-type").value,
    include_notes: $("#opt-notes").checked,
    include_conversations: $("#opt-convs").checked,
    auto_approve: $("#opt-approve").checked,
    limit: sample ? Number($("#opt-limit").value) || 10 : null,
  };
  if (!body.path) return toast("Choose an export first", true);
  if (!sample && !confirm("Process every remaining conversation? This can take hours with a local model. You can stop at any time and resume later.")) return;
  try {
    await api("/api/jobs/extract", { method: "POST", body });
    pollJob(true);
  } catch (e) {
    toast(e.message, true);
  }
}
$("#run-sample").addEventListener("click", () => startExtract(true));
$("#run-full").addEventListener("click", () => startExtract(false));

// ------------------------------------------------------------------ job progress (shared)

let pollTimer;
async function pollJob(force = false) {
  clearTimeout(pollTimer);
  let data;
  try {
    data = await api("/api/jobs/current");
  } catch {
    pollTimer = setTimeout(pollJob, 3000);
    return;
  }
  const job = data.job;
  const wasRunning = state.job && state.job.status === "running";
  state.job = job;
  renderJob(job, data.busy);
  if (data.busy) pollTimer = setTimeout(pollJob, 1000);
  else if (wasRunning || force) {
    refreshCounts();
    if (!$("#tab-review").hidden) loadQueue();
    if (!$("#tab-load").hidden) loadLoadTab();
  }
}

function renderJob(job, busy) {
  const pill = $("#job-pill");
  for (const b of ["#run-sample", "#run-full", "#load-dry", "#load-go"]) $(b).disabled = busy;
  if (!job) { pill.hidden = true; return; }
  const pct = job.todo ? Math.round((100 * job.index) / job.todo) : busy ? 0 : 100;
  pill.hidden = !busy;
  pill.textContent = `${job.label}: ${job.todo ? `${job.index}/${job.todo}` : "starting"}`;

  const card = $("#job-card");
  card.hidden = false;
  $("#job-title").textContent = job.label;
  $("#job-stop").hidden = !busy;
  $("#job-bar").style.width = `${pct}%`;
  $(".progress").setAttribute("aria-valuenow", String(pct));
  const words = { running: "Running", done: "Finished", stopped: "Stopped", error: "Failed" };
  let status = `${words[job.status] || job.status}`;
  if (job.todo) status += ` · ${job.index} of ${job.todo}`;
  if (job.stats) {
    const s = job.stats;
    const bits = Object.entries(s).filter(([k, v]) => v && k !== "errors" && typeof v !== "boolean").map(([k, v]) => `${k.replaceAll("_", " ")} ${v}`);
    if (bits.length) status += ` · ${bits.join(", ")}`;
  }
  if (job.error) status += ` · ${job.error}`;
  $("#job-status").textContent = status;
  const log = $("#job-log");
  log.replaceChildren(...job.log.slice().reverse().map((l) => el("li", { class: l.level }, `${l.at.slice(11, 19)}  ${l.text}`)));
}
$("#job-stop").addEventListener("click", async () => {
  await api("/api/jobs/stop", { method: "POST" });
  toast("Stopping after the current item…");
});

// ------------------------------------------------------------------ review tab

let countsSeq = 0;
async function refreshCounts() {
  const seq = ++countsSeq;
  try {
    const s = await api(`/api/candidates/stats?status=${encodeURIComponent($("#f-status").value)}`);
    if (seq !== countsSeq) return s; // a newer refresh owns the filter controls
    const badge = $("#pending-badge");
    badge.hidden = !s.counts.pending;
    badge.textContent = s.counts.pending;
    const current = $("#f-status").value;
    $("#counts").replaceChildren(
      ...state.meta.statuses.map((k) =>
        el("button", { class: "small", "aria-pressed": String(current === k), onclick: () => { $("#f-status").value = current === k ? "" : k; filterChanged(); } },
          k, el("b", {}, s.counts[k] || 0))));
    const tagSel = $("#f-tag");
    const keep = tagSel.value;
    tagSel.replaceChildren(el("option", { value: "" }, "All"), ...s.tags.map(([t, n]) => el("option", { value: t }, `${t} (${n})`)));
    tagSel.value = s.tags.some(([t]) => t === keep) ? keep : "";
    return s;
  } catch (e) {
    toast(e.message, true);
  }
}

function filters() {
  return { status: $("#f-status").value, tag: $("#f-tag").value, q: $("#f-q").value.trim() };
}

async function loadReview() {
  await refreshCounts();
  loadQueue();
}

let queueSeq = 0;
async function loadQueue() {
  const seq = ++queueSeq; // only the newest request may update the table
  const f = filters();
  const qs = new URLSearchParams({ ...f, offset: state.page.offset, limit: state.page.limit });
  let data;
  try {
    data = await api(`/api/candidates?${qs}`);
  } catch (e) {
    if (seq === queueSeq) toast(e.message, true);
    return;
  }
  if (seq !== queueSeq) return;
  if (!data.items.length && data.total > 0 && state.page.offset >= data.total) {
    // The last item on this page was just reviewed away: go to the last page that has items.
    state.page.offset = Math.floor((data.total - 1) / state.page.limit) * state.page.limit;
    return loadQueue();
  }
  state.page.total = data.total;
  const body = $("#queue");
  if (!data.items.length) {
    body.replaceChildren(el("tr", {}, el("td", { colspan: 5, class: "empty" },
      data.total === 0 && !f.status && !f.tag && !f.q ? "Nothing to review yet. Run an extraction first." : "No memories match these filters.")));
  } else {
    body.replaceChildren(...data.items.map(renderRow));
  }
  const end = Math.min(state.page.offset + data.items.length, data.total);
  $("#page-info").textContent = data.total ? `${state.page.offset + 1}–${end} of ${data.total.toLocaleString()}` : "";
  $("#prev").disabled = state.page.offset === 0;
  $("#next").disabled = end >= data.total;
  $("#approve-filter").textContent = `Approve all ${data.total.toLocaleString()} matching`;
  $("#sel-all").checked = false;
  syncSelection();
}

function renderRow(item) {
  const locked = item.status === "loaded";
  const check = el("input", { type: "checkbox", "aria-label": "Select", disabled: locked, checked: state.selected.has(item.id),
    onchange: (e) => { e.target.checked ? state.selected.add(item.id) : state.selected.delete(item.id); syncSelection(); } });
  const memory = el("div", { class: "memory", tabindex: locked ? null : 0, title: locked ? "Already in the memory store" : "Click to edit" }, item.content);
  if (!locked) {
    memory.addEventListener("click", () => startEdit(item, cell));
    memory.addEventListener("keydown", (e) => { if (e.key === "Enter") startEdit(item, cell); });
  }
  const meta = el("div", { class: "meta" },
    ...item.tags.map((t) => el("span", { class: "tag" }, t)),
    item.title ? el("span", { class: "from" }, `from “${item.title}”${item.date ? `, ${item.date}` : ""}`) : (item.date ? el("span", { class: "from" }, item.date) : null));
  const cell = el("td", {}, memory, meta);
  const actions = locked ? el("td", {}) : el("td", {}, el("div", { class: "row" },
    item.status !== "approved" ? el("button", { class: "small", onclick: () => setStatus(item.id, "approved") }, "Approve") : null,
    item.status !== "rejected" ? el("button", { class: "small secondary", onclick: () => setStatus(item.id, "rejected") }, "Reject") : null,
    item.status !== "pending" ? el("button", { class: "small secondary", onclick: () => setStatus(item.id, "pending") }, "Undo") : null));
  return el("tr", { dataset: { id: item.id } },
    el("td", {}, check), cell, el("td", { class: "small" }, item.memory_type),
    el("td", {}, el("span", { class: `status ${item.status}` }, item.status), item.note ? el("span", { class: "status-note" }, item.note) : null),
    actions);
}

function startEdit(item, cell) {
  const text = el("textarea", { rows: 3 }, item.content);
  const tags = el("input", { value: item.tags.join(", "), "aria-label": "Tags, comma separated" });
  const type = el("select", { "aria-label": "Type" }, ...state.meta.memory_types.map((t) => el("option", { value: t, selected: t === item.memory_type }, t)));
  const save = async () => {
    try {
      await api(`/api/candidates/${item.id}`, { method: "PATCH", body: {
        content: text.value, memory_type: type.value,
        tags: tags.value.split(",").map((t) => t.trim()).filter(Boolean) } });
      toast("Saved");
      loadQueue();
    } catch (e) { toast(e.message, true); }
  };
  cell.replaceChildren(el("div", { class: "editor" }, text,
    el("div", { class: "row" }, tags, type,
      el("button", { class: "small", onclick: save }, "Save"),
      el("button", { class: "small secondary", onclick: () => loadQueue() }, "Cancel"))));
  text.addEventListener("keydown", (e) => { if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) save(); if (e.key === "Escape") loadQueue(); });
  text.focus();
}

async function setStatus(id, status) {
  try {
    await api(`/api/candidates/${id}`, { method: "PATCH", body: { status } });
    state.selected.delete(id);
    await refreshCounts();
    loadQueue();
  } catch (e) { toast(e.message, true); }
}

function syncSelection() {
  $("#sel-count").textContent = `${state.selected.size} selected`;
  for (const b of $$("[data-scope=selected]")) b.disabled = state.selected.size === 0;
}

$("#sel-all").addEventListener("change", (e) => {
  for (const box of $$("#queue input[type=checkbox]:not(:disabled)")) {
    box.checked = e.target.checked;
    const id = Number(box.closest("tr").dataset.id);
    e.target.checked ? state.selected.add(id) : state.selected.delete(id);
  }
  syncSelection();
});

for (const b of $$("[data-bulk]")) {
  b.addEventListener("click", async () => {
    const status = b.dataset.bulk;
    let body;
    if (b.dataset.scope === "selected") {
      body = { status, ids: [...state.selected] };
    } else {
      const f = filters();
      if (!confirm(`Mark all ${state.page.total.toLocaleString()} memories matching these filters as ${status}?`)) return;
      body = { status, filter: { status: f.status || null, tag: f.tag || null, q: f.q || null, origin: null } };
      if (!f.status && !f.tag && !f.q) body.filter.status = "pending"; // "all" means everything still pending
    }
    try {
      const r = await api("/api/candidates/bulk", { method: "POST", body });
      toast(`${r.updated} marked ${status}`);
      state.selected.clear();
      await refreshCounts();
      loadQueue();
    } catch (e) { toast(e.message, true); }
  });
}

async function filterChanged() {
  state.page.offset = 0;
  state.selected.clear();
  await refreshCounts(); // may clear a tag that no longer applies: fetch rows with the final filters
  loadQueue();
}
$("#f-status").addEventListener("change", filterChanged);
$("#f-tag").addEventListener("change", filterChanged);
let searchTimer;
$("#f-q").addEventListener("input", () => { clearTimeout(searchTimer); searchTimer = setTimeout(filterChanged, 300); });
$("#prev").addEventListener("click", () => { state.page.offset = Math.max(0, state.page.offset - state.page.limit); loadQueue(); });
$("#next").addEventListener("click", () => { state.page.offset += state.page.limit; loadQueue(); });

// ------------------------------------------------------------------ load tab

async function loadLoadTab() {
  const s = await refreshCounts();
  if (!s) return;
  const c = s.counts;
  $("#load-summary").replaceChildren(
    el("strong", {}, `${(c.approved || 0).toLocaleString()} approved`), " memories are ready to load. ",
    el("span", { class: "muted" }, `${(c.loaded || 0).toLocaleString()} already loaded, ${(c.pending || 0).toLocaleString()} still pending review.`),
    c.failed ? el("span", { class: "status failed" }, ` ${c.failed} failed last time: approve them again to retry.`) : null);
  $("#load-go").disabled = !c.approved || (state.job && state.job.status === "running");
}

async function startLoad(dry) {
  const tag = $("#load-tag").value.trim();
  try {
    await api("/api/jobs/load", { method: "POST", body: { dry_run: dry, tags: tag ? [tag] : [] } });
    showTab("run");
    pollJob(true);
  } catch (e) { toast(e.message, true); }
}
$("#load-dry").addEventListener("click", () => startLoad(true));
$("#load-go").addEventListener("click", () => {
  if (confirm("Write all approved memories to the memory store?")) startLoad(false);
});

// ------------------------------------------------------------------ settings tab

async function loadSettings() {
  try {
    const data = await api("/api/settings");
    const form = $("#settings-form");
    for (const [key, info] of Object.entries(data.settings)) {
      const input = form.elements[key];
      if (!input) continue;
      if (input.type === "checkbox") input.checked = !!info.value;
      else if (input.type === "password") {
        input.value = "";
        input.placeholder = info.is_set ? "Saved · type a new key to replace it" : "Not set";
        input.dataset.isSet = info.is_set ? "1" : "";
      } else input.value = info.value ?? "";
      input.disabled = info.locked;
      input.title = info.locked ? "Set by an environment variable" : "";
    }
  } catch (e) { toast(e.message, true); }
}

$("#settings-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const form = e.target;
  const body = {};
  for (const input of form.elements) {
    if (!input.name || input.disabled) continue;
    if (input.type === "checkbox") body[input.name] = input.checked;
    else if (input.type === "password") { if (input.value) body[input.name] = input.value; }
    else if (input.type === "number") { if (input.value !== "") body[input.name] = Number(input.value); }
    else body[input.name] = input.value;
  }
  try {
    await api("/api/settings", { method: "PUT", body });
    $("#settings-saved").textContent = `Saved at ${new Date().toLocaleTimeString()}`;
    loadSettings();
  } catch (err) { toast(err.message, true); }
});

for (const b of $$("[data-check]")) {
  b.addEventListener("click", async () => {
    const out = $(`[data-result=${b.dataset.check}]`);
    out.className = "check-result";
    out.textContent = "Testing… (save first if you changed anything)";
    try {
      const r = await api(`/api/check/${b.dataset.check}`, { method: "POST" });
      out.className = `check-result ${r.ok ? "ok" : "bad"}`;
      out.textContent = r.message;
      if (r.models) $("#models").replaceChildren(...r.models.map((m) => el("option", { value: m })));
    } catch (e) {
      out.className = "check-result bad";
      out.textContent = e.message;
    }
  });
}
$("#prompt-default").addEventListener("click", () => {
  const ta = $("#settings-form").elements["extraction.prompt"];
  if (!ta.value || confirm("Replace the current prompt with the built-in one?")) ta.value = state.meta.default_prompt;
});

// ------------------------------------------------------------------ history tab

async function loadHistory() {
  try {
    const [runs, errors] = await Promise.all([api("/api/runs"), api("/api/errors")]);
    $("#runs").replaceChildren(...(runs.items.length ? runs.items.map((r) => {
      const s = r.stats || {};
      const result = r.finished_at
        ? `${s.candidates_added ?? 0} candidates from ${s.conversations_done ?? 0} conversations${s.notes ? ` and ${s.notes} saved memories` : ""}${s.conversations_failed ? `, ${s.conversations_failed} failed` : ""}${s.stopped ? " (stopped)" : ""}`
        : "did not finish";
      return el("tr", {}, el("td", {}, r.started_at.replace("T", " ").slice(0, 16)), el("td", {}, `${r.source_type}`),
        el("td", {}, r.model || "—"), el("td", {}, result));
    }) : [el("tr", {}, el("td", { colspan: 4, class: "muted" }, "No runs yet."))]));
    $("#errors").replaceChildren(...(errors.items.length
      ? errors.items.map((e) => el("li", {}, el("strong", {}, e.title || e.key), el("div", { class: "muted small" }, e.error)))
      : [el("li", { class: "muted" }, "None.")]));
  } catch (e) { toast(e.message, true); }
}

// ------------------------------------------------------------------ start

(async function init() {
  try {
    state.meta = await api("/api/meta");
  } catch (e) {
    toast(`Cannot reach the server: ${e.message}`, true);
    return;
  }
  $("#version").textContent = `v${state.meta.version}`;
  for (const [k, d] of Object.entries(state.meta.sources)) $("#source-type").append(el("option", { value: k }, d));
  for (const s of state.meta.statuses) $("#f-status").append(el("option", { value: s }, s));
  const destSel = $("#settings-form").elements["destination.type"];
  for (const [k, d] of Object.entries(state.meta.destinations)) destSel.append(el("option", { value: k }, `${k}: ${d}`));
  $("#f-status").value = "pending";
  syncSelection();
  showTab(location.hash.slice(1) || "run");
  refreshCounts();
  pollJob(true);
})();
