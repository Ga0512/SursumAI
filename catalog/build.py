"""Build the model catalog: site/models/models.json, behind sursumai.com/models.

    python catalog/build.py            # fetch from Hugging Face, write models.json
    python catalog/build.py --pages    # and the HTML pages (catalog/pages.py)

catalog/families.json picks the repos; everything else is read, never typed:
file sizes, dates and downloads from the Hugging Face API, the architecture
from the first megabytes of the GGUF itself (the same header llama.cpp reads),
and the advice from arithmetic on both. The rules that decide what a repo
offers are the agent's own (gguf_sets, gguf_quant), so the page never
recommends a file the deploy would not take.

A GGUF header costs a few megabytes to read, so it is kept in models.json
next to the repo's commit and only read again when the repo changes.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import inspect
import io
import json
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent import mtp                                            # noqa: E402
from agent.executor_llama import gguf_quant, gguf_sets           # noqa: E402

HERE = Path(__file__).resolve().parent
OUT = ROOT / "site" / "models" / "models.json"     # the pages, the app and anyone else read this
GIB = 2 ** 30
HF = "https://huggingface.co"
UA = {"User-Agent": "sursumai-catalog"}

# the context lengths advice is given in; deploys take any number, but these
# are the ones people recognise
CONTEXTS = [8192, 16384, 32768, 65536]
# llama.cpp keeps what does not fit on the card in system memory (-ngl auto);
# the advice assumes a PC with this much RAM when it offers that
OFFLOAD_RAM = 64 * GIB
# llama.cpp's compute buffers and the runtime itself, on top of weights and KV
OVERHEAD = 0.8 * GIB
OVERHEAD_SHARE = 0.03
# vLLM keeps CUDA graphs and activations beside the weights
VLLM_OVERHEAD = 2.0 * GIB
VLLM_GPU_SHARE = 0.90


# ---------- fetching ----------

def fetch(url: str, headers: dict | None = None, raw: bool = False, tries: int = 3):
    last = None
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, headers={**UA, **(headers or {})})
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = resp.read()
                return data if raw else json.loads(data)
        except urllib.error.HTTPError as e:
            if e.code in (401, 403, 404):
                return None                       # gated, private or gone: say so, don't retry
            last = e
        except (urllib.error.URLError, OSError, ValueError) as e:
            last = e
        time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"could not read {url}: {last}")


def repo_info(repo: str) -> dict | None:
    return fetch(f"{HF}/api/models/{repo}?blobs=true")


# ---------- the GGUF header ----------

_SCALARS = mtp._SCALARS
_STRING, _ARRAY = mtp._STRING, mtp._ARRAY


def _value(f, kind: int):
    if kind in _SCALARS:
        fmt = "<" + _SCALARS[kind]
        return struct.unpack(fmt, mtp._read(f, struct.calcsize(fmt)))[0]
    if kind == _STRING:
        (n,) = struct.unpack("<Q", mtp._read(f, 8))
        return mtp._read(f, n).decode("utf-8", "replace")
    if kind == _ARRAY:
        sub, count = struct.unpack("<IQ", mtp._read(f, 12))
        if sub in _SCALARS and count <= 4096:
            fmt = "<" + _SCALARS[sub] * count
            return list(struct.unpack(fmt, mtp._read(f, struct.calcsize(fmt))))
        f.seek(-12, io.SEEK_CUR)
        mtp._skip_value(f, kind)                  # a long list (the vocabulary): not needed
        return None
    raise ValueError(f"unknown GGUF value type {kind}")


def gguf_metadata(head: bytes) -> dict | None:
    """The architecture keys of a GGUF: everything before the tokenizer. None
    when the bytes end before they do (read more) or this is not a GGUF."""
    f = io.BytesIO(head)
    try:
        if mtp._read(f, 4) != b"GGUF":
            return None
        version, _tensors, kv_count = struct.unpack("<IQQ", mtp._read(f, 20))
        if version < 2:
            return None
        meta = {}
        for _ in range(kv_count):
            (n,) = struct.unpack("<Q", mtp._read(f, 8))
            key = mtp._read(f, n).decode("utf-8", "replace")
            (kind,) = struct.unpack("<I", mtp._read(f, 4))
            if key.startswith("tokenizer."):
                break                             # the architecture is all written by now
            meta[key] = _value(f, kind)
        return meta
    except (EOFError, ValueError, struct.error):
        return None


def read_header(repo: str, filename: str) -> dict | None:
    url = f"{HF}/{repo}/resolve/main/{urllib.parse.quote(filename)}"
    for size in (4, 16, 48):
        head = fetch(url, {"Range": f"bytes=0-{size * 2 ** 20 - 1}"}, raw=True)
        if head is None:
            return None
        meta = gguf_metadata(head)
        if meta is not None and "general.architecture" in meta:
            return meta
    return None


# ---------- what the header says ----------

def architecture(meta: dict) -> dict:
    """What memory and features follow from the header: KV bytes per token of
    context (split into the layers that keep every token and the ones that keep
    only a window), the longest context, experts, MTP layers."""
    arch = meta.get("general.architecture", "")
    g = lambda key, default=None: meta.get(f"{arch}.{key}", default)   # noqa: E731
    layers = int(g("block_count") or 0)
    heads = g("attention.head_count") or 0
    heads = max(heads) if isinstance(heads, list) else heads
    width = g("embedding_length") or 0
    key_len = g("attention.key_length") or (width // heads if heads else 0)
    value_len = g("attention.value_length") or key_len
    kv_heads = g("attention.head_count_kv")
    per_layer = kv_heads if isinstance(kv_heads, list) else [kv_heads or heads] * layers
    per_layer = (per_layer + [0] * layers)[:layers]

    # hybrid models (linear attention or state-space layers) keep a KV cache
    # only in their full-attention layers; llama.cpp writes 0 heads for the rest
    interval = g("full_attention_interval")
    if interval and not isinstance(kv_heads, list):
        per_layer = [h if (i + 1) % interval == 0 else 0 for i, h in enumerate(per_layer)]
    nextn = int(g("nextn_predict_layers") or 0)
    if nextn and len(per_layer) > nextn:
        per_layer = per_layer[:-nextn] + [0] * nextn      # MTP layers hold no cache of their own

    window = g("attention.sliding_window")
    pattern = g("attention.sliding_window_pattern")
    sliding = [False] * layers
    if window and isinstance(pattern, list):
        sliding = [bool(x) for x in (pattern + [False] * layers)[:layers]]
    elif window and isinstance(pattern, int) and pattern > 1:
        sliding = [(i + 1) % pattern != 0 for i in range(layers)]
    # a window with no pattern is counted as full: too much memory, never too little

    # the last layers can reuse an earlier layer's cache (Gemma 3n, Gemma 4 E*)
    shared = int(g("attention.shared_kv_layers") or 0)
    if 0 < shared < layers:
        per_layer = per_layer[:layers - shared] + [0] * shared

    lora = g("attention.kv_lora_rank")
    rope = g("rope.dimension_count") or 0
    key_swa = g("attention.key_length_swa") or key_len    # window layers can use smaller heads
    value_swa = g("attention.value_length_swa") or value_len
    if lora:                                               # MLA: one compressed latent per layer
        bytes_layer = [(lora + rope) * 2 if h else 0 for h in per_layer]
    else:
        bytes_layer = [h * ((key_swa + value_swa) if s else (key_len + value_len)) * 2
                       for h, s in zip(per_layer, sliding)]

    return {
        "arch": arch,
        "context": int(g("context_length") or 0),
        "kv_full": sum(b for b, s in zip(bytes_layer, sliding) if not s),
        "kv_window": sum(b for b, s in zip(bytes_layer, sliding) if s),
        "window": int(window or 0),
        "experts": int(g("expert_count") or 0),
        "experts_used": int(g("expert_used_count") or 0),
        "mtp": nextn > 0,
    }


def kv_bytes(a: dict, ctx: int) -> int:
    return a["kv_full"] * ctx + a["kv_window"] * min(ctx, a["window"] or ctx)


def bits(quant: str) -> int:
    q = quant.upper().replace("UD-", "")
    if q.startswith("MXFP4"):
        return 4
    if q.startswith(("BF16", "F16")):
        return 16
    if q.startswith("F32"):
        return 32
    digits = [c for c in q if c.isdigit()]
    return int(digits[0]) if digits else 0


QUALITY = {1: "very low", 2: "low", 3: "fair", 4: "good", 5: "very good", 6: "very good", 8: "near original",
           16: "original", 32: "original"}
# 2-bit files are made for the giant models, where they are the only way to
# fit at all and still answer well; a 27B at 2 bits is not worth running
TWO_BITS_FROM = 100e9

# within one bit width, the file people mean when they say "Q4"
PREFERRED = ["Q4_K_M", "Q5_K_M", "Q6_K", "Q8_0", "Q4_K_XL", "Q5_K_XL", "Q6_K_XL", "Q8_K_XL",
             "IQ4_XS", "Q3_K_M", "Q3_K_XL", "Q2_K_XL"]


def quants(siblings: list[dict]) -> list[dict]:
    """One entry per quantization the deploy accepts, with its total size."""
    size = {s["rfilename"]: s.get("size") or 0 for s in siblings}
    seen = {}
    for files in gguf_sets(list(size)):
        q = gguf_quant(files[0])
        if not q:
            continue
        entry = {"quant": q, "bits": bits(q), "size": sum(size[f] for f in files), "file": files[0]}
        old = seen.get(q.lower())
        if old is None or len(files[0]) < len(old["file"]):    # the agent takes the shortest name
            seen[q.lower()] = entry
    return sorted(seen.values(), key=lambda e: e["size"])


def _rank(q: dict) -> tuple:
    name = q["quant"].upper().replace("UD-", "")
    return (PREFERRED.index(name) if name in PREFERRED else len(PREFERRED), q["size"])


# ---------- advice ----------

def need(m: dict, q: dict, ctx: int) -> int:
    return int(q["size"] + m["mmproj_size"] + kv_bytes(m["a"], ctx) + OVERHEAD + OVERHEAD_SHARE * q["size"])


def usable(machine: dict) -> int:
    total = machine["memory_gb"] * GIB
    if machine["kind"] == "mac":
        return int(total * (0.67 if machine["memory_gb"] <= 36 else 0.75))
    return int(total * 0.94)


def best_context(fits, ceiling: int) -> int | None:
    best = None
    for ctx in CONTEXTS:
        if ctx > ceiling:
            break
        if fits(ctx):
            best = ctx
    return best


def advise_gguf(m: dict, machine: dict) -> dict | None:
    """The quantization and context to run on this machine, or None.

    Prefers the most faithful quantization that still leaves room for 32K
    tokens of context; 6 and 8 bits only when they leave a margin too, since a
    bigger file is also a slower one. Below 4 bits only when nothing else fits,
    and never 1 bit: it loads, but the answers are not worth it."""
    room = usable(machine)
    ceiling = m["a"]["context"] or 32768
    target = min(32768, ceiling)
    by_bits: dict[int, list] = {}
    for q in m["quants"]:
        by_bits.setdefault(q["bits"], []).append(q)
    choice = None
    for b in (8, 6, 5, 4):
        for q in sorted(by_bits.get(b, []), key=_rank):
            if need(m, q, target) <= room * (0.7 if b >= 6 else 1.0):
                choice = q
                break
        if choice:
            break
    if choice is None:
        small = min(8192, ceiling)
        lowest = (4, 3, 2) if (m.get("params") or 0) >= TWO_BITS_FROM else (4, 3)
        for b in lowest:
            fitting = [q for q in by_bits.get(b, []) if need(m, q, small) <= room]
            if fitting:
                choice = max(fitting, key=lambda q: q["size"])
                break
    offload = False
    if choice is None and machine["kind"] == "nvidia" and not machine.get("rent") and m["a"]["experts"] > 1:
        # a desktop card: what does not fit stays in the PC's memory. Fine for a
        # mixture-of-experts, which reads a few experts per token and is the
        # usual way to run a big model at home; a dense model that spills reads
        # all of itself through the CPU for every token, and crawls
        spill = room + OFFLOAD_RAM * 0.75
        fitting = [q for q in by_bits.get(4, []) if need(m, q, min(16384, ceiling)) <= spill]
        if fitting and min(q["size"] for q in fitting) > room * 0.5:
            choice, offload, room = min(fitting, key=_rank), True, spill
    if choice is None:
        return None
    ctx = best_context(lambda c: need(m, choice, c) <= room, ceiling) or min(8192, ceiling)
    return {"runtime": "llama", "quant": choice["quant"], "bits": choice["bits"], "context": ctx,
            "memory": need(m, choice, ctx), "mtp": m["a"]["mtp"], "offload": offload}


def advise_vllm(m: dict, machine: dict) -> dict | None:
    """vLLM with the original weights on an NVIDIA card: what you run when
    many people call it at once. Only when the original repo is readable
    without a token, fits on one card, and leaves at least 8K of context. On a
    desktop card that means the small models; a Mac has no vLLM."""
    base = m.get("base")
    if machine["kind"] != "nvidia" or not base or not base.get("size"):
        return None
    room = machine["memory_gb"] * GIB * VLLM_GPU_SHARE
    ceiling = m["a"]["context"] or 32768
    fits = lambda c: base["size"] + kv_bytes(m["a"], c) + VLLM_OVERHEAD <= room   # noqa: E731
    ctx = best_context(fits, min(ceiling, 131072))
    if ctx is None:
        return None
    return {"runtime": "vllm", "model": base["repo"], "context": ctx,
            "memory": int(base["size"] + kv_bytes(m["a"], ctx) + VLLM_OVERHEAD), "mtp": base.get("mtp", False)}


def command(m: dict, adv: dict) -> str:
    if adv["runtime"] == "vllm":
        cmd = f"sursumai deploy {adv['model']} --max-model-len {adv['context']} --gpu-memory {VLLM_GPU_SHARE}"
    else:
        cmd = f"sursumai deploy {m['repo']}:{adv['quant']} --max-model-len {adv['context']}"
    return cmd + (" --mtp" if adv.get("mtp") else "")


def deploy_link(m: dict, adv: dict) -> str:
    """Opens the dashboard's New deployment already filled in. It never starts
    anything: the person still reviews it and presses Deploy."""
    model = adv["model"] if adv["runtime"] == "vllm" else f"{m['repo']}:{adv['quant']}"
    q = {"model": model, "ctx": adv["context"]}
    if adv.get("mtp"):
        q["mtp"] = 1
    if adv["runtime"] == "vllm":
        q["mem"] = VLLM_GPU_SHARE
    return "http://localhost:3000/#/new?" + urllib.parse.urlencode(q)


# ---------- one model ----------

PUBLISHERS = {"Qwen": "Qwen", "google": "Google", "deepseek-ai": "DeepSeek", "zai-org": "Z.ai",
              "moonshotai": "Moonshot AI", "openai": "OpenAI", "nvidia": "NVIDIA", "LiquidAI": "Liquid AI",
              "mistralai": "Mistral", "meta-llama": "Meta", "meta-models": "Meta"}


def label(repo: str) -> str:
    name = repo.split("/", 1)[1]
    for cut in ("-GGUF", "-gguf"):
        name = name.replace(cut, "")
    return name


def base_repo(info: dict) -> str | None:
    base = (info.get("cardData") or {}).get("base_model")
    if isinstance(base, list):
        base = base[0] if base else None
    return base if isinstance(base, str) and "/" in base else None


def base_weights(repo: str) -> dict | None:
    info = repo_info(repo)
    if not info or info.get("gated"):
        return None                               # needs a token: no command we can hand out
    # only the weights at the top of the repo are what vLLM loads: openai/gpt-oss
    # keeps a second copy under original/, which counted twice
    size = sum(s.get("size") or 0 for s in info.get("siblings", [])
               if s["rfilename"].endswith(".safetensors") and "/" not in s["rfilename"])
    if not size:
        return None
    config = fetch(f"{HF}/{repo}/resolve/main/config.json")
    return {"repo": repo, "size": size, "mtp": bool(config and mtp.config_has_mtp(config))}


def reader_version() -> str:
    """Changes whenever the code that turns a header into numbers changes, so
    a fix there reaches every model on the next build instead of waiting for
    each repo to publish a new commit."""
    src = "".join(inspect.getsource(f) for f in (_value, gguf_metadata, architecture, base_weights))
    return hashlib.sha256(src.encode()).hexdigest()[:12]


def build_model(repo: str, cache: dict) -> dict | None:
    old = cache.get(repo) or {}
    info = repo_info(repo)
    if not info:
        # gated or gone today; a page that loses a model overnight because of
        # one bad answer is worse than one that is a day behind
        print(f"  ! {repo}: not found or gated" + (", kept yesterday's" if old else ", skipped"))
        return old or None
    siblings = info.get("siblings", [])
    qs = quants(siblings)
    if not qs:
        print(f"  ! {repo}: no GGUF the deploy would take, skipped")
        return None
    if old.get("sha") == info.get("sha") and old.get("a") and old.get("reader") == reader_version():
        a, base = old["a"], old.get("base")
    else:
        first = min(qs, key=_rank)["file"]
        meta = read_header(repo, first)
        if not meta:
            print(f"  ! {repo}: could not read the GGUF header" + (", kept yesterday's" if old else ", skipped"))
            return old or None
        a = architecture(meta)
        b = base_repo(info)
        base = base_weights(b) if b else None
    mmproj = [s for s in siblings if s["rfilename"].lower().endswith(".gguf") and "mmproj" in s["rfilename"].lower()]
    template = ((info.get("gguf") or {}).get("chat_template") or "")
    card = info.get("cardData") or {}
    b = base_repo(info)
    return {
        "repo": repo,
        "name": label(repo),
        "sha": info.get("sha"),
        "reader": reader_version(),
        "publisher": PUBLISHERS.get((b or repo).split("/")[0], (b or repo).split("/")[0]),
        "created": info.get("createdAt"),
        "updated": info.get("lastModified"),
        "downloads": info.get("downloads", 0),
        "likes": info.get("likes", 0),
        "license": card.get("license"),
        "params": (info.get("gguf") or {}).get("total"),
        "a": a,
        "base": base,
        "quants": qs,
        "mmproj_size": min((s.get("size") or 0) for s in mmproj) if mmproj else 0,
        "vision": bool(mmproj),
        "thinking": any(k in template for k in ("<think>", "enable_thinking", "reasoning_effort", "<|channel|>")),
        "tools": "tools" in template,
        "code": "coder" in repo.lower(),
    }


def advise(m: dict, machines: list[dict]) -> dict:
    out = {}
    for mc in machines:
        options = []
        for adv in (advise_gguf(m, mc), advise_vllm(m, mc)):
            if adv:
                adv["command"] = command(m, adv)
                adv["link"] = deploy_link(m, adv)
                options.append(adv)
        out[mc["id"]] = options
    return out


# ---------- all of it ----------

def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pages", action="store_true", help="also write the HTML pages")
    ap.add_argument("--only", help="build just this family slug (for trying things)")
    args = ap.parse_args()

    families = json.loads((HERE / "families.json").read_text(encoding="utf-8"))["families"]
    machines = json.loads((HERE / "hardware.json").read_text(encoding="utf-8"))["machines"]
    cache = {}
    if OUT.exists():
        for fam in json.loads(OUT.read_text(encoding="utf-8")).get("families", []):
            for m in fam["models"]:
                cache[m["repo"]] = m

    out = []
    for fam in families:
        if args.only and fam["slug"] != args.only:
            continue
        print(f"{fam['name']}")
        models = []
        for repo in fam["models"]:
            m = build_model(repo, cache)
            if m:
                m["advice"] = advise(m, machines)
                models.append(m)
                fits = [mc["name"] for mc in machines if m["advice"][mc["id"]]]
                print(f"  {m['name']}: {len(m['quants'])} quants, smallest fit: {fits[0] if fits else 'none'}")
        if models:
            out.append({**{k: fam[k] for k in ("slug", "name")}, "blurb": fam.get("blurb"), "models": models})

    if args.only and OUT.exists():                 # the other families stay as they were
        kept = json.loads(OUT.read_text(encoding="utf-8")).get("families", [])
        by_slug = {f["slug"]: f for f in kept} | {f["slug"]: f for f in out}
        out = [by_slug[f["slug"]] for f in families if f["slug"] in by_slug]
    before = sum(len(f["models"]) for f in json.loads(OUT.read_text(encoding="utf-8")).get("families", [])) \
        if OUT.exists() and not args.only else 0
    now = sum(len(f["models"]) for f in out)
    if now < before * 0.8:
        # something is wrong upstream, not twenty models gone at once
        sys.exit(f"only {now} models, against {before} in the last build: not writing anything")
    doc = {"built": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
           "machines": machines, "families": out}
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps(doc, indent=1, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    print(f"wrote {OUT.relative_to(ROOT)}: {sum(len(f['models']) for f in out)} models in {len(out)} families")
    if args.pages:
        from catalog import pages                                 # noqa: E402
        pages.write(doc)


if __name__ == "__main__":
    main()
