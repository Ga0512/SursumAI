"""The /models pages, written from site/models/models.json (catalog/build.py).

    python -m catalog.pages      # rewrite the pages without asking Hugging Face

Static HTML on purpose: a search engine reads it as it is, and a page per
model is what someone typing "run Qwen4 locally" lands on. models.js only
filters, remembers the machine you picked and copies commands.
"""
from __future__ import annotations

import datetime as dt
import html
import json
import re
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SITE = ROOT / "site"
GIB = 2 ** 30
NEW_DAYS = 30

FEATURES = [  # key, tag, filter label, phrase
    ("vision", "Vision", "Vision", "reads images"),
    ("thinking", "Thinking", "Thinking", "thinks before it answers"),
    ("tools", "Tools", "Tools", "calls tools"),
    ("code", "Code", "Code", "writes code"),
]

e = html.escape


def gb(n: float) -> str:
    v = n / GIB
    return f"{v:.0f} GB" if v >= 100 else f"{v:.1f} GB"


def tokens(n: int) -> str:
    if n >= 1048576 and n % 1048576 == 0:
        return f"{n // 1048576}M"
    if n >= 1024 and n % 1024 == 0:
        return f"{n // 1024}K"
    return f"{n:,}"


def count(n: int) -> str:
    for size, unit in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if n >= size:
            return f"{n / size:.1f}".rstrip("0").rstrip(".") + unit
    return str(n)


def day(iso: str | None) -> str:
    if not iso:
        return ""
    d = dt.datetime.fromisoformat(iso.replace("Z", "+00:00"))
    return f"{d:%b} {d.day}, {d.year}"


def variant(name: str) -> str:
    """What sets a model apart inside its family, in full: 4B-Instruct-2507."""
    from catalog.build import family_of
    fam = family_of(name)
    rest = name[len(fam):].strip("-_ ") if name.lower().startswith(fam.lower()) else ""
    return rest or name


def size_label(name: str, family: str) -> str:
    """What sets this model apart inside its family: 35B-A3B, E4B, Mini."""
    m = re.search(r"(?<![\w.])(E?\d+(?:\.\d+)?[Bb](?:-A\d+(?:\.\d+)?B)?)(?![\w])", name)
    if m:
        return m.group(1)
    rest = re.sub(re.escape(family.replace(" ", "-")), "", name, flags=re.I).strip("-")
    return rest or name


QUALITY = {1: "very low", 2: "low", 3: "fair", 4: "good", 5: "very good", 6: "very good", 8: "near original",
           16: "original", 32: "original"}


def is_moe(m: dict) -> bool:
    return m["a"]["experts"] > 1


def tags(m: dict) -> list[str]:
    out = [t for key, t, _, _ in FEATURES if m.get(key)]
    if is_moe(m):
        out.append("MoE")
    if (m.get("gguf") or {}).get("mtp") or (m.get("vllm") or {}).get("mtp"):
        out.append("Faster replies")
    out += [name for key, name in (("vllm", "vLLM"), ("gguf", "llama.cpp")) if m.get(key)]
    return out


def tag_key(t: str) -> str:
    return t.lower().replace(" ", "-")


def family_tags(f: dict) -> list[str]:
    seen = []
    for m in f["models"]:
        for t in tags(m):
            if t not in seen:
                seen.append(t)
    return seen


def blurb(f: dict) -> str:
    if f.get("blurb"):
        return f["blurb"]
    ms = f["models"]
    moe = [is_moe(m) for m in ms]
    kind = "mixture-of-experts" if all(moe) else "dense" if not any(moe) else "dense and mixture-of-experts"
    first = f"Open-weight {kind} model{'s' if len(ms) > 1 else ''} from {ms[0]['publisher']}."
    does = [phrase for key, _, _, phrase in FEATURES if any(m.get(key) for m in ms)]
    if not does:
        return first
    said = does[0] if len(does) == 1 else ", ".join(does[:-1]) + " and " + does[-1]
    return f"{first} {said[0].upper()}{said[1:]}."


def newest(f: dict) -> str:
    return max(m["created"] or "" for m in f["models"])


def options(m: dict, machine_id: str) -> list[dict]:
    return m["advice"].get(machine_id) or []


def fits_somewhere(f: dict, machines: list[dict]) -> list[str]:
    return [mc["id"] for mc in machines if any(options(m, mc["id"]) for m in f["models"])]


