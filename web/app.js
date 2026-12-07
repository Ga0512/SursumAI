const API = "/api";

/* The URL a program outside this page should use. API is relative — fine for
   the browser, which goes through the web server's proxy, but a snippet with
   base_url="/api/v1" fails the moment someone pastes it into Python. Clients
   talk to the central directly, on the same host the UI was opened on. */
/* The URL people copy into their own code: absolute, and on the central's port.
   The port is 8001 unless whoever runs this chose another one, which is why it
   is asked for instead of written here. */
let centralPort = 8001;

function publicBaseUrl() {
  return `${location.protocol}//${location.hostname}:${centralPort}/v1`;
}

async function loadConfig() {
  try {
    const res = await fetch(`${API}/meta/config`);
    if (res.ok) centralPort = (await res.json()).central_port || centralPort;
  } catch { /* the default is right for everyone who did not change it */ }
}

let selectedTarget = "local";
let selectedRuntime = "vllm";
let creating = false;

/* ---- auth ---- */
const TOKEN_KEY = "sg_token";
let authMode = "login";
let authSubmitting = false;
let dashTimer = null;

function getToken() {
  return localStorage.getItem(TOKEN_KEY);
}

function authHeaders() {
  const t = getToken();
  return t ? { Authorization: `Bearer ${t}` } : {};
}

function setSession(data) {
  localStorage.setItem(TOKEN_KEY, data.token);
  const u = document.getElementById("userName");
  u.textContent = data.user.name || data.user.email;
  u.classList.remove("hidden");
}

function clearSession() {
  if (dashTimer) clearInterval(dashTimer);
  dashTimer = null;
  lastDeployRefresh = null;
  localStorage.removeItem(TOKEN_KEY);
  const u = document.getElementById("userName");
  u.classList.add("hidden");
}

function toggleAuth() {
  if (authSubmitting) return;
  authMode = authMode === "login" ? "register" : "login";
  document.getElementById("authTitle").textContent =
    authMode === "register" ? "Create your account" : "Welcome back";
  document.getElementById("authSub").textContent =
    authMode === "register"
      ? "Create a local account to deploy and manage your models."
      : "Sign in to your model workspace.";
  document.getElementById("auth_password").autocomplete =
    authMode === "register" ? "new-password" : "current-password";
  document.getElementById("authBtn").textContent =
    authMode === "register" ? "Create account" : "Sign in";
  document.getElementById("authToggle").textContent =
    authMode === "register" ? "Back to sign in" : "Create account";
}

async function submitAuth() {
  if (authSubmitting) return;
  const email = document.getElementById("auth_email").value.trim();
  const password = document.getElementById("auth_password").value;
  if (!email || !password) { toast("Email and password required"); return; }
  const url = authMode === "register" ? `${API}/auth/register` : `${API}/auth/login`;
  const btn = document.getElementById("authBtn");
  const toggle = document.getElementById("authToggle");
  authSubmitting = true;
  btn.disabled = true;
  toggle.disabled = true;
  btn.textContent = authMode === "register" ? "Creating account..." : "Signing in...";
  try {
    const res = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ email, password }),
    });
    const data = await res.json();
    if (!res.ok) {
      toast(typeof data.detail === "string" ? data.detail : "Check your email and password and try again.");
      return;
    }
    setSession(data);
    document.getElementById("auth_password").value = "";
    switchDash("deploys");
    showView("dashboard");
    loadDeploys();
    checkUpdate();
    loadAccount();
    if (!dashTimer) dashTimer = setInterval(loadDeploys, 5000);
  } catch {
    toast("Could not connect to SursumAI. Check that it is running and try again.");
  } finally {
    authSubmitting = false;
    btn.disabled = false;
    toggle.disabled = false;
    btn.textContent = authMode === "register" ? "Create account" : "Sign in";
  }
}

function logout() {
  fetch(`${API}/auth/logout`, { method: "POST", headers: authHeaders() }).catch(() => {});
  clearSession();
  showView("login");
  document.getElementById("auth_email").value = "";
  document.getElementById("auth_password").value = "";
  authMode = "register";
  toggleAuth();
}

/* ---- update check ---- */
async function checkUpdate() {
  try {
    const res = await fetch(`${API}/meta/update`);
    if (!res.ok) return;
    const data = await res.json();
    const banner = document.getElementById("updateBanner");
    if (data.update_available) {
      document.getElementById("updateBannerText").textContent =
        `A new version is available: ${data.current} → ${data.latest}`;
      banner.classList.remove("hidden");
    } else {
      banner.classList.add("hidden");
    }
  } catch {}
}

async function applyUpdate() {
  const btn = document.querySelector(".update-btn");
  btn.disabled = true;
  btn.textContent = "Updating…";
  try {
    const res = await fetch(`${API}/meta/update`, { method: "POST", headers: authHeaders() });
    if (!res.ok) { toast("Update failed to start"); btn.disabled = false; btn.textContent = "Update now"; return; }
    toast("Updating… SursumAI will restart in a few minutes. Refresh when it's back.");
    document.getElementById("updateBannerText").textContent = "Updating… reload the page when SursumAI is back up.";
  } catch {
    toast("Could not reach server");
    btn.disabled = false;
    btn.textContent = "Update now";
  }
}

function restoreSession() {
  loadConfig();          // which port the copied URL should name
  // Whoever opens localhost already installed SursumAI, so there is nothing
  // to sell them: no token means the login form, and a stored session shows
  // the dashboard at once instead of flashing the form while /auth/me answers.
  if (!getToken()) { showView("login"); return; }
  showView("dashboard");
  fetch(`${API}/auth/me`, { headers: authHeaders() })
    .then((r) => (r.ok ? r.json() : null))
    .then((user) => {
      if (!user) { clearSession(); showView("login"); return; }
      const u = document.getElementById("userName");
      u.textContent = user.name || user.email;
      u.classList.remove("hidden");
      showView("dashboard");
      loadDeploys();
      checkUpdate();
      loadAccount();
      if (!dashTimer) dashTimer = setInterval(loadDeploys, 5000);
    })
    .catch(() => {});
}

const VIEWS = ["login", "dashboard"];
function showView(name) {
  VIEWS.forEach((v) => document.getElementById(v).classList.toggle("hidden", v !== name));
}

function toast(msg) {
  const t = document.getElementById("toast");
  t.textContent = msg;
  t.classList.add("show");
  setTimeout(() => t.classList.remove("show"), 2500);
}

/* ---- model provider picker (Bedrock-style) ---- */
const PROVIDERS = {
  qwen: {
    name: "Qwen",
    models: [
      { id: "Qwen/Qwen3.6-35B-A3B", tag: "Flagship · 2026", runtime: "vllm" },
      { id: "Qwen/Qwen3.6-27B", tag: "Dense · 2026", runtime: "vllm" },
      { id: "Qwen/Qwen3.5-397B-A17B", tag: "Huge MoE · 2026", runtime: "vllm" },
      { id: "Qwen/Qwen3-VL-32B-Instruct", tag: "Vision · 2025", runtime: "vllm" },
      { id: "Qwen/Qwen3-VL-8B-Instruct", tag: "Vision · 2025", runtime: "vllm" },
      { id: "Qwen/Qwen3-4B", tag: "Light · 2025", runtime: "vllm" },
      { id: "Qwen/Qwen3-30B-A3B-GGUF", tag: "MoE · GGUF", runtime: "llama" },
      { id: "Qwen/Qwen3-8B-GGUF", tag: "8B · GGUF", runtime: "llama" },
      { id: "Qwen/Qwen3-VL-8B-Instruct-GGUF", tag: "Vision · GGUF", runtime: "llama" },
      { id: "Qwen/Qwen3-4B-GGUF", tag: "4B · GGUF", runtime: "llama" },
      { id: "Qwen/Qwen3-1.7B-GGUF", tag: "1.7B · GGUF", runtime: "llama" },
      { id: "Qwen/Qwen3-0.6B-GGUF", tag: "0.6B · GGUF", runtime: "llama" },
    ],
  },
  kimi: {
    name: "Kimi",
    models: [
      { id: "moonshotai/Kimi-K3", tag: "Latest · 2026", runtime: "vllm" },
      { id: "moonshotai/Kimi-K2.6", tag: "Agentic · 2026", runtime: "vllm" },
      { id: "moonshotai/Kimi-K2.5", tag: "Multimodal · 2026", runtime: "vllm" },
      { id: "moonshotai/Kimi-VL-A3B-Thinking", tag: "Vision · 2026", runtime: "vllm" },
      { id: "unsloth/Kimi-K2-Instruct-GGUF", tag: "K2 · GGUF", runtime: "llama" },
    ],
  },
  deepseek: {
    name: "DeepSeek",
    models: [
      { id: "deepseek-ai/DeepSeek-V4-Flash", tag: "Flagship · 2026", runtime: "vllm" },
      { id: "deepseek-ai/DeepSeek-V4-Pro", tag: "Pro · 2026", runtime: "vllm" },
      { id: "deepseek-ai/DeepSeek-V4-Flash-0731", tag: "Newest · 2026", runtime: "vllm" },
      { id: "deepseek-ai/DeepSeek-V3.2", tag: "Prev gen", runtime: "vllm" },
      { id: "unsloth/DeepSeek-R1-Distill-Llama-8B-GGUF", tag: "R1 · 8B · GGUF", runtime: "llama" },
      { id: "unsloth/DeepSeek-R1-Distill-Qwen-1.5B-GGUF", tag: "R1 · 1.5B · GGUF", runtime: "llama" },
    ],
  },
  llama: {
    name: "Muse-Glimmer",
    models: [
      { id: "meta-models/Muse-Glimmer-30B", tag: "Muse · 2026", runtime: "vllm" },
      { id: "meta-models/Muse-Glimmer-30B-GGUF", tag: "Muse · GGUF", runtime: "llama" },
    ],
  },
  mistral: {
    name: "Mistral",
    models: [
      { id: "mistralai/Mistral-Small-4-119B-2603", tag: "Flagship · 2026", runtime: "vllm" },
      { id: "mistralai/Mistral-Medium-3.5-128B", tag: "Medium · 2026", runtime: "vllm" },
      { id: "mistralai/Mistral-Large-3-675B-Instruct-2512", tag: "Large · 2025", runtime: "vllm" },
      { id: "unsloth/Mistral-Small-24B-Instruct-2501-GGUF", tag: "Small · 24B · GGUF", runtime: "llama" },
    ],
  },
  bonsai: {
    name: "Bonsai",
    models: [
      { id: "prism-ml/Bonsai-8B-gguf", tag: "1-bit · 1.15GB · 2026", runtime: "llama" },
      { id: "prism-ml/Bonsai-4B-gguf", tag: "1-bit · 0.57GB · 2026", runtime: "llama" },
      { id: "prism-ml/Bonsai-1.7B-gguf", tag: "1-bit · 0.24GB · 2026", runtime: "llama" },
      { id: "prism-ml/Bonsai-27B-gguf", tag: "1-bit · 3.9GB · 2026", runtime: "llama" },
    ],
  },
};

