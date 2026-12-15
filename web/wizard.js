/* Deploying a model, in four steps: Model, Where, Settings, Review. Nothing
   starts before the last one, and after it the same sheet shows what is
   happening until the model answers. */

let selectedTarget = "local";
let selectedRuntime = "vllm";
let creating = false;
let editingId = null;
let lastCaps = null;
let lastFitMessage = "";
let lastFitBad = false;
// a runtime the person picked, or the model decided, is never undone by the
// machine's recommendation arriving late (it can take seconds to come back)
let runtimePicked = false;

/* ---- the catalog ---- */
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
    document.getElementById("f_model_hint").textContent =
      "Paste a Hugging Face link or org/model. A link to one GGUF file picks that quantization.";
    return;
  }

  const p = PROVIDERS[key];
  const models = p.models.filter((m) => !m.runtime || m.runtime === selectedRuntime);
  const keep = models.some((m) => m.id === prevModel) ? prevModel : (models.length ? models[0].id : "");
  box.classList.remove("hidden");
  input.classList.add("hidden");
  list.innerHTML = models.map((m) => `
    <button type="button" class="model-option ${m.id === keep ? "selected" : ""}" data-model="${escapeHtml(m.id)}" data-runtime="${m.runtime || ""}">
      <span class="mo-radio"></span>
      <span class="mo-name">${escapeHtml(m.id.split("/")[1])}<small>${escapeHtml(m.id.split("/")[0])}</small></span>
      <span class="mo-tag">${escapeHtml(m.tag)}</span>
    </button>`).join("");
  list.querySelectorAll(".model-option").forEach((el) => {
    el.addEventListener("click", () => {
      list.querySelectorAll(".model-option").forEach((x) => x.classList.remove("selected"));
      el.classList.add("selected");
      const prev = input.value;
      input.value = el.dataset.model;
      if (el.dataset.runtime && el.dataset.runtime !== selectedRuntime) setRuntimeForModel(el.dataset.runtime);
      applyFit(prev);
    });
  });
  input.value = keep;
  document.getElementById("f_model_hint").textContent = keep
    ? `${p.name}: pick a model.`
    : `${p.name} has nothing for ${runtimeName(selectedRuntime)} yet.`;
  if (keep && keep !== prevModel) applyFit(prevModel);
}

function pickerProvidersForRuntime() {
  for (const b of document.querySelectorAll(".provider")) {
    const key = b.dataset.provider;
    if (key === "custom") continue;
    const p = PROVIDERS[key];
    b.classList.toggle("hidden", !(p && p.models.some((m) => !m.runtime || m.runtime === selectedRuntime)));
  }
}

function setRuntime(r) {
  selectedRuntime = r;
  setTimeout(refreshQuants);
  syncTuning();
  document.querySelectorAll(".runtime-card").forEach((b) => b.classList.toggle("active", b.dataset.runtime === r));
  pickerProvidersForRuntime();
  const active = document.querySelector(".provider.active");
  let key = active ? active.dataset.provider : "qwen";
  if (key === "custom") return;
  const p = PROVIDERS[key];
  if (!(p && p.models.some((m) => !m.runtime || m.runtime === r))) {
    const first = document.querySelector(".provider:not(.hidden):not([data-provider=custom])");
    key = first ? first.dataset.provider : "custom";
  }
  if (key !== "custom") pickProvider(key);
}

function pickRuntime(r) {
  runtimePicked = true;
  setRuntime(r);
}

function setRuntimeForModel(r) {
  runtimePicked = true;
  setRuntime(r);
  document.getElementById("runtimeNote").textContent = r === "llama"
    ? "A GGUF model: it runs on llama.cpp, on any machine."
    : "A safetensors model: it runs on vLLM.";
}

