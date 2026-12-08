/* The other pages: Playground, Router, API keys and Settings. */

/* ---- playground: any model or router ---- */
const chatHistories = {};   // target -> [{role, content}]
const chatSessions = {};    // pool target -> session_id
let chatPoolList = [];
let chatController = null;

async function loadPools() {
  try {
    const res = await fetch(`${API}/pools`, { headers: authHeaders() });
    return res.ok ? res.json() : [];
  } catch { return []; }
}

async function loadChat() {
  const [pools, deploys] = await Promise.all([
    loadPools(),
    fetch(`${API}/deploys`, { headers: authHeaders() }).then((r) => r.json()).catch(() => lastDeploys),
  ]);
  chatPoolList = pools;
  if (Array.isArray(deploys)) lastDeploys = deploys;
  const healthy = deploys.filter((d) => d.status === "healthy");
  const sel = document.getElementById("chatTarget");
  const prev = sel.value;
  const modelOpts = healthy.map((d) => `<option value="${d.id}">${escapeHtml(displayName(d))}</option>`).join("");
  const poolOpts = pools.map((p) => `<option value="pool:${p.id}">${escapeHtml(p.name)} (${escapeHtml(p.mode || "escalation")})</option>`).join("");
  sel.innerHTML = !healthy.length && !pools.length
    ? '<option value="">Nothing running yet</option>'
    : (modelOpts ? `<optgroup label="Models">${modelOpts}</optgroup>` : "")
      + (poolOpts ? `<optgroup label="Routers">${poolOpts}</optgroup>` : "");
  if (prev && [...sel.options].some((o) => o.value === prev)) sel.value = prev;
  chatTargetChanged(prev !== sel.value);
  if (!sel.value) {
    document.getElementById("chatMessages").innerHTML = `<div class="chat-empty">
      Deploy a model to talk to it here.<br><button class="btn btn-primary btn-sm" onclick="openWizard()">Deploy a model</button></div>`;
  }
}

function chatTargetChanged(redraw = true) {
  const target = document.getElementById("chatTarget").value;
  document.getElementById("chatInput").disabled = !target;
  document.getElementById("chatSend").disabled = !target || !!chatController;
  const vision = chatTargetSeesImages(target);
  document.getElementById("chatAttach").disabled = !vision;
  if (!vision) removeChatImage();
  const apiRow = document.getElementById("chatApiRow");
  if (!target) { apiRow.classList.add("hidden"); return; }
  const pool = target.startsWith("pool:") ? chatPoolList.find((p) => "pool:" + p.id === target) : null;
  const d = pool ? null : lastDeploys.find((x) => x.id === target);
  document.getElementById("chatApiUrl").textContent =
    `model: "${pool ? pool.name : d ? d.spec.model : target}"`;
  apiRow.classList.remove("hidden");
  if (redraw) renderChatHistory(target);
}

function renderChatHistory(target) {
  const box = document.getElementById("chatMessages");
  const history = chatHistories[target] || [];
  box.innerHTML = history.length ? ""
    : `<div class="chat-empty">New conversation. Ask ${target.startsWith("pool:") ? "the router" : "the model"} anything.</div>`;
  for (const m of history) {
    chatBubble(box, m.role === "user" ? "user" : "assistant",
      m.role === "user" ? userBubbleHtml(m.content) : `<div class="content">${renderMarkdown(m.content)}</div>`);
  }
}

// a message with a picture is a list of parts; the text and the image are shown
function userBubbleHtml(content) {
  if (typeof content === "string") return `<div class="content">${escapeHtml(content)}</div>`;
  const text = (content.find((p) => p.type === "text") || {}).text || "";
  const img = content.find((p) => p.type === "image_url");
  return `<div class="content">${escapeHtml(text)}${
    img ? `<div class="play-image"><img src="${img.image_url.url}" alt="attached image"></div>` : ""}</div>`;
}

/* ---- a picture in the chat ---- */
let chatImageData = null;

// only a single model whose preflight found a vision projector; a router's
// members are not all guaranteed to read images
function chatTargetSeesImages(target) {
  if (!target || target.startsWith("pool:")) return false;
  const d = lastDeploys.find((x) => x.id === target);
  return !!(d && (d.preflight || []).find((c) => c.name === "vision" && c.ok));
}

function pickChatImage() {
  if (!document.getElementById("chatAttach").disabled) document.getElementById("chatImageInput").click();
}