function pickProvider(key) {
  const box = document.getElementById("provider_models");
  const list = document.getElementById("provider_models_list");
  const input = document.getElementById("f_model");
  const prevModel = input.value;
  document.querySelectorAll(".provider").forEach((p) => p.classList.toggle("active", p.dataset.provider === key));

  if (key === "custom") {
    box.classList.add("hidden");
    input.classList.remove("hidden");
    input.value = "";
    input.focus();
    document.getElementById("f_model_hint").textContent = "Paste your finetuned / huggingface model id.";
    return;
  }

  const p = PROVIDERS[key];
  const models = p.models.filter((m) => !m.runtime || m.runtime === selectedRuntime);
  const keep = models.some((m) => m.id === prevModel) ? prevModel : (models.length ? models[0].id : "");
  box.classList.remove("hidden");
  input.classList.add("hidden");
  input.value = "";
  list.innerHTML = models.map((m) => `
    <div class="model-static ${m.id === keep ? "selected" : ""}" data-model="${m.id}" data-runtime="${m.runtime || ""}">
      <span class="pmd">${m.id}</span>
      <span class="pmd-side">
        <span class="pmd-tag">${m.tag}</span>
        <span class="pmd-check">✓</span>
      </span>
    </div>`).join("");
  list.querySelectorAll(".model-static").forEach((el) => {
    el.addEventListener("click", () => {
      list.querySelectorAll(".model-static").forEach((x) => x.classList.remove("selected"));
      el.classList.add("selected");
      const prev = input.value;
      input.value = el.dataset.model;
      if (el.dataset.runtime && el.dataset.runtime !== selectedRuntime) setRuntimeForModel(el.dataset.runtime);
      applyFit(prev);
    });
  });
  input.value = keep;
  if (keep) {
    document.getElementById("f_model_hint").textContent = `${p.name}: select a model to deploy.`;
  } else {
    input.value = "";
    document.getElementById("f_model_hint").textContent = `${p.name} has no models for ${selectedRuntime.toUpperCase()} runtime.`;
  }
}

function pickerProvidersForRuntime() {
  const buttons = document.querySelectorAll(".provider");
  for (const b of buttons) {
    const key = b.dataset.provider;
    if (key === "custom") continue;
    const p = PROVIDERS[key];
    const has = p && p.models.some((m) => !m.runtime || m.runtime === selectedRuntime);
    b.classList.toggle("hidden", !has);
  }
}

/* The agent to ask about hardware and model fit. This machine's here; the
   Pro module points them at the machine chosen in its "Where to run". */
function capsUrl() { return `${API}/meta/capabilities`; }
function fitUrl(model) {
  return `${API}/meta/model_fit?model=${encodeURIComponent(model)}&runtime=${selectedRuntime}`;
}
function onDeployModalOpen() {}

function setRuntime(r) {
  selectedRuntime = r;
  setTimeout(refreshQuants);
  syncTuning();
  document.querySelectorAll(".runtime-card").forEach((b) => {
    b.classList.toggle("active", b.dataset.runtime === r);
  });
  pickerProvidersForRuntime();
  const active = document.querySelector(".provider.active");
  let key = active ? active.dataset.provider : "qwen";
  const p = PROVIDERS[key];
  const compatible = p && p.models.some((m) => !m.runtime || m.runtime === r);
  if (key === "custom" || !compatible) {
    const first = document.querySelector(".provider:not(.hidden):not([data-provider=custom])");
    key = first ? first.dataset.provider : "custom";
  }
  if (key !== "custom") pickProvider(key);
}

function setRuntimeForModel(r) {
  setRuntime(r);
  const note = document.getElementById("runtimeNote");
  if (r === "llama") {
    note.textContent = "GGUF model: using llama-server (runs on any machine).";
  } else {
    note.textContent = "Safetensors model: using vLLM for best performance.";
  }
}

/* ---- modal ---- */
let editingId = null;

async function openModal() {
  editingId = null;
  document.getElementById("modalTitle").textContent = "New deployment";
  document.getElementById("deployBtn").textContent = "Deploy";
  document.getElementById("f_model").value = "";
  document.getElementById("f_hf_token").value = "";
  document.getElementById("f_gpus").value = 1;
  document.getElementById("f_mem").value = 0.5;
  document.getElementById("f_len").value = 300;
  document.getElementById("f_tokens").value = 2048;
  document.getElementById("f_temp").value = 0;
  document.getElementById("f_port").value = "";
  fillTuning(null);
  document.getElementById("provider_models").classList.add("hidden");
  document.getElementById("f_model").classList.add("hidden");
  document.getElementById("modal").classList.remove("hidden");
  if (!editingId) pickProvider("qwen");
  onDeployModalOpen();
  await recommendRuntime();
}

async function recommendRuntime() {
  const note = document.getElementById("runtimeNote");
  try {
    const res = await fetch(capsUrl(), { headers: authHeaders() });
    const caps = await res.json();
    const rec = caps.recommended_runtime || "llama";
    setRuntime(rec);
    // vLLM only ever runs as a container. On a machine without Docker — a
    // RunPod pod is itself a container — picking it used to be allowed and
    // then failed in the preflight: the app knew and let you do it anyway.
    // vLLM runs in a container OR straight from an installed package; only
    // when neither is there is it out of reach
    lockRuntime(caps.docker === false && caps.vllm === false
      ? "vLLM needs Docker or the vllm package, and this machine has neither. "
        + "llama.cpp uses the same GPU without either."
      : "");
    if (rec === "vllm") {
      note.textContent = "NVIDIA GPU detected: using vLLM for best performance.";
    } else if (caps.gpu && !caps.docker && caps.vllm) {
      note.textContent = "NVIDIA GPU and vLLM already installed here: running it without Docker.";
    } else if (caps.gpu && !caps.docker) {
      note.textContent = "NVIDIA GPU found, but no Docker on this machine: using llama.cpp, "
                       + "which runs on the GPU without a container.";
    } else {
      note.textContent = "No NVIDIA GPU detected: using llama-server (works on any machine).";
    }
  } catch {
    setRuntime("llama");
    lockRuntime("");
    note.textContent = "Could not detect your machine: using llama-server.";
  }
}

/* Grey out vLLM with the reason, or give it back when `why` is empty. */
function lockRuntime(why) {
  const card = document.querySelector('.runtime-card[data-runtime="vllm"]');
  if (!card) return;
  card.classList.toggle("disabled", Boolean(why));
  card.disabled = Boolean(why);
  card.title = why;
  let hint = card.querySelector(".rwhy");
  if (why && !hint) {
    hint = document.createElement("span");
    hint.className = "rwhy";
    card.appendChild(hint);
  }
  if (hint) hint.textContent = why;
  if (why && selectedRuntime === "vllm") setRuntime("llama");
}

function closeModal() {
  editingId = null;
  document.getElementById("modal").classList.add("hidden");
  document.getElementById("progress").classList.add("hidden");
  document.getElementById("deployBtn").disabled = false;
}

async function openRedeploy(id) {
  const res = await fetch(`${API}/deploys/${id}`, { headers: authHeaders() });
  const d = await res.json();
  if (!res.ok) { toast(d.detail || "Failed to load deploy"); return; }
  editingId = id;
  document.getElementById("modalTitle").textContent = "Redeploy deployment";
  document.getElementById("deployBtn").textContent = "Redeploy";
  const s = d.spec;
  setModelField(s.model);
  onDeployModalOpen();
  setRuntime(s.runtime || "vllm");
  document.getElementById("f_gpus").value = s.gpus || 1;
  document.getElementById("f_mem").value = s.gpu_memory_utilization || 0.5;
  document.getElementById("f_len").value = s.max_model_len || 300;
  document.getElementById("f_tokens").value = s.max_tokens || 2048;
  document.getElementById("f_temp").value = s.temperature ?? 0;
  document.getElementById("f_port").value = s.port ?? "";
  document.getElementById("f_hf_token").value = "";
  fillTuning(s);
  document.getElementById("modal").classList.remove("hidden");
}

async function applyFit(prevModel) {
  const input = document.getElementById("f_model");
  refreshQuants();
  const model = modelWithQuant();
  if (!model || model === prevModel) return;
  const hint = document.getElementById("f_model_hint");
  try {
    const res = await fetch(fitUrl(model), { headers: authHeaders() });
    const fit = await res.json();
    if (!fit.ok || fit.fits === false) {
      hint.textContent = fit.message || "Selected model: customize configuration below if you like.";
      return;
    }
    if (!fit.suggest) { hint.textContent = "Selected model: customize configuration below if you like."; return; }
    document.getElementById("f_mem").value = fit.suggest.gpu_memory_utilization;
    document.getElementById("f_len").value = fit.suggest.max_model_len;
    const gb = (fit.weights_mb / 1024).toFixed(1);
    hint.textContent = `${model} needs ~${gb}GB VRAM for weights; suggested config below is editable.`;
  } catch {
    hint.textContent = "Selected model: customize configuration below if you like.";
  }
}

function setModelField(model) {
  const input = document.getElementById("f_model");
  const prev = input.value;
  for (const [key, p] of Object.entries(PROVIDERS)) {
    const m = p.models.find((m) => m.id === model);
    if (m) {
      if (m.runtime && m.runtime !== selectedRuntime) {
        setRuntime(m.runtime);
      }
      pickProvider(key);
      input.value = model;
      document.querySelectorAll(".model-static").forEach((el) => {
        el.classList.toggle("selected", el.dataset.model === model);
      });
      applyFit(prev);
      return;
    }
  }
  pickProvider("custom");
  input.value = model;
  applyFit(prev);
}

/* ---- quantization: which GGUF file of the repo, as `org/name:Q4_K_S` ----
   llama.cpp's own naming. The list comes straight from Hugging Face; "Auto"
   leaves the choice to the agent, which prefers the same order as below. */
const DEFAULT_QUANTS = ["Q4_K_M", "Q5_K_M", "Q6_K", "Q8_0", "Q4_0", "Q1_0"];
let quantRepo = null;

const SPLIT_RE = /-(\d{5})-of-(\d{5})\.gguf$/i;

function ggufQuant(file) {
  const name = file.split("/").pop();
  const stem = SPLIT_RE.test(name) ? name.replace(SPLIT_RE, "") : name.replace(/\.gguf$/i, "");
  const m = stem.match(/((?:UD-)?(?:I?Q\d[A-Z0-9_]*|BF16|F16|F32))$/i);
  return m ? m[1] : null;
}

/* The models a GGUF repo offers, the way the agent reads it
   (agent/executor_llama.py, gguf_sets): a single file, or every part of a
   split one with the sizes added up — big models are published split, and
   leaving those out left a repo offering only its small MTP heads. The vision
   encoder (mmproj) and the MTP heads are not models on their own. */
function ggufModels(siblings) {
  const groups = new Map();
  for (const f of siblings) {
    const path = f.rfilename || "";
    const low = path.toLowerCase();
    const folders = low.split("/").slice(0, -1);
    if (!low.endsWith(".gguf") || low.includes("mmproj") || folders.includes("mtp")
        || low.split("/").pop().startsWith("mtp-")) continue;
    const m = SPLIT_RE.exec(path);
    const key = m ? `split:${path.slice(0, m.index)}:${m[2]}` : `single:${path}`;
    if (!groups.has(key)) groups.set(key, { total: m ? Number(m[2]) : 1, parts: new Map(), first: null });
    const g = groups.get(key);
    g.parts.set(m ? Number(m[1]) : 1, f.size || 0);
    if (!m || Number(m[1]) === 1) g.first = path;
  }
  const out = [];
  for (const g of groups.values()) {
    const complete = g.parts.size === g.total
      && [...g.parts.keys()].every((n) => n >= 1 && n <= g.total);
    if (!complete || !g.first) continue;
    const q = ggufQuant(g.first);
    if (q) out.push({ q, file: g.first, size: [...g.parts.values()].reduce((a, b) => a + b, 0) });
  }
  return out;
}

function modelWithQuant() {
  const repo = document.getElementById("f_model").value.trim().split(":")[0];
  const row = document.getElementById("quant_row");
  const quant = row.classList.contains("hidden") ? "" : document.getElementById("f_quant").value;
  return repo && quant ? `${repo}:${quant}` : repo;
}

