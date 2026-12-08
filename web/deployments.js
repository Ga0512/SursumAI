/* Deployments: the list, the overview, and one deployment's own page. */

const STATUS_LABEL = {
  pending: "Queued", checking: "Checking", provisioning: "Starting",
  healthy: "Running", failed: "Failed", destroying: "Deleting", redeploying: "Redeploying",
};
const STARTING = ["pending", "checking", "provisioning", "redeploying"];

function statusPill(status) {
  const cls = status === "healthy" ? "good" : status === "failed" ? "bad" : STARTING.includes(status) ? "busy" : "";
  return `<span class="pill ${cls}"><span class="dot"></span>${STATUS_LABEL[status] || escapeHtml(status)}</span>`;
}

/* "1 GPU" is a count of NVIDIA cards for vLLM's tensor parallelism. For
   llama.cpp the number means nothing — on a Mac there is no NVIDIA GPU at all. */
function gpuLabel(spec) {
  if ((spec.runtime || "vllm") !== "vllm") return "";
  return ` · ${spec.gpus} GPU${spec.gpus > 1 ? "s" : ""}`;
}

const runtimeName = (r) => (r === "llama" ? "llama.cpp" : "vLLM");
const whereText = (d) => deployWhere(d) || "This computer";

/* ---- the list ---- */
let loadingDeploys = false;
let lastDeployRefresh = null;
let lastDeploys = [];
let depFilter = "all";

async function loadDeploys() {
  if (loadingDeploys || !getToken()) return;
  loadingDeploys = true;
  const sessionToken = getToken();
  const notice = document.getElementById("connNotice");
  try {
    const res = await fetch(`${API}/deploys`, { headers: authHeaders() });
    if (getToken() !== sessionToken) return;
    if (res.status === 401) {
      clearSession();
      showView("login");
      toast("Your session expired. Sign in to continue.");
      return;
    }
    if (!res.ok) throw new Error("Deployment refresh failed");
    const deploys = await res.json();
    if (!Array.isArray(deploys)) throw new Error("Invalid deployment response");
    // a response belonging to a signed-out session must not redraw its data
    if (getToken() !== sessionToken) return;
    const hadHealthy = lastDeploys.some((d) => d.status === "healthy");
    lastDeploys = deploys;
    lastDeployRefresh = new Date();
    notice.classList.add("hidden");
    document.getElementById("deployFreshness").textContent = "Live · refreshes every 5 seconds";
    const count = document.getElementById("navDeployCount");
    count.textContent = deploys.length;
    count.classList.toggle("hidden", !deploys.length);
    renderDeployLists();
    if (route.page === "router" && hadHealthy !== deploys.some((d) => d.status === "healthy")) { renderActions(); loadPoolsView(); }
  } catch {
    if (getToken() !== sessionToken) return;
    notice.textContent = lastDeployRefresh
      ? `Connection interrupted. Showing what was true at ${lastDeployRefresh.toLocaleTimeString()}. Retrying.`
      : "Could not load your models. Check that SursumAI is running. Retrying.";
    notice.classList.remove("hidden");
    document.getElementById("deployFreshness").textContent = "Waiting for connection";
  } finally {
    loadingDeploys = false;
  }
}

function renderDeployLists() {
  if (route.page === "overview") renderOverview(lastDeploys);
  if (route.page === "deployments") renderTable(lastDeploys);
}

function tokPerSec(d) {
  const v = d.metrics && d.status === "healthy" ? d.metrics.generation_tokens_per_s : null;
  return v == null ? "—" : `${v} tok/s`;
}

function renderTable(deploys) {
  document.querySelectorAll("#depFilter .seg-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.filter === depFilter);
    b.onclick = () => { depFilter = b.dataset.filter; renderTable(lastDeploys); };
  });
  const rows = document.getElementById("depRows");
  const shown = deploys.filter((d) =>
    depFilter === "all" ? true
    : depFilter === "running" ? d.status === "healthy"
    : depFilter === "starting" ? STARTING.includes(d.status)
    : d.status === "failed");
  if (!deploys.length) {
    rows.innerHTML = `<div class="t-empty"><h3>No deployments yet</h3>
      <p class="muted">Pick a model; SursumAI checks the machine, downloads it and brings it online.</p>
      <button class="btn btn-primary" onclick="openWizard()">Deploy a model</button></div>`;
    return;
  }
  if (!shown.length) { rows.innerHTML = `<div class="t-empty"><p class="muted">Nothing here.</p></div>`; return; }
  rows.innerHTML = shown.map((d) => `
    <a class="t-row" href="#/deployments/${d.id}">
      <span class="t-name"><b>${escapeHtml(displayName(d))}</b>
        <small>${escapeHtml(runtimeName(d.spec.runtime))}${gpuLabel(d.spec)} · ${escapeHtml(timeAgo(d.created_at))}</small></span>
      <span>${statusPill(d.status)}</span>
      <span class="t-where">${escapeHtml(whereText(d))}</span>
      <span class="t-num">${tokPerSec(d)}</span>
      <span class="t-model"><code>${escapeHtml(d.spec.model)}</code></span>
    </a>`).join("");
}