def smallest(f: dict, machines: list[dict], kind: str) -> str | None:
    for mc in machines:
        if mc["kind"] != kind:
            continue
        for m in f["models"]:
            for o in options(m, mc["id"]):
                return mc["name"] + (" (part on CPU)" if o.get("offload") else "")
    return None


def how(o: dict) -> str:
    if o["runtime"] == "vllm":
        return f"vLLM, {o['weights']} weights"
    extra = ", part on the CPU" if o.get("offload") else ""
    return f"{o['quant']} ({o['bits']}-bit, {QUALITY.get(o['bits'], '')}){extra}"


# ---------- the page frame ----------

HEAD = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<meta name="description" content="{description}">
<link rel="canonical" href="https://sursumai.com{path}">
<link rel="icon" href="/favicon.ico?v=2" sizes="any">
<link rel="icon" type="image/svg+xml" href="/favicon.svg?v=2">
<link rel="apple-touch-icon" href="/apple-touch-icon.png">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@500&family=Plus+Jakarta+Sans:ital,wght@0,700;0,800;1,800&display=swap" rel="stylesheet">
<link rel="stylesheet" href="/landing.css">
<link rel="stylesheet" href="/models.css">
</head>
<body class="models-page">
<svg width="0" height="0" style="position:absolute">
  <symbol id="mark" viewBox="0 0 800 800"><rect width="800" height="800" rx="180" fill="#0a2540"/><path d="M208 384A192 192 0 0 1 592 384Z" fill="#8f88ff"/><rect x="160" y="440" width="480" height="64" rx="32" fill="#fff"/><rect x="248" y="544" width="304" height="64" rx="32" fill="#fff" opacity=".5"/></symbol>
</svg>
<nav class="nav">
  <a class="brand" href="/"><svg><use href="#mark"/></svg>SursumAI</a>
  <a class="link on" href="/models/">Models</a>
  <a class="link" href="/#agents">Agents</a>
  <a class="link" href="/#pro">Pro</a>
  <a class="link" href="/#pricing">Pricing</a>
  <a class="link" href="/docs.html">Docs</a>
  <a class="gh" href="/#install">Install</a>
</nav>
<main class="mp">
"""

FOOT = """</main>
<footer>
  <span>SursumAI · MIT licensed · catalog updated {built}</span>
  <nav>
    <a href="/docs.html">Docs</a>
    <a href="https://github.com/Ga0512/SursumAI" target="_blank" rel="noopener">GitHub</a>
    <a href="/models/models.json">models.json</a>
  </nav>
