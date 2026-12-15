"""Reading Hugging Face, and the runtimes' own source for what they can load.

Every call is paced and a 429 waits for the time the Hub asks for: the daily
build is a guest of an API with limits, and one that hammers it gets the whole
catalog refused for an hour.
"""
from __future__ import annotations

import http.client
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HF = "https://huggingface.co"
UA = {"User-Agent": "sursumai-catalog (+https://sursumai.com/models)"}
ROOT = Path(__file__).resolve().parent.parent
API_GAP = 0.35            # seconds between calls to /api; file reads are not paced
MAX_WAIT = 300            # the longest a 429 is waited out before giving up

_last_api = [0.0]
calls = {"api": 0, "file": 0}


def fetch(url: str, headers: dict | None = None, raw: bool = False, tries: int = 4, with_next: bool = False):
    """JSON (or bytes) at url; None when the Hub says the thing is gated,
    private or gone. Anything else that keeps failing raises: a build that
    cannot read the Hub must stop, not publish a half-empty catalog."""
    last = None
    api = url.startswith(f"{HF}/api/")
    for attempt in range(tries):
        if api:
            wait = API_GAP - (time.monotonic() - _last_api[0])
            if wait > 0:
                time.sleep(wait)
            _last_api[0] = time.monotonic()
        calls["api" if api else "file"] += 1
        try:
            req = urllib.request.Request(url, headers={**UA, **(headers or {})})
            with urllib.request.urlopen(req, timeout=90) as resp:
                data = resp.read()
                body = data if raw else json.loads(data)
                if with_next:
                    m = re.search(r'<([^>]+)>;\s*rel="next"', resp.headers.get("Link") or "")
                    return body, (m.group(1) if m else None)
                return body
        except urllib.error.HTTPError as e:
            if e.code in (401, 403, 404, 451):
                return (None, None) if with_next else None
            last = e
            if e.code == 429:
                time.sleep(min(MAX_WAIT, int(e.headers.get("Retry-After") or 60)))
                continue
        except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as e:   # a cut read too
            last = e
        time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"could not read {url}: {last}")


# what the ranking needs to decide who gets in, without a call per model
RANK_FIELDS = ["downloads", "likes", "trendingScore", "createdAt", "lastModified", "sha", "safetensors",
               "gguf", "config", "cardData", "tags", "pipeline_tag", "gated"]


def _expand(fields=RANK_FIELDS) -> str:
    return "&".join("expand[]=" + f for f in fields)


def slim(item: dict) -> dict:
    """Only what the build reads: six thousand full entries, chat templates
    and tokenizer configs included, are hundreds of megabytes in memory."""
    gguf = item.get("gguf") or {}
    config = item.get("config") or {}
    return {
        **{k: item.get(k) for k in ("id", "downloads", "likes", "trendingScore", "createdAt", "lastModified",
                                    "sha", "pipeline_tag", "gated")},
        "safetensors": {"total": (item.get("safetensors") or {}).get("total")} if item.get("safetensors") else None,
        "gguf": {k: gguf.get(k) for k in ("architecture", "total", "chat_template")} if gguf else None,
        "config": {k: config[k] for k in ("architectures", "quantization_config") if k in config},
        "cardData": {"license": (item.get("cardData") or {}).get("license")},
        "tags": [t for t in item.get("tags") or [] if t.startswith("base_model:") or t in ("gguf", "conversational")],
    }


def ranking(pipeline: str, sort: str, count: int) -> list[dict]:
    out, url = [], f"{HF}/api/models?pipeline_tag={pipeline}&sort={sort}&limit={min(count, 1000)}&{_expand()}"
    while url and len(out) < count:
        page, url = fetch(url, with_next=True)
        out += [slim(i) for i in page or []]
    return out[:count]


def summary(repo: str) -> dict | None:
    """The same fields the ranking has, for a model the ranking did not bring."""
    found = fetch(f"{HF}/api/models/{repo}?{_expand()}")
    return slim(found) if found else None


def info(repo: str) -> dict | None:
    """Everything about one repo, with the size of every file."""
    return fetch(f"{HF}/api/models/{repo}?blobs=true")


def file(repo: str, name: str, raw: bool = False, revision: str = "main"):
    return fetch(f"{HF}/{repo}/resolve/{revision}/{urllib.parse.quote(name)}", raw=raw)


def quantized_from(base: str, gguf: bool) -> list[dict]:
    """Uploads the Hub knows were made from base, most downloaded first."""
    kind = "&filter=gguf" if gguf else "&filter=safetensors"
    url = (f"{HF}/api/models?filter=base_model:quantized:{urllib.parse.quote(base, safe='/')}{kind}"
           f"&sort=downloads&limit=30&{_expand()}")
    return [slim(i) for i in fetch(url) or []]


# ---------- what the pinned runtimes load ----------

def _pins() -> tuple[str, str]:
    """The vLLM image and llama.cpp build the deploy uses, read from the agent
    so moving a pin there moves the catalog too."""
    vllm = re.search(r'IMAGE = "vllm/vllm-openai:v([\d.]+)"', (ROOT / "agent" / "executor.py").read_text())
    llama = re.search(r'BIN_VERSION = "(b\d+)"', (ROOT / "agent" / "executor_llama.py").read_text())
    return vllm.group(1), llama.group(1)


def _block(src: str, name: str) -> str:
    i = src.index(name + " = {")
    depth = 0
    for j in range(i, len(src)):
        depth += {"{": 1, "}": -1}.get(src[j], 0)
        if depth == 0 and src[j] == "}":
            return src[i:j]
    return ""


def runtimes() -> dict:
    """The architectures each pinned runtime can load: vLLM's model registry
    (generation and multimodal models only) and llama.cpp's architecture
    names, from the source of the exact versions the deploy runs."""
    vllm_version, llama_build = _pins()
    reg = fetch(f"https://raw.githubusercontent.com/vllm-project/vllm/v{vllm_version}/"
                "vllm/model_executor/models/registry.py", raw=True).decode()
    vllm = set()
    for name in ("_TEXT_GENERATION_MODELS", "_MULTIMODAL_MODELS"):
        vllm |= set(re.findall(r'^\s+"([A-Za-z0-9_]+)":', _block(reg, name), re.M))
    arch = fetch(f"https://raw.githubusercontent.com/ggml-org/llama.cpp/{llama_build}/src/llama-arch.cpp",
                 raw=True).decode()
    llama = set(re.findall(r'\{\s*LLM_ARCH_[A-Z0-9_]+,\s*"([a-z0-9_.-]+)"\s*\}', arch))
    if len(vllm) < 50 or len(llama) < 50:
        raise RuntimeError("the runtimes' architecture lists came back nearly empty; their source moved")
    return {"vllm_version": vllm_version, "llama_build": llama_build,
            "vllm": sorted(vllm), "llama": sorted(llama)}