function attachChatImage(ev) {
  const [file] = imageFiles(ev.target.files);
  ev.target.value = "";
  if (!file) return;
  readImageFile(file, setChatImage);
}

function setChatImage(dataUrl) {
  chatImageData = dataUrl;
  document.getElementById("chatImageThumb").src = dataUrl;
  document.getElementById("chatImagePreview").classList.remove("hidden");
  document.getElementById("chatInput").focus();
}

function removeChatImage() {
  chatImageData = null;
  document.getElementById("chatImagePreview").classList.add("hidden");
  document.getElementById("chatImageThumb").removeAttribute("src");
}

function wireChatImages() {
  wireImageDrop(document.querySelector('[data-page="playground"] .chat-card'),
    document.getElementById("chatInput"),
    () => !document.getElementById("chatAttach").disabled, setChatImage);
}

function newChat() {
  const target = document.getElementById("chatTarget").value;
  if (target) { chatHistories[target] = []; delete chatSessions[target]; }
  renderChatHistory(target || "");
}

function copyChatApi() {
  const target = document.getElementById("chatTarget").value;
  if (!target) return;
  // both go through the public /v1 API with the account key
  const pool = target.startsWith("pool:") ? chatPoolList.find((p) => "pool:" + p.id === target) : null;
  const d = pool ? null : lastDeploys.find((x) => x.id === target);
  const modelRef = pool ? pool.name : d ? d.spec.model : target;
  copyText(`curl ${publicBaseUrl()}/chat/completions \\
  -H "Content-Type: application/json" \\
  -H "Authorization: Bearer $SURSUMAI_KEY" \\
  -d '{"model": "${modelRef}", "messages": [{"role": "user", "content": "Hello!"}]}'`);
}

async function sendChat() {
  const input = document.getElementById("chatInput");
  const text = input.value.trim();
  const target = document.getElementById("chatTarget").value;
  if ((!text && !chatImageData) || !target || chatController) return;
  input.value = "";
  const box = document.getElementById("chatMessages");
  const content = chatImageData
    ? [{ type: "text", text }, { type: "image_url", image_url: { url: chatImageData } }]
    : text;
  removeChatImage();
  chatBubble(box, "user", userBubbleHtml(content));
  const history = (chatHistories[target] = chatHistories[target] || []);
  history.push({ role: "user", content });
  const sendBtn = document.getElementById("chatSend");
  const stopBtn = document.getElementById("chatStop");
  sendBtn.disabled = true;
  stopBtn.classList.remove("hidden");
  chatController = new AbortController();
  const isPool = target.startsWith("pool:");
  let state = { started: false };
  try {
    const url = isPool ? `${API}/v1/chat/completions` : `${API}/deploys/${target}/chat`;
    const body = isPool
      ? { model: target.slice(5), messages: history, max_tokens: 2048, stream: true,
          session_id: chatSessions[target] || undefined, ...noThinkBody("chatNoThink") }
      : { messages: history, max_tokens: 2048, stream: true, ...noThinkBody("chatNoThink") };
    const res = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json", ...authHeaders() },
      body: JSON.stringify(body),
      signal: chatController.signal,
    });
    if (!res.ok) {
      let detail = "Request failed";
      try { const j = await res.json(); detail = j.detail || (j.error && j.error.message) || detail; } catch {}
      chatBubble(box, "error", `<div class="content">${escapeHtml(detail)}</div>`);
      return;
    }
    const bubble = pendingBubble(box, isPool ? "judging" : "thinking");
    let served = null;
    state = await streamInto(res, bubble, (obj) => {
      if (obj.session_id && isPool) chatSessions[target] = obj.session_id;
      served = obj.model || served;
    });
    if (state.error) { chatBubble(box, "error", `<div class="content">${escapeHtml(state.error)}</div>`); return; }
    if (state.text) history.push({ role: "assistant", content: state.text });
    if (served && isPool) {
      const tag = document.createElement("div");
      tag.className = "route-tag";
      tag.textContent = served;
      bubble.appendChild(tag);
    }
  } catch (e) {
    if (e.name === "AbortError") chatBubble(box, "assistant", '<div class="content"><em>stopped</em></div>');
    else if (state.started) chatBubble(box, "error", `<div class="content">The answer started and then stopped. The connection dropped mid-stream; the model may still be running, so check its logs before asking again.</div>`);
    else chatBubble(box, "error", `<div class="content">Could not reach the server</div>`);
  } finally {
    chatController = null;
    stopBtn.classList.add("hidden");
    sendBtn.disabled = false;
  }
}

