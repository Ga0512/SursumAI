/* Markdown and math for model answers, with no library.

   The old renderer was five regex replacements over the whole text: an escaped
   `\*` inside bold (`**Gomez\* †**`) left the asterisks on screen, `---` stayed
   a row of dashes, and there were no tables, numbered lists, links or math.
   This reads the answer the way markdown is written: blocks first (code,
   math, headings, rules, quotes, lists, tables, paragraphs), then the inline
   marks inside each block.

   Everything the model wrote is escaped before it becomes HTML. The only tags
   in the output are the ones built here, and a link is only ever http(s).

   Math is drawn by a small TeX reader (texToHtml): fractions, roots, sub- and
   superscripts, Greek, operators, accents, \text, \mathbb and matrices. The
   dashboard has no build step and no guaranteed internet, so no KaTeX. */

const MD_SLOT = /\u0000(\d+)\u0000/g;

function renderMarkdown(text) {
  const slots = [];
  const keep = (html) => `\u0000${slots.push(html) - 1}\u0000`;
  const src = String(text ?? "").replace(/\u0000/g, "").replace(/\r\n?/g, "\n");
  let html = mdBlocks(src.split("\n"), keep);
  // slots can hold slots (a link around bold, a list item with code)
  for (let pass = 0; pass < 8 && html.includes("\u0000"); pass++) {
    html = html.replace(MD_SLOT, (_, n) => slots[Number(n)]);
  }
  return `<div class="md">${html}</div>`;
}

/* ---- blocks ---- */

