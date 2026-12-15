"""What runs where: for each machine in hardware.json, the GGUF and context
llama.cpp should use, and the weights vLLM should load.

A model here is the dict catalog/build.py makes: "a" (memory per token of
context, from memory.py), "params", and a "gguf" and/or "vllm" entry for each
runtime that can load it.
"""
from __future__ import annotations

import urllib.parse

from catalog.memory import TWO_BITS_FROM, _rank, kv_bytes

GIB = 2 ** 30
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
VLLM_MAX_CONTEXT = 131072


def need(m: dict, q: dict, ctx: int) -> int:
    return int(q["size"] + m["gguf"]["mmproj"] + kv_bytes(m["a"], ctx) + OVERHEAD + OVERHEAD_SHARE * q["size"])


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
    2 bits only for the giant models, and never 1 bit."""
    if not m.get("gguf"):
        return None
    room = usable(machine)
    ceiling = m["a"]["context"] or 32768
    target = min(32768, ceiling)
    by_bits: dict[int, list] = {}
    for q in m["gguf"]["quants"]:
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
    return {"runtime": "llama", "repo": m["gguf"]["repo"], "quant": choice["quant"], "bits": choice["bits"],
            "context": ctx, "memory": need(m, choice, ctx), "mtp": m["gguf"]["mtp"], "offload": offload}


def advise_vllm(m: dict, machine: dict) -> dict | None:
    """vLLM on an NVIDIA card: what you run when many people call it at once.
    The original weights when they leave 32K of context; otherwise the
    smaller FP8 or AWQ upload that does; failing that, whichever leaves 8K.
    A Mac has no vLLM."""
    v = m.get("vllm")
    if machine["kind"] != "nvidia" or not v or not v["weights"]:
        return None
    room = machine["memory_gb"] * GIB * VLLM_GPU_SHARE
    ceiling = min(m["a"]["context"] or 32768, VLLM_MAX_CONTEXT)
    mem = lambda w, c: int(w["size"] + kv_bytes(m["a"], c) + VLLM_OVERHEAD)   # noqa: E731
    weights = sorted(v["weights"], key=lambda w: -w["size"])                  # most faithful first
    for floor in (min(32768, ceiling), min(8192, ceiling)):
        for w in weights:
            ctx = best_context(lambda c, w=w: mem(w, c) <= room, ceiling)
            if ctx and ctx >= floor:
                return {"runtime": "vllm", "repo": w["repo"], "weights": w["label"], "context": ctx,
                        "memory": mem(w, ctx), "mtp": v["mtp"]}
    return None


def _llama_needs_flag(repo: str) -> bool:
    # the CLI and the dashboard take a repo with GGUF in its name for llama.cpp
    return "gguf" not in repo.lower()


def command(adv: dict) -> str:
    if adv["runtime"] == "vllm":
        cmd = (f"sursumai deploy {adv['repo']} --runtime vllm --max-model-len {adv['context']}"
               f" --gpu-memory {VLLM_GPU_SHARE}")
    else:
        cmd = f"sursumai deploy {adv['repo']}:{adv['quant']}"
        cmd += " --runtime llama" if _llama_needs_flag(adv["repo"]) else ""
        cmd += f" --max-model-len {adv['context']}"
    return cmd + (" --mtp" if adv.get("mtp") else "")


def deploy_link(adv: dict) -> str:
    """Opens the dashboard's New deployment already filled in. It never starts
    anything: the person still reviews it and presses Deploy."""
    vllm = adv["runtime"] == "vllm"
    q = {"model": adv["repo"] if vllm else f"{adv['repo']}:{adv['quant']}", "ctx": adv["context"],
         "rt": adv["runtime"]}
    if adv.get("mtp"):
        q["mtp"] = 1
    if vllm:
        q["mem"] = VLLM_GPU_SHARE
    return "http://localhost:3000/#/new?" + urllib.parse.urlencode(q)


def advise(m: dict, machines: list[dict]) -> dict:
    out = {}
    for mc in machines:
        options = []
        for adv in (advise_gguf(m, mc), advise_vllm(m, mc)):
            if adv:
                adv["command"] = command(adv)
                adv["link"] = deploy_link(adv)
                options.append(adv)
        out[mc["id"]] = options
    return out