</footer>
<script src="/models.js"></script>
</body>
</html>
"""


def page(title: str, description: str, path: str, body: str, built: str) -> str:
    return (HEAD.format(title=e(title), description=e(description), path=path)
            + body + FOOT.format(built=e(day(built))))


def machine_select(machines: list[dict], label: str) -> str:
    groups = {"mac": "Mac (Apple Silicon)", "nvidia": "NVIDIA GPU"}
    out = [f'<label class="mp-pick"><span>{e(label)}</span><select id="machine">'
           '<option value="">Any machine</option>']
    for kind, name in groups.items():
        out.append(f'<optgroup label="{e(name)}">')
        out += [f'<option value="{e(mc["id"])}">{e(mc["name"])}{" (rent)" if mc.get("rent") else ""}</option>'
                for mc in machines if mc["kind"] == kind]
        out.append("</optgroup>")
    out.append("</select></label>")
    return "".join(out)


# ---------- /models/ ----------

def index(doc: dict) -> str:
    machines = doc["machines"]
    rows = []
    fit_text = {}
    for f in doc["families"]:
        fits = fits_somewhere(f, machines)
        ftags = family_tags(f)
        sizes = "".join(f'<span class="mp-size">{e(s)}</span>'
                        for s in dict.fromkeys(size_label(m["name"], f["name"]) for m in f["models"]))
        where = " · ".join(x for x in (smallest(f, machines, "mac"), smallest(f, machines, "nvidia")) if x)
        downloads = sum(m["downloads"] or 0 for m in f["models"])
        search = " ".join([f["name"], f["slug"], f["org"], f["publisher"]] + [m["id"] for m in f["models"]])
        fit_text[f["slug"]] = {}
        for mc in machines:
            # the largest model that runs well here (4 bits or more, at least
            # 16K of context); failing that, the largest that runs at all
            found = [(m, o) for m in f["models"] for o in options(m, mc["id"])[:1]]
            good = [x for x in found if (x[1].get("bits") or 16) >= 4 and x[1]["context"] >= 16384]
            whole = [x for x in good if not x[1].get("offload")]       # all on the card beats part on the CPU
            if found:
                m, o = (whole or good or found)[-1]
                fit_text[f["slug"]][mc["id"]] = (
                    f"{size_label(m['name'], f['name'])} at {o.get('quant') or 'full size'}, "
                    f"{tokens(o['context'])} context{', part on the CPU' if o.get('offload') else ''}")
        rows.append(f"""
  <li class="mp-row" data-slug="{e(f['slug'])}" data-search="{e(search.lower())}" data-tags="{e(' '.join(tag_key(t) for t in ftags))}" data-fits="{e(' '.join(fits))}" data-created="{e(newest(f))}" data-downloads="{downloads}" data-trending="{int(any(m.get('trending') for m in f['models']))}">
    <a href="{e(f['slug'])}/">
      <div class="mp-row-head"><h2>{e(f['name'])}</h2><span class="mp-new" hidden>New</span></div>
      <p class="mp-blurb">{e(blurb(f))}</p>
      <div class="mp-sizes">{sizes}</div>
      <div class="mp-tags">{''.join(f'<span>{e(t)}</span>' for t in ftags)}</div>
      <div class="mp-meta"><span class="mp-where" data-default="{e('Runs on ' + where if where else 'Too big for one machine')}">{e('Runs on ' + where if where else 'Too big for one machine')}</span>
        <span>{e(count(downloads))} downloads last month</span>
        <span class="mp-ago" data-date="{e(max(m['updated'] or '' for m in f['models']))}">updated {e(day(max(m['updated'] or '' for m in f['models'])))}</span></div>
    </a>
  </li>""")
    chips = "".join(f'<button type="button" class="mp-chip" data-tag="{e(tag_key(t))}">{e(t)}</button>'
                    for t in ["New", "Vision", "Thinking", "Tools", "Code", "MoE", "Faster replies", "vLLM",
                              "llama.cpp"])
    total = sum(len(f["models"]) for f in doc["families"])
    rt = doc.get("runtimes") or {}
    body = f"""
<header class="mp-head">
  <h1>Models</h1>
  <p>{total} open models from Hugging Face that SursumAI runs, and the machine each one needs. Every chat
    model people actually use gets in, as long as vLLM {e(rt.get("vllm", ""))} or llama.cpp {e(rt.get("llama", ""))}
    (the versions SursumAI deploys) can load it. Updated every day; the memory each needs is worked out from
    the model itself.</p>
</header>
<div class="mp-filters">
  <input id="q" type="search" placeholder="Search models" autocomplete="off" aria-label="Search models">
  {machine_select(machines, "Runs on")}
  <label class="mp-pick mp-sort"><span>Sort</span><select id="sort">
    <option value="downloads">Most used</option><option value="created">Newest</option>
    <option value="trending">Trending</option></select></label>
  <div class="mp-chips">{chips}</div>