async function refreshQuants() {
  const input = document.getElementById("f_model");
  const row = document.getElementById("quant_row");
  const select = document.getElementById("f_quant");
  const [repo, wanted] = input.value.trim().split(":");
  if (selectedRuntime === "vllm") { row.classList.add("hidden"); quantRepo = null; showVllmQuant(repo); return; }
  if (selectedRuntime !== "llama" || !/^[\w.-]+\/[\w.-]+$/.test(repo || "")) {
    row.classList.add("hidden"); quantRepo = null; return;
  }
  if (repo === quantRepo) { if (wanted) select.value = wanted; return; }
  quantRepo = repo;
  row.classList.add("hidden");                // the old repo's list is not this one's
  let files = [];
  try {
    const res = await fetch(`https://huggingface.co/api/models/${repo}?blobs=true`);
    if (res.ok) files = (await res.json()).siblings || [];
  } catch { /* offline or private: Auto still works */ }
  if (quantRepo !== repo) return;             // the user moved on meanwhile
  const models = ggufModels(files);
  if (!models.length) { row.classList.add("hidden"); return; }
  // the same rule the agent applies with no quantization given (_pick_gguf):
  // the first preferred one by file name, in repo order — so "Auto" names
  // what will really be downloaded (UD-Q4_K_M counts as a Q4_K_M)
  const auto = DEFAULT_QUANTS.map((d) => models.find((x) => x.file.includes(d)))
    .find(Boolean) || models[0];
  // one entry per quantization: the agent takes the shortest file name of a
  // quantization, and a repo can carry one twice (a folder and the root)
  const byQuant = new Map();
  for (const x of models) {
    const seen = byQuant.get(x.q.toLowerCase());
    if (!seen || x.file.length < seen.file.length) byQuant.set(x.q.toLowerCase(), x);
  }
  const quants = [...byQuant.values()].sort((a, b) => a.size - b.size);
  const gb = (n) => n ? ` · ${(n / 2 ** 30).toFixed(1)} GB` : "";
  select.innerHTML = `<option value="">Auto — ${escapeHtml(auto.q)}${gb(auto.size)}</option>` +
    quants.map((x) => `<option value="${escapeHtml(x.q)}">${escapeHtml(x.q)}${gb(x.size)}</option>`).join("");
  select.value = wanted && quants.some((x) => x.q === wanted) ? wanted : "";
  row.classList.remove("hidden");
}

/* On vLLM there is nothing to choose: a model is quantized by whoever published
   it, and vLLM reads that from the repository. Offering AWQ for a repo that has
   full weights only produced a container that died with "Cannot find the config
   file for awq" — so this field now reports instead of asking. */
async function showVllmQuant(repo) {
  const select = document.getElementById("f_quantization");
  const hint = document.getElementById("f_quantization_hint");
  const publishedAs = (q) => {
    select.innerHTML = `<option value="">${escapeHtml(q.toUpperCase())}</option>`;
    hint.textContent = `This repository is published quantized in ${q.toUpperCase()}, `
                     + "and vLLM loads it that way on its own.";
  };
  if (!/^[\w.-]+\/[\w.-]+$/.test(repo || "")) {
    select.innerHTML = '<option value="">—</option>';
    hint.textContent = "Pick a model first.";
    return;
  }
  select.innerHTML = '<option value="">Reading the model…</option>';
  try {
    const res = await fetch(`https://huggingface.co/api/models/${repo}`);
    if (!res.ok) throw new Error("not found");
    const info = await res.json();
    const q = ((info.config || {}).quantization_config || {}).quant_method;
    if (q) publishedAs(q);
    else {
      select.innerHTML = '<option value="">Full weights</option>';
      hint.textContent = "This model is not quantized. To run a quantized one, "
                       + "pick a repository that was published that way (its name usually ends in AWQ or GPTQ).";
    }
  } catch {
    // offline, or a private repo: say so instead of guessing
    select.innerHTML = '<option value="">Whatever the model says</option>';
    hint.textContent = "Could not read the repository; vLLM will use what it finds in the model.";
  }
}

/* A Hugging Face link pasted as is: the repo, and the quantization of the
   file when the link points at one. */
function fromHfLink(text) {
  const m = text.trim().match(/huggingface\.co\/([\w.-]+\/[\w.-]+)(?:\/(?:blob|resolve)\/[^/]+\/(.+\.gguf))?/i);
  if (!m) return text.trim();
  const q = m[2] ? ggufQuant(m[2]) : null;
  return q ? `${m[1]}:${q}` : m[1];
}

document.getElementById("f_model").addEventListener("change", (e) => {
  e.target.value = fromHfLink(e.target.value);
  // a link to one file of a GGUF repo only makes sense on llama.cpp
  if (e.target.value.includes(":") && selectedRuntime !== "llama") setRuntime("llama");
  applyFit("");
});
document.getElementById("f_quant").addEventListener("change", () => applyFit(""));

/* ---- dashboard ---- */
const STATUS_LABEL = {
  pending: "Pending", checking: "Checking", provisioning: "Provisioning",
  healthy: "Healthy", failed: "Failed",
  destroying: "Destroying", redeploying: "Redeploying",
};

let loadingDeploys = false;
let lastDeployRefresh = null;

async function loadDeploys() {
  if (loadingDeploys || !getToken()) return;
  loadingDeploys = true;
  const sessionToken = getToken();
  const notice = document.getElementById("deployConnection");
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
    // A response belonging to a signed-out session must not redraw its data.
    if (getToken() !== sessionToken) return;
    render(deploys);
    lastDeployRefresh = new Date();
    if (notice) notice.classList.add("hidden");
    const freshness = document.getElementById("deployFreshness");
    if (freshness) freshness.textContent = "Updated just now - refreshes automatically";
  } catch {
    if (getToken() !== sessionToken) return;
    if (notice) {
      notice.textContent = lastDeployRefresh
        ? "Connection interrupted. Showing the last update from " + lastDeployRefresh.toLocaleTimeString() + ". Retrying automatically."
        : "We could not load your models. Check that SursumAI is running. Retrying automatically.";
      notice.classList.remove("hidden");
    }
    const freshness = document.getElementById("deployFreshness");
    if (freshness) freshness.textContent = "Waiting for connection";
  } finally {
    loadingDeploys = false;
  }
}

function render(deploys) {
  const grid = document.getElementById("sursumaiGrid");
  const counts = {
    summaryTotal: deploys.length,
    summaryReady: deploys.filter((d) => d.status === "healthy").length,
    summaryStarting: deploys.filter((d) => ["pending", "checking", "provisioning", "redeploying"].includes(d.status)).length,
    summaryFailed: deploys.filter((d) => d.status === "failed").length,
  };
  for (const [id, value] of Object.entries(counts)) {
    const node = document.getElementById(id);
    if (node) node.textContent = value;
  }
  if (!deploys.length) {
    grid.innerHTML = `
      <div class="empty glass">
        <span class="empty-symbol" aria-hidden="true">+</span>
        <h3>Your first model starts here</h3>
        <p>Choose a model and we will check your machine, download the files and bring it online.</p>
        <button class="btn btn-primary" onclick="openModal()">Deploy your first model</button>
        <div class="getting-started">
          <div><b>01</b><span>Deploy a model<small>We prepare the runtime for your machine.</small></span></div>
          <div><b>02</b><span>Try it in Playground<small>Send a message and check the response.</small></span></div>
          <div><b>03</b><span>Connect your application<small>Create an API key and copy your example.</small></span></div>
        </div>
      </div>`;
    return;
  }
  grid.innerHTML = deploys.map(cardHTML).join("");
}

/* "1 GPU" is a count of NVIDIA cards for vLLM's --tensor-parallel-size. For
   llama.cpp the number is never used -- only whether it is zero -- so the card
   claimed "llama . 1 GPU" on a MacBook, where there is no NVIDIA GPU at all
   and the work runs on Metal. Say it only where it means something. */
function gpuLabel(spec) {
  if ((spec.runtime || "vllm") !== "vllm") return "";
  return ` · ${spec.gpus} GPU${spec.gpus > 1 ? "s" : ""}`;
}

function cardHTML(d) {
  const status = d.status;
  const where = deployWhere(d);
  const meta = `${d.spec.runtime || "vllm"}${where ? " · " + escapeHtml(where) : ""}${gpuLabel(d.spec)}`;
  const url = publicBaseUrl();
  // errors can carry text from ssh or an installer on another machine
  const err = d.error ? `<div class="meta" style="color:var(--red)">${escapeHtml(d.error)}</div>` : "";
  const stageLabel = deployStageLabel(d);
  const stage = stageLabel ? `<div class="meta">${stageLabel}</div>` : "";
  // The preflight checklist explains a deploy that is coming up or that
  // failed. Once it is healthy, seven green ticks on every card are noise —
  // they stay one click away, in Details.
  const showChecks = status !== "healthy" && d.preflight && d.preflight.length;
  const checks = showChecks ? `
    <div class="preflight">
      ${d.preflight.map((c) => `
        <span class="preflight-item ${c.ok ? "ok" : "bad"}">
          ${c.ok ? "&#10003;" : "!"} ${escapeHtml(c.name)}: ${escapeHtml(c.detail)}
        </span>`).join("")}
    </div>` : "";
  const m = d.metrics;
  // llama.cpp does not export request counts or KV usage; a 0 there reads as
  // "nothing happened", so show the same dash as for TTFT
  // llama.cpp does not export request counts, TTFT, per-token latency or KV
  // usage. Four tiles of dashes on every llama card was noise, so they are
  // left out there and kept for vLLM, which fills them.
  const onLlama = m && m.runtime === "llama";
  const tiles = m ? [
    ["Output", fmtTokens(m.generation_tokens), true],
    ["Input", fmtTokens(m.prompt_tokens), true],
    ["Output/s", m.generation_tokens_per_s ?? "—", true],
    ["Requests", m.requests, false],
    ["TTFT", m.ttft_avg_ms ? m.ttft_avg_ms + "ms" : "—", false],
    ["Token/s", m.output_token_avg_ms ? Math.round(1000 / m.output_token_avg_ms) + "/s" : "—", false],
    ["KV cache", (m.kv_cache_usage_perc ?? 0) + "%", false],
    ["Queue", `${m.num_running} / ${m.num_waiting}`, true],
  ].filter(([, , llama]) => llama || !onLlama) : [];
  const metrics = m && status === "healthy" ? `
    <div class="metrics-grid">
      ${tiles.map(([k, v]) => `<div class="metric"><span>${k}</span><b>${v}</b></div>`).join("")}
    </div>
    <div class="spark-row">
      <span class="spark-label">Output tokens / s</span>
      ${sparkSVG(d.spark)}
    </div>` : "";
  return `
    <div class="deploy-card glass" onclick="openDetail('${d.id}')">
      <div class="row">
        <span class="model">${escapeHtml(displayName(d))}</span>
        <span class="status ${status}"><span class="dot"></span>${STATUS_LABEL[status] || status}</span>
      </div>
      <div class="meta">${meta}</div>
      <div class="row">
        <code class="url">${escapeHtml(url)}</code>
        <button class="btn btn-ghost" onclick="event.stopPropagation();copyUrl(publicBaseUrl())" aria-label="Copy API base URL">Copy API URL</button>
      </div>
      ${err}
      ${stage}
      ${checks}
      ${metrics}
      <div class="card-actions" onclick="event.stopPropagation()">
        <button class="btn" onclick="openDetail('${d.id}')">Details</button>
        <button class="btn" onclick="openLogs('${d.id}')">Logs</button>
        <button class="btn" onclick="openRedeploy('${d.id}')">Redeploy</button>
        <button class="btn btn-danger" onclick="destroy('${d.id}')">Destroy</button>
      </div>
    </div>`;
}