function renderOverview(deploys) {
  const running = deploys.filter((d) => d.status === "healthy");
  const starting = deploys.filter((d) => STARTING.includes(d.status));
  const failed = deploys.filter((d) => d.status === "failed");
  const rate = running.reduce((s, d) => s + (Number(d.metrics && d.metrics.generation_tokens_per_s) || 0), 0);
  const out = running.reduce((s, d) => s + (Number(d.metrics && d.metrics.generation_tokens) || 0), 0);
  const stat = (label, value, note, cls = "") =>
    `<div class="stat ${cls}"><span>${label}</span><b>${value}</b><small>${note}</small></div>`;
  document.getElementById("ovStats").innerHTML =
    stat("Running", running.length, `of ${deploys.length} deployment${deploys.length === 1 ? "" : "s"}`)
    + stat("Starting", starting.length, starting.length ? "coming online" : "nothing pending")
    + stat("Needs attention", failed.length, failed.length ? "open it to see why" : "all good", failed.length ? "stat-bad" : "")
    + stat("Output now", `${Math.round(rate * 10) / 10}`, `tokens per second · ${fmtTokens(out)} so far`);
  document.getElementById("ovStart").classList.toggle("hidden", deploys.length > 0);
  const recent = [...deploys].sort((a, b) => String(b.updated_at || b.created_at).localeCompare(String(a.updated_at || a.created_at))).slice(0, 5);
  document.getElementById("ovRecent").innerHTML = recent.length
    ? recent.map((d) => `
      <a class="row-link" href="#/deployments/${d.id}">
        <span class="rl-main"><b>${escapeHtml(displayName(d))}</b><small>${escapeHtml(whereText(d))} · ${escapeHtml(runtimeName(d.spec.runtime))}</small></span>
        ${statusPill(d.status)}
      </a>`).join("")
    : `<p class="muted">Nothing deployed yet.</p>`;
}

/* ---- one deployment ---- */
let detailId = null;
let detailTab = "overview";
let detailDeploy = null;

function openDetail(id, tab) {
  const changed = detailId !== id;
  detailId = id;
  detailTab = tab || "overview";
  document.querySelectorAll("#dpTabs .tab").forEach((t) => {
    t.classList.toggle("active", t.dataset.tab === detailTab);
    t.onclick = () => go(`/deployments/${id}/${t.dataset.tab}`);
  });
  document.querySelectorAll('[data-page="deployment"] .tab-pane').forEach((p) =>
    p.classList.toggle("active", p.dataset.pane === detailTab));
  if (changed) {
    detailDeploy = null;
    document.getElementById("dpName").textContent = "Loading…";
    document.getElementById("logsContent").textContent = "Loading…";
    document.getElementById("dpEvents").innerHTML = "";
    renderPlayHistory();
  }
  const known = lastDeploys.find((d) => d.id === id);
  if (known) paintDetail(known);
  refreshDetail();
  if (detailTab === "playground") renderPlayHistory();
}

function leaveDetail() {
  detailId = null;
  detailDeploy = null;
}

async function refreshDetail() {
  if (!detailId) return;
  const id = detailId;
  let d;
  try {
    const res = await fetch(`${API}/deploys/${id}`, { headers: authHeaders() });
    d = await res.json();
    if (res.status === 404) { toast("That deployment no longer exists"); go("/deployments"); return; }
    if (!res.ok) return;
  } catch { return; }
  if (detailId !== id) return;
  paintDetail(d);
  if (detailTab === "logs") refreshLogs();
  if (detailTab === "activity") loadEvents();
  if (detailTab === "code") renderSnippets();
}