function stopChat() { if (chatController) chatController.abort(); }

/* ---- router (pools) ---- */
const MODE_TEXT = {
  escalation: "Escalation", classifier: "Classifier", advisor: "Advisor",
  stage: "Stage rules", round_robin: "Round-robin",
};

async function loadPoolsView() {
  const [pools, deploys] = await Promise.all([
    loadPools(),
    fetch(`${API}/deploys`, { headers: authHeaders() }).then((r) => r.json()).catch(() => null),
  ]);
  if (Array.isArray(deploys)) lastDeploys = deploys;
  const byId = Object.fromEntries(lastDeploys.map((d) => [d.id, d]));
  const grid = document.getElementById("poolsGrid");
  if (!pools.length) {
    const none = !lastDeploys.some((d) => d.status === "healthy");
    grid.innerHTML = `<div class="card empty-card">
      <h3>No routers yet</h3>
      <p class="muted">${none ? "A router needs models that are running. Deploy one first, then a second, stronger one."
                              : "Put a cheap model and a strong one behind one name. Your code sends that name as the model."}</p>
      ${none ? `<button class="btn btn-primary" onclick="openWizard()">Deploy a model</button>`
             : `<button class="btn btn-primary" onclick="openPoolModal()">New router</button>`}</div>`;
    return;
  }
  grid.innerHTML = pools.map((p) => {
    const ids = p.model_ids || [];
    // a router needs two running members; green only when all of them are
    const live = ids.filter((m) => byId[m] && byId[m].status === "healthy").length;
    const state = live >= 2 && live === ids.length ? ["good", "Routing"]
      : live >= 2 ? ["busy", `${ids.length - live} down`]
      : ["bad", `Not routing · ${live} of ${ids.length} running`];
    const ladder = ids.map((m, i) => {
      const d = byId[m];
      const name = d ? escapeHtml(displayName(d)) : "removed";
      const off = !d || d.status !== "healthy";
      return `<span class="ladder-item ${off ? "off" : ""}"><small>${i === 0 ? "first" : i === ids.length - 1 ? "strongest" : "then"}</small>${name}</span>`;
    }).join('<span class="ladder-arrow"></span>');
    return `
      <div class="card pool-card">
        <div class="pool-top">
          <div><h3>${escapeHtml(p.name)}</h3><p class="muted small">${MODE_TEXT[p.mode || "escalation"] || escapeHtml(p.mode)} · call it as <code>model="${escapeHtml(p.name)}"</code></p></div>
          <span class="pill ${state[0]}"><span class="dot"></span>${state[1]}</span>
        </div>
        <div class="ladder">${ladder}</div>
        <div class="pool-actions">
          <button class="btn btn-sm" onclick="tryPool('${p.id}')">Try it</button>
          <button class="btn btn-sm" onclick="openPoolLog('${p.id}')">Routing log</button>
          <button class="btn btn-sm" onclick="editPool('${p.id}')">Edit</button>
          <button class="btn btn-sm btn-danger-ghost" onclick="deletePool('${p.id}')">Delete</button>
        </div>
      </div>`;
  }).join("");
}

async function tryPool(id) {
  go("/playground");
  await loadChat();
  const sel = document.getElementById("chatTarget");
  sel.value = "pool:" + id;
  chatTargetChanged();
}

let poolHealthyDeploys = [];
let editingPoolId = null;

/* A router's order is its configuration: first is the cheap model, last the
   one worth escalating to. Sort by the parameter count in the name. */
function paramsOf(model) {
  const m = /(\d+(?:\.\d+)?)\s*B(?![a-z])/i.exec(model.split("/").pop());
  return m ? parseFloat(m[1]) : Infinity;
}

function cheapestFirst(deploys) {
  return [...deploys].sort((a, b) => paramsOf(a.spec.model) - paramsOf(b.spec.model));
}

async function healthyForPool() {
  const deploys = await fetch(`${API}/deploys`, { headers: authHeaders() }).then((r) => r.json()).catch(() => lastDeploys);
  poolHealthyDeploys = deploys.filter((d) => d.status === "healthy");
  document.getElementById("p_judge").innerHTML = '<option value="">The first model</option>'
    + poolHealthyDeploys.map((d) => `<option value="${d.id}">${escapeHtml(displayName(d))}</option>`).join("");
  return poolHealthyDeploys;
}

