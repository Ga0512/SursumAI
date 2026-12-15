/* SursumAI dashboard — the shell.

   Four plain scripts, no build: this one (session, navigation, account, the
   shared helpers), deployments.js (the list and one deployment's page),
   wizard.js (deploying, step by step) and workspace.js (playground, router,
   API keys, settings). They share globals on purpose: the Pro module is a
   script served later and plugs into the same names. */

const API = "/api";

/* The URL people copy into their own code: absolute, and on the central's port.
   API is relative — fine for the browser, which goes through the web server's
   proxy, but a snippet with base_url="/api/v1" fails the moment someone pastes
   it into Python. The port is 8001 unless whoever runs this chose another one,
   which is why it is asked for instead of written here. */
let centralPort = 8001;

function publicBaseUrl() {
  return `${location.protocol}//${location.hostname}:${centralPort}/v1`;
}

async function loadConfig() {
  try {
    const res = await fetch(`${API}/meta/config`);
    if (res.ok) centralPort = (await res.json()).central_port || centralPort;
  } catch { /* the default is right for everyone who did not change it */ }
  document.querySelectorAll("#ovBaseUrl, #keysBaseUrl").forEach((el) => { el.textContent = publicBaseUrl(); });
}

/* ---- session ---- */
const TOKEN_KEY = "sg_token";
let authMode = "login";
let authSubmitting = false;
let dashTimer = null;

function getToken() { return localStorage.getItem(TOKEN_KEY); }

function authHeaders() {
  const t = getToken();
  return t ? { Authorization: `Bearer ${t}` } : {};
}

function showUser(user) {
  const label = user.name || user.email || "";
  document.getElementById("userName").textContent = label;
  document.getElementById("userInitial").textContent = (label[0] || "·").toUpperCase();
}

function clearSession() {
  if (dashTimer) clearInterval(dashTimer);
  dashTimer = null;
  lastDeployRefresh = null;
  localStorage.removeItem(TOKEN_KEY);
}

function toggleAuth() {
  if (authSubmitting) return;
  authMode = authMode === "login" ? "register" : "login";
  const register = authMode === "register";
  document.getElementById("authTitle").textContent = register ? "Create your account" : "Welcome back";
  document.getElementById("authSub").textContent = register
    ? "A local account, to deploy and manage your models."
    : "Sign in to your model workspace.";
  document.getElementById("auth_password").autocomplete = register ? "new-password" : "current-password";
  document.getElementById("authBtn").textContent = register ? "Create account" : "Sign in";
  document.getElementById("authToggle").textContent = register ? "I already have an account" : "Create account";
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
  btn.textContent = authMode === "register" ? "Creating account…" : "Signing in…";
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
    localStorage.setItem(TOKEN_KEY, data.token);
    showUser(data.user);
    document.getElementById("auth_password").value = "";
    enterApp();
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
  forgetAccountData();
  showView("login");
  document.getElementById("auth_email").value = "";
  document.getElementById("auth_password").value = "";
  authMode = "register";
  toggleAuth();
}

/* The next person to sign in on this browser starts at the Overview and sees
   nothing of the last one: not their deployments for the second before the
   list reloads, not their chats, not the page they were on. */
function forgetAccountData() {
  history.replaceState(null, "", location.pathname);
  lastDeploys = [];
  for (const store of [playHistories, chatHistories, chatSessions]) {
    for (const k of Object.keys(store)) delete store[k];
  }
  for (const id of ["depRows", "ovStats", "ovRecent", "poolsGrid", "keysList", "chatMessages",
                    "playMessages", "chatTarget", "dpEvents", "logsContent", "dpConfig", "navDeployCount"]) {
    const el = document.getElementById(id);
    if (el) el.innerHTML = "";
  }
}

function enterApp() {
  showView("dashboard");
  if (!location.hash) history.replaceState(null, "", "#/overview");
  renderRoute();
  loadDeploys();
  checkUpdate();
  loadAccount();
  if (!dashTimer) dashTimer = setInterval(tick, 5000);
}

/* One clock for the whole page: the list, and whatever the open page watches. */
function tick() {
  loadDeploys();
  if (route.page === "deployment") refreshDetail();
}