function paintDetail(d) {
  detailDeploy = d;
  const name = displayName(d);
  document.getElementById("crumbs").innerHTML =
    `<a href="#/deployments">Deployments</a><span>/</span><span>${escapeHtml(name)}</span>`;
  document.getElementById("pageTitle").textContent = "";
  document.getElementById("pageSub").textContent = "";
  document.getElementById("dpName").textContent = name;
  document.getElementById("dpStatus").outerHTML = statusPill(d.status).replace('<span class="pill', '<span id="dpStatus" class="pill');
  document.getElementById("dpMeta").textContent =
    `${runtimeName(d.spec.runtime)}${gpuLabel(d.spec)} · ${whereText(d)} · created ${shortDate(d.created_at)}`;
  document.getElementById("dpUrl").textContent = publicBaseUrl();
  document.getElementById("dpModelId").textContent = d.spec.model;

  const progress = document.getElementById("dpProgress");
  progress.classList.toggle("hidden", !STARTING.includes(d.status));
  if (STARTING.includes(d.status)) progress.innerHTML = progressHTML(d);

  const err = document.getElementById("dpError");
  err.classList.toggle("hidden", d.status !== "failed" || !d.error);
  if (d.status === "failed" && d.error) {
    err.innerHTML = `<b>This deployment stopped.</b> ${escapeHtml(d.error)}
      <div class="notice-actions"><a class="btn btn-sm" href="#/deployments/${d.id}/logs">Open the logs</a>
      <button class="btn btn-sm" onclick="openRedeploy('${d.id}')">Change settings and retry</button></div>`;
  }
  document.getElementById("dpMetricsCard").classList.toggle("hidden", d.status !== "healthy");
  if (d.status === "healthy") renderDetailMetrics(d);
  renderConfig(d);
  if (d.status === "healthy") enablePlayground(d);
  else disablePlayground(d.status);
}

/* What the wait is, in words and as a timeline. The download is the long one
   — minutes on a big model — and the difference between "still coming down"
   and "warming up" is the whole reason this is not one spinner. */
const STEPS = ["Check the machine", "Download the model", "Start the server", "Ready"];

function stepOf(d) {
  if (d.status === "healthy") return 4;
  if (d.status === "checking" || d.status === "pending") return 0;
  const stage = (d.stage || "").toLowerCase();
  // "already downloaded" also contains the word, and it is the opposite state
  if (stage.includes("already")) return 2;
  if (!stage || stage.includes("download") || stage.includes("rent")) return 1;
  return 2;
}

function deployOrbState(d) {
  return ["checking", "downloading", "starting", "starting"][Math.min(stepOf(d), 3)];
}

function progressHTML(d) {
  const at = stepOf(d);
  const items = STEPS.map((label, i) => {
    const state = i < at ? "done" : i === at ? "now" : "next";
    const detail = i === at && d.stage ? `<small>${escapeHtml(d.stage)}</small>` : "";
    const mark = state === "now" ? `<span class="orb" data-state="${deployOrbState(d)}"></span>` : `<span class="tl-dot"></span>`;
    return `<li class="tl-${state}">${mark}<span><b>${label}</b>${detail}</span></li>`;
  }).join("");
  const checks = (d.preflight || []).filter((c) => !c.ok);
  const bad = checks.length ? `<ul class="checks">${checks.map((c) =>
    `<li class="bad"><b>${escapeHtml(c.name)}</b> ${escapeHtml(c.detail)}</li>`).join("")}</ul>` : "";
  return `<div class="card-head"><h2>${d.status === "redeploying" ? "Redeploying" : "Coming online"}</h2>
    <span class="muted small">Big models take minutes to download. You can leave this page.</span></div>
    <ol class="progress-steps">${items}</ol>${bad}`;
}