function sparkSVG(series) {
  if (!series || series.length < 2) return `<div class="spark-empty">—</div>`;
  const W = 260, H = 44, pad = 2;
  const max = Math.max(...series, 1);
  const pts = series.map((v, i) => {
    const x = pad + (i / (series.length - 1)) * (W - pad * 2);
    const y = H - pad - (v / max) * (H - pad * 2);
    return `${x.toFixed(1)},${y.toFixed(1)}`;
  }).join(" ");
  const area = `${pad},${H - pad} ${pts} ${W - pad},${H - pad}`;
  const last = series[series.length - 1];
  return `
    <svg class="spark" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">
      <defs>
        <linearGradient id="sparkfill" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="#635bff" stop-opacity="0.35"/>
          <stop offset="100%" stop-color="#635bff" stop-opacity="0"/>
        </linearGradient>
      </defs>
      <polygon points="${area}" fill="url(#sparkfill)"/>
      <polyline points="${pts}" fill="none" stroke="#635bff" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>
    </svg>
    <span class="spark-last">${last}/s</span>`;
}

function fmtTokens(n) {
  if (n == null) return "—";
  if (n >= 1e6) return (n / 1e6).toFixed(2) + "M";
  if (n >= 1e3) return (n / 1e3).toFixed(1) + "k";
  return String(n);
}

async function copyUrl(url) {
  if (!url || url === "…") { toast("No endpoint yet"); return; }
  try { await navigator.clipboard.writeText(url); toast("Copied!"); }
  catch { toast(url); }
}

/* ---- account API keys ----
   One key for the whole account, like every other model provider. The
   plaintext exists only in this page, only right after it is minted. */
let newKey = "";

async function loadApiKeys() {
  const list = document.getElementById("keysList");
  let keys = [];
  try {
    const res = await fetch(`${API}/api-keys`, { headers: authHeaders() });
    if (res.ok) keys = await res.json();
  } catch {
    list.innerHTML = `<div class="keys-empty">Could not reach the server.</div>`;
    return;
  }
  document.getElementById("keysBaseUrl").textContent = publicBaseUrl();
  if (!keys.length) {
    list.innerHTML = `<div class="keys-empty">No keys yet. Create one to call your
      models from anywhere.</div>`;
    return;
  }
  list.innerHTML = keys.map((k) => `
    <div class="key-row">
      <div class="key-main">
        <div class="key-name">${escapeHtml(k.name)}</div>
        <code class="key-display">${k.display}</code>
      </div>
      <div class="key-meta">
        <span>created ${shortDate(k.created_at)}</span>
        <span>${k.last_used_at ? "last used " + shortDate(k.last_used_at) : "never used"}</span>
      </div>
      <button class="btn btn-ghost btn-sm" onclick="revokeApiKey('${k.id}', '${escapeHtml(k.name)}')">Revoke</button>
    </div>`).join("");
}

/* What the user calls this deployment: the name they gave it, or the model id.
   Two quantizations of one model are otherwise two identical-looking cards. */
function displayName(d) {
  return (d.spec && d.spec.name) || (d.spec && d.spec.model) || "";
}

function escapeHtml(text) {
  const div = document.createElement("div");
  div.textContent = text ?? "";
  return div.innerHTML;
}

function shortDate(iso) {
  if (!iso) return "—";
  try { return new Date(iso).toLocaleDateString(); } catch { return iso; }
}

async function createApiKey() {
  const input = document.getElementById("keyName");
  const name = input.value.trim();
  const res = await fetch(`${API}/api-keys`, {
    method: "POST",
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify({ name }),
  });
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    toast(body.detail || "Could not create the key");
    return;
  }
  const created = await res.json();
  newKey = created.key;
  input.value = "";
  document.getElementById("keyRevealValue").textContent = newKey;
  document.getElementById("keyReveal").classList.remove("hidden");
  loadApiKeys();
}

async function copyNewKey() {
  try { await navigator.clipboard.writeText(newKey); toast("API key copied!"); }
  catch { toast("Could not copy — select it by hand"); }
}

function dismissNewKey() {
  newKey = "";
  document.getElementById("keyRevealValue").textContent = "";
  document.getElementById("keyReveal").classList.add("hidden");
}

async function revokeApiKey(id, name) {
  if (!confirm(`Revoke "${name}"? Anything using it stops working immediately.`)) return;
  const res = await fetch(`${API}/api-keys/${id}`, {
    method: "DELETE", headers: authHeaders(),
  });
  toast(res.ok ? "Key revoked" : "Could not revoke the key");
  loadApiKeys();
}

async function destroy(id) {
  if (!confirm(`Destroy ${id.slice(0, 8)}?`)) return;
  await fetch(`${API}/deploys/${id}`, { method: "DELETE", headers: authHeaders() });
  toast("Destroyed");
  loadDeploys();
}

/* ---- logs ---- */
let logsTimer = null;
let logsDeployId = null;

async function openLogs(id) {
  logsDeployId = id;
  document.getElementById("logsTitle").textContent = `Logs: ${id.slice(0, 8)}`;
  document.getElementById("logsModal").classList.remove("hidden");
  await refreshLogs();
  logsTimer = setInterval(refreshLogs, 5000);
}

function closeLogs() {
  if (logsTimer) { clearInterval(logsTimer); logsTimer = null; }
  if (poolLogTimer) { clearInterval(poolLogTimer); poolLogTimer = null; }
  logsDeployId = null;
  document.getElementById("logsModal").classList.add("hidden");
}

async function refreshLogs() {
  if (!logsDeployId) return;
  const el = document.getElementById("logsContent");
  try {
    const res = await fetch(`${API}/deploys/${logsDeployId}/logs?tail=500`, { headers: authHeaders() });
    const data = await res.json();
    if (!res.ok) { el.textContent = data.detail || "Failed to load logs"; return; }
    el.textContent = data.logs || "(no output yet)";
    el.scrollTop = el.scrollHeight;
  } catch {
    el.textContent = "Could not reach server";
  }
}

/* ---- Tuning: the optional overrides ----
   Fields are shown or hidden per runtime and never cleared on the way: going
   to vLLM and back finds llama's numbers where they were left. Only "Reset to
   automatic" empties them, because losing what you typed to a click you undo
   is how a form becomes something people fight with. */

const TUNING = [
  ["f_name", "name", "text"],
  ["f_kv", "kv_cache", "text"],
  ["f_thinking", "thinking", "text"],
  ["f_parallel", "parallel", "int"],
  ["f_top_p", "top_p", "float"],
  ["f_repeat", "repeat_penalty", "float"],
  ["f_ngl", "gpu_layers", "text"],
  ["f_threads", "threads", "int"],
  ["f_flash", "flash_attn", "bool"],
  ["f_quantization", "quantization", "text"],
  ["f_offload", "cpu_offload_gb", "int"],
  ["f_trust", "trust_remote_code", "bool"],
];

function syncTuning() {
  const llama = selectedRuntime === "llama";
  document.querySelectorAll(".llama-only").forEach((el) => el.classList.toggle("hidden", !llama));
  document.querySelectorAll(".vllm-only").forEach((el) => el.classList.toggle("hidden", llama));
}

function tuningFields() {
  const out = {};
  const llama = selectedRuntime === "llama";
  for (const [id, field, kind] of TUNING) {
    const el = document.getElementById(id);
    if (!el || el.closest(".field")?.classList.contains("hidden")) continue;
    if (kind === "bool") { out[field] = el.checked; continue; }
    const raw = el.value.trim();
    if (kind === "text") { out[field] = raw; continue; }
    // 0 is how the API is told to go back to automatic
    out[field] = raw === "" ? 0 : (kind === "int" ? parseInt(raw, 10) : parseFloat(raw));
  }
  // a field the runtime does not have must not travel with a stale value
  for (const [, field] of TUNING) if (!(field in out)) out[field] = llama ? vllmDefault(field) : llamaDefault(field);
  return out;
}

const vllmDefault = (f) => ({ quantization: "", trust_remote_code: false, cpu_offload_gb: 0 }[f]);
const llamaDefault = (f) => ({ gpu_layers: "", threads: 0, flash_attn: false, thinking: "",
                               top_p: 0, repeat_penalty: 0 }[f]);

function fillTuning(spec) {
  for (const [id, field, kind] of TUNING) {
    const el = document.getElementById(id);
    if (!el) continue;
    const value = spec ? spec[field] : null;
    if (kind === "bool") el.checked = Boolean(value);
    else el.value = value === null || value === undefined || value === "" ? "" : value;
  }
  syncTuning();
}

function resetTuning() {
  fillTuning(null);
  toast("Tuning back to automatic");
}

/* ---- create / redeploy ---- */
async function deploy() {
  if (creating) return;
  const payload = {
    model: modelWithQuant(),
    runtime: selectedRuntime,
    target: selectedTarget,
    gpus: parseInt(document.getElementById("f_gpus").value, 10) || 1,
    gpu_memory_utilization: parseFloat(document.getElementById("f_mem").value) || 0.5,
    max_model_len: parseInt(document.getElementById("f_len").value, 10) || 300,
    max_tokens: parseInt(document.getElementById("f_tokens").value, 10) || 2048,
    temperature: parseFloat(document.getElementById("f_temp").value) || 0,
    hf_token: document.getElementById("f_hf_token").value.trim() || undefined,
    ...tuningFields(),
    port: parseInt(document.getElementById("f_port").value, 10) || undefined,
    // what the Pro module adds to a deploy (the machine it runs on); nothing here
    ...(editingId ? {} : proDeployFields()),
  };
  if (!payload.model) { toast("Enter a model"); return; }

  creating = true;
  document.getElementById("progress").classList.remove("hidden");
  document.getElementById("progressText").textContent = "Starting deployment…";
  setOrb("checking");
  document.getElementById("deployBtn").disabled = true;
  try {
    const url = editingId ? `${API}/deploys/${editingId}/redeploy` : `${API}/deploys`;
    const res = await fetch(url, {
      method: "POST", headers: { "Content-Type": "application/json", ...authHeaders() }, body: JSON.stringify(payload),
    });
    const data = await res.json();
    if (!res.ok) { toast(data.detail || "Deploy failed"); document.getElementById("deployBtn").disabled = false; return; }
    await pollUntilHealthy(data.id);
  } finally {
    creating = false;
  }
}

/* What the wait is, in words and as an orb state. The download is the long
   one — minutes on a big model — and the difference between "still coming
   down" and "warming up" is the whole reason this is not one spinner. */
function deployStageLabel(d) {
  const s = d.status;
  if (s === "checking") return "Checking your machine…";
  if (s === "provisioning") return `Provisioning${d.stage ? " — " + d.stage : "…"}`;
  if (s === "redeploying") return "Redeploying…";
  return null;
}

function deployOrbState(d) {
  if (d.status === "checking") return "checking";
  const stage = (d.stage || "").toLowerCase();
  // "already downloaded" also contains the word, and it is the opposite state
  if (stage.includes("already")) return "starting";
  if (stage.includes("download")) return "downloading";
  return "starting";
}

function setOrb(state) {
  const orb = document.getElementById("progressOrb");
  if (orb) orb.dataset.state = state;
}

async function pollUntilHealthy(id) {
  for (let i = 0; i < 180; i++) {
    await new Promise((r) => setTimeout(r, 3000));
    let d = null;
    try {
      const res = await fetch(`${API}/deploys/${id}`, { headers: authHeaders() });
      if (res.ok) d = await res.json();
    } catch { /* retry */ }
    const label = d && deployStageLabel(d);
    if (label) {
      document.getElementById("progressText").textContent = label;
      setOrb(deployOrbState(d));
    }
    if (d && (d.status === "healthy" || d.status === "failed")) {
      document.getElementById("progress").classList.add("hidden");
      document.getElementById("deployBtn").disabled = false;
      closeModal();
      showView("dashboard");
      loadDeploys();
      checkUpdate();
      if (d.status === "failed") {
        const err = d.error || "Deploy failed";
        toast(err.length > 90 ? err.slice(0, 90) + "…" : err);
      } else {
        toast("Deploy is ready!");
      }
      return;
    }
  }
  document.getElementById("progress").classList.add("hidden");
  document.getElementById("deployBtn").disabled = false;
}