async function openPoolModal() {
  editingPoolId = null;
  const healthy = await healthyForPool();
  if (!healthy.length) { toast("Deploy a model first"); return; }
  document.getElementById("poolTitle").textContent = "New router";
  document.getElementById("poolBtnSubmit").textContent = "Create router";
  document.getElementById("p_name").value = "";
  document.getElementById("p_mode").value = "escalation";
  const box = document.getElementById("p_models");
  box.innerHTML = "";
  const ladder = cheapestFirst(healthy);
  addPoolModel(ladder[0]?.id);
  addPoolModel(ladder.length > 1 ? ladder[ladder.length - 1].id : ladder[0]?.id);
  document.getElementById("poolModal").classList.remove("hidden");
}

async function editPool(poolId) {
  const pool = (await loadPools()).find((p) => p.id === poolId);
  if (!pool) { toast("Router not found"); return; }
  const healthy = await healthyForPool();
  if (!healthy.length) { toast("Deploy a model first"); return; }
  editingPoolId = poolId;
  document.getElementById("poolTitle").textContent = `Edit ${pool.name}`;
  document.getElementById("poolBtnSubmit").textContent = "Save";
  document.getElementById("p_name").value = pool.name || "";
  document.getElementById("p_mode").value = pool.mode || "escalation";
  document.getElementById("p_judge").value = pool.judge_id || "";
  const box = document.getElementById("p_models");
  box.innerHTML = "";
  for (const m of pool.model_ids || [pool.weak_id, pool.strong_id]) addPoolModel(m);
  document.getElementById("poolModal").classList.remove("hidden");
}

function addPoolModel(selectedId) {
  const opts = poolHealthyDeploys.map((d) =>
    `<option value="${d.id}" ${d.id === selectedId ? "selected" : ""}>${escapeHtml(displayName(d))}</option>`).join("");
  const div = document.createElement("div");
  div.className = "pool-model-row";
  div.innerHTML = `<span class="pm-num"></span><select class="input">${opts}</select>
    <button type="button" class="icon-btn" title="Remove" aria-label="Remove" onclick="this.parentElement.remove()">
      <svg viewBox="0 0 24 24"><path d="M6 6l12 12M18 6L6 18"/></svg></button>`;
  document.getElementById("p_models").appendChild(div);
}

function closePoolModal() {
  editingPoolId = null;
  document.getElementById("poolModal").classList.add("hidden");
}