function restoreSession() {
  loadConfig();
  // Whoever opens localhost already installed SursumAI, so there is nothing
  // to sell them: no token means the login form, and a stored session shows
  // the app at once instead of flashing the form while /auth/me answers.
  if (!getToken()) { showView("login"); return; }
  showView("dashboard");
  fetch(`${API}/auth/me`, { headers: authHeaders() })
    .then((r) => (r.ok ? r.json() : null))
    .then((user) => {
      if (!user) { clearSession(); showView("login"); return; }
      showUser(user);
      enterApp();
    })
    .catch(() => { enterApp(); });
}

function showView(name) {
  document.getElementById("login").classList.toggle("hidden", name !== "login");
  document.getElementById("dashboard").classList.toggle("hidden", name !== "dashboard");
}

/* ---- update check ---- */
async function checkUpdate() {
  try {
    const res = await fetch(`${API}/meta/update`);
    if (!res.ok) return;
    const data = await res.json();
    if (data.current) document.getElementById("sbVersion").textContent = `SursumAI v${data.current}`;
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
    toast("Updating… SursumAI restarts in a few minutes. Reload when it is back.");
    document.getElementById("updateBannerText").textContent = "Updating… reload the page when SursumAI is back up.";
  } catch {
    toast("Could not reach server");
    btn.disabled = false;
    btn.textContent = "Update now";
  }
}

/* ---- navigation ----
   The address says where you are: #/deployments/<id>/logs survives a reload
   and the back button works, which a stack of modals never did. */
const PAGES = {
  overview: ["Overview", "Everything running in your workspace."],
  deployments: ["Deployments", "Every model you deployed, where it runs and how it is doing."],
  deployment: ["", ""],
  playground: ["Playground", "Talk to a model or a router before any code touches it."],
  router: ["Router", "Several models behind one name, each message sent to the right one."],
  machines: ["Machines", "Where your models can run: this computer, your servers, rented GPUs."],
  keys: ["API keys", "One OpenAI-compatible URL. One key for every model and router."],
  settings: ["Settings", "This installation, the runtimes on this computer, and your plan."],
};

let route = { page: "overview", id: null, tab: null };