/* ---- deploy detail modal ---- */
let detailId = null;
let detailTimer = null;

function openDetail(id) {
  detailId = id;
  document.getElementById("detailModal").classList.remove("hidden");
  switchTab("metrics");
  refreshDetail();
  if (detailTimer) clearInterval(detailTimer);
  detailTimer = setInterval(refreshDetail, 5000);
}

function closeDetail() {
  if (detailTimer) { clearInterval(detailTimer); detailTimer = null; }
  detailId = null;
  document.getElementById("detailModal").classList.add("hidden");
}

function switchTab(name) {
  document.querySelectorAll("#detailModal .tab").forEach((t) =>
    t.classList.toggle("active", t.dataset.tab === name));
  document.querySelectorAll("#detailModal .tab-pane").forEach((p) =>
    p.classList.toggle("active", p.id === "tab-" + name));
  if (name === "code") renderSnippets();
  if (name === "test") renderPlayHistory();
}

async function refreshDetail() {
  if (!detailId) return;
  const res = await fetch(`${API}/deploys/${detailId}`, { headers: authHeaders() });
  const d = await res.json();
  if (!res.ok) { toast(d.detail || "Failed"); return; }
  renderDetailMetrics(d);
  if (d.status === "healthy") enablePlayground(d);
  else disablePlayground(d.status);
}

function renderDetailMetrics(d) {
  document.getElementById("detailTitle").textContent = displayName(d);
  document.getElementById("detailSub").textContent =
    `${d.spec.runtime}${deployWhere(d) ? " · " + deployWhere(d) : ""}${gpuLabel(d.spec)}`;
  const st = document.getElementById("detailStatus");
  st.className = `status ${d.status}`;
  st.innerHTML = `<span class="dot"></span>${STATUS_LABEL[d.status] || d.status}`;
  document.getElementById("detailUrl").textContent = publicBaseUrl();

  const m = d.metrics;
  if (!m || d.status !== "healthy") {
    document.getElementById("detailMetricsGrid").innerHTML =
      `<div class="metric" style="grid-column:1/-1"><span>Status</span><b>${STATUS_LABEL[d.status] || d.status}</b></div>`;
    document.getElementById("detailSpark").innerHTML = `<div class="spark-empty">—</div>`;
    return;
  }

  const isLlama = m.runtime === "llama";
  // llama.cpp does not expose request/completion counters or KV/TTFT stats.
  const reqVal = isLlama ? "—" : fmtInt(m.requests);
  const failVal = isLlama ? "—" : (m.requests_failed > 0 ? m.requests_failed : "—");
  const kvVal = isLlama ? "—" : (m.kv_cache_usage_perc ? m.kv_cache_usage_perc + "%" : "—");
  const ttftVal = isLlama ? "—" : (m.ttft_avg_ms ? m.ttft_avg_ms + "ms" : "—");
  const latVal = isLlama ? "—" : (m.e2e_latency_avg_ms ? m.e2e_latency_avg_ms + "ms" : "—");

  // [label, value, exported by llama.cpp?] — a llama deploy used to show six
  // tiles that could never hold a number; the ones it cannot fill are dropped
  const cards = [
    ["Output tokens", fmtTokens(m.generation_tokens), true],
    ["Output /s", m.generation_tokens_per_s ?? "—", true],
    ["Input /s", m.prompt_tokens_per_s ?? "—", true],
    ["Queue", `${m.num_running} / ${m.num_waiting}`, true],
    ["Requests", reqVal, false],
    ["Failed", failVal, false],
    ["KV cache", kvVal, false],
    ["TTFT", ttftVal, false],
    ["Latency", latVal, false],
    ["Cached", fmtTokens(m.prompt_tokens_cached), false],
  ].filter(([, , onLlama]) => onLlama || !isLlama);
  document.getElementById("detailMetricsGrid").innerHTML =
    cards.map(([k, v]) => `<div class="metric"><span>${k}</span><b>${v}</b></div>`).join("");

  document.getElementById("detailSpark").innerHTML =
    sparkSVG(d.spark) || `<div class="spark-empty">—</div>`;
}

function fmtInt(n) {
  return n == null ? "—" : String(n);
}

/* ---- playground (deploy detail) ---- */
const playHistories = {};   // deployId -> [{role, content}]
let playImageData = null;
let playIsVision = false;
let playController = null;
let playStreaming = false;

function getPlayHistory() {
  return (playHistories[detailId] = playHistories[detailId] || []);
}

function enablePlayground(d) {
  document.getElementById("playInput").disabled = false;
  document.getElementById("playSend").disabled = false;
  playIsVision = !!(d.preflight || []).find((c) => c.name === "vision" && c.ok);
  document.getElementById("playAttach").disabled = !playIsVision;
  if (!playIsVision) removePlayImage();
}

function renderPlayHistory() {
  const box = document.getElementById("playMessages");
  const history = getPlayHistory();
  box.innerHTML = history.length
    ? ""
    : '<div class="play-empty">Send a message to test this model.</div>';
  for (const m of history) {
    const div = document.createElement("div");
    div.className = `msg ${m.role === "user" ? "user" : "assistant"}`;
    div.innerHTML = `<div class="role">${m.role === "user" ? "You" : "Assistant"}</div>` +
      `<div class="content">${escapeHtml(m.content)}</div>`;
    box.appendChild(div);
  }
  box.scrollTop = box.scrollHeight;
}

function disablePlayground(status) {
  document.getElementById("playInput").disabled = true;
  document.getElementById("playSend").disabled = true;
  document.getElementById("playAttach").disabled = true;
  removePlayImage();
  const box = document.getElementById("playMessages");
  if (!box.querySelector(".msg")) {
    box.innerHTML = `<div class="play-empty">Deploy is ${(STATUS_LABEL[status] || status).toLowerCase()}. Test available when healthy.</div>`;
  }
}

function pickPlayImage() {
  if (document.getElementById("playAttach").disabled) return;
  document.getElementById("playImageInput").click();
}

function attachPlayImage(ev) {
  const file = ev.target.files && ev.target.files[0];
  if (!file) return;
  if (file.size > 10 * 1024 * 1024) { toast("Image too large (max 10 MB)"); return; }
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

function addPlayMsg(role, html, meta) {
  const box = document.getElementById("playMessages");
  const empty = box.querySelector(".play-empty");
  if (empty) empty.remove();
  const div = document.createElement("div");
  div.className = `msg ${role === "user" ? "user" : role === "error" ? "error" : "assistant"}`;
  div.innerHTML = `<div class="role">${role === "user" ? "You" : "Assistant"}</div>${html}` +
    (meta ? `<div class="meta">${meta}</div>` : "");
  box.appendChild(div);
  box.scrollTop = box.scrollHeight;
}

async function sendPlay() {
  const input = document.getElementById("playInput");
  const text = input.value.trim();
  if ((!text && !playImageData) || !detailId) return;
  input.value = "";
  const userHtml = escapeHtml(text) +
    (playImageData ? `<div class="play-image"><img src="${playImageData}" alt="attached image"></div>` : "");
  addPlayMsg("user", `<div class="content">${userHtml}</div>`);
  const content = playImageData
    ? [
        { type: "text", text },
        { type: "image_url", image_url: { url: playImageData } },
      ]
    : text;
  getPlayHistory().push({ role: "user", content });
  const sendBtn = document.getElementById("playSend");
  const stopBtn = document.getElementById("playStop");
  sendBtn.disabled = true;
  stopBtn.classList.remove("hidden");
  playStreaming = true;
  playController = new AbortController();
  // a byte of the answer proves the server was reached; see the catch
  let started = false;
  try {
    const res = await fetch(`${API}/deploys/${detailId}/chat`, {
      method: "POST",
      headers: { "Content-Type": "application/json", ...authHeaders() },
      body: JSON.stringify({ messages: getPlayHistory(), max_tokens: 2048, stream: true,
                             ...noThinkBody("playNoThink") }),
      signal: playController.signal,
    });
    if (!res.ok) {
      let detail = "Request failed";
      try { detail = (await res.json()).detail || detail; } catch {}
      addPlayMsg("error", `<div class="content">${escapeHtml(detail)}</div>`);
      return;
    }
    // create the assistant bubble up-front so we can fill it token by token
    const box = document.getElementById("playMessages");
    const div = document.createElement("div");
    div.className = "msg assistant";
    // a model that reasons takes a minute before its first word; without this
    // the page looked frozen and people pressed send again
    // "thinking", never the pool ternary: this tab talks to one deploy, so
    // there is no judge. The ternary was copied from sendChat, where isPool
    // exists -- here it was an unbound identifier, so every message raised a
    // ReferenceError before the bubble was appended and the catch below
    // reported "Could not reach server" about a model that had already
    // answered. This tab had never worked.
    div.innerHTML = '<div class="role">Assistant</div><details class="think hidden"><summary>Reasoning</summary><div class="think-body"></div></details>'
                  + '<div class="content"><span class="orb" data-state="thinking"></span></div>';
    box.appendChild(div);
    const thinkEl = div.querySelector(".think");
    // reasoning is collapsed by default: on a thinking model it is longer than
    // the answer and pushed the answer out of view
    const thinkBody = div.querySelector(".think-body");
    const contentEl = div.querySelector(".content");

    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buf = "";
    let usage = null;
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      started = true;
      let sep;
      while ((sep = buf.indexOf("\n\n")) >= 0) {
        const chunk = buf.slice(0, sep);
        buf = buf.slice(sep + 2);
        for (const line of chunk.split("\n")) {
          if (!line.startsWith("data:")) continue;
          const data = line.slice(5).trim();
          if (!data || data === "[DONE]") continue;
          try {
            const obj = JSON.parse(data);
            if (obj.error) { addPlayMsg("error", `<div class="content">${escapeHtml(obj.error)}</div>`); return; }
            if (obj.usage) usage = obj.usage;
            const delta = obj.choices && obj.choices[0] && obj.choices[0].delta;
            if (!delta) continue;
            if (delta.reasoning_content) {
              thinkEl.classList.remove("hidden");
              thinkBody.textContent += delta.reasoning_content;
            }
            if (delta.content) contentEl.textContent += delta.content;
            box.scrollTop = box.scrollHeight;
          } catch {}
        }
      }
    }
    if (!contentEl.textContent && thinkEl.classList.contains("hidden")) {
      contentEl.textContent = "(no content)";
    }
    if (contentEl.textContent) {
      getPlayHistory().push({ role: "assistant", content: contentEl.textContent });
      contentEl.innerHTML = renderMarkdown(contentEl.textContent);
    }
    const ctx = usage ? (usage.prompt_tokens || 0) + (usage.completion_tokens || 0) : 0;
    const meta = usage
      ? `conversation memory: ${ctx} tokens in context — the model remembers everything said so far`
      : "";
    if (meta) {
      const m = document.createElement("div");
      m.className = "meta";
      m.textContent = meta;
      div.appendChild(m);
    }
    box.scrollTop = box.scrollHeight;
  } catch (e) {
    if (e.name === "AbortError") {
      addPlayMsg("assistant", '<div class="content"><em>stopped</em></div>');
    } else if (started) {
      // Reached and then cut off: a proxy timeout, a dropped tunnel, a
      // killed process. Saying "could not reach" here cost two debugging
      // sessions on the wrong layer.
      addPlayMsg("error", `<div class="content">The answer started and then stopped. The connection dropped mid-stream &mdash; the model may still be running, so check Logs before asking again.</div>`);
    } else {
      addPlayMsg("error", `<div class="content">Could not reach server</div>`);
    }
  } finally {
    playStreaming = false;
    playController = null;
    stopBtn.classList.add("hidden");
    sendBtn.disabled = false;
  }
}