async function recommendRuntime() {
  const note = document.getElementById("runtimeNote");
  try {
    const res = await fetch(capsUrl(), { headers: authHeaders() });
    const caps = await res.json();
    lastCaps = caps;
    const rec = caps.recommended_runtime || "llama";
    if (!runtimePicked) setRuntime(rec);
    // vLLM runs in a container OR straight from an installed package; only
    // when neither is there is it out of reach
    lockRuntime(caps.docker === false && caps.vllm === false
      ? "Needs Docker or vLLM installed, and this machine has neither." : "");
    note.textContent = rec === "vllm"
      ? "NVIDIA GPU found: vLLM is the fastest choice here."
      : caps.gpu && !caps.docker && caps.vllm
        ? "NVIDIA GPU and vLLM already installed: it runs without Docker."
        : caps.gpu && !caps.docker
          ? "NVIDIA GPU found, but no Docker: llama.cpp uses the GPU without a container."
          : "No NVIDIA GPU here: llama.cpp runs on this machine as it is.";
  } catch {
    lastCaps = null;
    if (!runtimePicked) setRuntime("llama");
    lockRuntime("");
    note.textContent = "Could not look at the machine: using llama.cpp, which runs anywhere.";
  }
  renderWhereDefault();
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
    hint = document.createElement("em");
    hint.className = "rwhy";
    card.appendChild(hint);
  }
  if (hint) hint.textContent = why;
  if (why && selectedRuntime === "vllm") setRuntime("llama");
}

async function applyFit(prevModel) {
  refreshQuants();
  const model = modelWithQuant();
  if (!model || model === prevModel) return;
  const hint = document.getElementById("f_model_hint");
  const say = (text, bad = false) => {
    lastFitMessage = text ? text[0].toUpperCase() + text.slice(1) : "";
    lastFitBad = bad;
    hint.textContent = lastFitMessage;
    hint.classList.toggle("hint-bad", bad);
  };
  try {
    const res = await fetch(fitUrl(model), { headers: authHeaders() });
    const fit = await res.json();
    if (modelWithQuant() !== model) return;      // the user moved on meanwhile
    if (!fit.ok || fit.fits === false) { say(fit.message || "", fit.fits === false); return; }
    if (!fit.suggest) { say(""); return; }
    document.getElementById("f_mem").value = fit.suggest.gpu_memory_utilization;
    document.getElementById("f_len").value = fit.suggest.max_model_len;
    const gb = (fit.weights_mb / 1024).toFixed(1);
    say(`About ${gb} GB of weights. Context length and memory were set to fit this machine; you can change them.`);
  } catch {
    say("");
  }
}