function renderDetailMetrics(d) {
  const m = d.metrics;
  const grid = document.getElementById("dpMetrics");
  if (!m) { grid.innerHTML = `<p class="muted">No numbers yet. They appear after the first request.</p>`; document.getElementById("dpSpark").innerHTML = ""; return; }
  const llama = m.runtime === "llama";
  // [label, value, exported by llama.cpp?] — tiles a runtime cannot fill are
  // left out instead of showing a dash forever
  const tiles = [
    ["Output tokens", fmtTokens(m.generation_tokens), true],
    ["Output / s", m.generation_tokens_per_s ?? "—", true],
    ["Input / s", m.prompt_tokens_per_s ?? "—", true],
    ["Running / waiting", `${m.num_running ?? 0} / ${m.num_waiting ?? 0}`, true],
    ["Requests", m.requests ?? "—", false],
    ["Failed", m.requests_failed || "—", false],
    ["KV cache", m.kv_cache_usage_perc ? m.kv_cache_usage_perc + "%" : "—", false],
    ["First token", m.ttft_avg_ms ? m.ttft_avg_ms + " ms" : "—", false],
    ["Latency", m.e2e_latency_avg_ms ? m.e2e_latency_avg_ms + " ms" : "—", false],
    ["Cached input", fmtTokens(m.prompt_tokens_cached), false],
  ].filter(([, , onLlama]) => onLlama || !llama);
  grid.innerHTML = tiles.map(([k, v]) => `<div class="metric"><span>${k}</span><b>${v}</b></div>`).join("");
  document.getElementById("dpSpark").innerHTML = sparkSVG(d.spark);
}

function sparkSVG(series) {
  if (!series || series.length < 2) return `<div class="spark-empty">Waiting for traffic</div>`;
  const W = 600, H = 64, pad = 3;
  const max = Math.max(...series, 1);
  const pts = series.map((v, i) => {
    const x = pad + (i / (series.length - 1)) * (W - pad * 2);
    const y = H - pad - (v / max) * (H - pad * 2);
    return `${x.toFixed(1)},${y.toFixed(1)}`;
  }).join(" ");
  const area = `${pad},${H - pad} ${pts} ${W - pad},${H - pad}`;
  return `<svg class="spark" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">
      <polygon points="${area}" style="fill:var(--accent-soft);stroke:none"/>
      <polyline points="${pts}" style="fill:none;stroke:var(--accent);stroke-width:2" stroke-linejoin="round" stroke-linecap="round" vector-effect="non-scaling-stroke"/>
    </svg><span class="spark-last">${series[series.length - 1]}/s now</span>`;
}

function renderConfig(d) {
  const s = d.spec;
  const llama = s.runtime === "llama";
  const rows = [
    ["Model", `<code>${escapeHtml(s.model)}</code>`],
    ["Name", escapeHtml(s.name || "—")],
    ["Format", runtimeName(s.runtime)],
    ["Runs on", escapeHtml(whereText(d))],
    ["Context length", `${s.max_model_len} tokens`],
    ["Longest answer", `${s.max_tokens} tokens`],
    ["Temperature", s.temperature ?? 0],
  ];
  if (!llama) rows.push(["GPU memory", `${Math.round((s.gpu_memory_utilization || 0) * 100)}% of the card`], ["GPUs", s.gpus]);
  const optional = [
    ["KV cache", s.kv_cache], ["Conversations at once", s.parallel], ["Thinking", s.thinking],
    ["Top-p", s.top_p], ["Repeat penalty", s.repeat_penalty], ["GPU layers", s.gpu_layers],
    ["CPU threads", s.threads], ["Flash attention", s.flash_attn ? "on" : ""],
    ["CPU offload", s.cpu_offload_gb ? s.cpu_offload_gb + " GiB" : ""],
    ["Trust remote code", s.trust_remote_code ? "on" : ""],
  ].filter(([, v]) => v !== undefined && v !== null && v !== "" && v !== 0);
  rows.push(...optional.map(([k, v]) => [k, escapeHtml(String(v))]));
  rows.push(["Port", s.port ?? "automatic"], ["Created", escapeHtml(new Date(d.created_at).toLocaleString())]);
  document.getElementById("dpConfig").innerHTML = rows.map(([k, v]) => `<span>${k}</span><div>${v}</div>`).join("");
}

/* ---- logs and activity ---- */
async function refreshLogs() {
  if (!detailId) return;
  const el = document.getElementById("logsContent");
  const atBottom = el.scrollTop + el.clientHeight >= el.scrollHeight - 30;
  try {
    const res = await fetch(`${API}/deploys/${detailId}/logs?tail=500`, { headers: authHeaders() });
    const data = await res.json();
    if (!res.ok) { el.textContent = data.detail || "Could not load the logs"; return; }
    el.textContent = data.logs || "(no output yet)";
    if (atBottom) el.scrollTop = el.scrollHeight;
  } catch {
    el.textContent = "Could not reach the server";
  }
}

