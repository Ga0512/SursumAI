/* Run the dashboard's two chat senders for real, in node, against a canned
   SSE reply and a stub DOM.

   It exists because of one line. The Test tab of a deploy (`sendPlay`) carried
   `data-state="${isPool ? "judging" : "thinking"}"`, copied from `sendChat`
   where `isPool` is a local. Here it was an unbound identifier, so every
   message raised a ReferenceError inside the try -- before the assistant
   bubble was appended -- and the catch reported "Could not reach server" about
   a model that had already answered in 1.7 s. The tab had never worked, on any
   machine, and `node --check` cannot see it: the syntax is valid and the
   failure is at runtime. Only running the thing finds it.

   No npm, no jsdom: the dashboard has no build step and the CI has node. */

const fs = require("fs");
const path = require("path");
const vm = require("vm");

// the dashboard is four plain scripts sharing globals, loaded in this order
const SRC = ["app.js", "markdown.js", "deployments.js", "wizard.js", "workspace.js"]
  .map((f) => path.join(__dirname, "..", "web", f));

/* --- the smallest DOM that app.js can run against ------------------------ */

function el(id) {
  const self = {
    id,
    value: "",
    textContent: "",
    innerHTML: "",
    checked: false,
    disabled: false,
    hidden: false,
    scrollTop: 0,
    scrollHeight: 0,
    children: [],
    style: {},
    dataset: {},
    files: [],
    classList: {
      _s: new Set(),
      add(c) { this._s.add(c); },
      remove(c) { this._s.delete(c); },
      toggle(c, on) { on ? this._s.add(c) : this._s.delete(c); },
      contains(c) { return this._s.has(c); },
    },
    addEventListener() {},
    removeEventListener() {},
    appendChild(c) { c.parentElement = self; self.children.push(c); return c; },
    removeChild() {},
    remove() {},
    insertAdjacentHTML() {},
    focus() {},
    click() {},
    setAttribute() {},
    removeAttribute() {},
    getAttribute() { return null; },
    closest() { return null; },
    /* one stable element per selector, so that `contentEl.textContent +=`
       accumulates somewhere the test can read back */
    _q: new Map(),
    querySelector(sel) {
      if (!self._q.has(sel)) self._q.set(sel, el(id + sel));
      return self._q.get(sel);
    },
    querySelectorAll() { return []; },
  };
  return self;
}

const made = new Map();
const byId = (id) => {
  if (!made.has(id)) made.set(id, el(id));
  return made.get(id);
};

const sandbox = {
  console,
  TextDecoder,
  TextEncoder,
  AbortController,
  setTimeout,
  clearTimeout,
  setInterval: () => 0,
  clearInterval: () => {},
  Date,
  JSON,
  Math,
  document: {
    getElementById: byId,
    createElement: () => el("new"),
    querySelector: () => el("q"),
    querySelectorAll: () => [],
    addEventListener: () => {},
    body: el("body"),
    documentElement: el("html"),
  },
  localStorage: {
    _m: new Map(),
    getItem(k) { return this._m.has(k) ? this._m.get(k) : null; },
    setItem(k, v) { this._m.set(k, String(v)); },
    removeItem(k) { this._m.delete(k); },
  },
  location: { href: "http://localhost:3000/", hostname: "localhost", origin: "http://localhost:3000", search: "" },
  navigator: { clipboard: { writeText: async () => {} }, userAgent: "node" },
  fetch: async () => { throw new Error("no fetch stubbed yet"); },
  alert: () => {},
  requestAnimationFrame: (f) => f(),
  addEventListener: () => {},
  history: { replaceState() {} },
  MutationObserver: class { observe() {} },
};
sandbox.window = sandbox;
sandbox.globalThis = sandbox;

/* --- load the scripts, then reach into their scope ----------------------- */

