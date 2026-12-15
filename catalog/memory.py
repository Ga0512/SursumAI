"""How much memory a model needs: the KV cache per token of context, read
from the GGUF header (the same keys llama.cpp reads) or, for a model with no
GGUF, from its config.json; and the quantizations a GGUF repo offers, by the
agent's own rules (gguf_sets, gguf_quant), so the catalog never recommends a
file the deploy would not take.
"""
from __future__ import annotations

import hashlib
import inspect
import io
import struct
import urllib.parse

from agent import mtp
from agent.executor_llama import gguf_quant, gguf_sets

from catalog import hub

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


def architecture(meta: dict) -> dict:
    """What memory and features follow from the header: KV bytes per token of
    context (split into the layers that keep every token and the ones that keep
    only a window), the longest context, experts, MTP layers."""
    arch = meta.get("general.architecture", "")
    g = lambda key, default=None: meta.get(f"{arch}.{key}", default)   # noqa: E731

    def n(key) -> int:
        # one number, or one per layer (Nemotron-H writes expert_used_count per layer)
        v = g(key)
        return int(max(v, default=0) if isinstance(v, list) else v or 0)
    layers = n("block_count")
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
    interval = n("full_attention_interval")
    if interval and not isinstance(kv_heads, list):
        per_layer = [h if (i + 1) % interval == 0 else 0 for i, h in enumerate(per_layer)]
    nextn = n("nextn_predict_layers")
    if nextn and len(per_layer) > nextn:
        per_layer = per_layer[:-nextn] + [0] * nextn      # MTP layers hold no cache of their own

    window = n("attention.sliding_window")
    pattern = g("attention.sliding_window_pattern")
    sliding = [False] * layers
    if window and isinstance(pattern, list):
        sliding = [bool(x) for x in (pattern + [False] * layers)[:layers]]
    elif window and isinstance(pattern, int) and pattern > 1:
        sliding = [(i + 1) % pattern != 0 for i in range(layers)]
    # a window with no pattern is counted as full: too much memory, never too little

    # the last layers can reuse an earlier layer's cache (Gemma 3n, Gemma 4 E*)
    shared = n("attention.shared_kv_layers")
    if 0 < shared < layers:
        per_layer = per_layer[:layers - shared] + [0] * shared

    lora = n("attention.kv_lora_rank")
    rope = n("rope.dimension_count")
    key_swa = g("attention.key_length_swa") or key_len    # window layers can use smaller heads
    value_swa = g("attention.value_length_swa") or value_len
    if lora:                                               # MLA: one compressed latent per layer
        bytes_layer = [(lora + rope) * 2 if h else 0 for h in per_layer]
    else:
        bytes_layer = [h * ((key_swa + value_swa) if s else (key_len + value_len)) * 2
                       for h, s in zip(per_layer, sliding)]

    return {
        "arch": arch,
        "context": n("context_length"),
        "kv_full": sum(b for b, s in zip(bytes_layer, sliding) if not s),
        "kv_window": sum(b for b, s in zip(bytes_layer, sliding) if s),
        "window": window,
        "experts": n("expert_count"),
        "experts_used": n("expert_used_count"),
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


def read_header(repo: str, filename: str, revision: str = "main") -> dict | None:
    """The architecture keys of a GGUF on the Hub, read from its first megabytes.
    Only general.architecture and the keys under it are kept: that is what the
    cache holds, so a change to architecture() never means downloading again."""
    for size in (4, 16, 48):
        head = hub.fetch(f"{hub.HF}/{repo}/resolve/{revision}/{urllib.parse.quote(filename)}",
                         {"Range": f"bytes=0-{size * 2 ** 20 - 1}"}, raw=True)
        if head is None:
            return None
        meta = gguf_metadata(head)
        if meta is not None and "general.architecture" in meta:
            arch = meta["general.architecture"]
            return {k: v for k, v in meta.items() if k == "general.architecture" or k.startswith(arch + ".")}
    return None


def from_config(cfg: dict) -> dict:
    """The same numbers as architecture(), from a transformers config.json.
    Every family writes it a little differently; when a layout is not
    understood, every layer is counted as keeping the whole context, which
    errs on the side of more memory, never less."""
    c = cfg.get("text_config") or cfg           # a vision model keeps its language model here
    layers = int(c.get("num_hidden_layers") or 0)
    heads = int(c.get("num_attention_heads") or 0)
    kv = int(c.get("num_key_value_heads") or heads)
    kv = max(kv, int(c.get("num_global_key_value_heads") or 0))
    head_dim = int(c.get("head_dim") or (int(c.get("hidden_size") or 0) // heads if heads else 0))
    head_dim = max(head_dim, int(c.get("global_head_dim") or 0))

    kind = ["full"] * layers                    # full, window or none (linear, mamba, conv)
    types = c.get("layer_types")
    pattern = c.get("hybrid_override_pattern")
    blocks = c.get("layers_block_type")
    interval = c.get("full_attention_interval")
    if isinstance(types, list) and len(types) == layers:
        for i, t in enumerate(map(str.lower, map(str, types))):
            kind[i] = ("window" if "sliding" in t or t in ("local", "chunked_attention")
                       else "full" if "full" in t or t in ("attention", "global") else "none")
    elif isinstance(pattern, str) and len(pattern) == layers:
        kind = ["full" if ch == "*" else "none" for ch in pattern]     # Nemotron-H: * attention, M mamba
    elif isinstance(blocks, list) and len(blocks) == layers:
        kind = ["full" if "attention" in str(b) else "none" for b in blocks]
    elif interval:
        kind = ["full" if (i + 1) % int(interval) == 0 else "none" for i in range(layers)]

    lora, rope = c.get("kv_lora_rank"), c.get("qk_rope_head_dim") or 0
    per = (int(lora) + int(rope)) * 2 if lora else kv * head_dim * 2 * 2
    window = int(c.get("sliding_window") or 0)
    if not window:
        kind = ["full" if k == "window" else k for k in kind]
    experts = (c.get("num_experts") or c.get("num_local_experts") or c.get("n_routed_experts")
               or c.get("moe_num_experts") or 0)
    context = c.get("max_position_embeddings") or cfg.get("max_position_embeddings") or 0
    return {
        "arch": str(c.get("model_type") or cfg.get("model_type") or ""),
        "context": int(context),
        "kv_full": per * kind.count("full"),
        "kv_window": per * kind.count("window"),
        "window": window,
        "experts": int(experts),
        "experts_used": int(c.get("num_experts_per_tok") or c.get("moe_k") or 0),
        "mtp": mtp.config_has_mtp(cfg),
    }


def parser_version() -> str:
    """Changes whenever the code that reads a GGUF header changes, so a fix
    there reaches every model on the next build. The numbers worked out from a
    header (architecture) are not cached: a fix there needs no download."""
    src = "".join(inspect.getsource(f) for f in (_value, gguf_metadata, read_header))
    return hashlib.sha256(src.encode()).hexdigest()[:12]