</div>
<ul class="mp-list" id="list">{''.join(rows)}
</ul>
<p class="mp-empty" id="empty" hidden>Nothing matches. Try another machine or fewer filters.</p>
<button type="button" class="mp-more" id="more" hidden></button>
<script type="application/json" id="fitText">{json.dumps(fit_text)}</script>
"""
    return page("Open models you can run locally, and the machine each one needs | SursumAI",
                f"{total} open models, from Qwen, Gemma, DeepSeek, gpt-oss and more: which Mac or NVIDIA GPU "
                "runs each one, on vLLM or llama.cpp, at which quantization and context, with the command to "
                "deploy it.",
                "/models/", body, doc["built"])


# ---------- /models/<family>/ ----------

def model_section(m: dict, f: dict, machines: list[dict]) -> str:
    a = m["a"]
    facts = []
    if a["context"]:
        facts.append(f"Context up to {tokens(a['context'])} tokens")
    if is_moe(m):
        facts.append(f"{a['experts']} experts, {a['experts_used']} active per token")
    if m.get("params") and not re.search(r"\d", size_label(m["name"], f["name"])):
        # only when the name does not say it: the file's count includes the
        # embedding tables, and "56.4B" next to "35B-A3B" reads as a mistake
        facts.append(f"{m['params'] / 1e9:.1f}B parameters")
    if m["created"]:
        facts.append(f"published {day(m['created'])}")
    if m.get("license"):
        facts.append(f"license {m['license']}")
    facts.append(f"{count(m['downloads'] or 0)} downloads last month")

    rows = []
    rent = None
    for mc in machines:
        opts = options(m, mc["id"])
        if not opts:
            rows.append(f'<tr class="mp-no" data-machine="{e(mc["id"])}"><th>{e(mc["name"])}</th>'
                        f'<td colspan="4">Too big</td></tr>')
            continue
        if mc.get("rent") and rent is None:
            rent = mc["name"]
        for i, o in enumerate(opts):
            name = e(mc["name"]) if i == 0 else ""
            rent_tag = '<span class="mp-rent">rent with Pro</span>' if mc.get("rent") and i == 0 else ""
            rows.append(f"""<tr data-machine="{e(mc['id'])}"><th>{name}{rent_tag}</th>
        <td>{e(how(o))}</td><td>{e(tokens(o['context']))}</td><td>{e(gb(o['memory']))}</td>
        <td class="mp-act"><button type="button" class="mp-copy" data-copy="{e(o['command'])}" title="{e(o['command'])}">Copy command</button>
          <a class="mp-open" href="{e(o['link'])}" title="Opens New deployment in your SursumAI, filled in. Nothing starts until you press Deploy.">Open in SursumAI</a></td></tr>""")

    best = next((o for mc in machines for o in options(m, mc["id"])), None)
    start = ""
    if best:
        start = f"""<div class="mp-start"><span>Start here</span><code>{e(best['command'])}</code>
      <button type="button" class="mp-copy" data-copy="{e(best['command'])}">Copy</button></div>"""

    files = ""
    if m.get("gguf"):
        qrows = "".join(
            f"<tr><th>{e(q['quant'])}</th><td>{q['bits']}-bit, {e(QUALITY.get(q['bits'], ''))}</td>"
            f"<td>{e(gb(q['size']))}</td><td>{e(gb(_need(m, q, 8192)))}</td>"
            f"<td>{e(gb(_need(m, q, min(32768, a['context'] or 32768))))}</td></tr>"
            for q in m["gguf"]["quants"])
        files += f"""
  <details class="mp-files"><summary>llama.cpp: every GGUF in <a href="https://huggingface.co/{e(m['gguf']['repo'])}" target="_blank" rel="noopener">{e(m['gguf']['repo'])}</a> ({len(m['gguf']['quants'])})</summary>
    <div class="mp-table"><table>
      <thead><tr><th>Quantization</th><th>Quality</th><th>File</th><th>Memory, 8K context</th><th>Memory, 32K</th></tr></thead>
      <tbody>{qrows}</tbody>
    </table></div>
  </details>"""
    if m.get("vllm"):
        wrows = "".join(
            f'<tr><th>{e(w["label"])}</th><td><a href="https://huggingface.co/{e(w["repo"])}" target="_blank" '
            f'rel="noopener">{e(w["repo"])}</a></td><td>{e(gb(w["size"]))}</td></tr>' for w in m["vllm"]["weights"])
        files += f"""
  <details class="mp-files"><summary>vLLM: the weights it can load ({len(m['vllm']['weights'])})</summary>
    <div class="mp-table"><table>
      <thead><tr><th>Weights</th><th>Repository</th><th>Size</th></tr></thead>
      <tbody>{wrows}</tbody>
    </table></div>
  </details>"""

    notes = []
    why = m.get("no_vllm")
    if why == "gated":
        notes.append("The original weights need a Hugging Face login, so vLLM is not offered here; "
                     "the GGUF runs without one.")
    elif why == "arch":
        notes.append("The vLLM version SursumAI deploys does not load this model yet; llama.cpp does.")
    if (m.get("gguf") or {}).get("mtp") or (m.get("vllm") or {}).get("mtp"):
        notes.append("This model has an MTP layer. Add <code>--mtp</code> (Faster replies in the dashboard) and "
                     "it guesses the next tokens and checks them in one step: the same answer, sooner.")
    if m["vision"]:
        notes.append("Reads images: the vision encoder is downloaded with it and counted in the memory above.")
    if rent and not any(options(m, mc["id"]) for mc in machines if not mc.get("rent")):
        notes.append(f'No machine this big at hand? <a href="/#pro">SursumAI Pro</a> rents an {e(rent)} by the hour '
                     "and deploys it there, with the same URL for your code.")

    return f"""
