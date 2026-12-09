"""Faster replies (MTP): off unless asked for, and refused with a sentence
wherever it would kill the server.

Read from the pinned sources: llama.cpp b12977 takes `--spec-type draft-mtp`
and loads the layer by `<arch>.nextn_predict_layers`; vLLM 0.21 takes
`--speculative-config {"method": "mtp", ...}`. Unsloth's Qwen4 GGUFs carry the
layer inside the model file and measured 1.51x on one B200.
"""
import asyncio
import io
import json
import struct

import pytest

from agent import app as agent_app
from agent import executor, executor_llama, mtp
from core.spec import Spec, SpecError


# ---- off unless asked for ----

def test_it_is_off_by_default_and_survives_the_round_trip():
    assert Spec(model="org/m").mtp is False
    spec = Spec.from_dict(Spec(model="org/m", mtp=True).to_dict())
    assert spec.mtp is True


def test_a_value_that_is_not_yes_or_no_is_refused():
    with pytest.raises(SpecError, match="mtp"):
        Spec(model="org/m", mtp="yes").validate()


def _vllm(**kw):
    spec = Spec(model="org/m", runtime="vllm", **kw)
    spec.validate()
    return executor.build_cmd(spec, "d" * 32)


def _llama(**kw):
    spec = Spec(model="org/m-GGUF", runtime="llama", **kw)
    spec.validate()
    return executor_llama._binary_build_cmd(spec, "d" * 32, {"gguf": "/m/x.gguf"}, "llama-server")


def test_nothing_changes_for_a_deploy_that_did_not_ask():
    assert "--speculative-config" not in _vllm()
    assert "--spec-type" not in _llama()


def test_vllm_is_told_the_one_method_name_it_keeps():
    """0.21 turns the per-model names (qwen3_next_mtp, …) into "mtp" with a
    deprecation warning; sending "mtp" is what keeps working."""
    line = _vllm(mtp=True)
    config = json.loads(line[line.index("--speculative-config") + 1])
    assert config == {"method": "mtp", "num_speculative_tokens": 2}


def test_llama_cpp_drafts_with_the_layer_inside_the_model_file():
    line = _llama(mtp=True)
    assert line[line.index("--spec-type") + 1] == "draft-mtp"
    assert line[line.index("--spec-draft-n-max") + 1] == "2"
    assert "-md" not in line and "--model-draft" not in line    # no extra file


# ---- vLLM: the layer is in config.json ----

@pytest.mark.parametrize("config,has", [
    # Qwen/Qwen3.6-35B-A3B: a vision model keeps the language model's config inside
    ({"model_type": "qwen3_5_moe", "text_config": {"model_type": "qwen3_5_moe_text",
                                                   "mtp_num_hidden_layers": 1}}, True),
    ({"model_type": "deepseek_v3", "num_nextn_predict_layers": 1}, True),
    # Qwen3-Next has the layer and no count; vLLM assumes it
    ({"model_type": "qwen3_next"}, True),
    ({"model_type": "qwen3"}, False),                         # Qwen/Qwen3-8B
    ({"model_type": "x", "num_nextn_predict_layers": 0}, False),
])
def test_which_configs_have_the_layer(config, has):
    assert mtp.config_has_mtp(config) is has


def test_vllm_refuses_a_model_without_the_layer_before_starting(monkeypatch):
    monkeypatch.setattr(mtp, "_fetch_config", lambda model, token="": {"model_type": "qwen3"})
    check = mtp.vllm_check("Qwen/Qwen3-8B")
    assert not check["ok"] and "without an MTP layer" in check["detail"]


def test_an_unreadable_config_does_not_block_the_deploy(monkeypatch):
    """Gated or offline: vLLM itself will say, and Logs shows it."""
    monkeypatch.setattr(mtp, "_fetch_config", lambda model, token="": None)
    assert mtp.vllm_check("org/gated")["ok"]


def test_the_vllm_preflight_asks_only_when_mtp_is_on(monkeypatch):
    monkeypatch.setattr(executor, "_runtime_strategy", lambda: "docker")
    monkeypatch.setattr(executor, "_gpu_available", lambda: True)
    monkeypatch.setattr(executor, "_gpu_count", lambda: 1)
    monkeypatch.setattr(executor, "_image_present", lambda: True)
    monkeypatch.setattr(executor, "_hf_check", lambda spec: (True, "found"))
    monkeypatch.setattr(mtp, "_fetch_config", lambda model, token="": {"model_type": "qwen3"})
    names = lambda spec: [c["name"] for c in executor.preflight(spec)]
    assert "mtp" not in names(Spec(model="org/m"))
    bad = [c for c in executor.preflight(Spec(model="org/m", mtp=True)) if c["name"] == "mtp"]
    assert bad and not bad[0]["ok"]


# ---- llama.cpp: the layer is in the GGUF header ----

def _s(text: str) -> bytes:
    raw = text.encode()
    return struct.pack("<Q", len(raw)) + raw


def _gguf(kvs: list[tuple[str, int, bytes]]) -> bytes:
    out = b"GGUF" + struct.pack("<IQQ", 3, 0, len(kvs))
    for key, kind, value in kvs:
        out += _s(key) + struct.pack("<I", kind) + value
    return out