async function loadEvents() {
  if (!detailId) return;
  const box = document.getElementById("dpEvents");
  try {
    const res = await fetch(`${API}/deploys/${detailId}/events`, { headers: authHeaders() });
    if (!res.ok) return;
    const { events } = await res.json();
    box.innerHTML = events.length ? events.map((e) => `
      <li><span class="tl-when">${escapeHtml(new Date(e.at).toLocaleString())}</span>
        ${statusPill(e.status)}
        ${e.error ? `<p>${escapeHtml(e.error)}</p>` : ""}</li>`).join("")
      : `<li class="muted">Nothing recorded yet.</li>`;
  } catch {}
}

async function destroy(id) {
  const d = lastDeploys.find((x) => x.id === id) || detailDeploy;
  const name = d ? displayName(d) : id.slice(0, 8);
  if (!confirm(`Delete "${name}"? The model stops and its address stops answering.`)) return;
  const res = await fetch(`${API}/deploys/${id}`, { method: "DELETE", headers: authHeaders() });
  toast(res.ok ? "Deployment deleted" : "Could not delete it");
  if (res.ok && route.page === "deployment") go("/deployments");
  loadDeploys();
}

/* ---- playground, on the deployment's page ---- */
const playHistories = {};   // deployId -> [{role, content}]
let playImageData = null;
let playController = null;

const getPlayHistory = () => (playHistories[detailId] = playHistories[detailId] || []);

function enablePlayground(d) {
  document.getElementById("playInput").disabled = false;
  document.getElementById("playSend").disabled = !!playController;
  const vision = !!(d.preflight || []).find((c) => c.name === "vision" && c.ok);
  document.getElementById("playAttach").disabled = !vision;
  if (!vision) removePlayImage();
  const empty = document.querySelector("#playMessages .chat-empty");
  if (empty && !getPlayHistory().length) empty.textContent = "Send a message to test this model.";
}

function disablePlayground(status) {
  document.getElementById("playInput").disabled = true;
  document.getElementById("playSend").disabled = true;
  document.getElementById("playAttach").disabled = true;
  removePlayImage();
  const box = document.getElementById("playMessages");
  if (!box.querySelector(".msg")) {
    box.innerHTML = `<div class="chat-empty">The model is ${(STATUS_LABEL[status] || status).toLowerCase()}. You can talk to it once it is running.</div>`;
  }
}

function renderPlayHistory() {
  const box = document.getElementById("playMessages");
  const history = detailId ? getPlayHistory() : [];
  box.innerHTML = history.length ? "" : '<div class="chat-empty">Send a message to test this model.</div>';
  for (const m of history) {
    const text = typeof m.content === "string" ? m.content : (m.content.find((p) => p.type === "text") || {}).text || "";
    chatBubble(box, m.role === "user" ? "user" : "assistant",
      `<div class="content">${m.role === "user" ? escapeHtml(text) : renderMarkdown(text)}</div>`);
  }
}

function pickPlayImage() {
  if (!document.getElementById("playAttach").disabled) document.getElementById("playImageInput").click();
}

function attachPlayImage(ev) {
  const file = ev.target.files && ev.target.files[0];
  if (!file) return;
  if (file.size > 10 * 1024 * 1024) { toast("Image too large (10 MB at most)"); return; }
  const reader = new FileReader();
  reader.onload = () => {
    playImageData = reader.result;
    document.getElementById("playImageThumb").src = playImageData;
    document.getElementById("playImagePreview").classList.remove("hidden");
  };
  reader.readAsDataURL(file);
  ev.target.value = "";
}

function removePlayImage() {
  playImageData = null;
  document.getElementById("playImagePreview").classList.add("hidden");
  document.getElementById("playImageThumb").removeAttribute("src");
}