function stopPlay() {
  if (playController) playController.abort();
}

function clearPlay() {
  if (detailId) delete playHistories[detailId];
  document.getElementById("playMessages").innerHTML =
    '<div class="play-empty">Memory cleared. The model forgot this conversation.</div>';
}

/* ---- code snippets ---- */
let currentLang = "python";
let currentSnippet = "";

function switchLang(lang) {
  currentLang = lang;
  document.querySelectorAll(".code-tab").forEach((t) =>
    t.classList.toggle("active", t.dataset.lang === lang));
  renderSnippets();
}

function buildSnippets(d) {
  // the account's key and the central's URL: the deployment's own port and
  // internal key are implementation details the user never has to touch
  const url = publicBaseUrl().replace(/\/v1$/, "");
  const model = d.spec.model;
  const python = `from openai import OpenAI

client = OpenAI(base_url="${url}/v1", api_key="YOUR_SURSUMAI_KEY")

resp = client.chat.completions.create(
    model="${model}",
    messages=[{"role": "user", "content": "Hello!"}],
    max_tokens=512,
)
print(resp.choices[0].message.content)`;

  const js = `import OpenAI from "openai";

const client = new OpenAI({
  baseURL: "${url}/v1",
  apiKey: "YOUR_SURSUMAI_KEY",
});

const resp = await client.chat.completions.create({
  model: "${model}",
  messages: [{ role: "user", content: "Hello!" }],
  max_tokens: 512,
});

console.log(resp.choices[0].message.content);`;

  const curl = `curl ${url}/v1/chat/completions \\
  -H "Content-Type: application/json" \\
  -H "Authorization: Bearer $SURSUMAI_KEY" \\
  -d '{
    "model": "${model}",
    "messages": [{"role": "user", "content": "Hello!"}],
    "max_tokens": 512
  }'`;

  return { python, js, curl };
}

async function renderSnippets() {
  if (!detailId) return;
  const res = await fetch(`${API}/deploys/${detailId}`, { headers: authHeaders() });
  const d = await res.json();
  const snippets = buildSnippets(d);
  currentSnippet = snippets[currentLang] || "";
  document.getElementById("codeBlock").textContent = currentSnippet;
}

async function copySnippet() {
  if (!currentSnippet) return;
  try { await navigator.clipboard.writeText(currentSnippet); toast("Copied!"); }
  catch { toast(currentSnippet.slice(0, 60) + "…"); }
}

/* Just enough markdown for model replies: models answer in markdown all the
   time, and raw **asterisks** made every answer look unfinished. The text is
   HTML-escaped first, so nothing the model writes can become markup. */
