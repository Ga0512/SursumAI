/* web/markdown.js, run for real: what a model writes and what the chat shows.
   Run by tests/test_web_markdown.py. */
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const web = path.join(__dirname, "..", "web");
const app = fs.readFileSync(path.join(web, "app.js"), "utf8");
const escapeSrc = app.match(/function escapeHtml\(s\) \{[\s\S]*?\n\}/)[0];
const sandbox = {};
vm.createContext(sandbox);
vm.runInContext(escapeSrc + "\n" + fs.readFileSync(path.join(web, "markdown.js"), "utf8")
  + "\nthis.renderMarkdown = renderMarkdown; this.texToHtml = texToHtml;", sandbox);
const md = (t) => sandbox.renderMarkdown(t);

let failed = 0;
function check(name, cond, got) {
  if (!cond) { failed++; console.log(`FAIL ${name}\n  got: ${got}`); }
}
const has = (name, html, ...parts) => parts.forEach((p) => check(`${name}: has ${p}`, html.includes(p), html));
const lacks = (name, html, ...parts) => parts.forEach((p) => check(`${name}: lacks ${p}`, !html.includes(p), html));

// the answer that broke it: a paper's header, escaped marks inside bold
const paper = `Attention Is All You Need

---

Ashish Vaswani\\*
Google Brain

**Aidan N. Gomez\\* †**
University of Toronto

Abstract`;
let h = md(paper);
has("paper", h, "<hr>", "<strong>Aidan N. Gomez* †</strong>", "Ashish Vaswani*", "Google Brain");
lacks("paper", h, "\\*", "**", "---");

// nothing the model writes becomes markup
h = md('<img src=x onerror=alert(1)> [click](javascript:alert(1)) <script>x</script>\n```html\n<b>hi</b>\n```');
lacks("xss", h, "<img", "<script", 'href="javascript', "<b>hi");
has("xss", h, "&lt;img", "&lt;b&gt;hi");

// links: only http(s)
h = md("see [the docs](https://sursumai.com/docs) or https://example.com/a_b.");
has("links", h, '<a href="https://sursumai.com/docs" target="_blank" rel="noopener noreferrer">the docs</a>',
  '<a href="https://example.com/a_b"');
lacks("links", h, "a_b.</a>");

// headings, quotes, emphasis
h = md("# Title\n## Sub\n> quoted *text*\n\nsome _it_ and ~~gone~~ and ***both***, snake_case_name, 2*3*4");
has("blocks", h, "<h1>Title</h1>", "<h2>Sub</h2>", "<blockquote><p>quoted <em>text</em></p></blockquote>",
  "<em>it</em>", "<del>gone</del>", "<strong><em>both</em></strong>", "snake_case_name", "2*3*4");

// lists: nested, numbered from where they start, tasks
h = md("1. one\n2. two\n   - inner\n   - inner 2\n3. three\n\n- [x] done\n- [ ] todo");
has("lists", h, "<ol><li>one</li><li>two<ul><li>inner</li><li>inner 2</li></ul></li><li>three</li></ol>",
  "☑", "☐");
h = md("3. three\n4. four");
has("ordered start", h, '<ol start="3">');

// tables
h = md("| Model | VRAM |\n|:------|-----:|\n| Qwen 8B | 6 GB |\n| `a\\|b` | 1 |");
has("table", h, '<th style="text-align:left">Model</th>', '<th style="text-align:right">VRAM</th>',
  '<td style="text-align:left">Qwen 8B</td>', '<td style="text-align:right">6 GB</td>',
  '<code class="md-code">a|b</code>');

// code: language shown, and a fence still arriving is code already
h = md("```python\nprint('*not bold*')\n```");
has("code", h, '<span class="md-lang">python</span>', "print(&#39;*not bold*&#39;)");
lacks("code", h, "<em>");
h = md("text\n```js\nconst a = 1;");
has("unclosed fence", h, "<code>const a = 1;</code>");

// math
h = md("Energy $E = mc^2$ costs $5 and $10 today.");
has("inline math", h, '<span class="md-math">', "<sup>2</sup>", "$5 and $10");
h = md("$$\n\\text{Attention}(Q,K,V) = \\text{softmax}\\left(\\frac{QK^T}{\\sqrt{d_k}}\\right)V\n$$");
has("attention", h, '<div class="md-math-block">', '<span class="tex-up">Attention</span>', 'class="tex-frac"',
  'class="tex-sqrt"', "<sub><i>k</i></sub>");
lacks("attention", h, "\\left", "\\frac", "$$");
h = md("\\[ x \\in \\mathbb{R}^n, \\alpha \\leq \\beta \\]  and \\( \\sum_{i=1}^{n} x_i \\)");
has("delimiters", h, "ℝ", "α", "≤", "β", "∑", "<sub><i>i</i>=1</sub>");
h = md("$$\\begin{pmatrix} a & b \\\\ c & d \\end{pmatrix}$$");
has("matrix", h, 'class="tex-matrix"', 'class="tex-delim">(', '<span class="tex-cell"><i>a</i></span>');
h = md("$$\\sum_{i=1}^{n} x_i \\quad \\left[ \\frac{a}{b} \\right]$$ and $\\sum_{i=1}^n x_i$");
has("display limits", h, '<span class="tex-op"><span class="tex-op-lim"><i>n</i></span><span class="tex-op-main">∑</span>',
  '<span class="tex-big">[</span>', '<span class="tex-big">]</span>', "∑<sub><i>i</i>=1</sub><sup><i>n</i></sup>");
lacks("display limits", h, "\\left", "\\right");
h = md("$$\\weird{x}$$");
has("unknown command shows, does not vanish", h, "\\weird");
check("tex never throws", typeof sandbox.texToHtml("\\frac{") === "string", "");

if (failed) { console.log(`${failed} failed`); process.exit(1); }
console.log("markdown ok");