const MD_FENCE = /^ {0,3}(`{3,}|~{3,})\s*([\w+#.-]*)/;
const MD_HEADING = /^ {0,3}(#{1,6})\s+(.*?)\s*#*\s*$/;
const MD_RULE = /^ {0,3}([-*_])(?:\s*\1){2,}\s*$/;
const MD_ITEM = /^(\s*)([-*+]|\d{1,9}[.)])\s+(.*)$/;
const MD_TABLE_SEP = /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$/;

function mdBlocks(lines, keep) {
  const out = [];
  let para = [];
  const flush = () => {
    if (para.length) out.push(`<p>${para.map((l) => mdInline(l.trim(), keep)).join("<br>")}</p>`);
    para = [];
  };
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];

    // fenced code: an unclosed fence is code still arriving
    let m = line.match(MD_FENCE);
    if (m) {
      flush();
      const fence = m[1];
      const body = [];
      for (i++; i < lines.length && !lines[i].trim().startsWith(fence); i++) body.push(lines[i]);
      i++;
      out.push(mdCode(body.join("\n"), m[2]));
      continue;
    }

    // display math: $$ … $$ or \[ … \], on one line or several
    const t = line.trim();
    if (t.startsWith("$$") || t.startsWith("\\[")) {
      const close = t.startsWith("$$") ? "$$" : "\\]";
      const first = t.slice(2);
      let body = null;
      let end = i;
      let after = "";
      const k = first.indexOf(close);
      if (k >= 0) {
        body = first.slice(0, k);
        after = first.slice(k + 2);
      } else {
        const acc = [first];
        for (let j = i + 1; j < lines.length; j++) {
          const c = lines[j].indexOf(close);
          if (c >= 0) { acc.push(lines[j].slice(0, c)); after = lines[j].slice(c + 2); body = acc.join("\n"); end = j; break; }
          acc.push(lines[j]);
        }
      }
      if (body !== null && body.trim()) {
        flush();
        out.push(keep(`<div class="md-math-block">${texToHtml(body.trim(), true)}</div>`));
        if (after.trim()) para.push(after);
        i = end + 1;
        continue;
      }
    }

    if (!t) { flush(); i++; continue; }

    m = line.match(MD_HEADING);
    if (m) {
      flush();
      const n = m[1].length;
      out.push(`<h${n}>${mdInline(m[2], keep)}</h${n}>`);
      i++;
      continue;
    }

    if (MD_RULE.test(line)) { flush(); out.push("<hr>"); i++; continue; }

    if (/^ {0,3}>/.test(line)) {
      flush();
      const quoted = [];
      while (i < lines.length && /^ {0,3}>/.test(lines[i])) quoted.push(lines[i++].replace(/^ {0,3}> ?/, ""));
      out.push(`<blockquote>${mdBlocks(quoted, keep)}</blockquote>`);
      continue;
    }

    if (line.includes("|") && i + 1 < lines.length && MD_TABLE_SEP.test(lines[i + 1])) {
      flush();
      const rows = [line];
      const sep = lines[i + 1];
      for (i += 2; i < lines.length && lines[i].includes("|") && lines[i].trim(); i++) rows.push(lines[i]);
      out.push(mdTable(rows, sep, keep));
      continue;
    }

    if (MD_ITEM.test(line)) {
      flush();
      const items = [];
      while (i < lines.length) {
        const im = lines[i].match(MD_ITEM);
        if (im) {
          items.push({ indent: im[1].replace(/\t/g, "    ").length, marker: im[2], text: im[3] });
          i++;
        } else if (lines[i].trim() && /^\s{2,}/.test(lines[i]) && items.length) {
          items[items.length - 1].text += "\n" + lines[i].trim();     // a wrapped item
          i++;
        } else if (!lines[i].trim()) {
          // a blank line ends the list unless the list goes on after it
          let j = i;
          while (j < lines.length && !lines[j].trim()) j++;
          if (j < lines.length && (MD_ITEM.test(lines[j]) || /^\s{2,}\S/.test(lines[j]))) { i = j; continue; }
          break;
        } else {
          break;
        }
      }
      out.push(mdList(items, keep));
      continue;
    }

    para.push(line);
    i++;
  }
  flush();
  return out.join("");
}

function mdCode(code, lang) {
  const label = lang ? `<span class="md-lang">${escapeHtml(lang)}</span>` : "";
  return `<pre class="md-pre">${label}<code>${escapeHtml(code)}</code></pre>`;
}

function mdList(items, keep) {
  let html = "";
  const stack = [];   // {indent, tag}
  const open = (it) => {
    const ordered = /\d/.test(it.marker);
    const tag = ordered ? "ol" : "ul";
    const start = ordered && parseInt(it.marker, 10) !== 1 ? ` start="${parseInt(it.marker, 10)}"` : "";
    stack.push({ indent: it.indent, tag });
    return `<${tag}${start}>`;
  };
  const item = (it) => {
    let text = it.text;
    let box = "";
    const task = text.match(/^\[([ xX])\]\s+/);
    if (task) {
      box = `<span class="md-task">${task[1] === " " ? "☐" : "☑"}</span> `;
      text = text.slice(task[0].length);
    }
    return `<li>${box}${text.split("\n").map((l) => mdInline(l, keep)).join("<br>")}`;
  };
  for (const it of items) {
    const tag = /\d/.test(it.marker) ? "ol" : "ul";
    while (stack.length > 1 && it.indent < stack[stack.length - 1].indent) {
      html += `</li></${stack.pop().tag}>`;
    }
    const top = stack[stack.length - 1];
    if (!top) {
      html += open(it) + item(it);
    } else if (it.indent > top.indent) {
      html += open(it) + item(it);                     // nested inside the open item
    } else if (top.tag !== tag) {
      html += `</li></${stack.pop().tag}>` + open(it) + item(it);
    } else {
      html += "</li>" + item(it);
    }
  }
  while (stack.length) html += `</li></${stack.pop().tag}>`;
  return html;
}

function mdCells(row) {
  const cells = [];
  let cur = "";
  const s = row.trim().replace(/^\|/, "").replace(/\|$/, "");
  for (let k = 0; k < s.length; k++) {
    // \| is a pipe inside a cell, code included (as GitHub reads it)
    if (s[k] === "\\" && s[k + 1] === "|") { cur += "|"; k++; continue; }
    if (s[k] === "|") { cells.push(cur.trim()); cur = ""; continue; }
    cur += s[k];
  }
  cells.push(cur.trim());
  return cells;
}

function mdTable(rows, sep, keep) {
  const align = mdCells(sep).map((c) =>
    c.startsWith(":") && c.endsWith(":") ? "center" : c.endsWith(":") ? "right" : c.startsWith(":") ? "left" : "");
  const cell = (tag, text, k) =>
    `<${tag}${align[k] ? ` style="text-align:${align[k]}"` : ""}>${mdInline(text, keep)}</${tag}>`;
  const head = mdCells(rows[0]);
  const body = rows.slice(1).map((r) => {
    const cells = mdCells(r);
    return `<tr>${head.map((_, k) => cell("td", cells[k] || "", k)).join("")}</tr>`;
  });
  return `<div class="md-table"><table><thead><tr>${head.map((h, k) => cell("th", h, k)).join("")}</tr></thead>`
    + `<tbody>${body.join("")}</tbody></table></div>`;
}

/* ---- inline ---- */

function mdLink(url, label) {
  return `<a href="${url}" target="_blank" rel="noopener noreferrer">${label}</a>`;
}

function mdInline(s, keep) {
  // code spans first: nothing inside them is markdown or math
  s = s.replace(/(`+)([\s\S]*?[^`])\1(?!`)/g, (_, _t, code) =>
    keep(`<code class="md-code">${escapeHtml(code.replace(/^ (.+) $/, "$1"))}</code>`));
  // math: \( … \) and $ … $ (a $ followed by a space, or a closing one followed
  // by a digit, is money: "$5 and $10" stays text)
  s = s.replace(/\\\((.+?)\\\)/g, (_, tex) => keep(`<span class="md-math">${texToHtml(tex)}</span>`));
  s = s.replace(/(^|[^\\$\w])\$(?![\s$])([^$\n]*?[^\s\\$])\$(?![\d$])/g, (_, pre, tex) =>
    pre + keep(`<span class="md-math">${texToHtml(tex)}</span>`));
  s = s.replace(/(^|[^\\$\w])\$([^\s$\\])\$(?![\d$])/g, (_, pre, tex) =>
    pre + keep(`<span class="md-math">${texToHtml(tex)}</span>`));
  // a backslash before a mark makes it a plain character
  s = s.replace(/\\([\\`*_{}\[\]()#+\-.!|~<>$])/g, (_, c) => keep(escapeHtml(c)));
  s = escapeHtml(s);
  // links, then bare addresses; only http(s) ever becomes a link
  s = s.replace(/!?\[([^\]]+)\]\(\s*(https?:\/\/[^\s)]+?)(?:\s+&quot;[^&]*&quot;)?\s*\)/g,
    (_, label, url) => keep(mdLink(url, label)));
  s = s.replace(/(^|[\s(])(https?:\/\/[^\s<]*[^\s<.,;:!?)'"])/g, (_, pre, url) => pre + keep(mdLink(url, url)));
  // emphasis
  s = s.replace(/\*\*\*(?=\S)([\s\S]*?\S)\*\*\*/g, "<strong><em>$1</em></strong>");
  s = s.replace(/\*\*(?=\S)([\s\S]*?\S)\*\*/g, "<strong>$1</strong>");
  s = s.replace(/(^|[^\w])__(?=\S)([\s\S]*?\S)__(?!\w)/g, "$1<strong>$2</strong>");
  s = s.replace(/(^|[^*\w])\*(?=[^\s*])([^*]*?[^\s*]|[^\s*])\*(?![*\w])/g, "$1<em>$2</em>");
  s = s.replace(/(^|[^\w])_(?=[^\s_])([^_]*?[^\s_]|[^\s_])_(?!\w)/g, "$1<em>$2</em>");
  s = s.replace(/~~(?=\S)([\s\S]*?\S)~~/g, "<del>$1</del>");
  return s;
}

/* ---- TeX ---- */

const TEX_SYMBOLS = {
  alpha: "α", beta: "β", gamma: "γ", delta: "δ", epsilon: "ϵ", varepsilon: "ε", zeta: "ζ", eta: "η",
  theta: "θ", vartheta: "ϑ", iota: "ι", kappa: "κ", lambda: "λ", mu: "μ", nu: "ν", xi: "ξ", pi: "π",
  varpi: "ϖ", rho: "ρ", varrho: "ϱ", sigma: "σ", varsigma: "ς", tau: "τ", upsilon: "υ", phi: "ϕ",
  varphi: "φ", chi: "χ", psi: "ψ", omega: "ω", Gamma: "Γ", Delta: "Δ", Theta: "Θ", Lambda: "Λ",
  Xi: "Ξ", Pi: "Π", Sigma: "Σ", Upsilon: "Υ", Phi: "Φ", Psi: "Ψ", Omega: "Ω",
  times: "×", cdot: "·", div: "÷", pm: "±", mp: "∓", ast: "∗", star: "⋆", circ: "∘", bullet: "•",
  leq: "≤", le: "≤", geq: "≥", ge: "≥", neq: "≠", ne: "≠", approx: "≈", equiv: "≡", sim: "∼",
  simeq: "≃", cong: "≅", propto: "∝", ll: "≪", gg: "≫", prec: "≺", succ: "≻",
  in: "∈", notin: "∉", ni: "∋", subset: "⊂", subseteq: "⊆", supset: "⊃", supseteq: "⊇", cup: "∪",
  cap: "∩", emptyset: "∅", varnothing: "∅", setminus: "∖", forall: "∀", exists: "∃", nexists: "∄",
  neg: "¬", lnot: "¬", land: "∧", wedge: "∧", lor: "∨", vee: "∨", oplus: "⊕", otimes: "⊗", odot: "⊙",
  to: "→", rightarrow: "→", leftarrow: "←", gets: "←", leftrightarrow: "↔", Rightarrow: "⇒",
  Leftarrow: "⇐", Leftrightarrow: "⇔", implies: "⇒", iff: "⇔", mapsto: "↦", uparrow: "↑",
  downarrow: "↓", longrightarrow: "⟶", longleftarrow: "⟵", hookrightarrow: "↪",
  infty: "∞", partial: "∂", nabla: "∇", sum: "∑", prod: "∏", coprod: "∐", int: "∫", iint: "∬",
  iiint: "∭", oint: "∮", bigcup: "⋃", bigcap: "⋂", ldots: "…", cdots: "⋯", vdots: "⋮", ddots: "⋱",
  dots: "…", prime: "′", angle: "∠", perp: "⊥", parallel: "∥", mid: "∣", top: "⊤", bot: "⊥",
  langle: "⟨", rangle: "⟩", lfloor: "⌊", rfloor: "⌋", lceil: "⌈", rceil: "⌉", lvert: "|",
  rvert: "|", vert: "|", Vert: "‖", lVert: "‖", rVert: "‖", hbar: "ℏ", ell: "ℓ", Re: "ℜ", Im: "ℑ",
  aleph: "ℵ", wp: "℘", deg: "°", checkmark: "✓", therefore: "∴", because: "∵",
  quad: " ", qquad: "  ", ",": " ", ":": " ", ";": " ", "!": "",
  " ": " ", "{": "{", "}": "}", "%": "%", "$": "$", "&": "&", "#": "#", "_": "_", "|": "‖",
  backslash: "\\", lbrace: "{", rbrace: "}", lbrack: "[", rbrack: "]", colon: ":",
};
const TEX_FUNCTIONS = new Set(["sin", "cos", "tan", "cot", "sec", "csc", "arcsin", "arccos", "arctan",
  "sinh", "cosh", "tanh", "log", "ln", "lg", "exp", "lim", "max", "min", "sup", "inf", "det", "dim",
  "ker", "gcd", "arg", "Pr", "liminf", "limsup", "mod", "bmod"]);
// how TeX spaces things: a relation gets room on both sides, a binary operator
// a little less, and an operator with nothing on its left is unary (−x)
const TEX_RELATIONS = new Set(["leq", "le", "geq", "ge", "neq", "ne", "approx", "equiv", "sim",
  "simeq", "cong", "propto", "ll", "gg", "prec", "succ", "in", "notin", "ni", "subset", "subseteq",
  "supset", "supseteq", "to", "rightarrow", "leftarrow", "gets", "leftrightarrow", "Rightarrow",
  "Leftarrow", "Leftrightarrow", "implies", "iff", "mapsto", "longrightarrow", "longleftarrow",
  "hookrightarrow", "mid", "parallel", "perp"]);
const TEX_BINARY = new Set(["times", "cdot", "div", "pm", "mp", "ast", "star", "circ", "bullet",
  "cup", "cap", "setminus", "land", "wedge", "lor", "vee", "oplus", "otimes", "odot"]);
const TEX_ACCENTS = { hat: "̂", widehat: "̂", tilde: "̃", widetilde: "̃",
  vec: "⃗", dot: "̇", ddot: "̈", acute: "́", grave: "̀", breve: "̆",
  check: "̌" };
const TEX_BB = { R: "ℝ", N: "ℕ", Z: "ℤ", Q: "ℚ", C: "ℂ", P: "ℙ", E: "𝔼", H: "ℍ", F: "𝔽", 1: "𝟙" };
const TEX_CAL = { A: "𝒜", B: "ℬ", C: "𝒞", D: "𝒟", E: "ℰ", F: "ℱ", G: "𝒢", H: "ℋ", I: "ℐ", J: "𝒥",
  K: "𝒦", L: "ℒ", M: "ℳ", N: "𝒩", O: "𝒪", P: "𝒫", Q: "𝒬", R: "ℛ", S: "𝒮", T: "𝒯", U: "𝒰",
  V: "𝒱", W: "𝒲", X: "𝒳", Y: "𝒴", Z: "𝒵" };
const TEX_BRACKETS = { pmatrix: ["(", ")"], bmatrix: ["[", "]"], Bmatrix: ["{", "}"],
  vmatrix: ["|", "|"], Vmatrix: ["‖", "‖"], cases: ["{", ""] };
// sizing and spacing commands that take nothing and draw nothing
const TEX_SIZED = new Set(["left", "right", "middle", "big", "Big", "bigg", "Bigg", "bigl", "bigr",
  "Bigl", "Bigr", "biggl", "biggr"]);
// in a display block these take their limits above and below, as TeX sets them
const TEX_BIG_OPS = new Set(["sum", "prod", "coprod", "bigcup", "bigcap", "lim", "max", "min", "sup",
  "inf", "liminf", "limsup", "argmax", "argmin"]);
const TEX_IGNORED = new Set(["displaystyle", "textstyle", "scriptstyle", "limits",
  "nolimits", "nonumber", "notag", "label"]);

function texToHtml(src, display = false) {
  let i = 0;
  let script = 0;      // inside a sub- or superscript, TeX sets things tight
  const esc = (c) => escapeHtml(c);
  const peek = () => src[i];

  function skipSpaces() { while (i < src.length && /\s/.test(src[i])) i++; }

  function readGroupRaw() {
    // the raw text of {…} (for \text and environment names), or one char
    skipSpaces();
    if (src[i] !== "{") return src[i++] || "";
    let depth = 0;
    const start = ++i;
    for (; i < src.length; i++) {
      if (src[i] === "\\") { i++; continue; }
      if (src[i] === "{") depth++;
      else if (src[i] === "}") { if (depth === 0) break; depth--; }
    }
    const raw = src.slice(start, i);
    i++;
    return raw;
  }

  function arg() {
    // one argument: a {group} or a single token
    skipSpaces();
    if (src[i] === "{") {
      i++;
      const html = seq("}");
      i++;
      return html;
    }
    return atom();
  }

  function command() {
    i++;                                    // the backslash
    let name = "";
    if (/[a-zA-Z]/.test(src[i] || "")) { while (/[a-zA-Z]/.test(src[i] || "")) name += src[i++]; }
    else name = src[i++] || "";
    if (TEX_SIZED.has(name)) {
      // a delimiter that grows with what it encloses: \left( \frac{a}{b} \right)
      skipSpaces();
      let d = src[i++] || "";
      if (d === "\\") {
        let n = "";
        if (/[a-zA-Z]/.test(src[i] || "")) { while (/[a-zA-Z]/.test(src[i] || "")) n += src[i++]; }
        else n = src[i++] || "";
        d = TEX_SYMBOLS[n] ?? (n === "|" ? "‖" : "");
      }
      if (d === "." || !d) return "";
      return `<span class="tex-big">${esc(d)}</span>`;
    }
    if (TEX_IGNORED.has(name)) {
      if (name === "label") readGroupRaw();
      skipSpaces();
      if (src[i] === ".") i++;              // \left. is an invisible delimiter
      return "";
    }
    if (name === "frac" || name === "dfrac" || name === "tfrac" || name === "cfrac") {
      const num = arg();
      const den = arg();
      return `<span class="tex-frac"><span>${num}</span><span>${den}</span></span>`;
    }
    if (name === "binom" || name === "dbinom" || name === "tbinom") {
      const n = arg();
      const k = arg();
      return `(<span class="tex-frac tex-binom"><span>${n}</span><span>${k}</span></span>)`;
    }
    if (name === "sqrt") {
      skipSpaces();
      let index = "";
      if (src[i] === "[") {
        const close = src.indexOf("]", i);
        index = `<sup class="tex-root">${texToHtml(src.slice(i + 1, close < 0 ? src.length : close))}</sup>`;
        i = close < 0 ? src.length : close + 1;
      }
      return `${index}√<span class="tex-sqrt">${arg()}</span>`;
    }
    if (["text", "textrm", "textnormal", "mbox", "textup", "operatorname", "mathrm", "textsf",
         "mathsf", "texttt", "mathtt"].includes(name)) {
      const raw = name.startsWith("text") || name === "mbox" ? readGroupRaw() : null;
      return `<span class="tex-up">${raw !== null ? esc(raw) : arg().replace(/<\/?i>/g, "")}</span>`;
    }
    if (name === "textbf" || name === "mathbf" || name === "boldsymbol" || name === "bm") return `<b>${arg()}</b>`;
    if (name === "textit" || name === "mathit" || name === "emph") return `<i>${arg()}</i>`;
    if (name === "mathbb" || name === "mathbbm") {
      const raw = readGroupRaw();
      return [...raw].map((c) => TEX_BB[c] || esc(c)).join("");
    }
    if (name === "mathcal" || name === "mathscr") {
      const raw = readGroupRaw();
      return [...raw].map((c) => TEX_CAL[c] || esc(c)).join("");
    }
    if (name in TEX_ACCENTS) {
      const inner = arg();
      return `<span class="tex-acc">${inner}${TEX_ACCENTS[name]}</span>`;
    }
    if (name === "bar" || name === "overline") return `<span class="tex-over">${arg()}</span>`;
    if (name === "underline") return `<u>${arg()}</u>`;
    if (name === "overbrace" || name === "underbrace") return arg();
    if (name === "not") return `${atom()}̸`;
    if (name === "begin") return environment(readGroupRaw());
    if (name === "\\") return "<br>";
    if (name === "operatorname*") return `<span class="tex-up">${arg()}</span>`;
    if (TEX_FUNCTIONS.has(name)) {
      // \sin\theta reads "sin θ"; \sin(x) and \sin^2 stay tight
      skipSpaces();
      const gap = /[a-zA-Z0-9\\]/.test(src[i] || "") && !src.startsWith("\\left", i) ? "\u2009" : "";
      return `<span class="tex-up">${name}</span>${gap}`;
    }
    if (name in TEX_SYMBOLS) return esc(TEX_SYMBOLS[name]);
    return `<span class="tex-unknown">\\${esc(name)}</span>`;
  }

  function environment(name) {
    const end = `\\end{${name}}`;
    const close = src.indexOf(end, i);
    const body = src.slice(i, close < 0 ? src.length : close);
    i = close < 0 ? src.length : close + end.length;
    const rows = body.split(/\\\\/).map((r) => r.trim()).filter((r, k, all) => r || k < all.length - 1);
    const table = rows.map((r) =>
      `<span class="tex-row">${r.split(/(?<!\\)&/).map((c) => `<span class="tex-cell">${texToHtml(c.trim())}</span>`).join("")}</span>`
    ).join("");
    const [l, r] = TEX_BRACKETS[name.replace(/\*$/, "")] || ["", ""];
    const grid = `<span class="tex-matrix${name.startsWith("align") || name === "cases" ? " tex-left" : ""}">${table}</span>`;
    return `${l ? `<span class="tex-delim">${esc(l)}</span>` : ""}${grid}${r ? `<span class="tex-delim">${esc(r)}</span>` : ""}`;
  }

  function atom() {
    const c = peek();
    if (c === undefined) return "";
    if (c === "\\") return command();
    if (c === "{") { i++; const html = seq("}"); i++; return html; }
    if (/[a-zA-Z]/.test(c)) { i++; return `<i>${c}</i>`; }
    if (c === "'") { i++; return "′"; }
    if (c === "~") { i++; return " "; }
    if (c === "-") { i++; return "−"; }
    if (c === "*") { i++; return "∗"; }
    i++;
    return /\s/.test(c) ? "" : esc(c);
  }

  function kindOf(raw) {
    const t = raw.trim();
    if (/^[=<>]$/.test(t)) return "rel";
    if (/^[+\-*]$/.test(t)) return "bin";
    if (/^[([{]$/.test(t) || /^\\(left|langle|lbrace|lfloor|lceil|\{)/.test(t)) return "open";
    if (t === ",") return "punct";
    const m = t.match(/^\\([a-zA-Z]+)$/);
    if (m && TEX_RELATIONS.has(m[1])) return "rel";
    if (m && TEX_BINARY.has(m[1])) return "bin";
    return "ord";
  }

  function seq(stop) {
    let html = "";
    let last = "start";
    while (i < src.length && src[i] !== stop) {
      if (src[i] === "^" || src[i] === "_") {
        // a script with nothing before it still shows
        const tag = src[i] === "^" ? "sup" : "sub";
        i++;
        script++;
        html += `<${tag}>${arg()}</${tag}>`;
        script--;
        last = "ord";
        continue;
      }
      if (/\s/.test(src[i])) { i++; continue; }
      const from = i;
      let piece = atom();
      if (!piece) continue;
      const opName = (src.slice(from, i).match(/^\\([a-zA-Z]+)$/) || [])[1];
      if (display && !script && TEX_BIG_OPS.has(opName)) {
        let below = "";
        let above = "";
        for (;;) {
          skipSpaces();
          if (src[i] === "\\" && src.startsWith("\\limits", i)) { i += 7; continue; }
          if (src[i] !== "_" && src[i] !== "^") break;
          const which = src[i++];
          script++;
          const part = arg();
          script--;
          if (which === "_") below = part; else above = part;
        }
        if (below || above) {
          piece = `<span class="tex-op"><span class="tex-op-lim">${above}</span>`
            + `<span class="tex-op-main">${piece}</span><span class="tex-op-lim">${below}</span></span>`;
        }
      }
      const kind = script ? "ord" : kindOf(src.slice(from, i));
      if (kind === "rel") html += `<span class="tex-rel">${piece}</span>`;
      else if (kind === "bin" && !["start", "rel", "open", "bin", "punct"].includes(last)) html += `<span class="tex-bin">${piece}</span>`;
      else if (kind === "punct") html += piece + "\u2009";
      else html += piece;
      last = kind;
    }
    // letters side by side read as one italic run
    return html.replace(/<\/i><i>/g, "");
  }

  try {
    return seq(undefined);
  } catch {
    return `<span class="tex-up">${esc(src)}</span>`;
  }
}