async function createPool() {
  const name = document.getElementById("p_name").value.trim() || "default";
  const judge_id = document.getElementById("p_judge").value || null;
  const mode = document.getElementById("p_mode").value;
  const model_ids = [...document.querySelectorAll("#p_models select")].map((s) => s.value);
  if (model_ids.length < 2) { toast("A router needs at least 2 models"); return; }
  if (new Set(model_ids).size !== model_ids.length) { toast("The same model is in twice"); return; }
  const res = await fetch(editingPoolId ? `${API}/pools/${editingPoolId}` : `${API}/pools`, {
    method: editingPoolId ? "PUT" : "POST",
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify({ name, judge_id, mode, model_ids }),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) { toast(typeof data.detail === "string" ? data.detail : "Could not save the router"); return; }
  toast(editingPoolId ? "Router saved" : "Router created");
  closePoolModal();
  loadPoolsView();
}

async function deletePool(poolId) {
  const pool = (await loadPools()).find((p) => p.id === poolId);
  if (!confirm(`Delete the router "${pool ? pool.name : poolId.slice(0, 8)}"? The models keep running.`)) return;
  const res = await fetch(`${API}/pools/${poolId}`, { method: "DELETE", headers: authHeaders() });
  toast(res.ok ? "Router deleted" : "Could not delete the router");
  loadPoolsView();
}

let poolLogTimer = null;

async function openPoolLog(poolId) {
  const pool = (await loadPools()).find((p) => p.id === poolId);
  document.getElementById("logsTitle").textContent = `Routing log · ${pool ? pool.name : poolId.slice(0, 8)}`;
  document.getElementById("logsModal").classList.remove("hidden");
  if (poolLogTimer) clearInterval(poolLogTimer);
  poolLogTimer = setInterval(() => refreshPoolLog(poolId), 5000);
  await refreshPoolLog(poolId);
}

function closeLogs() {
  if (poolLogTimer) { clearInterval(poolLogTimer); poolLogTimer = null; }
  document.getElementById("logsModal").classList.add("hidden");
}

async function refreshPoolLog(poolId) {
  const el = document.getElementById("poolLogContent");
  try {
    const res = await fetch(`${API}/pools/${poolId}/log`, { headers: authHeaders() });
    const data = await res.json();
    if (!res.ok) { el.textContent = data.detail || "Could not load the log"; return; }
    if (!data.length) { el.textContent = "No messages routed yet."; return; }
    // the log stores deploy ids; a person wants the model name and the time
    const nameOf = Object.fromEntries(lastDeploys.map((d) => [d.id, displayName(d)]));
    const when = (iso) => new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
    el.textContent = data.map((e) =>
      `${when(e.created_at)}  ${e.decision.padEnd(10)} → ${nameOf[e.model_served] || e.model_served.slice(0, 12)}  ${e.tokens} tokens`
    ).join("\n");
  } catch {
    el.textContent = "Could not reach the server";
  }
}

/* ---- API keys ----
   One key for the whole account, like every other model provider. The
   plaintext exists only in this page, only right after it is minted. */
let newKey = "";

async function loadApiKeys() {
  const list = document.getElementById("keysList");
  document.getElementById("keysBaseUrl").textContent = publicBaseUrl();
  let keys = [];
  try {
    const res = await fetch(`${API}/api-keys`, { headers: authHeaders() });
    if (res.ok) keys = await res.json();
  } catch {
    list.innerHTML = `<p class="muted">Could not reach the server.</p>`;
    return;
  }
  if (!keys.length) {
    list.innerHTML = `<p class="muted">No keys yet. Create one to call your models from your code.</p>`;
    return;
  }
  list.innerHTML = `<div class="key-head"><span>Name</span><span>Key</span><span>Created</span><span>Last used</span><span></span></div>`
    + keys.map((k) => `
    <div class="key-row">
      <b>${escapeHtml(k.name)}</b>
      <code>${escapeHtml(k.display)}</code>
      <span class="muted">${shortDate(k.created_at)}</span>
      <span class="muted">${k.last_used_at ? timeAgo(k.last_used_at) : "never"}</span>
      <button class="btn btn-sm btn-danger-ghost" data-revoke="${k.id}" data-name="${escapeHtml(k.name)}">Revoke</button>
    </div>`).join("");
  list.querySelectorAll("[data-revoke]").forEach((b) => { b.onclick = () => revokeApiKey(b.dataset.revoke, b.dataset.name); });
}

async function createApiKey() {
  const input = document.getElementById("keyName");
  const res = await fetch(`${API}/api-keys`, {
    method: "POST",
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify({ name: input.value.trim() }),
  });
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    toast(body.detail || "Could not create the key");
    return;
  }
  newKey = (await res.json()).key;
  input.value = "";
  document.getElementById("keyRevealValue").textContent = newKey;
  document.getElementById("keyReveal").classList.remove("hidden");
  loadApiKeys();
}

async function copyNewKey() {
  try { await navigator.clipboard.writeText(newKey); toast("Key copied"); }
  catch { toast("Could not copy; select it by hand"); }
}

function dismissNewKey() {
  newKey = "";
  document.getElementById("keyRevealValue").textContent = "";
  document.getElementById("keyReveal").classList.add("hidden");
}

async function revokeApiKey(id, name) {
  if (!confirm(`Revoke "${name}"? Anything using it stops working immediately.`)) return;
  const res = await fetch(`${API}/api-keys/${id}`, { method: "DELETE", headers: authHeaders() });
  toast(res.ok ? "Key revoked" : "Could not revoke the key");
  loadApiKeys();
}

/* ---- settings ----
   What the machine already has. A rented pod is rarely empty, so the page
   shows what is there and only offers to fill a real gap. Installing vLLM is
   8 GB and minutes, so it never happens on its own. */
let runtimesTimer = null;

