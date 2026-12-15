"""Build the model catalog: site/models/models.json, behind sursumai.com/models.

    python catalog/build.py --pages          # everything, and the HTML pages
    python catalog/build.py --only qwen3     # just the models whose id has this, for trying things

Nobody picks the models. Every chat model on Hugging Face that is used enough
(catalog/rules.json) gets in when the deploy can actually run it: its
architecture is one the pinned vLLM or llama.cpp loads (read from their own
source, hub.runtimes) and it fits one of the machines in hardware.json.

A model is its original repository. A GGUF made from it is how llama.cpp runs
it, an FP8 or AWQ upload is a smaller way for vLLM to run it, a copy under
another account is the same model; their downloads count as its own. The
relation comes from the Hub's base_model tags.

What a repo looks like is kept in catalog/cache.json next to the commit it
was read at, so a day only reads what changed (the Actions job keeps that file
in its cache). A model that cannot be read today keeps yesterday's entry.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
import traceback
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from catalog import advice, hub, memory                           # noqa: E402

HERE = Path(__file__).resolve().parent
OUT = ROOT / "site" / "models" / "models.json"     # the pages, the app and anyone else read this
CACHE = HERE / "cache.json"
NOW = dt.datetime.now(dt.timezone.utc)


# ---------- the cache ----------

class Cache:
    def __init__(self, path: Path):
        self.path = path
        self.data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        self.used: set[str] = set()

    def get(self, key: str, version: str, make):
        self.used.add(key)
        hit = self.data.get(key)
        if hit and hit.get("v") == version:
            return hit["d"]
        value = make()
        if value is not None:
            self.data[key] = {"v": version, "d": value}
        return value

    def save(self, prune: bool = False) -> None:
        data = {k: v for k, v in self.data.items() if k in self.used} if prune else self.data
        self.path.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8", newline="\n")


# ---------- reading a ranking entry ----------

def org(repo: str) -> str:
    return repo.split("/", 1)[0]


def relation(item: dict) -> tuple[str | None, str | None]:
    """What the Hub says this repo was made from: ("quantized", base),
    ("finetune", base), ("adapter", base), ("merge", base) or (None, None)."""
    plain = None
    for t in item.get("tags") or []:
        if not t.startswith("base_model:"):
            continue
        rest = t[len("base_model:"):]
        kind, _, base = rest.partition(":")
        if kind in ("quantized", "finetune", "adapter", "merge") and "/" in base:
            return kind, base
        if "/" in rest:
            plain = rest
    return ("finetune", plain) if plain else (None, None)


def stem(repo: str) -> str:
    """A repo's name with the uploader's decorations off, to tell a copy from a
    model: bartowski/Qwen_Qwen3-8B-GGUF and unsloth/Qwen3-8B are qwen3-8b."""
    name = repo.split("/", 1)[-1].lower()
    head, sep, tail = name.partition("_")
    if sep and "-" not in head:                    # bartowski writes Org_Model
        name = tail
    return re.sub(r"([-_.](gguf|unsloth-bnb-4bit|bnb-4bit|unsloth|fp8-dynamic|fp8|awq|gptq-int4|gptq|int4|int8|"
                  r"w4a16|w8a8|nvfp4|mlx|imatrix|i1))+$", "", name)


def excluded(repo: str, rules: dict) -> bool:
    if org(repo) in rules["exclude_orgs"]:
        return True
    low = repo.split("/", 1)[-1].lower()
    for w in rules["exclude_words"]:
        if (w in low) if w.startswith("-") else re.search(rf"(?<![a-z]){re.escape(w)}(?![a-z])", low):
            return True
    return False


def chatty(item: dict) -> bool:
    name = item["id"].split("/", 1)[1]
    return ("conversational" in (item.get("tags") or []) or item.get("pipeline_tag") == "image-text-to-text"
            or bool((item.get("gguf") or {}).get("chat_template"))
            or bool(re.search(r"instruct|chat|(^|[-_])it($|[-_])|thinking|reason", name, re.I)))


def created(item: dict) -> dt.datetime | None:
    try:
        return dt.datetime.fromisoformat(item["createdAt"].replace("Z", "+00:00"))
    except (KeyError, AttributeError, ValueError):
        return None


def params_of(item: dict) -> int:
    return int((item.get("safetensors") or {}).get("total") or (item.get("gguf") or {}).get("total") or 0)


# ---------- who gets in ----------

def select(items: list[dict], trending: set[str], rules: dict, rt: dict, lookup=None) -> list[dict]:
    """The originals worth a page, each with the uploads made from it."""
    lookup = lookup or hub.summary
    by_id = {i["id"]: i for i in items}
    originals: dict[str, dict] = {}
    variants: list[tuple[str, dict, str]] = []      # (base, item, gguf | quant | copy)
    orphans: list[dict] = []                         # GGUF repos that do not say what they came from
    for item in by_id.values():
        kind, base = relation(item)
        is_gguf = bool(item.get("gguf")) or "gguf" in (item.get("tags") or [])
        if kind == "adapter":
            continue
        if base and (kind == "quantized" or is_gguf):
            variants.append((base, item, "gguf" if is_gguf else "quant"))
        elif base and kind == "finetune" and stem(item["id"]) == stem(base):
            variants.append((base, item, "copy"))    # the same weights under another account
        elif is_gguf:
            orphans.append(item)
        elif not excluded(item["id"], rules):
            originals[item["id"]] = {"item": item}

    copy_of = {item["id"]: base for base, item, kind in variants if kind == "copy"}

    def canon(repo: str) -> str:
        seen = set()
        while repo in copy_of and repo not in seen:
            seen.add(repo)
            repo = copy_of[repo]
        return repo

    # a base the ranking did not bring, but whose uploads are popular enough
    pending: dict[str, int] = defaultdict(int)
    for base, item, _ in variants:
        b = canon(base)
        if b not in originals:
            pending[b] += item.get("downloads") or 0
    for b, d in sorted(pending.items(), key=lambda kv: -kv[1]):
        if d >= rules["min_downloads"] and not excluded(b, rules):
            s = by_id.get(b) or lookup(b)
            if s and not s.get("gguf") and relation(s)[0] != "quantized":
                originals[b] = {"item": s}

    for o in originals.values():
        o.update(gguf=[], quant=[], downloads=o["item"].get("downloads") or 0)
    for base, item, kind in variants:
        o = originals.get(canon(base))
        if o is None:
            continue
        o["downloads"] += item.get("downloads") or 0
        if kind in ("gguf", "quant") and org(item["id"]) not in rules["exclude_orgs"]:
            o[kind].append(item)
    by_stem = {stem(k): o for k, o in originals.items()}
    for item in orphans:
        o = by_stem.get(stem(item["id"]))
        if o is not None:
            o["downloads"] += item.get("downloads") or 0
            o["gguf"].append(item)
        elif not excluded(item["id"], rules):        # a model that only exists as GGUF
            originals[item["id"]] = {"item": item, "gguf": [item], "quant": [], "only_gguf": True,
                                     "downloads": item.get("downloads") or 0}

    keep = []
    since = dt.datetime.fromisoformat(rules["created_after"]).replace(tzinfo=dt.timezone.utc)
    for oid, o in originals.items():
        item = o["item"]
        born = created(item)
        young = born and (NOW - born).days <= rules["new_days"]
        derived = relation(item)[0] in ("finetune", "merge")
        floor = rules["finetune_min_downloads"] if derived else rules["min_downloads"]
        popular = o["downloads"] >= floor or bool(
            young and o["downloads"] >= rules["new_min_downloads"]
            and (oid in trending or any(g["id"] in trending for g in o["gguf"])))
        params = params_of(item) or max((params_of(g) for g in o["gguf"]), default=0)
        arch = ((item.get("config") or {}).get("architectures") or [None])[0]
        runnable = (arch in rt["vllm"] or not o["gguf"]      # no GGUF known yet: the build looks for one
                    or any((g.get("gguf") or {}).get("architecture") in rt["llama"] for g in o["gguf"]))
        if (popular and born and born >= since and (not params or params >= rules["min_params"])
                and (chatty(item) or any(chatty(g) for g in o["gguf"])) and runnable):
            keep.append({"id": oid, **o, "params": params, "trending": oid in trending})
    keep.sort(key=lambda o: -o["downloads"])
    return keep[:rules["max_models"]]


# ---------- one model ----------

def _files(info: dict) -> list:
    return [[s["rfilename"], s.get("size") or 0] for s in info.get("siblings", [])
            if s["rfilename"].endswith((".safetensors", ".gguf", ".jinja")) or s["rfilename"] in (
                "tokenizer_config.json", "chat_template.json", "config.json")]


def repo_files(cache: Cache, repo: str, sha: str) -> dict | None:
    """The files of a repo with their sizes, and whether it is gated."""
    def make():
        inf = hub.info(repo)
        if not inf:
            return None
        return {"files": _files(inf), "gated": bool(inf.get("gated")),
                "license": (inf.get("cardData") or {}).get("license")}
    return cache.get(f"files:{repo}", sha, make)


def weight_label(item: dict) -> str | None:
    """FP8, AWQ, GPTQ, NVFP4 or INT4 for a pre-quantized upload vLLM loads, from
    its config; None when it is not one (bitsandbytes, or nothing)."""
    qc = (item.get("config") or {}).get("quantization_config") or {}
    method = str(qc.get("quant_method") or "").lower()
    if method == "compressed-tensors":
        groups = qc.get("config_groups") or {}
        w = next(iter(groups.values()), {}).get("weights") or {}
        bits, kind = w.get("num_bits"), w.get("type") or "int"
        label = "FP8" if bits == 8 and kind == "float" else "NVFP4" if bits == 4 and kind == "float" \
            else f"INT{bits}" if bits else None
    elif method == "modelopt":
        label = str(qc.get("quant_algo") or "FP8").upper()
    else:
        label = {"fp8": "FP8", "awq": "AWQ", "gptq": "GPTQ", "mxfp4": "MXFP4"}.get(method)
    # NVFP4 runs only on Blackwell cards; the machines here are mostly not
    return None if label and "NVFP4" in label else label


def chat_template(cache: Cache, repo: str, sha: str, files: list) -> str:
    names = {f for f, _ in files}

    def make():
        for name in ("chat_template.jinja", "chat_template.json", "tokenizer_config.json"):
            if name in names:
                body = hub.file(repo, name, raw=True, revision=sha)
                if body:
                    text = body.decode("utf-8", "replace")
                    if name.endswith(".json"):
                        try:
                            text = str(json.loads(text).get("chat_template") or "")
                        except ValueError:
                            text = ""
                    if text:
                        return {"t": text[:20000]}
        return {"t": ""}
    return cache.get(f"template:{repo}", sha, make)["t"]


def gguf_route(o: dict, cache: Cache, rules: dict, rt: dict) -> tuple[dict | None, dict | None, str]:
    """The GGUF llama.cpp should run: the first of rules.gguf_publishers that has
    one the deploy takes, then the original publisher's own, then the most
    downloaded. Returns (route, header numbers, chat template)."""
    found = list(o["gguf"])
    if not found and not o.get("only_gguf"):
        week = NOW.strftime("%G-W%V")                     # look again once a week
        found = cache.get(f"search:{o['id']}", week, lambda: hub.quantized_from(o["id"], gguf=True))
    prefer = rules["gguf_publishers"]
    found = sorted({g["id"]: g for g in found}.values(), key=lambda g: (
        prefer.index(org(g["id"])) if org(g["id"]) in prefer else len(prefer) + (org(g["id"]) != org(o["id"])),
        -(g.get("downloads") or 0)))
    parser = memory.parser_version()
    for g in found[:4]:
        if (g.get("gguf") or {}).get("architecture") not in rt["llama"] or org(g["id"]) in rules["exclude_orgs"]:
            continue
        files = repo_files(cache, g["id"], g["sha"])
        if not files or files["gated"]:
            continue
        qs = memory.quants([{"rfilename": f, "size": s} for f, s in files["files"]])
        if not qs:
            continue

        meta = cache.get(f"gguf:{g['id']}", f"{g['sha']}:{parser}", lambda g=g, qs=qs: memory.read_header(
            g["id"], min(qs, key=memory._rank)["file"], revision=g["sha"]))
        a = memory.architecture(meta) if meta else None
        if not a or a["arch"] not in rt["llama"]:
            continue
        mmproj = [s for f, s in files["files"] if f.lower().endswith(".gguf") and "mmproj" in f.lower()]
        route = {"repo": g["id"], "quants": [{k: q[k] for k in ("quant", "bits", "size")} for q in qs],
                 "mmproj": min(mmproj) if mmproj else 0, "mtp": a["mtp"]}
        return route, a, (g.get("gguf") or {}).get("chat_template") or ""
    return None, None, ""


def vllm_route(o: dict, cache: Cache, rules: dict, rt: dict) -> tuple[dict | None, dict | None, dict | None]:
    """The weights vLLM should load: the original, plus up to two smaller
    uploads it reads directly. Returns (route, config numbers, files)."""
    item = o["item"]
    if o.get("only_gguf"):
        return None, None, None
    files = repo_files(cache, o["id"], item["sha"])
    if not files:
        return None, None, None
    cfg = cache.get(f"config:{o['id']}", item["sha"],
                    lambda: hub.file(o["id"], "config.json", revision=item["sha"]))
    a = memory.from_config(cfg) if isinstance(cfg, dict) else None
    arch = ((item.get("config") or {}).get("architectures") or [None])[0]
    # only the weights at the top of the repo are what vLLM loads: openai/gpt-oss
    # keeps a second copy under original/
    size = sum(s for f, s in files["files"] if f.endswith(".safetensors") and "/" not in f)
    if arch not in rt["vllm"] or files["gated"] or not size or not a:
        return None, a, files
    weights = [{"repo": o["id"], "label": weight_label(item) or "original", "size": size}]
    prefer = [org(o["id"])] + rules["vllm_quant_publishers"]
    quants = sorted((q for q in o["quant"] if weight_label(q) and org(q["id"]) in prefer),
                    key=lambda q: (prefer.index(org(q["id"])), -(q.get("downloads") or 0)))
    for q in quants:
        if len(weights) == 3 or weight_label(q) in {w["label"] for w in weights}:
            continue
        qf = repo_files(cache, q["id"], q["sha"])
        qsize = sum(s for f, s in (qf or {}).get("files", []) if f.endswith(".safetensors") and "/" not in f)
        if qf and not qf["gated"] and qsize and qsize < size * 0.8:
            weights.append({"repo": q["id"], "label": weight_label(q), "size": qsize})
    return {"weights": weights, "mtp": bool(memory.mtp.config_has_mtp(cfg))}, a, files


def build_model(o: dict, cache: Cache, rules: dict, rt: dict) -> dict | None:
    item = o["item"]
    gguf, a_gguf, template = gguf_route(o, cache, rules, rt)
    vllm, a_cfg, files = vllm_route(o, cache, rules, rt)
    if not gguf and not vllm:
        return None
    a = dict(a_gguf or a_cfg)
    if not a["context"] and a_cfg:
        a["context"] = a_cfg["context"]
    if not template and files:
        template = chat_template(cache, o["id"], item["sha"], files["files"])
    why = None                                     # why vLLM is not offered, when it is not
    if not vllm and not o.get("only_gguf"):
        arch = ((item.get("config") or {}).get("architectures") or [None])[0]
        why = "gated" if files and files["gated"] else "arch" if arch not in rt["vllm"] else None
    name = o["id"].split("/", 1)[1]
    if o.get("only_gguf"):
        name = re.sub(r"[-_.]gguf$", "", name, flags=re.I)
    pub = org(o["id"])
    return {
        "id": o["id"],
        "name": name,
        "publisher": rules["publishers"].get(pub, pub),
        "created": item.get("createdAt"),
        "updated": item.get("lastModified"),
        "downloads": o["downloads"],
        "likes": item.get("likes") or 0,
        "trending": o["trending"],
        "license": (item.get("cardData") or {}).get("license") or (files or {}).get("license"),
        "params": o["params"],
        "a": a,
        "gguf": gguf,
        "vllm": vllm,
        "no_vllm": why,
        "vision": item.get("pipeline_tag") == "image-text-to-text" or bool(gguf and gguf["mmproj"]),
        "thinking": any(k in template for k in ("<think>", "enable_thinking", "reasoning_effort", "<|channel|>")),
        "tools": "tools" in template,
        "code": bool(re.search(r"code|coder", name, re.I)),
    }


# ---------- families ----------

_SIZE = re.compile(r"^(?:[ae]?\d+(?:\.\d+)?[bmk]|\d+x\d+(?:\.\d+)?b)$", re.I)
_DROP = {"instruct", "chat", "it", "base", "hf", "thinking", "think", "preview", "gguf", "fp8", "awq", "bf16"}


def family_of(name: str) -> str:
    """Qwen3-30B-A3B-Instruct-2507 is Qwen3, gemma-4-E4B-it is gemma-4: the
    name without sizes, dates and the instruct/chat/it suffixes."""
    name = re.sub(r"(?i)[-_](qat|unquantized|q\d_\d|q\d_k(_[sml])?)(?=$|[-_])", "", name)
    keep = [t for t in re.split(r"[-_ ]", name)
            if t and not (_SIZE.match(t) or t.lower() in _DROP or re.fullmatch(r"\d{4}|\d{6,8}", t))]
    return "-".join(keep) or name


def pretty(family: str) -> str:
    out = re.sub(r"-(?=\d)", " ", family)
    return out[0].upper() + out[1:] if out[:1].islower() and not out.lower().startswith("gpt") else out


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9.]+", "-", text.lower()).strip("-.")


def families(models: list[dict]) -> list[dict]:
    groups: dict[tuple, list] = defaultdict(list)
    for m in models:
        groups[(org(m["id"]), family_of(m["name"]).lower())].append(m)
    out, taken = [], defaultdict(int)
    for (owner, _), ms in groups.items():
        ms.sort(key=lambda m: (m["params"] or 0, m["name"]))
        name = family_of(max(ms, key=lambda m: m["downloads"])["name"])
        out.append({"name": pretty(name), "org": owner, "publisher": ms[0]["publisher"], "key": name,
                    "downloads": sum(m["downloads"] for m in ms), "models": ms})
    out.sort(key=lambda f: -f["downloads"])
    for f in out:                        # the most used family gets the plain slug
        slug = slugify(f["key"])
        taken[slug] += 1
        f["slug"] = slug if taken[slug] == 1 else slugify(f"{f['org']}-{f['key']}")
        del f["key"]
    return out


# ---------- all of it ----------

def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pages", action="store_true", help="also write the HTML pages")
    ap.add_argument("--only", help="build just the models whose id contains this (for trying things)")
    ap.add_argument("--allow-shrink", action="store_true",
                    help="write even if the catalog lost more than 20%% (after tightening rules.json on purpose)")
    args = ap.parse_args()

    rules = json.loads((HERE / "rules.json").read_text(encoding="utf-8"))
    machines = json.loads((HERE / "hardware.json").read_text(encoding="utf-8"))["machines"]
    rt = hub.runtimes()
    rt_sets = {"vllm": set(rt["vllm"]), "llama": set(rt["llama"])}
    print(f"vLLM {rt['vllm_version']}: {len(rt['vllm'])} architectures; "
          f"llama.cpp {rt['llama_build']}: {len(rt['llama'])}")

    items, trending = {}, set()
    for pipeline in rules["pipelines"]:
        for item in hub.ranking(pipeline, "downloads", rules["ranking_by_downloads"]):
            items.setdefault(item["id"], item)
        for item in hub.ranking(pipeline, "trendingScore", rules["ranking_by_trending"]):
            items.setdefault(item["id"], item)
            trending.add(item["id"])
    print(f"{len(items)} repos in the rankings")

    cache = Cache(CACHE)
    today = NOW.strftime("%Y-%m-%d")
    chosen = select(list(items.values()), trending, rules, rt_sets,
                    lookup=lambda b: cache.get(f"summary:{b}", today, lambda: hub.summary(b)))
    if args.only:
        chosen = [o for o in chosen if args.only.lower() in o["id"].lower()]
    print(f"{len(chosen)} models to look at")

    old = json.loads(OUT.read_text(encoding="utf-8")) if OUT.exists() else {}
    yesterday = {m["id"]: m for f in old.get("families", []) for m in f["models"] if "gguf" in m}
    models, kept = [], 0
    for n, o in enumerate(chosen, 1):
        try:
            m = build_model(o, cache, rules, rt_sets)
        except RuntimeError as e:
            # the Hub failed on this one today; a page that loses a model
            # overnight because of one bad answer is worse than a day-old one
            print(f"  ! {o['id']}: {e}")
            m = yesterday.get(o["id"])
            kept += bool(m)
        except Exception:                                  # a repo nobody expected: say which, go on
            print(f"  ! {o['id']}: could not be read")
            traceback.print_exc()
            m = yesterday.get(o["id"])
        if m:
            m["advice"] = advice.advise(m, machines)
            if any(m["advice"].values()):
                models.append(m)
        if n % 50 == 0:
            cache.save()
            print(f"  {n}/{len(chosen)} looked at, {len(models)} in ({hub.calls['api']} API calls)")
    cache.save(prune=not args.only)

    if args.only and yesterday:                # the rest stays as it was
        mine = {m["id"] for m in models}
        models += [m for m in yesterday.values() if m["id"] not in mine]
    before = len(yesterday)
    if not args.only and not args.allow_shrink and len(models) < before * 0.8:
        sys.exit(f"only {len(models)} models, against {before} in the last build: not writing anything")
    fams = families(models)
    doc = {"built": NOW.strftime("%Y-%m-%dT%H:%M:%SZ"),
           "runtimes": {"vllm": rt["vllm_version"], "llama": rt["llama_build"]},
           "machines": machines, "families": fams}
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps(doc, separators=(",", ":"), ensure_ascii=False) + "\n", encoding="utf-8",
                   newline="\n")
    print(f"wrote {OUT.relative_to(ROOT)}: {len(models)} models in {len(fams)} families"
          f"{f', {kept} kept from yesterday' if kept else ''} ({hub.calls['api']} API calls, "
          f"{hub.calls['file']} file reads)")
    if args.pages:
        from catalog import pages                                 # noqa: E402
        pages.write(doc)


if __name__ == "__main__":
    main()