async function sendPlay() {
  const input = document.getElementById("playInput");
  const text = input.value.trim();
  if ((!text && !playImageData) || !detailId || playController) return;
  const id = detailId;
  input.value = "";
  const box = document.getElementById("playMessages");
  chatBubble(box, "user", `<div class="content">${escapeHtml(text)}${
    playImageData ? `<div class="play-image"><img src="${playImageData}" alt="attached image"></div>` : ""}</div>`);
  const content = playImageData
    ? [{ type: "text", text }, { type: "image_url", image_url: { url: playImageData } }]
    : text;
  removePlayImage();
  const history = getPlayHistory();
  history.push({ role: "user", content });
  const sendBtn = document.getElementById("playSend");
  const stopBtn = document.getElementById("playStop");
  sendBtn.disabled = true;
  stopBtn.classList.remove("hidden");
  playController = new AbortController();
  let state = { started: false };
  try {
    const res = await fetch(`${API}/deploys/${id}/chat`, {
      method: "POST",
      headers: { "Content-Type": "application/json", ...authHeaders() },
      body: JSON.stringify({ messages: history, max_tokens: 2048, stream: true, ...noThinkBody("playNoThink") }),
      signal: playController.signal,
    });
    if (!res.ok) {
      let detail = "Request failed";
      try { detail = (await res.json()).detail || detail; } catch {}
      chatBubble(box, "error", `<div class="content">${escapeHtml(detail)}</div>`);
      return;
    }
    // a model that reasons takes a minute before its first word; without the
    // orb the page looked frozen and people pressed send again
    const bubble = pendingBubble(box, "thinking");
    let usage = null;
    state = await streamInto(res, bubble, (obj) => { if (obj.usage) usage = obj.usage; });
    if (state.error) { chatBubble(box, "error", `<div class="content">${escapeHtml(state.error)}</div>`); return; }
    if (state.text) history.push({ role: "assistant", content: state.text });
    if (usage) {
      const meta = document.createElement("div");
      meta.className = "meta";
      meta.textContent = `${(usage.prompt_tokens || 0) + (usage.completion_tokens || 0)} tokens in this conversation`;
      bubble.appendChild(meta);
    }
  } catch (e) {
    if (e.name === "AbortError") chatBubble(box, "assistant", '<div class="content"><em>stopped</em></div>');
    // reached and then cut off: a proxy timeout, a dropped tunnel, a killed
    // process. "Could not reach" here sent debugging to the wrong layer.
    else if (state.started) chatBubble(box, "error", `<div class="content">The answer started and then stopped. The connection dropped mid-stream; the model may still be running, so check Logs before asking again.</div>`);
    else chatBubble(box, "error", `<div class="content">Could not reach the server</div>`);
  } finally {
    playController = null;
    stopBtn.classList.add("hidden");
    sendBtn.disabled = false;
  }
}

function stopPlay() { if (playController) playController.abort(); }

function clearPlay() {
  if (detailId) delete playHistories[detailId];
  document.getElementById("playMessages").innerHTML =
    '<div class="chat-empty">New conversation. The model forgot the last one.</div>';
}

/* ---- code ---- */
let currentLang = "python";
let currentSnippet = "";

document.querySelectorAll("#codeLangs .seg-btn").forEach((b) => {
  b.onclick = () => {
    currentLang = b.dataset.lang;
    document.querySelectorAll("#codeLangs .seg-btn").forEach((x) => x.classList.toggle("active", x === b));
    renderSnippets();
  };
});

function buildSnippets(d) {
  // the account's key and the central's URL: the deployment's own port and
  // internal key are details the user never has to touch
  const url = publicBaseUrl();
  const model = d.spec.model;
  return {
    python: `from openai import OpenAI

client = OpenAI(base_url="${url}", api_key="YOUR_SURSUMAI_KEY")

resp = client.chat.completions.create(
    model="${model}",
    messages=[{"role": "user", "content": "Hello!"}],
    max_tokens=512,
)
print(resp.choices[0].message.content)`,
    js: `import OpenAI from "openai";

const client = new OpenAI({
  baseURL: "${url}",
  apiKey: "YOUR_SURSUMAI_KEY",
});

const resp = await client.chat.completions.create({
  model: "${model}",
  messages: [{ role: "user", content: "Hello!" }],
  max_tokens: 512,
});

console.log(resp.choices[0].message.content);`,
    curl: `curl ${url}/chat/completions \\
  -H "Content-Type: application/json" \\
  -H "Authorization: Bearer $SURSUMAI_KEY" \\
  -d '{
    "model": "${model}",
    "messages": [{"role": "user", "content": "Hello!"}],
    "max_tokens": 512
  }'`,
  };
}

function renderSnippets() {
  if (!detailDeploy) return;
  currentSnippet = buildSnippets(detailDeploy)[currentLang] || "";
  document.getElementById("codeBlock").textContent = currentSnippet;
}

function copySnippet() { copyText(currentSnippet); }