ARCH = ("general.architecture", 8, _s("qwen4exp"))
VOCAB = ("tokenizer.ggml.tokens", 9, struct.pack("<IQ", 8, 3) + _s("a") + _s("b") + _s("c"))
SCORES = ("tokenizer.ggml.scores", 9, struct.pack("<IQ", 6, 3) + struct.pack("<3f", 0, 1, 2))
LAYERS = ("qwen4exp.nextn_predict_layers", 4, struct.pack("<I", 1))


def test_a_file_with_the_layer_says_so():
    assert mtp.gguf_nextn_layers(io.BytesIO(_gguf([ARCH, VOCAB, SCORES, LAYERS]))) == 1


def test_a_file_without_it_says_zero():
    assert mtp.gguf_nextn_layers(io.BytesIO(_gguf([ARCH, VOCAB, SCORES]))) == 0


def test_a_header_cut_short_is_not_a_no():
    """The preflight reads the first megabytes over HTTP; when the key is
    further in, the answer is "do not know", decided on the downloaded file."""
    whole = _gguf([ARCH, VOCAB, SCORES, LAYERS])
    assert mtp.gguf_nextn_layers(io.BytesIO(whole[:40])) is None
    assert mtp.gguf_nextn_layers(io.BytesIO(b"not a gguf at all")) is None


def _resolved():
    return {"model": "org/m-GGUF", "gguf": "m-Q4_K_M.gguf", "revision": "abc"}


def test_the_cuda_build_without_docker_is_too_old(monkeypatch):
    check = executor_llama._mtp_preflight(Spec(model="org/m-GGUF", runtime="llama", mtp=True),
                                          _resolved(), "cuda")
    assert not check["ok"] and "install Docker" in check["detail"]


def test_an_old_llama_image_is_caught_before_the_container(monkeypatch):
    """The :server-cuda image is pulled once and never updated."""
    monkeypatch.setattr(executor_llama, "_gpu_available", lambda: True)
    monkeypatch.setattr(mtp, "image_knows_mtp", lambda image: False)
    check = executor_llama._mtp_preflight(Spec(model="org/m-GGUF", runtime="llama", mtp=True),
                                          _resolved(), "docker")
    assert not check["ok"] and "docker pull" in check["detail"]


@pytest.mark.parametrize("layers,ok", [(1, True), (0, False), (None, True)])
def test_the_model_file_decides(monkeypatch, tmp_path, layers, ok):
    monkeypatch.setattr(executor_llama, "MODELS_DIR", tmp_path)
    monkeypatch.setattr(mtp, "gguf_remote", lambda *a, **kw: layers)
    check = executor_llama._mtp_preflight(Spec(model="org/m-GGUF", runtime="llama", mtp=True),
                                          _resolved(), "binary")
    assert check["ok"] is ok


def test_the_start_refuses_a_downloaded_file_without_the_layer(monkeypatch, tmp_path):
    """The last word, on the bytes on disk: nothing is launched."""
    model = tmp_path / "m.gguf"
    model.write_bytes(_gguf([ARCH, VOCAB]))
    monkeypatch.setattr(executor_llama, "LOGS_DIR", tmp_path)
    monkeypatch.setattr(executor_llama, "resolve_model",
                        lambda spec: {**_resolved(), "vision": False, "mmproj": None})
    monkeypatch.setattr(executor_llama, "_download_gguf", lambda spec, r, d: {"gguf": str(model)})
    launched = []
    monkeypatch.setattr(executor_llama.subprocess, "Popen", lambda *a, **kw: launched.append(a))
    with pytest.raises(executor_llama.TransportError, match="without an MTP layer"):
        executor_llama.start(Spec(model="org/m-GGUF", runtime="llama", mtp=True), "d" * 32)
    assert not launched
    assert "not starting" in (tmp_path / f"{'d' * 12}.log").read_text()


# ---- a refused start is known in seconds, not after 15 minutes ----

def test_the_agent_reports_why_a_start_gave_up(monkeypatch):
    def refuse(spec, deploy_id):
        raise executor_llama.TransportError(mtp.NO_LAYER)

    monkeypatch.setattr(executor_llama, "start", refuse)
    monkeypatch.setattr(agent_app, "_persist_spec", lambda d, s: None)
    asyncio.run(agent_app._deploy_job("d1", Spec(model="org/m-GGUF", runtime="llama", mtp=True)))
    assert agent_app.START_ERRORS["d1"] == mtp.NO_LAYER
    agent_app.START_ERRORS.pop("d1", None)


def test_the_central_stops_waiting_and_shows_the_sentence(monkeypatch):
    from central import agent_client, app as central_app

    async def _no_wait(_seconds):
        return None

    monkeypatch.setattr(central_app.asyncio, "sleep", _no_wait)
    calls = []

    def status(deploy_id, agent=None):
        calls.append(1)
        return {"healthy": False, "stage": "", "log_bytes": 10, "start_error": mtp.NO_LAYER}

    monkeypatch.setattr(agent_client, "status", status)
    assert asyncio.run(central_app._wait_healthy("d1")) is False
    assert len(calls) == 1
    # the reason of THIS start comes first: the log also holds older ones
    monkeypatch.setattr(agent_client, "logs",
                        lambda deploy_id, tail=300, agent=None: "CUDA out of memory")
    reason = central_app._why_it_died("d1", type("D", (), {"machine_id": None})())
    assert reason == mtp.NO_LAYER
