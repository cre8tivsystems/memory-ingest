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

function showTab(route) {
  let [name, arg] = route.split("/");
  if (!$(`#tab-${name}`)) { name = "run"; arg = undefined; }
  for (const b of $$("nav [role=tab]")) b.setAttribute("aria-selected", String(b.dataset.tab === name));
  for (const s of $$("main > section")) s.hidden = s.id !== `tab-${name}`;
  const hash = arg ? `#${name}/${arg}` : `#${name}`;
  if (location.hash !== hash) history.replaceState(null, "", hash);
  if (name === "compare") return showCompare(arg ? Number(arg) : null);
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
    $("#import-dir").textContent = data.import_dir + (data.error ? ` (${data.error})` : "");
    sel.replaceChildren();
    const usable = data.entries.filter((e) => e.type);
    for (const e of usable) {
      if (e.path === "@inbox") { sel.append(el("option", { value: e.path }, e.label)); continue; }
      const name = e.path === "." ? "(the import folder itself)" : e.path;
      sel.append(el("option", { value: e.path }, `${name}  ·  ${state.meta.sources[e.type] || e.type}`));
    }
    if (!usable.some((e) => e.path !== "@inbox")) {
      sel.append(el("option", { value: "", disabled: true }, data.error || "No exports found: put one in the import folder"));
    }
    if (!keep && usable.length > 1) sel.value = usable[1].path; // an export, rather than the inbox, by default
    if (keep && [...sel.options].some((o) => o.value === keep)) sel.value = keep;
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
  if (!$("#tab-compare").hidden) compareJobTick(job, data.busy, wasRunning);
}

function renderJob(job, busy) {
  const pill = $("#job-pill");
  for (const b of ["#run-sample", "#run-full", "#load-dry", "#load-go"]) $(b).disabled = busy;
  if (!job) { pill.hidden = true; return; }
  const pct = job.todo ? Math.round((100 * job.index) / job.todo) : busy ? 0 : 100;
  pill.hidden = !busy;
  pill.textContent = `${job.label}: ${job.todo ? `${job.index}/${job.todo}` : "starting"}`;

  pill.onclick = () => showTab(job.kind === "compare" && job.experiment_id ? `compare/${job.experiment_id}` : "run");
  pill.style.cursor = "pointer";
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

$("#settings-form").addEventListener("input", () => { state.settingsDirty = true; });

async function loadDevices() {
  try {
    const [d, sch] = await Promise.all([api("/api/devices"), api("/api/schedule")]);
    const when = (t) => (t ? t.replace("T", " ").slice(0, 16) : "never");
    $("#devices").replaceChildren(...(d.items.length ? d.items.map((x) => el("tr", { class: x.revoked_at ? "revoked" : null },
      el("td", {}, x.name), el("td", {}, when(x.created_at)), el("td", {}, when(x.last_seen_at)), el("td", {}, x.uploads),
      el("td", {}, x.revoked_at ? "revoked" : el("button", { class: "small danger", onclick: async () => {
        if (!confirm(`Revoke ${x.name}? It will no longer be able to send sessions.`)) return;
        try { await api(`/api/devices/${x.id}`, { method: "DELETE" }); loadDevices(); } catch (e) { toast(e.message, true); }
      } }, "Revoke")))) : [el("tr", {}, el("td", { colspan: 5, class: "muted" }, "No devices yet."))]));
    const inbox = sch.inbox;
    const n = (k, one, many) => `${k} ${k === 1 ? one : many}`;
    $("#schedule-status").textContent = `Inbox: ${n(inbox.conversations, "session", "sessions")} from ${n(inbox.devices, "device", "devices")}, ` +
      `${inbox.waiting} not yet extracted. ` + (sch.enabled ? `Next run at ${sch.time}` : "Schedule is off") +
      (sch.last_run ? `; last run ${sch.last_run}.` : ".");
  } catch (e) { toast(e.message, true); }
}

$("#device-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const name = e.target.elements.name.value.trim();
  if (!name) return toast("Give the device a name", true);
  try {
    const r = await api("/api/devices", { method: "POST", body: { name } });
    e.target.reset();
    $("#device-token-name").textContent = r.name;
    $("#device-token-value").value = r.token;
    // localhost works only on this computer: the device needs this server's network address.
    const local = /^(localhost|127\.0\.0\.1|\[::1\])$/.test(location.hostname);
    const url = local ? `http://<this-server's-address>:${location.port || 80}` : location.origin;
    $("#device-token-setup").textContent =
      `pipx install "git+https://github.com/cre8tivsystems/memory-ingest"\n` +
      `memory-ingest agent setup --url ${url} --token ${r.token}\n` +
      `memory-ingest push --all`;
    $("#device-token").hidden = false;
    loadDevices();
  } catch (err) { toast(err.message, true); }
});
$("#device-token-copy").addEventListener("click", async () => {
  try { await navigator.clipboard.writeText($("#device-token-value").value); toast("Copied"); }
  catch { $("#device-token-value").select(); toast("Press Ctrl+C to copy", true); }
});