<section class="mp-model" id="{e(m['name'])}">
  <div class="mp-model-head">
    <h2>{e(m['name'])}</h2>
    <a class="mp-hf" href="https://huggingface.co/{e(m['id'])}" target="_blank" rel="noopener">{e(m['id'])} on Hugging Face</a>
  </div>
  <p class="mp-facts">{' · '.join(e(x) for x in facts)}</p>
  <div class="mp-tags">{''.join(f'<span>{e(t)}</span>' for t in tags(m))}</div>
  {start}
  <h3>Which machine runs it</h3>
  <div class="mp-table"><table class="mp-fit">
    <thead><tr><th>Machine</th><th>Runs it as</th><th>Context</th><th>Memory</th><th></th></tr></thead>
    <tbody>{''.join(rows)}</tbody>
  </table></div>
  {''.join(f'<p class="mp-note">{n}</p>' for n in notes)}{files}
</section>"""


def _need(m: dict, q: dict, ctx: int) -> int:
    from catalog.advice import need
    return need(m, q, ctx)


def family_page(f: dict, doc: dict) -> str:
    machines = doc["machines"]
    ftags = family_tags(f)
    jump = ""
    if len(f["models"]) > 1:
        jump = '<div class="mp-sizes mp-jump">' + "".join(
            f'<a class="mp-size" href="#{e(m["name"])}">{e(variant(m["name"]))}</a>'
            for m in f["models"]) + "</div>"
    sections = "".join(model_section(m, f, machines) for m in f["models"])
    body = f"""
<div class="mp-crumbs"><a href="/models/">Models</a> / {e(f['name'])}</div>
<header class="mp-head mp-fam" data-created="{e(newest(f))}">
  <h1>{e(f['name'])} <span class="mp-new" hidden>New</span></h1>
  <p>{e(blurb(f))}</p>
  <div class="mp-tags">{''.join(f'<span>{e(t)}</span>' for t in ftags)}</div>
  {jump}
</header>
<div class="mp-filters mp-filters-fam">{machine_select(machines, "Your machine")}
  <p class="mp-hint">Pick yours and the table shows what runs on it.</p></div>
{sections}
<p class="mp-fine">Memory is an estimate: the file, the context you choose, and what the runtime needs on top.
  On a Mac the GPU gets about two thirds of the memory on smaller machines and three quarters on larger ones,
  and the table already counts that. Leave some room for everything else you have open.
  "Part on the CPU" assumes a PC with 64 GB of RAM: slower, and the usual way to run a big MoE on a desktop card.
  vLLM keeps 90% of the card for itself and only runs on NVIDIA.</p>
"""
    names = ", ".join(m["name"] for m in f["models"])
    smallest_mac = smallest(f, machines, "mac")
    desc = (f"Run {f['name']} locally ({names}). Which Mac or NVIDIA GPU it needs"
            + (f", from a {smallest_mac}" if smallest_mac else "")
            + ", at which quantization and context, and the command to deploy it.")
    return page(f"Run {f['name']} locally: Mac and GPU requirements | SursumAI", desc,
                f"/models/{f['slug']}/", body, doc["built"])


def write(doc: dict) -> None:
    out = SITE / "models"
    out.mkdir(exist_ok=True)
    slugs = {f["slug"] for f in doc["families"]}
    for d in out.iterdir():                     # a family that left the catalog takes its page along
        if d.is_dir() and d.name not in slugs and (d / "index.html").exists():
            shutil.rmtree(d)
    (out / "index.html").write_text(index(doc), encoding="utf-8", newline="\n")
    for f in doc["families"]:
        d = out / f["slug"]
        d.mkdir(exist_ok=True)
        (d / "index.html").write_text(family_page(f, doc), encoding="utf-8", newline="\n")
    print(f"wrote site/models/: index and {len(doc['families'])} family pages")


if __name__ == "__main__":
    write(json.loads((SITE / "models" / "models.json").read_text(encoding="utf-8")))