function parseRoute() {
  const parts = location.hash.replace(/^#\/?/, "").split("/").filter(Boolean);
  if (parts[0] === "deployments" && parts[1]) return { page: "deployment", id: parts[1], tab: parts[2] || "overview" };
  return { page: PAGES[parts[0]] ? parts[0] : "overview", id: null, tab: null };
}

function go(path) {
  if (location.hash === "#" + path) renderRoute();
  else location.hash = path;
}

window.addEventListener("hashchange", () => { if (getToken()) renderRoute(); });

/* sursumai.com/models links here as #/new?model=org/name:Q4_K_M&ctx=32768&mtp=1:
   the New deployment form, filled in. It never starts anything; the person
   still goes through the steps and presses Deploy. */
function takeDeployLink() {
  const m = location.hash.match(/^#\/new\?(.*)$/);
  if (!m) return null;
  const q = new URLSearchParams(m[1]);
  history.replaceState(null, "", "#/deployments");
  return { model: q.get("model") || "", ctx: q.get("ctx"), mtp: q.get("mtp") === "1", mem: q.get("mem"),
           rt: q.get("rt") };
}

function renderRoute() {
  const link = takeDeployLink();
  const prev = route;
  route = parseRoute();
  const nav = route.page === "deployment" ? "deployments" : route.page;
  document.querySelectorAll(".sb-link").forEach((a) => a.classList.toggle("active", a.dataset.nav === nav));
  document.querySelectorAll(".page").forEach((p) => p.classList.toggle("active", p.dataset.page === route.page));
  // pages a Pro module added on its own (older modules) carry their view name
  document.querySelectorAll(".pro-view").forEach((el) =>
    el.classList.toggle("hidden", el.dataset.view !== route.page));
  const [title, sub] = PAGES[route.page];
  document.getElementById("pageTitle").textContent = title;
  document.getElementById("pageSub").textContent = sub;
  document.getElementById("crumbs").innerHTML = "";
  renderActions();
  document.getElementById("main").scrollTop = 0;
  if (prev.page === "deployment" && (route.page !== "deployment" || prev.id !== route.id)) leaveDetail();

  if (route.page === "overview" || route.page === "deployments") renderDeployLists();
  if (route.page === "deployment") openDetail(route.id, route.tab);
  if (route.page === "playground") loadChat();
  if (route.page === "router") loadPoolsView();
  if (route.page === "keys") loadApiKeys();
  if (route.page === "settings") loadSettings();
  if (route.page === "machines") renderMachinesPage();
  try { onProView(route.page); } catch (e) { console.error(e); }
  if (link) openWizardWith(link);
}

/* The old name, still called by Pro modules written for the tabbed layout. */
function switchDash(view) { go("/" + ({ deploys: "deployments", pools: "router", chat: "playground" }[view] || view)); }
function dashView() { return route.page; }

/* The header's action belongs to the page you are on. */
function renderActions() {
  const box = document.getElementById("pageActions");
  const p = route.page;
  if (p === "overview" || p === "deployments") {
    box.innerHTML = `<button class="btn btn-primary" onclick="openWizard()">New deployment</button>`;
  } else if (p === "router") {
    const none = !lastDeploys.some((d) => d.status === "healthy");
    box.innerHTML = `<button class="btn btn-primary" onclick="openPoolModal()" ${none ? "disabled title=\"Deploy a model first\"" : ""}>New router</button>`;
  } else {
    box.innerHTML = "";
  }
}

/* Machines without Pro: say what it is instead of a dead page. With Pro the
   module fills #machinesRoot itself. */
function renderMachinesPage() {
  const root = document.getElementById("machinesRoot");
  // a module that built its own page (or fills this one) owns it
  if (root.dataset.pro) return;
  if (document.querySelector('.pro-view[data-view="machines"]')) { root.innerHTML = ""; return; }
  if (accountState.pro) {
    root.innerHTML = `<div class="card"><p class="muted">Loading Pro…</p></div>`;
    return;
  }
  root.innerHTML = `
    <div class="card machines-upsell">
      <div class="where-preview">
        <div class="wp-item on"><b>This computer</b><span>Free. Every model runs here today.</span></div>
        <div class="wp-item"><b>Your servers</b><span>Any machine you reach over SSH.</span></div>
        <div class="wp-item"><b>Rented GPUs</b><span>Runpod, Vast.ai and Verda, under an hourly limit you set.</span></div>
      </div>
      <h2>Run models beyond this computer</h2>
      <p class="muted">Pro adds your servers and rented GPUs as places to deploy. Your code keeps calling the same URL.</p>
      <button class="btn btn-primary" onclick="openUpgrade()">See Pro</button>
    </div>`;
}

/* ---- helpers ---- */
function toast(msg) {
  const t = document.getElementById("toast");
  t.textContent = msg;
  t.classList.add("show");
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => t.classList.remove("show"), 2800);
}

/* ---- images in a chat: the button, a drop on the chat, or a paste ---- */
const MAX_IMAGE_BYTES = 10 * 1024 * 1024;
const NO_VISION = "This model cannot read images. Pick a vision model to send pictures.";

function imageFiles(list) {
  return [...(list || [])].filter((f) => f && /^image\//.test(f.type));
}

// the same three rules whichever way the picture arrived
function readImageFile(file, done) {
  if (!file) return;
  if (file.size > MAX_IMAGE_BYTES) { toast("Image too large (10 MB at most)"); return; }
  const reader = new FileReader();
  reader.onload = () => done(reader.result);
  reader.onerror = () => toast("Could not read that image");
  reader.readAsDataURL(file);
}

function draggingFiles(e) {
  return !!(e.dataTransfer && [...(e.dataTransfer.types || [])].includes("Files"));
}

// card: where a drop lands; input: the textarea a paste goes to;
// canAttach(): whether the model on the other end reads images
function wireImageDrop(card, input, canAttach, attach) {
  if (!card || !input) return;
  let depth = 0;   // dragenter/leave fire for every child the pointer crosses
  const off = () => { depth = 0; card.classList.remove("drop-on", "drop-no"); };
  card.addEventListener("dragenter", (e) => {
    if (!draggingFiles(e)) return;
    e.preventDefault();
    depth++;
    card.classList.add(canAttach() ? "drop-on" : "drop-no");
  });
  card.addEventListener("dragover", (e) => {
    if (!draggingFiles(e)) return;
    e.preventDefault();
    e.dataTransfer.dropEffect = canAttach() ? "copy" : "none";
  });
  card.addEventListener("dragleave", (e) => {
    if (!draggingFiles(e)) return;
    if (--depth <= 0) off();
  });
  card.addEventListener("drop", (e) => {
    if (!draggingFiles(e)) return;
    e.preventDefault();
    off();
    const [file] = imageFiles(e.dataTransfer.files);
    if (!file) { toast("Only images can be attached"); return; }
    if (!canAttach()) { toast(NO_VISION); return; }
    readImageFile(file, attach);
  });
  input.addEventListener("paste", (e) => {
    const items = [...((e.clipboardData && e.clipboardData.items) || [])];
    const item = items.find((i) => i.kind === "file" && /^image\//.test(i.type));
    if (!item) return;            // text pastes as text, as always
    e.preventDefault();
    if (!canAttach()) { toast(NO_VISION); return; }
    readImageFile(item.getAsFile(), attach);
  });
}

// a file dropped beside the chat would otherwise replace the dashboard with it
function guardPageDrops() {
  for (const type of ["dragover", "drop"]) {
    window.addEventListener(type, (e) => { if (draggingFiles(e)) e.preventDefault(); });
  }
}

function escapeHtml(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

async function copyText(text) {
  if (!text || text === "…") { toast("Nothing to copy yet"); return; }
  try { await navigator.clipboard.writeText(text); toast("Copied"); }
  catch { toast(text.length > 80 ? text.slice(0, 80) + "…" : text); }
}
const copyUrl = copyText;   // the Pro module calls it by this name

/* What the user calls this deployment: the name they gave it, or the model id. */
function displayName(d) {
  return (d.spec && d.spec.name) || (d.spec && d.spec.model) || "";
}

function shortDate(iso) {
  if (!iso) return "—";
  try { return new Date(iso).toLocaleDateString(); } catch { return iso; }
}

function timeAgo(iso) {
  const t = Date.parse(iso);
  if (!t) return "";
  const s = Math.max(0, (Date.now() - t) / 1000);
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.floor(s / 60)} min ago`;
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
  return `${Math.floor(s / 86400)} d ago`;
}

function fmtTokens(n) {
  if (n == null) return "—";
  if (n >= 1e6) return (n / 1e6).toFixed(2) + "M";
  if (n >= 1e3) return (n / 1e3).toFixed(1) + "k";
  return String(n);
}

/* renderMarkdown, for model replies, lives in markdown.js */

/* "Fast": ask for an answer without the model thinking first. The page sends
   the standard flag and the central turns it into what the model obeys. */
function noThinkBody(checkboxId) {
  const box = document.getElementById(checkboxId);
  return box && box.checked ? { chat_template_kwargs: { enable_thinking: false } } : {};
}

/* Read a streamed chat answer into a bubble: reasoning collapsed, the answer
   rendered as markdown when it ends. Shared by both chats. */
async function streamInto(res, bubble, onObject) {
  const box = bubble.parentElement;
  const thinkEl = bubble.querySelector(".think");
  const thinkBody = bubble.querySelector(".think-body");
  const contentEl = bubble.querySelector(".content");
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buf = "";
  const state = { started: false, error: null };
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buf += decoder.decode(value, { stream: true });
    state.started = true;
    let sep;
    while ((sep = buf.indexOf("\n\n")) >= 0) {
      const chunk = buf.slice(0, sep);
      buf = buf.slice(sep + 2);
      for (const line of chunk.split("\n")) {
        if (!line.startsWith("data:")) continue;
        const data = line.slice(5).trim();
        if (!data || data === "[DONE]") continue;
        let obj;
        try { obj = JSON.parse(data); } catch { continue; }
        if (obj.error) { state.error = typeof obj.error === "string" ? obj.error : (obj.error.message || "error"); return state; }
        if (onObject) onObject(obj);
        const delta = obj.choices && obj.choices[0] && obj.choices[0].delta;
        if (!delta) continue;
        if (delta.reasoning_content) {
          thinkEl.classList.remove("hidden");
          thinkBody.textContent += delta.reasoning_content;
        }
        if (delta.content) contentEl.textContent += delta.content;
        box.scrollTop = box.scrollHeight;
      }
    }
  }
  if (!contentEl.textContent && thinkEl.classList.contains("hidden")) contentEl.textContent = "(no content)";
  state.text = contentEl.textContent;
  if (state.text) contentEl.innerHTML = renderMarkdown(state.text);
  return state;
}

function chatBubble(box, role, html) {
  const empty = box.querySelector(".chat-empty");
  if (empty) empty.remove();
  const div = document.createElement("div");
  div.className = `msg ${role}`;
  div.innerHTML = html;
  box.appendChild(div);
  box.scrollTop = box.scrollHeight;
  return div;
}

/* A bubble waiting for the model: the orb says which wait it is. */
function pendingBubble(box, orbState) {
  return chatBubble(box, "assistant",
    '<details class="think hidden"><summary>Reasoning</summary><div class="think-body"></div></details>'
    + `<div class="content"><span class="orb" data-state="${orbState}"></span></div>`);
}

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
  const pro = !!accountState.pro;
  document.getElementById("planName").textContent = pro ? "Pro plan" : "Free plan";
  document.getElementById("planCta").textContent = accountState.warning
    ? "Check your Pro sign-in"
    : pro ? "Servers and rented GPUs are on" : "Go Pro: servers and rented GPUs";
  document.getElementById("planCard").classList.toggle("is-pro", pro);
  document.getElementById("planCard").classList.toggle("warn", !!accountState.warning);
  document.getElementById("navMachinesTag").classList.toggle("hidden", pro);
  document.getElementById("upgradeOffer").classList.toggle("hidden", pro);
  document.getElementById("upgradeActive").classList.toggle("hidden", !pro);
  document.getElementById("upgradeSub").textContent = pro
    ? "Machines is in the menu on the left."
    : "Run models beyond this computer.";
  if (pro) {
    // a revoked token keeps working until the signed answer expires; saying so
    // beats Pro disappearing one morning with no explanation
    const who = document.getElementById("licensedTo");
    who.textContent = accountState.warning || `Signed in as ${accountState.email || "your account"}.`;
    who.classList.toggle("warn", !!accountState.warning);
  }
  const buy = document.getElementById("upgradeBuy");
  const store = accountState.store;
  if (store && !store.includes("api.sursum.ai")) {
    buy.href = store;
    buy.textContent = "Go Pro";
    buy.classList.remove("disabled");
  } else {
    buy.removeAttribute("href");
    buy.textContent = "Coming soon";
    buy.classList.add("disabled");
  }
  const settings = document.getElementById("planSettingsBody");
  if (settings) {
    settings.innerHTML = pro
      ? `<div class="spec-row"><span class="dot dot-on"></span><b>Pro</b><span class="muted">${escapeHtml(accountState.warning || accountState.email || "active")}</span></div>
         <button class="btn btn-sm" onclick="openUpgrade()">Manage</button>`
      : `<p class="muted">Free: every model runs on this computer. Pro adds your servers and rented GPUs.</p>
         <button class="btn btn-sm btn-primary" onclick="openUpgrade()">Go Pro</button>`;
  }
  if (route.page === "machines") renderMachinesPage();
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
  if (!confirm("Sign this computer out of SursumAI Pro? Your account keeps working elsewhere.")) return;
  const res = await fetch(`${API}/meta/account`, { method: "DELETE", headers: authHeaders() });
  accountState = res.ok ? await res.json() : { pro: false, connected: false };
  renderAccount();
  toast("This computer is back to the free edition");
  onAccountChanged();
}

/* ---- the Pro module's interface ----
   Nothing of the Machines page is in these files. When the account is Pro and
   its module is loaded, the module serves its own script and styles, fetched
   here with the session (they are not public) and run in place. These defaults
   are what the free edition does: nothing. */
function onAccountChanged() {}
function proDeployFields() { return {}; }
function onProView(view) {}
function onDeployModalOpen() {}
/* Where a deploy runs, for its row (nothing to say when it is here), and the
   address to show for it. The Pro module overrides both. */
function deployWhere(d) { return ""; }
/* What the review step should say about the place picked (what renting
   costs, for one). Nothing to say about this computer. */
function proReviewNote() { return ""; }
function displayUrl(d) { return d.endpoint || "…"; }
/* The agent to ask about hardware and model fit: this computer's, unless the
   Pro module points them at the machine chosen in the deploy's "Where" step. */
function capsUrl() { return `${API}/meta/capabilities`; }
function fitUrl(model) {
  return `${API}/meta/model_fit?model=${encodeURIComponent(model)}&runtime=${selectedRuntime}`;
}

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
    // the module adds its pages after this one drew the current page
    script.onload = () => { if (getToken()) renderRoute(); };
    document.body.appendChild(script);
    proUiLoaded = true;
  } catch {}
}

document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  for (const [id, close] of [["wizard", () => closeWizard()], ["poolModal", () => closePoolModal()],
                             ["logsModal", () => closeLogs()], ["upgradeModal", () => closeUpgrade()]]) {
    if (!document.getElementById(id).classList.contains("hidden")) { close(); return; }
  }
});

document.addEventListener("DOMContentLoaded", () => {
  guardPageDrops();
  wirePlayImages();
  wireChatImages();
  restoreSession();
});