async function loadSettings() {
  state.settingsDirty = false;
  loadDevices();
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
    state.settingsDirty = false;
    loadSettings();
  } catch (err) { toast(err.message, true); }
});

// Per section: a counter bumped by every test click and every edit, so a result is shown only
// if nothing in that section changed while it was being fetched.
const checkSeq = { llm: 0, destination: 0 };
$("#settings-form").addEventListener("input", (e) => {
  const section = e.target.name?.split(".")[0];
  if (!(section in checkSeq)) return;
  checkSeq[section]++;
  const out = $(`[data-result=${section}]`);
  if (out.textContent) { out.className = "check-result"; out.textContent = ""; }
});

for (const b of $$("[data-check]")) {
  b.addEventListener("click", async () => {
    const seq = ++checkSeq[b.dataset.check];
    const out = $(`[data-result=${b.dataset.check}]`);
    out.className = "check-result";
    out.textContent = "Testing…";
    // Test what is on screen, saved or not. Empty API key fields mean "the saved key".
    const section = b.dataset.check === "llm" ? "llm." : "destination.";
    const body = {};
    for (const input of $("#settings-form").elements) {
      if (!input.name?.startsWith(section) || input.disabled) continue;
      if (input.type === "number") { if (input.value !== "") body[input.name] = Number(input.value); }
      else if (input.type === "password") { if (input.value) body[input.name] = input.value; }
      else if (input.type !== "checkbox") body[input.name] = input.value;
    }
    try {
      const r = await api(`/api/check/${b.dataset.check}`, { method: "POST", body });
      if (seq !== checkSeq[b.dataset.check]) return; // values changed or a newer test started
      out.className = `check-result ${r.ok ? "ok" : "bad"}`;
      out.textContent = r.message + (r.ok && state.settingsDirty ? " Not saved yet: click Save settings to keep these values." : "");
      if (r.models) $("#models").replaceChildren(...r.models.map((m) => el("option", { value: m })));
    } catch (e) {
      if (seq !== checkSeq[b.dataset.check]) return;
      out.className = "check-result bad";
      out.textContent = e.message;
    }
  });
}
$("#prompt-default").addEventListener("click", () => {
  const ta = $("#settings-form").elements["extraction.prompt"];
  if (!ta.value || confirm("Replace the current prompt with the built-in one?")) ta.value = state.meta.default_prompt;
});


// ------------------------------------------------------------------ compare tab

const cmp = { id: null, exp: null, settings: null, models: [], lastRefresh: 0 };

async function showCompare(id) {
  if (id && id !== cmp.id) {
    // Never show one comparison's content while the buttons act on another.
    cmp.exp = null;
    $("#cmpd-title").textContent = "Loading…";
    for (const sel of ["#cmpd-meta", "#cmpd-sum-head", "#cmpd-sum", "#cmpd-convs"]) $(sel).replaceChildren();
    $("#cmpd-resume").hidden = $("#cmpd-stop").hidden = $("#cmpd-progress").hidden = true;
  }
  cmp.id = id;
  $("#compare-list").hidden = !!id;
  $("#compare-detail").hidden = !id;
  if (id) return loadExperiment();
  await Promise.all([loadExperimentList(), prepareCompareForm()]);
}