const source = SRC.map((f) => fs.readFileSync(f, "utf8")).join(";\n") + `
;globalThis.__harness = {
  sendPlay, sendChat, loadDeploys, submitAuth, refreshQuants,
  setDetail(v) { detailId = v; },
  setRuntime(v) { selectedRuntime = v; },
  play: () => document.getElementById("playMessages"),
  chat: () => document.getElementById("chatMessages"),
};`;

vm.createContext(sandbox);
vm.runInContext(source, sandbox, { filename: "web/*.js" });
const H = sandbox.__harness;

/* --- the canned reply ---------------------------------------------------- */

function sseReply(text) {
  const frames = text.split(" ").map(
    (w) => `data: ${JSON.stringify({ choices: [{ delta: { content: w + " " } }] })}\n\n`
  );
  frames.push("data: [DONE]\n\n");
  let i = 0;
  return {
    ok: true,
    status: 200,
    json: async () => ({}),
    body: {
      getReader: () => ({
        read: async () =>
          i < frames.length
            ? { done: false, value: new TextEncoder().encode(frames[i++]) }
            : { done: true, value: undefined },
      }),
    },
  };
}

/* --- the tests ----------------------------------------------------------- */

const failures = [];
const check = (name, cond, detail) => {
  if (!cond) failures.push(`${name}: ${detail}`);
  else console.log(`  ok  ${name}`);
};

async function run(label, send, prepare) {
  const bubbles = [];
  sandbox.fetch = async () => sseReply("Hey there");
  prepare();
  /* the catch in both senders swallows everything, so watch what it renders */
  const box = label === "sendPlay" ? H.play() : H.chat();
  box.children.length = 0;
  const seen = [];
  const original = box.appendChild;
  box.appendChild = (c) => { seen.push(c); return original.call(box, c); };
  await send();
  box.appendChild = original;

  const html = seen.map((c) => String(c.innerHTML || "")).join("\n");
  check(`${label} does not report a failure`,
        !/Could not reach (the )?server|started and then stopped/.test(html),
        `rendered an error instead of the answer:\n${html}`);
  check(`${label} creates the assistant bubble`,
        seen.some((c) => c.className === "msg assistant"),
        `no assistant bubble -- the function threw before appending it:\n${html}`);
  /* the real assertion: the tokens reached the bubble */
  const answered = seen.some(
    (c) => (c.querySelector(".content").textContent || "").includes("Hey there"));
  check(`${label} renders the streamed answer`, answered,
        "the tokens never reached the bubble");
  return bubbles;
}