function renderMarkdown(text) {
  let html = escapeHtml(text);
  html = html.replace(/```[a-zA-Z0-9_-]*\n([\s\S]*?)```/g,
                      (_, code) => `<pre class="md-pre"><code>${code.replace(/\n$/, "")}</code></pre>`);
  html = html.replace(/`([^`\n]+)`/g, '<code class="md-code">$1</code>');
  html = html.replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>");
  html = html.replace(/^#{1,6} +(.+)$/gm, "<strong>$1</strong>");
  html = html.replace(/^([ \t]*)[-*] +/gm, "$1• ");
  return html;
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

/* ---- dashboard tabs (deploys / chat) ---- */
/* "Fast": ask for an answer without the model thinking first. The page sends
   the standard flag and the central turns it into what the model obeys, so the
   conversation on screen stays exactly what the person typed. Off by default:
   a model's own behaviour is what its author published, and the answer is
   worse at anything that needs working out. */
function noThinkBody(checkboxId) {
  const box = document.getElementById(checkboxId);
  return box && box.checked ? { chat_template_kwargs: { enable_thinking: false } } : {};
}

/* ---- settings ---- */
/* What the machine already has. A rented pod is rarely empty — it usually
   ships PyTorch and sometimes vLLM — so the dashboard shows what is there and
   only offers to fill a real gap. Installing vLLM is 8 GB and minutes, so it
   never happens on its own. */
let runtimesTimer = null;

async function loadRuntimes() {
  const box = document.getElementById("runtimesList");
  if (!box) return;
  let r;
  try {
    const res = await fetch(`${API}/meta/runtimes`, { headers: authHeaders() });
    if (!res.ok) throw new Error("no");
    r = await res.json();
  } catch {
    box.textContent = "Could not ask this machine what it has.";
    return;
  }

  const caps = await fetch(`${API}/meta/capabilities`, { headers: authHeaders() })
    .then((x) => x.json()).catch(() => ({}));
  const rows = [
    ["GPU", caps.gpu, caps.gpu ? `NVIDIA driver ${r.driver || "?"}` : "no NVIDIA GPU here"],
    ["Docker", caps.docker, caps.docker ? "runs vLLM in its own image" : "not installed"],
    ["vLLM", r.vllm.present,
      r.vllm.present ? `${r.vllm.version || "installed"} · ${r.vllm.where}`
                     : `not here — about ${r.vllm.needs_gb} GB to install`],
    ["PyTorch", r.torch.present,
      r.torch.present ? `${r.torch.version} · CUDA ${r.torch.cuda || "none"}` : "not installed"],
    ["llama.cpp", true, "always available — SursumAI brings its own"],
  ];

  box.innerHTML = rows.map(([name, ok, detail]) => `
    <div class="runtime-row">
      <span class="runtime-dot ${ok ? "on" : "off"}"></span>
      <span class="runtime-name">${name}</span>
      <span class="runtime-detail">${escapeHtml(detail)}</span>
    </div>`).join("") + runtimeAction(r, caps);

  const log = document.getElementById("runtimesLog");
  log.classList.toggle("hidden", !r.installing_vllm || !r.log);
  if (r.installing_vllm) {
    log.textContent = r.log || "";
    log.scrollTop = log.scrollHeight;
    if (!runtimesTimer) runtimesTimer = setInterval(loadRuntimes, 5000);
  } else if (runtimesTimer) {
    clearInterval(runtimesTimer);
    runtimesTimer = null;
  }
}

function runtimeAction(r, caps) {
  if (r.installing_vllm) {
    return `<div class="runtime-act"><span class="orb" data-state="downloading"></span>
      Installing vLLM — this takes a few minutes, you can leave this page.</div>`;
  }
  if (r.vllm.present || caps.docker || !caps.gpu) return "";
  if (!r.vllm.can_install) {
    return `<div class="runtime-act">Not enough free disk to install vLLM
      (${r.free_disk_gb} GB free, needs about ${r.vllm.needs_gb + 2} GB).</div>`;
  }
  return `<div class="runtime-act">
    <button class="btn btn-ghost btn-sm" onclick="installVllm(this)">Install vLLM</button>
    <span>Needs about ${r.vllm.needs_gb} GB and a few minutes. It goes in its own folder
      and does not touch the Python already on this machine. llama.cpp works today,
      with no install.</span>
  </div>`;
}

async function installVllm(btn) {
  btn.disabled = true;
  btn.textContent = "Starting…";
  try {
    const res = await fetch(`${API}/meta/runtimes/vllm`, { method: "POST", headers: authHeaders() });
    if (!res.ok) { toast((await res.json()).detail || "Could not start"); btn.disabled = false; return; }
  } catch {
    toast("Could not reach server");
    btn.disabled = false;
    return;
  }
  loadRuntimes();
}

async function loadSettings() {
  loadRuntimes();
  try {
    const d = await (await fetch(`${API}/meta/update`)).json();
    document.getElementById("settingsVersion").textContent = d.current ? `v${d.current}` : "";
  } catch { /* the version is a nicety */ }
}

async function uninstallApp() {
  const input = document.getElementById("uninstallPassword");
  const btn = document.getElementById("uninstallBtn");
  if (!input.value) { input.focus(); return; }
  btn.disabled = true;
  btn.textContent = "Uninstalling…";
  try {
    const res = await fetch(`${API}/meta/uninstall`, {
      method: "POST", headers: { ...authHeaders(), "Content-Type": "application/json" },
      body: JSON.stringify({ password: input.value }),
    });
    const d = await res.json().catch(() => ({}));
    if (!res.ok) {
      toast(d.detail === "wrong password" ? "Wrong password" : (d.detail || "Could not uninstall"));
      btn.disabled = false; btn.textContent = "Uninstall";
      return;
    }
  } catch {
    toast("Could not reach server"); btn.disabled = false; btn.textContent = "Uninstall"; return;
  }
  try { localStorage.removeItem(TOKEN_KEY); } catch {}
  document.body.innerHTML = `<div class="uninstalled"><h1>SursumAI was removed</h1>
    <p>Everything is gone from this computer. You can close this tab.</p>
    <p class="muted">To install it again, run the install command from the SursumAI site.</p></div>`;
}

const WORKSPACE_PAGES = {
  deploys: ["Your models", "Deploy, monitor and connect your models from one place."],
  pools: ["Model pools", "Group models and choose how each request is routed."],
  chat: ["Playground", "Try your models and pools before connecting your application."],
  keys: ["API access", "Create a key and connect through one OpenAI-compatible endpoint."],
  settings: ["Settings", "Manage this installation and the runtimes available on your machine."],
};

function switchDash(view) {
  const page = WORKSPACE_PAGES[view] || ["Machines", "Manage the machines connected to your workspace."];
  document.getElementById("workspaceTitle").textContent = page[0];
  document.getElementById("workspaceDescription").textContent = page[1];
  document.querySelectorAll(".dash-tab").forEach((t) =>
    t.classList.toggle("active", t.dataset.view === view));
  document.getElementById("deploysView").classList.toggle("hidden", view !== "deploys");
  document.getElementById("poolsView").classList.toggle("hidden", view !== "pools");
  document.getElementById("chatView").classList.toggle("hidden", view !== "chat");
  document.getElementById("keysView").classList.toggle("hidden", view !== "keys");
  document.getElementById("settingsView").classList.toggle("hidden", view !== "settings");
  // views added by the Pro module carry this class and their own data-view
  document.querySelectorAll(".pro-view").forEach((el) =>
    el.classList.toggle("hidden", el.dataset.view !== view));
  syncDashActions(view);
  if (view === "chat") loadChat();
  if (view === "pools") loadPoolsView();
  if (view === "keys") loadApiKeys();
  if (view === "settings") loadSettings();
  onProView(view);
}

/* The header action belongs to the tab you are on: "+ New" deploys a model,
   "+ Pool" groups them. Neither means anything on Playground or API keys. */
function dashView() {
  const active = document.querySelector(".dash-tab.active");
  return active ? active.dataset.view : "deploys";
}

function syncDashActions(view) {
  view = view || dashView();
  const poolable = !document.getElementById("poolBtn").dataset.blocked;
  document.getElementById("newBtn").classList.toggle("hidden", view !== "deploys");
  document.getElementById("poolBtn").classList.toggle("hidden", view !== "pools" || !poolable);
}

async function loadPoolsView() {
  const pools = await loadPools();
  let deploys = [];
  try {
    const res = await fetch(`${API}/deploys`, { headers: authHeaders() });
    if (res.ok) deploys = await res.json();
  } catch {}
  const byId = Object.fromEntries(deploys.map((d) => [d.id, d]));
  const grid = document.getElementById("poolsGrid");
  if (!pools.length) {
    grid.innerHTML = `
      <div class="empty glass">
        <h3>No pools yet</h3>
        <p>A pool pairs 2+ models and routes each message to the best one.</p>
        <br />
        <button class="btn btn-primary" onclick="openPoolModal()">+ New pool</button>
      </div>`;
    return;
  }
  grid.innerHTML = pools.map((p) => {
    const ids = p.model_ids || [];
    const models = ids.map((m) => {
      const d = byId[m];
      if (!d) return `${m.slice(0, 8)} <em>(removed)</em>`;
      return d.status === "healthy" ? displayName(d) : `${displayName(d)} <em>(${d.status})</em>`;
    }).join(", ");
    // The badge used to be green for every pool, including one whose models
    // had all been destroyed — it looked ready and answered every message with
    // an error. The router needs two running members; say so when it has not.
    const live = ids.filter((m) => byId[m] && byId[m].status === "healthy").length;
    const mode = p.mode || "escalation";
    const state = live >= 2 && live === ids.length ? ["healthy", mode]
      : live >= 2 ? ["pending", `${mode} · ${ids.length - live} down`]
      : ["failed", `not routing · ${live} of ${ids.length} running`];
    return `
      <div class="deploy-card pool-card glass">
        <div class="row">
          <span class="model">◆ ${p.name}</span>
          <span class="status ${state[0]}"><span class="dot"></span>${state[1]}</span>
        </div>
        <div class="meta">${models}</div>
        <div class="card-actions" onclick="event.stopPropagation()">
          <button class="btn" onclick="openPoolLog('${p.id}')">Log</button>
          <button class="btn" onclick="editPool('${p.id}')">Edit</button>
          <button class="btn btn-danger" onclick="deletePool('${p.id}')">Delete</button>
        </div>
      </div>`;
  }).join("");
}

/* ---- pools ---- */
async function loadPools() {
  const res = await fetch(`${API}/pools`, { headers: authHeaders() });
  if (!res.ok) return [];
  return res.json();
}

async function loadChat() {
  const [pools, deploys] = await Promise.all([
    loadPools(),
    fetch(`${API}/deploys`, { headers: authHeaders() }).then((r) => r.json()),
  ]);
  chatPoolList = pools;
  const healthy = deploys.filter((d) => d.status === "healthy");
  const sel = document.getElementById("chatTarget");
  const prev = sel.value;
  const poolOpts = pools.length
    ? pools.map((p) => `<option value="pool:${p.id}">Pool: ${p.name} (${p.mode || "escalation"})</option>`).join("")
    : "";
  const modelOpts = healthy.length
    ? healthy.map((d) => `<option value="${d.id}">Model: ${displayName(d)} (${d.id.slice(0, 8)})</option>`).join("")
    : '<option value="">No healthy models yet</option>';
  sel.innerHTML = (poolOpts ? `<optgroup label="Pools">${poolOpts}</optgroup>` : "") +
    `<optgroup label="Models">${modelOpts}</optgroup>`;
  if (prev && [...sel.options].some((o) => o.value === prev)) sel.value = prev;
  const poolBtn = document.getElementById("poolBtn");
  if (healthy.length) delete poolBtn.dataset.blocked;
  else poolBtn.dataset.blocked = "1";
  syncDashActions();
  const hasTarget = !!sel.value;
  document.getElementById("chatInput").disabled = !hasTarget;
  document.getElementById("chatSend").disabled = !hasTarget;
  if (!hasTarget) {
    document.getElementById("chatMessages").innerHTML =
      `<div class="play-empty">Deploy a model to test it, or create a pool to route between models.</div>`;
  } else if (prev !== sel.value) {
    renderChatHistory(sel.value);
  }
}

function chatTargetChanged() {
  const target = document.getElementById("chatTarget").value;
  const hasTarget = !!target;
  document.getElementById("chatInput").disabled = !hasTarget;
  document.getElementById("chatSend").disabled = !hasTarget;
  const apiRow = document.getElementById("chatApiRow");
  const apiUrl = document.getElementById("chatApiUrl");
  const delBtn = document.getElementById("chatApiDel");
  if (!target) { apiRow.classList.add("hidden"); return; }
  const isPool = target.startsWith("pool:");
  delBtn.classList.toggle("hidden", !isPool);
  if (isPool) {
    const pool = chatPoolList.find((p) => "pool:" + p.id === target);
    apiUrl.textContent = `POST /v1/chat/completions  { "model": "${pool ? pool.name : target.slice(5)}", "messages": [...] }`;
  } else {
    apiUrl.textContent = `POST /deploys/${target}/chat  (${target.slice(0, 8)}…)`;
  }
  apiRow.classList.remove("hidden");
  if (target) renderChatHistory(target);
}

async function deleteChatPool() {
  const target = document.getElementById("chatTarget").value;
  if (!target || !target.startsWith("pool:")) return;
  const poolId = target.slice(5);
  const pool = chatPoolList.find((p) => p.id === poolId);
  if (!confirm(`Delete pool "${pool ? pool.name : poolId.slice(0, 8)}"?`)) return;
  const res = await fetch(`${API}/pools/${poolId}`, { method: "DELETE", headers: authHeaders() });
  if (!res.ok) { toast("Failed to delete pool"); return; }
  toast("Pool deleted");
  await loadChat();
  if (chatHistories[target]) delete chatHistories[target];
  renderChatHistory(document.getElementById("chatTarget").value || "");
}

function copyChatApi() {
  const target = document.getElementById("chatTarget").value;
  if (!target) return;
  // Both go through the public /v1 API with the account key. The model branch
  // used to point at /deploys/{id}/chat, a management route that refuses API
  // keys by design — the copied command answered 403 to its own user.
  const pool = target.startsWith("pool:") ? chatPoolList.find((p) => "pool:" + p.id === target) : null;
  const modelRef = pool ? pool.name : target;
  const snippet = `curl ${publicBaseUrl()}/chat/completions \\
  -H "Content-Type: application/json" \\
  -H "Authorization: Bearer $SURSUMAI_KEY" \\
  -d '{"model": "${modelRef}", "messages": [{"role": "user", "content": "Hello!"}]}'`;
  const done = () => toast("API snippet copied!");
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(snippet).then(done).catch(() => toast(snippet.slice(0, 80) + "…"));
  } else {
    toast(snippet.slice(0, 80) + "…");
  }
}

let poolHealthyDeploys = [];

let editingPoolId = null;

/* A pool's order is its configuration: first is the cheap model, last the one
   worth escalating to. The modal used to preselect deploys in whatever order
   the API returned them — often strongest first, which is a router that sends
   everything to the expensive model and "escalates" to the cheap one. Sort by
   the parameter count in the name; models without one keep their place last. */
function paramsOf(model) {
  const m = /(\d+(?:\.\d+)?)\s*B(?![a-z])/i.exec(model.split("/").pop());
  return m ? parseFloat(m[1]) : Infinity;
}

function cheapestFirst(deploys) {
  return [...deploys].sort((a, b) => paramsOf(a.spec.model) - paramsOf(b.spec.model));
}

async function openPoolModal() {
  const deploys = await fetch(`${API}/deploys`, { headers: authHeaders() }).then((r) => r.json());
  const healthy = deploys.filter((d) => d.status === "healthy");
  if (!healthy.length) { toast("Deploy a model first"); return; }
  poolHealthyDeploys = healthy;
  const opts = healthy.map((d) => `<option value="${d.id}">${displayName(d)} (${d.id.slice(0, 8)})</option>`).join("");
  document.getElementById("p_judge").innerHTML = '<option value="">—</option>' + opts;
  document.getElementById("p_name").value = "";
  const box = document.getElementById("p_models");
  box.innerHTML = "";
  const ladder = cheapestFirst(healthy);
  addPoolModel(ladder[0]?.id);
  addPoolModel(ladder.length > 1 ? ladder[ladder.length - 1].id : ladder[0]?.id);
  document.getElementById("poolModal").classList.remove("hidden");
}

async function editPool(poolId) {
  editingPoolId = poolId;
  const pools = await loadPools();
  const pool = pools.find((p) => p.id === poolId);
  if (!pool) { toast("Pool not found"); return; }
  const deploys = await fetch(`${API}/deploys`, { headers: authHeaders() }).then((r) => r.json());
  const healthy = deploys.filter((d) => d.status === "healthy");
  poolHealthyDeploys = healthy;
  if (!healthy.length) { toast("Deploy a model first"); return; }
  const opts = healthy.map((d) => `<option value="${d.id}">${displayName(d)} (${d.id.slice(0, 8)})</option>`).join("");
  document.getElementById("p_judge").innerHTML = '<option value="">—</option>' + opts;
  document.getElementById("p_name").value = pool.name || "";
  document.getElementById("p_mode").value = pool.mode || "escalation";
  if (pool.judge_id) document.getElementById("p_judge").value = pool.judge_id;
  const box = document.getElementById("p_models");
  box.innerHTML = "";
  for (const m of pool.model_ids || [pool.weak_id, pool.strong_id]) {
    addPoolModel(m);
  }
  document.getElementById("poolModal").classList.remove("hidden");
}

function addPoolModel(selectedId) {
  const opts = poolHealthyDeploys.map((d) =>
    `<option value="${d.id}" ${d.id === selectedId ? "selected" : ""}>${displayName(d)} (${d.id.slice(0, 8)})</option>`
  ).join("");
  const div = document.createElement("div");
  div.className = "pool-model-row";
  div.innerHTML = `<select class="input">${opts}</select>
    <button type="button" class="btn btn-ghost pool-model-remove" title="Remove" onclick="this.parentElement.remove()">✕</button>`;
  document.getElementById("p_models").appendChild(div);
}

function closePoolModal() {
  editingPoolId = null;
  document.getElementById("poolModal").classList.add("hidden");
}

async function createPool() {
  const name = document.getElementById("p_name").value.trim() || "Default";
  const judge_id = document.getElementById("p_judge").value || null;
  const mode = document.getElementById("p_mode").value;
  const model_ids = [...document.querySelectorAll("#p_models select")].map((s) => s.value);
  if (model_ids.length < 2) { toast("Add at least 2 models"); return; }
  if (new Set(model_ids).size !== model_ids.length) { toast("Duplicate models in pool"); return; }
  const url = editingPoolId ? `${API}/pools/${editingPoolId}` : `${API}/pools`;
  const method = editingPoolId ? "PUT" : "POST";
  const res = await fetch(url, {
    method,
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify({ name, judge_id, mode, model_ids }),
  });
  const data = await res.json();
  if (!res.ok) { toast(data.detail || "Pool save failed"); return; }
  closePoolModal();
  toast(editingPoolId ? "Pool updated" : "Pool created. The router is ready");
  loadChat();
  loadPoolsView();
}

async function deletePool(poolId) {
  const pools = await loadPools();
  const pool = pools.find((p) => p.id === poolId);
  if (!confirm(`Delete pool "${pool ? pool.name : poolId.slice(0, 8)}"?`)) return;
  const res = await fetch(`${API}/pools/${poolId}`, { method: "DELETE", headers: authHeaders() });
  if (!res.ok) { toast("Failed to delete pool"); return; }
  toast("Pool deleted");
  loadPoolsView();
  loadChat();
}

let poolLogTimer = null;

async function openPoolLog(poolId) {
  const pools = await loadPools();
  const pool = pools.find((p) => p.id === poolId);
  document.getElementById("logsTitle").textContent = `Log — ${pool ? pool.name : poolId.slice(0, 8)}`;
  document.getElementById("logsModal").classList.remove("hidden");
  if (poolLogTimer) clearInterval(poolLogTimer);
  poolLogTimer = setInterval(() => refreshPoolLog(poolId), 5000);
  await refreshPoolLog(poolId);
}

async function refreshPoolLog(poolId) {
  const el = document.getElementById("logsContent");
  try {
    const res = await fetch(`${API}/pools/${poolId}/log`, { headers: authHeaders() });
    const data = await res.json();
    if (!res.ok) { el.textContent = data.detail || "Failed to load log"; return; }
    if (!data.length) { el.textContent = "(no routing decisions yet)"; return; }
    // the log stores deploy ids and ISO timestamps with microseconds; a person
    // reading "who answered what" wants the model name and the time of day
    let deploys = [];
    try {
      const r = await fetch(`${API}/deploys`, { headers: authHeaders() });
      if (r.ok) deploys = await r.json();
    } catch {}
    const nameOf = Object.fromEntries(deploys.map((d) => [d.id, displayName(d)]));
    const when = (iso) => new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
    el.textContent = data.map((e) =>
      `${when(e.created_at)}  ${e.decision.padEnd(10)} → ${nameOf[e.model_served] || e.model_served.slice(0, 12)}  ${e.tokens} tokens`
    ).join("\n");
  } catch {
    el.textContent = "Could not reach server";
  }
}

/* ---- chat / playground (model or pool) ---- */
const chatHistories = {};   // target -> [{role, content}]
const chatSessions = {};    // pool target -> session_id
let chatPoolList = [];
let chatController = null;

function chatTargetLabel(t) {
  if (t.startsWith("pool:")) return t.slice(5);
  return t.slice(0, 8) + "…";
}

function addChatMsg(role, html, routeTag, routeClass) {
  const box = document.getElementById("chatMessages");
  const empty = box.querySelector(".play-empty");
  if (empty) empty.remove();
  const div = document.createElement("div");
  div.className = `msg ${role === "user" ? "user" : role === "error" ? "error" : "assistant"}`;
  div.innerHTML = `<div class="role">${role === "user" ? "You" : "Assistant"}</div>${html}` +
    (routeTag ? `<div class="route-tag ${routeClass || ""}">${routeTag}</div>` : "");
  box.appendChild(div);
  box.scrollTop = box.scrollHeight;
}

function renderChatHistory(target) {
  const box = document.getElementById("chatMessages");
  const history = chatHistories[target] || [];
  box.innerHTML = history.length
    ? ""
    : `<div class="play-empty">New chat. Ask ${target.startsWith("pool:") ? "the pool" : "the model"} anything.</div>`;
  for (const m of history) {
    const div = document.createElement("div");
    div.className = `msg ${m.role === "user" ? "user" : "assistant"}`;
    div.innerHTML = `<div class="role">${m.role === "user" ? "You" : "Assistant"}</div>` +
      `<div class="content">${escapeHtml(m.content)}</div>`;
    box.appendChild(div);
  }
  box.scrollTop = box.scrollHeight;
}

function newChat() {
  const target = document.getElementById("chatTarget").value;
  if (target) chatHistories[target] = [];
  document.getElementById("chatMessages").innerHTML =
    `<div class="play-empty">New chat. Ask ${target && target.startsWith("pool:") ? "the pool" : "the model"} anything.</div>`;
}

async function sendChat() {
  const input = document.getElementById("chatInput");
  const text = input.value.trim();
  const target = document.getElementById("chatTarget").value;
  if (!text || !target) return;
  input.value = "";
  addChatMsg("user", `<div class="content">${escapeHtml(text)}</div>`);
  const history = (chatHistories[target] = chatHistories[target] || []);
  history.push({ role: "user", content: text });
  const sendBtn = document.getElementById("chatSend");
  const stopBtn = document.getElementById("chatStop");
  sendBtn.disabled = true;
  stopBtn.classList.remove("hidden");
  chatController = new AbortController();
  const isPool = target.startsWith("pool:");
  // a byte of the answer proves the server was reached; see the catch
  let started = false;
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
      try { detail = (await res.json()).detail || detail; } catch {}
      addChatMsg("error", `<div class="content">${escapeHtml(detail)}</div>`);
      return;
    }
    const box = document.getElementById("chatMessages");
    const div = document.createElement("div");
    div.className = "msg assistant";
    // a model that reasons takes a minute before its first word; without this
    // the page looked frozen and people pressed send again
    div.innerHTML = '<div class="role">Assistant</div><details class="think hidden"><summary>Reasoning</summary><div class="think-body"></div></details>'
                  + `<div class="content"><span class="orb" data-state="${isPool ? "judging" : "thinking"}"></span></div>`;
    box.appendChild(div);
    const thinkEl = div.querySelector(".think");
    // reasoning is collapsed by default: on a thinking model it is longer than
    // the answer and pushed the answer out of view
    const thinkBody = div.querySelector(".think-body");
    const contentEl = div.querySelector(".content");

    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buf = "";
    let servedModel = null;
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      started = true;
      let sep;
      while ((sep = buf.indexOf("\n\n")) >= 0) {
        const chunk = buf.slice(0, sep);
        buf = buf.slice(sep + 2);
        for (const line of chunk.split("\n")) {
          if (!line.startsWith("data:")) continue;
          const data = line.slice(5).trim();
          if (!data || data === "[DONE]") continue;
          try {
            const obj = JSON.parse(data);
            if (obj.error) { addChatMsg("error", `<div class="content">${escapeHtml(obj.error)}</div>`); return; }
            if (obj.session_id && isPool) chatSessions[target] = obj.session_id;
            servedModel = obj.model || servedModel;
            const delta = obj.choices && obj.choices[0] && obj.choices[0].delta;
            if (!delta) continue;
            if (delta.reasoning_content) {
              thinkEl.classList.remove("hidden");
              thinkBody.textContent += delta.reasoning_content;
            }
            if (delta.content) contentEl.textContent += delta.content;
            box.scrollTop = box.scrollHeight;
          } catch {}
        }
      }
    }
    if (!contentEl.textContent && thinkEl.classList.contains("hidden")) {
      contentEl.textContent = "(no content)";
    }
    if (contentEl.textContent) {
      history.push({ role: "assistant", content: contentEl.textContent });
      contentEl.innerHTML = renderMarkdown(contentEl.textContent);
    }
    if (servedModel && isPool) {
      const tag = document.createElement("div");
      tag.className = "route-tag";
      tag.textContent = servedModel;
      div.appendChild(tag);
    }
    box.scrollTop = box.scrollHeight;
  } catch (e) {
    if (e.name === "AbortError") {
      addChatMsg("assistant", '<div class="content"><em>stopped</em></div>');
    } else if (started) {
      addChatMsg("error", `<div class="content">The answer started and then stopped. The connection dropped mid-stream &mdash; the model may still be running, so check Logs before asking again.</div>`);
    } else {
      addChatMsg("error", `<div class="content">Could not reach server</div>`);
    }
  } finally {
    chatController = null;
    stopBtn.classList.add("hidden");
    sendBtn.disabled = false;
  }
}

function stopChat() {
  if (chatController) chatController.abort();
}

/* ---- init ---- */
restoreSession();

/* ---- the SursumAI account (Pro) ----
   Free needs no account. Buying Pro creates one on sursumai.com; the token from
   that account, pasted here, is what turns the Pro features on. The answer is
   signed and cached, so this machine keeps working when our service does not. */


let accountState = { pro: false, connected: false };

async function loadAccount() {
  try {
    const res = await fetch(`${API}/meta/account`, { headers: authHeaders() });
    if (res.ok) accountState = await res.json();
  } catch {}
  renderAccount();
  loadProUi();
  return accountState;
}

function renderAccount() {
  const btn = document.getElementById("proBtn");
  if (!btn) return;
  btn.textContent = accountState.pro ? "Pro" : "Go Pro";
  btn.classList.toggle("btn-pro-active", !!accountState.pro);
  document.getElementById("upgradeOffer").classList.toggle("hidden", !!accountState.pro);
  document.getElementById("upgradeActive").classList.toggle("hidden", !accountState.pro);
  if (accountState.pro) {
    document.getElementById("upgradeTitle").textContent = "SursumAI Pro";
    document.getElementById("upgradeSub").textContent =
      "Thank you — Machines is in the tabs above.";
    // a revoked token keeps working until the signed answer expires; saying so
    // beats Pro disappearing one morning with no explanation
    document.getElementById("licensedTo").textContent =
      accountState.warning || `Signed in as ${accountState.email || "your account"}.`;
    document.getElementById("licensedTo").classList.toggle("warn", !!accountState.warning);
  }
  const buy = document.getElementById("upgradeBuy");
  // the account service the app talks to is also where people subscribe
  const store = accountState.store;
  if (store && !store.includes("api.sursum.ai")) {
    buy.href = store;
    buy.textContent = "Go Pro";
    buy.classList.remove("disabled");
  } else {
    // no store yet: say so instead of a button that goes nowhere
    buy.removeAttribute("href");
    buy.textContent = "Coming soon";
    buy.classList.add("disabled");
  }
}

function openUpgrade() {
  document.getElementById("licenseError").classList.add("hidden");
  document.getElementById("upgradeModal").classList.remove("hidden");
  loadAccount();
}

function closeUpgrade() {
  document.getElementById("upgradeModal").classList.add("hidden");
}

async function connectAccount() {
  const input = document.getElementById("licenseKey");
  const error = document.getElementById("licenseError");
  const btn = document.getElementById("activateBtn");
  btn.disabled = true;
  btn.textContent = "Connecting…";
  try {
    const res = await fetch(`${API}/meta/account`, {
      method: "POST",
      headers: { "Content-Type": "application/json", ...authHeaders() },
      body: JSON.stringify({ token: input.value }),
    });
    const data = await res.json();
    if (!res.ok) {
      // the message comes from the account check and is written for the buyer
      error.textContent = data.detail || "could not connect this token";
      error.classList.remove("hidden");
      return;
    }
    accountState = data;
    input.value = "";
    error.classList.add("hidden");
    renderAccount();
    toast(data.pro ? "SursumAI Pro is on" : "Account connected (free plan)");
    loadProUi();
    onAccountChanged();
  } catch {
    error.textContent = "could not reach SursumAI";
    error.classList.remove("hidden");
  } finally {
    btn.disabled = false;
    btn.textContent = "Connect";
  }
}

async function disconnectAccount() {
  if (!confirm("Sign this machine out of SursumAI Pro? Your account keeps working elsewhere.")) return;
  const res = await fetch(`${API}/meta/account`, { method: "DELETE", headers: authHeaders() });
  accountState = res.ok ? await res.json() : { pro: false, connected: false };
  renderAccount();
  toast("This machine is back to the free edition");
  onAccountChanged();
}

/* The Pro module overrides this to show or hide its own tabs. In the free
   edition there is nothing more to do. */
function onAccountChanged() {}

/* ---- the Pro module's interface ----
   Nothing of the Machines tab is in this file. When the account is Pro and its
   module is loaded, the module serves its own script and styles, fetched here
   with the session (they are not public) and run in place. These defaults are
   what the free edition does: nothing. */

function proDeployFields() { return {}; }
function onProView(view) {}

let proUiLoaded = false;

async function loadProUi() {
  if (proUiLoaded || !accountState.pro) return;
  try {
    const [js, css] = await Promise.all([
      fetch(`${API}/pro/ui.js`, { headers: authHeaders() }),
      fetch(`${API}/pro/ui.css`, { headers: authHeaders() }),
    ]);
    if (!js.ok) return;              // Pro, but the module is not loaded yet
    if (css.ok) {
      const style = document.createElement("style");
      style.textContent = await css.text();
      document.head.appendChild(style);
    }
    const script = document.createElement("script");
    script.src = URL.createObjectURL(new Blob([await js.text()], { type: "text/javascript" }));
    document.body.appendChild(script);
    proUiLoaded = true;
  } catch {}
}

/* Where a deploy runs, for its card (nothing to say when it is here), and the
   address to show for it. The Pro module overrides both for deploys on other
   machines. */
function deployWhere(d) { return ""; }
function displayUrl(d) { return d.endpoint || "…"; }