async function loadExperimentList() {
  try {
    const data = await api("/api/experiments");
    $("#cmp-rows").replaceChildren(...(data.items.length ? data.items.map((e) => el("tr", {},
      el("td", {}, el("a", { href: `#compare/${e.id}`, class: "back" }, e.name)),
      el("td", { class: "small" }, e.source_path.split(/[\\/]/).pop()),
      el("td", {}, e.n_variants),
      el("td", {}, `${e.n_results} of ${e.expected}`),
      el("td", { class: "small" }, e.created_at.replace("T", " ").slice(0, 16)),
      el("td", {}, el("a", { href: `#compare/${e.id}`, class: "back" }, "Open")),
    )) : [el("tr", {}, el("td", { colspan: 6, class: "muted" }, "No comparisons yet."))]));
  } catch (e) { toast(e.message, true); }
}

async function prepareCompareForm() {
  const strat = $("#cmp-strategy");
  if (!strat.options.length) {
    for (const [k, d] of Object.entries(state.meta.strategies)) strat.append(el("option", { value: k }, d));
  }
  try {
    const [srcs, sets] = await Promise.all([api("/api/sources"), api("/api/settings")]);
    cmp.settings = sets.settings;
    const sel = $("#cmp-path"), keep = sel.value || $("#source-path").value;
    sel.replaceChildren(...srcs.entries.filter((e) => e.type).map((e) =>
      el("option", { value: e.path }, e.label || (e.path === "." ? "(the import folder itself)" : e.path))));
    if ([...sel.options].some((o) => o.value === keep)) sel.value = keep;
  } catch (e) { toast(e.message, true); }
  if (!$("#cmp-variants").children.length) { addVariant(); addVariant(); }
  else for (const v of $$("#cmp-variants .variant")) fillPlaceholders(v);
  if (!cmp.models.length) {
    api("/api/check/llm", { method: "POST" }).then((r) => {
      cmp.models = r.models || [];
      $("#cmp-models")?.replaceChildren(...cmp.models.map((m) => el("option", { value: m })));
    }).catch(() => {});
  }
}

const VARIANT_FIELDS = [
  ["llm.model", "Model", "text"], ["llm.base_url", "Server URL", "text"], ["llm.api_key", "API key", "password"],
  ["llm.temperature", "Temperature", "number"], ["extraction.max_memories", "Most memories per call", "number"],
];

function fillPlaceholders(card) {
  for (const [key, , type] of VARIANT_FIELDS) {
    const input = card.querySelector(`[data-key="${key}"]`);
    const cur = cmp.settings?.[key];
    if (!input || !cur) continue;
    const shown = cur.value === "" ? (key === "llm.model" ? "the server's first model" : "not set") : cur.value;
    input.placeholder = type === "password" ? (cur.is_set ? "same as Settings (saved)" : "same as Settings (none)")
      : `same as Settings: ${shown}`;
  }
}

function addVariant() {
  const box = $("#cmp-variants");
  if (box.children.length >= 4) return toast("Up to four variants", true);
  // First letter no card is using, so removing and adding cards never repeats a label.
  const used = new Set($$("#cmp-variants [data-key=label]").map((i) => i.value.trim()));
  const letter = [..."ABCDEFGH"].find((l) => !used.has(l)) || "";
  const card = el("div", { class: "variant" },
    el("div", { class: "row between" },
      el("label", { class: "grow" }, "Label", el("input", { "data-key": "label", value: letter })),
      el("button", { type: "button", class: "small secondary", onclick: () => { if (box.children.length > 2) card.remove(); else toast("A comparison needs at least two variants", true); } }, "Remove")),
    ...VARIANT_FIELDS.map(([key, label, type]) => el("label", {}, label,
      el("input", { "data-key": key, type, step: type === "number" ? "any" : null,
        list: key === "llm.model" ? "cmp-models" : null, autocomplete: "off" }))),
    el("details", {}, el("summary", {}, "Custom prompt"),
      el("textarea", { "data-key": "extraction.prompt", rows: 8, spellcheck: "false",
        placeholder: "Empty: the prompt from Settings. May use {subject} and {max_memories}." }),
      el("button", { type: "button", class: "link", onclick: (e) => { e.target.previousElementSibling.value = state.meta.default_prompt; } }, "Start from the built-in prompt")));
  if (!$("#cmp-models")) document.body.append(el("datalist", { id: "cmp-models" }, ...cmp.models.map((m) => el("option", { value: m }))));
  box.append(card);
  fillPlaceholders(card);
}
$("#cmp-add").addEventListener("click", addVariant);
$("#cmp-strategy").addEventListener("change", (e) => { $("#cmp-seed-wrap").hidden = e.target.value !== "random"; });