(async () => {
  console.log("dashboard senders:");
  await run("sendPlay", () => H.sendPlay(), () => {
    H.setDetail("deploy-123");
    byId("playInput").value = "hey";
  });
  await run("sendChat", () => H.sendChat(), () => {
    byId("chatInput").value = "hey";
    byId("chatTarget").value = "deploy-123";
  });

  console.log("sign in:");
  byId("auth_email").value = "person@example.com";
  byId("auth_password").value = "wrong-password";
  let finishAuth;
  let authRequests = 0;
  sandbox.fetch = () => {
    authRequests++;
    return new Promise((resolve) => { finishAuth = resolve; });
  };
  const pendingAuth = H.submitAuth();
  await H.submitAuth();
  check("sign in ignores duplicate submissions", authRequests === 1, "sent duplicate login requests");
  check("sign in indicates pending request", byId("authBtn").disabled, "button was still enabled");
  finishAuth({ ok: false, json: async () => ({ detail: "Incorrect email or password" }) });
  await pendingAuth;
  check("failed sign in restores the form", !byId("authBtn").disabled && !byId("authToggle").disabled,
    "form stayed disabled");
  check("failed sign in explains the error", byId("toast").textContent === "Incorrect email or password",
    "error was not shown");

  console.log("dashboard refresh:");
  sandbox.localStorage.setItem("sg_token", "test-session");
  sandbox.fetch = async () => ({ ok: true, status: 200, json: async () => [] });
  await H.loadDeploys();
  check("empty workspace explains the next step",
    !byId("ovStart").classList.contains("hidden"), "missing onboarding");
  const lastGrid = byId("ovStats").innerHTML;
  sandbox.fetch = async () => { throw new Error("offline"); };
  await H.loadDeploys();
  check("offline refresh preserves the last data",
    byId("ovStats").innerHTML === lastGrid, "last data was removed");
  check("offline refresh warns that data is stale",
    !byId("connNotice").classList.contains("hidden") &&
    byId("connNotice").textContent.includes("Connection interrupted"), "missing stale-data warning");
  sandbox.fetch = async () => ({ ok: true, status: 200, json: async () => [] });
  await H.loadDeploys();
  check("recovery clears the connection warning",
    byId("connNotice").classList.contains("hidden"), "warning remained after recovery");
  sandbox.fetch = async () => ({ ok: false, status: 401 });
  await H.loadDeploys();
  check("expired session returns to sign in",
    sandbox.localStorage.getItem("sg_token") === null &&
    !byId("login").classList.contains("hidden"), "expired session stayed active");

  /* --- the quantization list of a repo whose models are all split ------- */
  /* unsloth/Qwen4-35B-A3B-GGUF as Hugging Face lists it (a part of it): every
     model is two parts in its own folder, and the only single files are the
     MTP heads and the mmproj. The list offered the MTP heads and nothing else,
     and deploying one died with "unknown model architecture". */
  console.log("quantizations:");
  const GB = 2 ** 30;
  const qwen4 = [
    ["MTP/mtp-Qwen4-35B-A3B-Q4_K.gguf", 1.47],
    // each mark alone is enough: the folder, or the name
    ["MTP/Qwen4-35B-A3B-Q8_0.gguf", 1.87], ["mtp-Qwen4-35B-A3B-Q5_K.gguf", 1.57],
    ["UD-IQ1_S/Qwen4-35B-A3B-UD-IQ1_S-00001-of-00002.gguf", 9.08],
    ["UD-IQ1_S/Qwen4-35B-A3B-UD-IQ1_S-00002-of-00002.gguf", 10.73],
    ["UD-Q4_K_M/Qwen4-35B-A3B-UD-Q4_K_M-00002-of-00002.gguf", 10.73],
    ["UD-Q4_K_M/Qwen4-35B-A3B-UD-Q4_K_M-00001-of-00002.gguf", 22.04],
    ["UD-Q6_K/Qwen4-35B-A3B-UD-Q6_K-00001-of-00002.gguf", 27.18],     // part 2 missing
    ["mmproj-BF16.gguf", 0.84],
  ].map(([rfilename, gb]) => ({ rfilename, size: Math.round(gb * GB) }));
  H.setRuntime("llama");
  byId("f_model").value = "unsloth/Qwen4-35B-A3B-GGUF";
  sandbox.fetch = async () => ({ ok: true, json: async () => ({ siblings: qwen4 }) });
  await H.refreshQuants();
  const options = byId("f_quant").innerHTML;
  check("split models are offered",
    options.includes('value="UD-Q4_K_M"') && options.includes('value="UD-IQ1_S"'), options);
  check("a split model is offered at the size of all its parts",
    options.includes("UD-Q4_K_M · 32.8 GB") && options.includes("UD-IQ1_S · 19.8 GB"), options);
  check("the MTP heads and the vision encoder are not offered as models",
    !/value="Q4_K"|value="Q8_0"|value="Q5_K"|BF16/.test(options), options);
  check("a split model with a part missing is not offered", !options.includes("UD-Q6_K"), options);
  check("Auto names what the agent will pick (UD-Q4_K_M, not the smallest)",
    options.includes("Automatic: UD-Q4_K_M · 32.8 GB"), options);
  check("the quantization row is shown",
    !byId("quant_row").classList.contains("hidden"), "row hidden");

  if (failures.length) {
    console.error("\nFAILED");
    for (const f of failures) console.error("  " + f);
    process.exit(1);
  }
  console.log("\nall good");
})();
