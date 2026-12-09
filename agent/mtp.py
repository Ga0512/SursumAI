"""Multi-token prediction (MTP): whether a deploy can draft with it.

MTP is a small extra layer some models are published with (Qwen3.5/3.6/4,
DeepSeek, GLM) that guesses the next tokens; the server checks the guesses in
one step and keeps the ones the model agrees with. Same answers, fewer steps:
Unsloth measured 1.51x on Qwen4 35B-A3B (one B200, one conversation).

It is off unless the person turns it on (`Spec.mtp`), and turned on where it
cannot work it kills the server: a model without the layer, or a llama.cpp
older than `draft-mtp`. Every refusal here is a sentence, decided before the
runtime starts, never a container that dies with a line of C++.
"""
from __future__ import annotations

import io
import json
import logging
import struct
import subprocess
import urllib.error
import urllib.request

log = logging.getLogger(__name__)

# What each runtime is told. 2 drafted tokens is what both publishers' own
# commands use: Unsloth's README for llama.cpp ("--spec-draft-n-max 2 or
# higher") and the Qwen model cards for vLLM.
DRAFT_TOKENS = 2
VLLM_ARGS = ["--speculative-config",
             json.dumps({"method": "mtp", "num_speculative_tokens": DRAFT_TOKENS})]
LLAMA_ARGS = ["--spec-type", "draft-mtp", "--spec-draft-n-max", str(DRAFT_TOKENS)]

NO_LAYER = ("this model was published without an MTP layer — turn off "
            "Faster replies (MTP) in Tuning")
OLD_IMAGE = ("the llama.cpp image on this machine is older than MTP — run "
             "`docker pull {image}` and deploy again, or turn off Faster replies "
             "(MTP) in Tuning")
OLD_CUDA_BUILD = ("the llama.cpp CUDA build used here without Docker is older "
                  "than MTP — install Docker, or turn off Faster replies (MTP) in "
                  "Tuning")

# model types whose MTP layer vLLM finds without a count in config.json
# (vllm/config/speculative.py, v0.21.0: qwen3_next defaults n_predict)
_VLLM_IMPLICIT = {"qwen3_next"}


# ---- vLLM: read config.json ----

def config_has_mtp(config: dict) -> bool:
    """The two keys publishers use for the count, at the top level or in
    text_config (a vision model keeps the language model's there)."""
    for c in (config, config.get("text_config") or {}):
        for key in ("num_nextn_predict_layers", "mtp_num_hidden_layers"):
            if isinstance(c.get(key), int) and c[key] > 0:
                return True
        if c.get("model_type") in _VLLM_IMPLICIT:
            return True
    return False


def _fetch_config(model: str, token: str = "") -> dict | None:
    url = f"https://huggingface.co/{model}/resolve/main/config.json"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"} if token else {})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.load(resp)
    except (urllib.error.URLError, ValueError, OSError) as e:
        log.debug("could not read config.json of %s: %s", model, e)
        return None


def vllm_check(model: str, token: str = "") -> dict:
    config = _fetch_config(model, token)
    if config is None:
        # gated, offline, or no config: vLLM itself will say, and Logs shows it
        return {"name": "mtp", "ok": True,
                "detail": "MTP on — could not read the model's config to confirm it has the layer"}
    if config_has_mtp(config):
        return {"name": "mtp", "ok": True, "detail": "MTP on — the model has the layer"}
    return {"name": "mtp", "ok": False, "detail": NO_LAYER}


# ---- llama.cpp: read the GGUF header ----

# GGUF value types (ggml/include/gguf.h)
_SCALARS = {0: "B", 1: "b", 2: "H", 3: "h", 4: "I", 5: "i", 6: "f", 7: "?",
            10: "Q", 11: "q", 12: "d"}
_STRING, _ARRAY = 8, 9


def _read(f, n: int) -> bytes:
    data = f.read(n)
    if len(data) != n:
        raise EOFError
    return data


def _skip_value(f, kind: int) -> None:
    if kind in _SCALARS:
        _read(f, struct.calcsize("<" + _SCALARS[kind]))
    elif kind == _STRING:
        (n,) = struct.unpack("<Q", _read(f, 8))
        _read(f, n)
    elif kind == _ARRAY:
        sub, count = struct.unpack("<IQ", _read(f, 12))
        if sub in _SCALARS:
            _read(f, struct.calcsize("<" + _SCALARS[sub]) * count)
        else:
            for _ in range(count):
                _skip_value(f, sub)
    else:
        raise ValueError(f"unknown GGUF value type {kind}")


def gguf_nextn_layers(f) -> int | None:
    """How many MTP layers the file says it has (`<arch>.nextn_predict_layers`,
    the key llama.cpp loads them by). 0 when the metadata ends without it;
    None when the bytes end first (a partial read) or this is not a GGUF."""
    try:
        if _read(f, 4) != b"GGUF":
            return None
        version, _tensors, kv_count = struct.unpack("<IQQ", _read(f, 20))
        if version < 2:
            return None
        for _ in range(kv_count):
            (n,) = struct.unpack("<Q", _read(f, 8))
            key = _read(f, n).decode("utf-8", "replace")
            (kind,) = struct.unpack("<I", _read(f, 4))
            if key.endswith(".nextn_predict_layers") and kind in _SCALARS and kind != 7:
                fmt = "<" + _SCALARS[kind]
                return int(struct.unpack(fmt, _read(f, struct.calcsize(fmt)))[0])
            _skip_value(f, kind)
        return 0
    except (EOFError, ValueError, struct.error):
        return None


def gguf_local(path: str) -> int | None:
    try:
        with open(path, "rb") as f:
            return gguf_nextn_layers(f)
    except OSError:
        return None


# the architecture keys come before the tokenizer's long arrays, so the first
# few megabytes answer; when they do not, the downloaded file does
HEADER_BYTES = 8 * 1024 * 1024


def gguf_remote(model: str, filename: str, token: str = "", revision: str = "main") -> int | None:
    url = f"https://huggingface.co/{model}/resolve/{revision}/{filename}"
    headers = {"Range": f"bytes=0-{HEADER_BYTES - 1}"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30) as resp:
            head = resp.read(HEADER_BYTES)
    except (urllib.error.URLError, OSError) as e:
        log.debug("could not read the header of %s/%s: %s", model, filename, e)
        return None
    return gguf_nextn_layers(io.BytesIO(head))


def llama_check(layers: int | None) -> dict:
    if layers is None:
        return {"name": "mtp", "ok": True,
                "detail": "MTP on — checked on the model file once it is downloaded"}
    if layers > 0:
        return {"name": "mtp", "ok": True, "detail": "MTP on — the model file has the layer"}
    return {"name": "mtp", "ok": False, "detail": NO_LAYER}


# ---- llama.cpp in Docker: the image is not pinned ----

_IMAGE_ANSWERS: dict[str, bool] = {}


def image_knows_mtp(image: str) -> bool | None:
    """Whether the local image's llama-server lists `draft-mtp`. The image is
    pulled once and never updated, so a machine can hold one from before MTP.
    None when it cannot be asked (not pulled yet: the pull brings a new one)."""
    try:
        ident = subprocess.run(["docker", "image", "inspect", "-f", "{{.Id}}", image],
                               capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if ident.returncode != 0:
        return None
    key = ident.stdout.strip()
    if key in _IMAGE_ANSWERS:
        return _IMAGE_ANSWERS[key]
    try:
        out = subprocess.run(["docker", "run", "--rm", image, "--help"],
                             capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return None
    knows = "draft-mtp" in (out.stdout + out.stderr)
    _IMAGE_ANSWERS[key] = knows
    return knows