$("#cmp-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = e.target.elements;
  const variants = $$("#cmp-variants .variant").map((card) => {
    const overrides = {};
    for (const input of card.querySelectorAll("[data-key]")) {
      const key = input.dataset.key;
      if (key === "label" || input.value.trim() === "") continue;
      overrides[key] = input.type === "number" ? Number(input.value) : input.value;
    }
    return { label: card.querySelector("[data-key=label]").value.trim(), overrides };
  });
  if (variants.every((v) => !Object.keys(v.overrides).length)) return toast("Change at least one setting in a variant: otherwise they are all the same", true);
  try {
    const r = await api("/api/experiments", { method: "POST", body: {
      name: f.name.value.trim(), path: f.path.value, sample_size: Number(f.sample_size.value),
      strategy: f.strategy.value, min_chars: Number(f.min_chars.value), seed: Number(f.seed.value), variants } });
    for (const input of $$("#cmp-variants input[type=password]")) input.value = "";
    showTab(`compare/${r.id}`);
    pollJob(true);
  } catch (err) { toast(err.message, true); }
});

function describeVariant(v) {
  const o = v.overrides, bits = [];
  if (o["llm.model"]) bits.push(o["llm.model"]);
  if (o["llm.base_url"]) bits.push(o["llm.base_url"].replace(/^https?:\/\//, ""));
  if (v.api_key_set) bits.push("own API key");
  if (o["llm.temperature"] !== undefined) bits.push(`temperature ${o["llm.temperature"]}`);
  if (o["extraction.max_memories"] !== undefined) bits.push(`≤${o["extraction.max_memories"]} per call`);
  if (o["extraction.prompt"]) bits.push("custom prompt");
  return bits.join(" · ") || "current Settings";
}

let experimentSeq = 0;
async function loadExperiment() {
  // The user may switch comparisons while this request is out: only the newest request for
  // the comparison still on screen may change the page (or its errors redirect it).
  const seq = ++experimentSeq, id = cmp.id;
  let exp;
  try {
    exp = await api(`/api/experiments/${id}`);
  } catch (e) {
    if (seq !== experimentSeq || id !== cmp.id) return;
    toast(e.message, true);
    return showTab("compare");
  }
  if (seq !== experimentSeq || id !== cmp.id) return;
  cmp.exp = exp;
  cmp.lastRefresh = Date.now();
  const p = exp.params || {};
  $("#cmpd-title").textContent = exp.name;
  $("#cmpd-meta").textContent = `${exp.sample.length} conversations from ${exp.source_path.split(/[\\/]/).pop()}` +
    ` (${state.meta.strategies[p.strategy] || p.strategy}${p.min_chars ? `, ${p.min_chars}+ characters` : ""}) · created ${exp.created_at.replace("T", " ").slice(0, 16)}`;
  const expected = exp.sample.length * exp.variants.length;
  const have = exp.summary.reduce((n, s) => n + s.done + s.failed, 0);
  const failed = exp.summary.reduce((n, s) => n + s.failed, 0);
  $("#cmpd-resume").hidden = exp.running || (have >= expected && !failed);
  $("#cmpd-stop").hidden = !exp.running;
  renderSummary(exp);
  renderConversations(exp);
}

function renderSummary(exp) {
  // One column per variant, one row per measure: fits two to four variants on any screen.
  const fmt = (v, suffix = "") => (v === null || v === undefined ? "—" : `${v.toLocaleString()}${suffix}`);
  const cols = exp.summary.map((s) => ({ s, v: exp.variants.find((x) => x.id === s.variant_id) }));
  const best = (key, higher = true) => {
    const vals = cols.map(({ s }) => s[key]).filter((x) => x !== null && x !== undefined);
    if (vals.length < 2 || new Set(vals).size === 1) return null;
    return higher ? Math.max(...vals) : Math.min(...vals);
  };
  const rows = [
    ["Changes", ({ v }) => el("span", { class: "what" }, describeVariant(v))],
    ["Memories", ({ s }) => fmt(s.memories), "memories"],
    ["Per conversation", ({ s }) => fmt(s.per_conversation), "per_conversation"],
    ["Only here", ({ s }) => fmt(s.unique), "unique"],
    ["Average length", ({ s }) => fmt(s.avg_chars, " characters")],
    ["Time", ({ s }) => (s.seconds === null ? "—" : `${fmt(s.seconds, "s")} · ${fmt(s.avg_seconds, "s")} each`), "seconds", false],
    ["Tokens in / out", ({ s }) => (s.prompt_tokens || s.completion_tokens ? `${fmt(s.prompt_tokens)} / ${fmt(s.completion_tokens)}` : "—")],
    ["Failed", ({ s }) => (s.failed ? el("span", { class: "err" }, `${s.failed} of ${s.conversations}`) : "none")],
    ["Keep rate", ({ s }) => (s.keep_rate === null ? "not rated yet" : `${Math.round(s.keep_rate * 100)}% of ${s.rated} rated`), "keep_rate"],
    ["", ({ s, v }) => el("button", { class: "small", disabled: exp.running || !s.done, onclick: () => openAdopt(v, s) }, `Use ${v.label}`)],
  ];
  $("#cmpd-sum-head").replaceChildren(el("tr", {}, el("th", {}, ""), ...cols.map(({ s, v }) =>
    el("th", { scope: "col" }, s.label, v.adopted_at ? el("span", { class: "tag", style: "margin-left:.4rem" }, "in use") : null))));
  $("#cmpd-sum").replaceChildren(...rows.map(([label, cell, key, higher = true]) => {
    const top = key ? best(key, higher) : null;
    return el("tr", {}, el("th", { scope: "row" }, label), ...cols.map((c) =>
      el("td", { class: top !== null && c.s[key] === top ? "best" : null }, cell(c))));
  }));
}

function renderConversations(exp) {
  $("#cmpd-convs").replaceChildren(...exp.conversations.map((c) => el("article", { class: "conv" },
    el("header", {}, el("strong", {}, c.title || "(not run yet)"),
      el("span", { class: "muted small" }, [c.date, c.chars ? `${c.chars.toLocaleString()} characters` : null].filter(Boolean).map((x) => ` · ${x}`).join(""))),
    el("div", { class: "cols" }, ...exp.variants.map((v) => {
      const r = c.results[String(v.id)];
      const head = el("h4", {}, el("span", {}, v.label),
        r && !r.error ? el("span", {}, `${r.memories.length} · ${r.seconds ?? "?"}s`) : null);
      if (!r) return el("div", { class: "col" }, head, el("p", { class: "muted small" }, exp.running ? "Waiting…" : "Not run"));
      if (r.error) return el("div", { class: "col" }, head, el("p", { class: "err" }, r.error));
      if (!r.memories.length) return el("div", { class: "col" }, head, el("p", { class: "muted small" }, "No memories."));
      return el("div", { class: "col" }, head, ...r.memories.map((m, i) => el("div", { class: `mem ${m.rating || ""}` },
        el("div", { class: "text" }, m.content),
        el("div", { class: "row" },
          m.unique ? el("span", { class: "only", title: "No other variant found something similar" }, "only here") : null,
          el("span", { class: "tag" }, m.memory_type),
          el("span", { class: "grow" }),
          ...["keep", "drop"].map((k) => el("button", { type: "button", class: `rate ${k}`, "aria-pressed": String(m.rating === k),
            onclick: () => rateMemory(r.id, i, m.rating === k ? null : k) }, k === "keep" ? "Keep" : "Drop"))))));
    })))));
}

async function rateMemory(resultId, index, rating) {
  try {
    await api(`/api/experiments/${cmp.id}/results/${resultId}`, { method: "PATCH", body: { index, rating } });
    loadExperiment();
  } catch (e) { toast(e.message, true); }
}

function openAdopt(v, s) {
  const d = $("#adopt-dialog");
  $("#adopt-label").textContent = v.label;
  $("#adopt-results").checked = false;
  $("#adopt-note").textContent = `${describeVariant(v)}. ${s.done} conversations with ${s.memories} memories` +
    (s.rated ? `, ${s.rated - s.kept} marked Drop.` : ".");
  d.returnValue = "";
  d.onclose = async () => {
    if (d.returnValue !== "ok") return;
    const body = { settings: $("#adopt-settings").checked, results: $("#adopt-results").checked };
    if (!body.settings && !body.results) return;
    try {
      const r = await api(`/api/experiments/${cmp.id}/variants/${v.id}/adopt`, { method: "POST", body });
      const names = { "llm.model": "model", "llm.base_url": "server URL", "llm.temperature": "temperature",
        "llm.max_tokens": "max output tokens", "extraction.max_memories": "memories per call", "extraction.prompt": "prompt",
        "extraction.chunk_chars": "chunk size", "extraction.overlap_chars": "chunk overlap", "llm.api_key": "API key" };
      const nice = (keys) => keys.map((k) => names[k] || k).join(", ");
      const bits = [];
      if (r.settings_saved.length) bits.push(`Settings updated: ${nice(r.settings_saved)}`);
      if (r.settings_skipped.length) bits.push(`kept ${nice(r.settings_skipped)} (set by environment)`);
      if (body.results) bits.push(`${r.candidates_added} memories sent to review`);
      toast(bits.join("; ") || "Nothing to change: this variant uses the current settings");
      refreshCounts();
      loadExperiment();
    } catch (e) { toast(e.message, true); }
  };
  d.showModal();
}

function compareJobTick(job, busy, wasRunning) {
  if (!cmp.id) { if (wasRunning && !busy) loadExperimentList(); return; }
  const mine = job && job.kind === "compare" && job.experiment_id === cmp.id;
  $("#cmpd-progress").hidden = !(mine && (busy || job.status === "error"));
  if (mine) {
    const pct = job.todo ? Math.round((100 * job.index) / job.todo) : 0;
    $("#cmpd-bar").style.width = `${pct}%`;
    const last = job.log.length ? job.log[job.log.length - 1].text : "Starting…";
    $("#cmpd-status").textContent = job.error ? `Stopped: ${job.error}` : `${job.index} of ${job.todo ?? "?"} · ${last}`;
  }
  // Refresh results while running (at most every 3 s) and once when the job ends.
  if ((mine && busy && Date.now() - cmp.lastRefresh > 3000) || (mine && wasRunning && !busy)) loadExperiment();
}

$("#cmpd-stop").addEventListener("click", async () => { await api("/api/jobs/stop", { method: "POST" }); toast("Stopping after the current conversation…"); });
$("#cmpd-resume").addEventListener("click", async () => {
  try { await api(`/api/experiments/${cmp.id}/run`, { method: "POST" }); pollJob(true); loadExperiment(); }
  catch (e) { toast(e.message, true); }
});
$("#cmpd-delete").addEventListener("click", async () => {
  if (!cmp.exp || cmp.exp.id !== cmp.id) return; // still loading
  if (!confirm("Delete this comparison and its results? Nothing in the review queue or memory store is affected.")) return;
  try { await api(`/api/experiments/${cmp.id}`, { method: "DELETE" }); showTab("compare"); }
  catch (e) { toast(e.message, true); }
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