function setModelField(model) {
  const input = document.getElementById("f_model");
  const prev = input.value;
  for (const [key, p] of Object.entries(PROVIDERS)) {
    const m = p.models.find((x) => x.id === model);
    if (!m) continue;
    if (m.runtime && m.runtime !== selectedRuntime) setRuntimeForModel(m.runtime);
    pickProvider(key);
    input.value = model;
    document.querySelectorAll(".model-option").forEach((el) => el.classList.toggle("selected", el.dataset.model === model));
    applyFit(prev);
    return;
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
  const m = stem.match(/((?:UD-)?(?:MXFP4(?:_MOE)?|[IT]?Q\d[A-Z0-9_]*|BF16|F16|F32))$/i);
  return m ? m[1] : null;
}

/* The models a GGUF repo offers, the way the agent reads it
   (agent/executor_llama.py, gguf_sets): a single file, or every part of a
   split one with the sizes added up. The vision encoder (mmproj), the MTP
   heads and the draft models for speculative decoding are not models on
   their own (_DRAFTS in the agent). */
const GGUF_DRAFTS = ["mtp", "eagle", "eagle3", "dspark", "dflash", "draft"];
function ggufModels(siblings) {
  const groups = new Map();
  for (const f of siblings) {
    const path = f.rfilename || "";
    const low = path.toLowerCase();
    const folders = low.split("/").slice(0, -1);
    const name = low.split("/").pop();
    if (!low.endsWith(".gguf") || low.includes("mmproj") || GGUF_DRAFTS.some((d) => folders.includes(d))
        || GGUF_DRAFTS.some((d) => name.startsWith(d + "-"))) continue;
    const m = SPLIT_RE.exec(path);
    const key = m ? `split:${path.slice(0, m.index)}:${m[2]}` : `single:${path}`;
    if (!groups.has(key)) groups.set(key, { total: m ? Number(m[2]) : 1, parts: new Map(), first: null });
    const g = groups.get(key);
    g.parts.set(m ? Number(m[1]) : 1, f.size || 0);
    if (!m || Number(m[1]) === 1) g.first = path;
  }
  const out = [];
  for (const g of groups.values()) {
    const complete = g.parts.size === g.total && [...g.parts.keys()].every((n) => n >= 1 && n <= g.total);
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
  // the same rule the agent applies with no quantization given: the first
  // preferred one by file name, in repo order (UD-Q4_K_M counts as Q4_K_M)
  const auto = DEFAULT_QUANTS.map((d) => models.find((x) => x.file.includes(d))).find(Boolean) || models[0];
  // one entry per quantization: the agent takes the shortest file name
  const byQuant = new Map();
  for (const x of models) {
    const seen = byQuant.get(x.q.toLowerCase());
    if (!seen || x.file.length < seen.file.length) byQuant.set(x.q.toLowerCase(), x);
  }
  const quants = [...byQuant.values()].sort((a, b) => a.size - b.size);
  const gb = (n) => n ? ` · ${(n / 2 ** 30).toFixed(1)} GB` : "";
  select.innerHTML = `<option value="">Automatic: ${escapeHtml(auto.q)}${gb(auto.size)}</option>` +
    quants.map((x) => `<option value="${escapeHtml(x.q)}">${escapeHtml(x.q)}${gb(x.size)}</option>`).join("");
  select.value = wanted && quants.some((x) => x.q === wanted) ? wanted : "";
  row.classList.remove("hidden");
}

/* On vLLM there is nothing to choose: a model is quantized by whoever published
   it, and vLLM reads that from the repository. This field reports. */
async function showVllmQuant(repo) {
  const select = document.getElementById("f_quantization");
  const hint = document.getElementById("f_quantization_hint");
  if (!/^[\w.-]+\/[\w.-]+$/.test(repo || "")) {
    select.innerHTML = '<option value="">—</option>';
    hint.textContent = "Pick a model first.";
    return;
  }
  select.innerHTML = '<option value="">Reading the model…</option>';
  try {
    const res = await fetch(`https://huggingface.co/api/models/${repo}`);
    if (!res.ok) throw new Error("not found");
    const q = (((await res.json()).config || {}).quantization_config || {}).quant_method;
    if (q) {
      select.innerHTML = `<option value="">${escapeHtml(q.toUpperCase())}</option>`;
      hint.textContent = `Published quantized in ${q.toUpperCase()}; vLLM loads it that way on its own.`;
    } else {
      select.innerHTML = '<option value="">Full weights</option>';
      hint.textContent = "Not quantized. For a quantized one, pick a repository published that way (AWQ, GPTQ).";
    }
  } catch {
    select.innerHTML = '<option value="">Whatever the model says</option>';
    hint.textContent = "Could not read the repository; vLLM uses what it finds in the model.";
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
  // a link to one file of a GGUF repo, or a repo named GGUF, only makes sense
  // on llama.cpp: vLLM refuses a GGUF-only repo, and only after the deploy
  const gguf = e.target.value.includes(":") || /gguf/i.test(e.target.value.split("/").pop() || "");
  if (gguf && selectedRuntime !== "llama") setRuntimeForModel("llama");
  applyFit("");
});
document.getElementById("f_quant").addEventListener("change", () => applyFit(""));

/* ---- tuning: the optional overrides ----
   Fields are shown or hidden per runtime and never cleared on the way: going
   to vLLM and back finds llama's numbers where they were left. Only "Reset to
   automatic" empties them. */
const TUNING = [
  ["f_name", "name", "text"],
  ["f_kv", "kv_cache", "text"],
  ["f_thinking", "thinking", "text"],
  ["f_mtp", "mtp", "bool"],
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
  toast("Back to automatic");
}

/* ---- where ----
   This computer is always a place to run. The Pro module renders servers and
   rented GPUs into #whereCards (inside #whereSec) and hides #whereSec when it
   has none; the free cards stay out of its way. */
function renderWhereDefault() {
  const box = document.getElementById("whereDefault");
  if (!box) return;
  const c = lastCaps || {};
  const here = c.gpu ? "NVIDIA GPU" + (c.docker ? " · Docker" : "") + (c.vllm ? " · vLLM" : "")
    : "CPU or Apple GPU · llama.cpp";
  const pro = !!accountState.pro;
  const locked = (title, text) => `
    <button type="button" class="where-card locked" onclick="${pro ? "closeWizard();go('/machines');if(window.openAddMachine)openAddMachine()" : "openUpgrade()"}">
      <span class="wc-radio"></span>
      <span class="wc-main"><b>${title}</b><small>${text}</small></span>
      <span class="tag">${pro ? "Set up" : "Pro"}</span>
    </button>`;
  box.innerHTML = `
    <button type="button" class="where-card active">
      <span class="wc-radio"></span>
      <span class="wc-main"><b>This computer</b><small>${escapeHtml(here)}</small></span>
      <span class="tag tag-free">Free</span>
    </button>
    ${locked("Your server", pro ? "Add a machine you reach over SSH in Machines." : "Any machine you reach over SSH.")}
    ${locked("Rent a GPU", pro ? "Connect Runpod, Vast.ai or Verda in Machines." : "Runpod, Vast.ai or Verda, under an hourly limit you set.")}`;
  syncWhere();
}

function syncWhere() {
  const sec = document.getElementById("whereSec");
  const cards = document.getElementById("whereCards");
  const proShown = sec && !sec.classList.contains("hidden") && cards.children.length > 0;
  document.getElementById("whereDefault").classList.toggle("hidden", proShown);
}
new MutationObserver(syncWhere).observe(document.getElementById("whereSec"),
  { attributes: true, childList: true, subtree: true });

/* The name of the place picked, for the review: whatever card is active. */
function whereLabel() {
  const pro = document.querySelector("#whereSec:not(.hidden) #whereCards .active .tname, #whereSec:not(.hidden) #whereCards .active b");
  return pro ? pro.textContent.trim() : "This computer";
}

/* ---- the steps ---- */
const STEP_NAMES = { model: "Model", where: "Where", settings: "Settings", review: "Review" };
let wzSteps = ["model", "where", "settings", "review"];
let wzStep = "model";
let wzPoll = 0;

function openWizard() {
  editingId = null;
  runtimePicked = false;
  wzPoll++;
  wzSteps = ["model", "where", "settings", "review"];
  document.getElementById("wzTitle").textContent = "New deployment";
  document.getElementById("wzSub").textContent = "Four short steps. Nothing starts until the last one.";
  document.getElementById("f_model").value = "";
  document.getElementById("f_hf_token").value = "";
  document.getElementById("f_gpus").value = 1;
  document.getElementById("f_mem").value = 0.5;
  document.getElementById("f_len").value = 300;
  document.getElementById("f_tokens").value = 2048;
  document.getElementById("f_temp").value = 0;
  document.getElementById("f_port").value = "";
  lastFitMessage = "";
  lastFitBad = false;
  fillTuning(null);
  document.getElementById("provider_models").classList.add("hidden");
  document.getElementById("f_model").classList.add("hidden");
  document.getElementById("wizard").classList.remove("hidden");
  showStep("model");
  pickProvider("qwen");
  renderWhereDefault();
  try { onDeployModalOpen(); } catch (e) { console.error(e); }
  return recommendRuntime();
}
const openModal = openWizard;   // the Pro module opens it by this name

/* The form, filled in from a link on sursumai.com/models (takeDeployLink). */
async function openWizardWith({ model, ctx, mtp, mem, rt }) {
  if (!/^[\w.-]+\/[\w.-]+(:[\w.-]+)?$/.test(model)) return;
  await openWizard();
  setRuntimeForModel(rt === "vllm" || rt === "llama" ? rt : /gguf/i.test(model.split(":")[0]) ? "llama" : "vllm");
  setModelField(model);
  if (/^\d{3,7}$/.test(ctx || "")) document.getElementById("f_len").value = ctx;
  if (/^(0?\.\d+|1)$/.test(mem || "")) document.getElementById("f_mem").value = mem;
  document.getElementById("f_mtp").checked = Boolean(mtp);
  syncTuning();
}

async function openRedeploy(id) {
  const res = await fetch(`${API}/deploys/${id}`, { headers: authHeaders() });
  const d = await res.json();
  if (!res.ok) { toast(d.detail || "Could not load the deployment"); return; }
  editingId = id;
  wzPoll++;
  wzSteps = ["model", "settings", "review"];   // where it runs does not move
  document.getElementById("wzTitle").textContent = `Change ${displayName(d)}`;
  document.getElementById("wzSub").textContent = "It keeps answering with the old settings until the new ones are up.";
  const s = d.spec;
  lastFitMessage = "";
  document.getElementById("wizard").classList.remove("hidden");
  try { onDeployModalOpen(); } catch (e) { console.error(e); }
  setRuntime(s.runtime || "vllm");
  setModelField(s.model);
  document.getElementById("f_gpus").value = s.gpus || 1;
  document.getElementById("f_mem").value = s.gpu_memory_utilization || 0.5;
  document.getElementById("f_len").value = s.max_model_len || 300;
  document.getElementById("f_tokens").value = s.max_tokens || 2048;
  document.getElementById("f_temp").value = s.temperature ?? 0;
  document.getElementById("f_port").value = s.port ?? "";
  document.getElementById("f_hf_token").value = "";
  fillTuning(s);
  showStep("settings");
}

function closeWizard() {
  wzPoll++;
  editingId = null;
  document.getElementById("wizard").classList.add("hidden");
}
const closeModal = closeWizard;

function showStep(step) {
  wzStep = step;
  const at = wzSteps.indexOf(step);
  document.querySelectorAll("#wizard .wz-pane").forEach((p) => p.classList.toggle("active", p.dataset.step === step));
  const progress = step === "progress";
  document.getElementById("wzSteps").innerHTML = wzSteps.map((s, i) => {
    const state = progress || i < at ? "done" : i === at ? "now" : "next";
    return `<li class="st-${state}" ${state === "done" && !progress ? `onclick="showStep('${s}')"` : ""}>
      <span class="st-num">${i + 1}</span>${STEP_NAMES[s]}</li>`;
  }).join("");
  const back = document.getElementById("wzBack");
  const next = document.getElementById("wzNext");
  back.classList.toggle("invisible", at <= 0 || progress);
  next.disabled = false;
  document.getElementById("wzHint").textContent = "";
  if (step === "review") {
    next.textContent = editingId ? "Redeploy" : "Deploy";
    renderReview();
  } else if (!progress) {
    next.textContent = "Continue";
  }
  if (step === "settings") {
    const note = document.getElementById("wzFitNote");
    note.textContent = lastFitMessage;
    note.className = `notice ${lastFitBad ? "notice-warn" : "notice-info"}`;
    note.classList.toggle("hidden", !lastFitMessage);
  }
  if (step === "where") syncWhere();
  document.querySelector("#wizard .sheet-body").scrollTop = 0;
}

function wizardBack() {
  const at = wzSteps.indexOf(wzStep);
  if (at > 0) showStep(wzSteps[at - 1]);
}

function wizardNext() {
  if (wzStep === "progress") { const id = wzDeployId; closeWizard(); go(`/deployments/${id}`); return; }
  if (wzStep === "model" && !modelWithQuant()) {
    toast("Pick a model first");
    return;
  }
  if (wzStep === "review") { deploy(); return; }
  showStep(wzSteps[wzSteps.indexOf(wzStep) + 1]);
}

function renderReview() {
  const llama = selectedRuntime === "llama";
  const v = (id) => document.getElementById(id).value;
  const rows = [
    ["Model", `<code>${escapeHtml(modelWithQuant())}</code>`],
    ["Format", runtimeName(selectedRuntime)],
    ["Runs on", escapeHtml(editingId ? "Where it runs now" : whereLabel())],
    ["Context length", `${escapeHtml(v("f_len"))} tokens`],
    ["Longest answer", `${escapeHtml(v("f_tokens"))} tokens`],
    ["Temperature", escapeHtml(v("f_temp"))],
  ];
  if (!llama) rows.push(["GPU memory", `${Math.round(parseFloat(v("f_mem")) * 100)}% of the card`]);
  if (v("f_name").trim()) rows.unshift(["Name", escapeHtml(v("f_name").trim())]);
  const changed = TUNING.filter(([id, , kind]) => {
    const el = document.getElementById(id);
    if (id === "f_name" || id === "f_quantization" || el.closest(".field")?.classList.contains("hidden")) return false;
    return kind === "bool" ? el.checked : el.value.trim() !== "";
  }).map(([id]) => document.querySelector(`label[for="${id}"]`)?.textContent.trim()
                  || document.getElementById(id).closest("label")?.textContent.trim() || id);
  rows.push(["Advanced", changed.length ? escapeHtml(changed.join(", ")) : "Automatic"]);
  document.getElementById("wzReview").innerHTML = rows.map(([k, val]) => `<span>${k}</span><div>${val}</div>`).join("");
  let note = "";
  try { note = editingId ? "" : proReviewNote(); } catch (e) { console.error(e); }
  document.getElementById("wzReviewExtra").innerHTML =
    (note ? `<div class="notice notice-warn">${escapeHtml(note)}</div>` : "")
    + (lastFitMessage ? `<div class="notice ${lastFitBad ? "notice-warn" : "notice-info"}">${escapeHtml(lastFitMessage)}</div>` : "");
}

/* ---- deploy, then watch it come up ---- */
let wzDeployId = null;

async function deploy() {
  if (creating) return;
  let extra;
  try {
    // what the Pro module adds (the machine it runs on). It asks before
    // renting, and declining throws: nothing is sent.
    extra = editingId ? {} : proDeployFields();
  } catch {
    return;
  }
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
    ...extra,
  };
  if (!payload.model) { toast("Pick a model first"); showStep("model"); return; }

  creating = true;
  const next = document.getElementById("wzNext");
  next.disabled = true;
  next.textContent = editingId ? "Redeploying…" : "Deploying…";
  try {
    const url = editingId ? `${API}/deploys/${editingId}/redeploy` : `${API}/deploys`;
    const res = await fetch(url, {
      method: "POST", headers: { "Content-Type": "application/json", ...authHeaders() }, body: JSON.stringify(payload),
    });
    const data = await res.json();
    if (!res.ok) {
      next.disabled = false;
      next.textContent = editingId ? "Redeploy" : "Deploy";
      document.getElementById("wzReviewExtra").innerHTML =
        `<div class="notice notice-bad">${escapeHtml(typeof data.detail === "string" ? data.detail : "The deploy was refused.")}</div>`;
      return;
    }
    wzDeployId = data.id;
    loadDeploys();
    watchDeploy(data);
  } catch {
    next.disabled = false;
    next.textContent = editingId ? "Redeploy" : "Deploy";
    toast("Could not reach SursumAI");
  } finally {
    creating = false;
  }
}

async function watchDeploy(d) {
  const mine = ++wzPoll;
  document.getElementById("wzTitle").textContent = `Deploying ${displayName(d) || modelWithQuant()}`;
  document.getElementById("wzSub").textContent = "You can close this. It keeps going, and the deployment's page shows the same.";
  showStep("progress");
  const next = document.getElementById("wzNext");
  next.textContent = "Open the deployment";
  const box = document.getElementById("wzProgress");
  box.innerHTML = progressHTML({ status: "checking", spec: d.spec || {} });
  // a big download takes long, so this follows the deploy for as long as the
  // sheet is open; it stops on its own when it is closed
  while (mine === wzPoll) {
    await new Promise((r) => setTimeout(r, 2500));
    if (mine !== wzPoll) return;
    let cur = null;
    try {
      const res = await fetch(`${API}/deploys/${d.id}`, { headers: authHeaders() });
      if (res.ok) cur = await res.json();
    } catch { continue; }
    if (!cur || mine !== wzPoll) continue;
    if (cur.status === "healthy") {
      box.innerHTML = `<div class="done-state">
        <span class="done-mark good"></span>
        <h3>${escapeHtml(displayName(cur))} is running</h3>
        <p class="muted">Call it at <code>${escapeHtml(publicBaseUrl())}</code> with <code>model="${escapeHtml(cur.spec.model)}"</code>.</p>
        <div class="done-actions">
          <button class="btn btn-primary" onclick="closeWizard();go('/deployments/${cur.id}/playground')">Try it</button>
          <button class="btn" onclick="closeWizard();go('/deployments/${cur.id}/code')">Get the code</button>
        </div></div>`;
      next.textContent = "Done";
      loadDeploys();
      return;
    }
    if (cur.status === "failed") {
      box.innerHTML = `<div class="done-state">
        <span class="done-mark bad"></span>
        <h3>It did not start</h3>
        <p>${escapeHtml(cur.error || "The model server stopped.")}</p>
        <div class="done-actions">
          <button class="btn" onclick="closeWizard();go('/deployments/${cur.id}/logs')">Open the logs</button>
          <button class="btn" onclick="openRedeploy('${cur.id}')">Change settings and retry</button>
        </div></div>`;
      next.textContent = "Open the deployment";
      loadDeploys();
      return;
    }
    box.innerHTML = progressHTML(cur);
  }
}