async function loadRuntimes() {
  const box = document.getElementById("runtimesList");
  let r;
  try {
    const res = await fetch(`${API}/meta/runtimes`, { headers: authHeaders() });
    if (!res.ok) throw new Error("no");
    r = await res.json();
  } catch {
    box.textContent = "Could not ask this machine what it has.";
    return;
  }
  const caps = await fetch(`${API}/meta/capabilities`, { headers: authHeaders() }).then((x) => x.json()).catch(() => ({}));
  const rows = [
    ["GPU", caps.gpu, caps.gpu ? `NVIDIA, driver ${r.driver || "?"}` : "No NVIDIA GPU"],
    ["Docker", caps.docker, caps.docker ? "Runs vLLM in its own image" : "Not installed"],
    ["vLLM", r.vllm.present, r.vllm.present ? `${r.vllm.version || "installed"} · ${r.vllm.where}` : `Not installed, about ${r.vllm.needs_gb} GB`],
    ["PyTorch", r.torch.present, r.torch.present ? `${r.torch.version} · CUDA ${r.torch.cuda || "none"}` : "Not installed"],
    ["llama.cpp", true, "Always available; SursumAI brings its own"],
  ];
  box.innerHTML = rows.map(([name, ok, detail]) => `
    <div class="spec-row"><span class="dot ${ok ? "dot-on" : ""}"></span><b>${name}</b><span class="muted">${escapeHtml(detail)}</span></div>`).join("")
    + runtimeAction(r, caps);
  const log = document.getElementById("runtimesLog");
  log.classList.toggle("hidden", !r.installing_vllm || !r.log);
  if (r.installing_vllm) {
    log.textContent = r.log || "";
    log.scrollTop = log.scrollHeight;
    if (!runtimesTimer) runtimesTimer = setInterval(() => { if (route.page === "settings") loadRuntimes(); }, 5000);
  } else if (runtimesTimer) {
    clearInterval(runtimesTimer);
    runtimesTimer = null;
  }
}

function runtimeAction(r, caps) {
  if (r.installing_vllm) {
    return `<div class="spec-act"><span class="orb" data-state="downloading"></span>
      Installing vLLM. It takes a few minutes; you can leave this page.</div>`;
  }
  if (r.vllm.present || caps.docker || !caps.gpu) return "";
  if (!r.vllm.can_install) {
    return `<div class="spec-act">Not enough free disk for vLLM (${r.free_disk_gb} GB free, it needs about ${r.vllm.needs_gb + 2} GB).</div>`;
  }
  return `<div class="spec-act">
    <button class="btn btn-sm" onclick="installVllm(this)">Install vLLM</button>
    <span class="muted">About ${r.vllm.needs_gb} GB and a few minutes, in its own folder. llama.cpp works today with no install.</span>
  </div>`;
}

async function installVllm(btn) {
  btn.disabled = true;
  btn.textContent = "Starting…";
  try {
    const res = await fetch(`${API}/meta/runtimes/vllm`, { method: "POST", headers: authHeaders() });
    if (!res.ok) { toast((await res.json()).detail || "Could not start"); btn.disabled = false; return; }
  } catch {
    toast("Could not reach the server");
    btn.disabled = false;
    return;
  }
  loadRuntimes();
}

async function loadSettings() {
  loadRuntimes();
  renderAccount();
  try {
    const d = await (await fetch(`${API}/meta/update`)).json();
    document.getElementById("settingsVersion").textContent = d.current ? `SursumAI v${d.current}` : "";
  } catch { /* the version is a nicety */ }
}

async function uninstallApp() {
  const input = document.getElementById("uninstallPassword");
  const btn = document.getElementById("uninstallBtn");
  if (!input.value) { input.focus(); return; }
  btn.disabled = true;
  btn.textContent = "Uninstalling…";
  const fail = (msg) => { toast(msg); btn.disabled = false; btn.textContent = "Uninstall"; };
  try {
    const res = await fetch(`${API}/meta/uninstall`, {
      method: "POST", headers: { ...authHeaders(), "Content-Type": "application/json" },
      body: JSON.stringify({ password: input.value }),
    });
    const d = await res.json().catch(() => ({}));
    if (!res.ok) { fail(d.detail === "wrong password" ? "Wrong password" : (d.detail || "Could not uninstall")); return; }
  } catch {
    fail("Could not reach the server");
    return;
  }
  try { localStorage.removeItem(TOKEN_KEY); } catch {}
  document.body.innerHTML = `<div class="uninstalled"><h1>SursumAI was removed</h1>
    <p>Everything is gone from this computer. You can close this tab.</p>
    <p class="muted">To install it again, run the install command from the SursumAI site.</p></div>`;
}
