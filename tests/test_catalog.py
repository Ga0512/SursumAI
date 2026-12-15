"""The model catalog (catalog/build.py, catalog/pages.py): the memory each
model needs, the advice per machine, and the pages built from it. Nothing here
talks to Hugging Face; the last part reads the committed models.json."""
import json
import re
from pathlib import Path

import pytest

from catalog import build, pages

ROOT = Path(__file__).resolve().parent.parent
GIB = 2 ** 30


def header(arch, **keys):
    return {"general.architecture": arch, **{f"{arch}.{k}": v for k, v in keys.items()}}


def test_a_hybrid_model_keeps_a_cache_only_in_its_attention_layers():
    """Qwen4 35B-A3B: 40 layers, one in four is full attention, 2 KV heads of
    256. 20 KB per token, not the 80 KB that counting every layer gives."""
    a = build.architecture(header("qwen4moe", block_count=40, **{
        "attention.head_count": 16, "attention.head_count_kv": 2, "attention.key_length": 256,
        "attention.value_length": 256, "full_attention_interval": 4, "context_length": 1048576,
        "expert_count": 256, "expert_used_count": 8}))
    assert a["kv_full"] == 10 * 2 * 512 * 2 == 20480
    assert a["kv_window"] == 0 and a["experts"] == 256 and not a["mtp"]


def test_the_mtp_layer_is_found_and_holds_no_cache():
    a = build.architecture(header("qwen4moe", block_count=41, nextn_predict_layers=1, **{
        "attention.head_count": 16, "attention.head_count_kv": 2, "attention.key_length": 128}))
    assert a["mtp"] and a["kv_full"] == 40 * 2 * 256 * 2


def test_window_layers_with_their_own_head_size():
    """Gemma 4: a bool per layer says which keep only a window, and those
    layers have smaller heads (key_length_swa). The pattern used to be skipped,
    which counted every layer as full and made Gemma look three times bigger."""
    a = build.architecture(header("gemma4", block_count=6, **{
        "attention.head_count": 32, "attention.head_count_kv": [16, 16, 16, 16, 16, 4],
        "attention.key_length": 512, "attention.value_length": 512,
        "attention.key_length_swa": 256, "attention.value_length_swa": 256,
        "attention.sliding_window": 1024,
        "attention.sliding_window_pattern": [True, True, True, True, True, False]}))
    assert a["kv_window"] == 5 * 16 * 512 * 2
    assert a["kv_full"] == 4 * 1024 * 2
    assert build.kv_bytes(a, 32768) == a["kv_full"] * 32768 + a["kv_window"] * 1024


def test_mla_keeps_one_latent_per_layer():
    a = build.architecture(header("deepseek2", block_count=2, **{
        "attention.head_count": 128, "attention.head_count_kv": 128,
        "attention.kv_lora_rank": 512, "rope.dimension_count": 64}))
    assert a["kv_full"] == 2 * 576 * 2


@pytest.mark.parametrize("quant,b", [("MXFP4", 4), ("UD-TQ1_0", 1), ("BF16", 16), ("UD-IQ4_XS", 4),
                                     ("Q8_0", 8), ("UD-Q2_K_XL", 2)])
def test_bits(quant, b):
    assert build.bits(quant) == b


def test_a_draft_model_is_not_a_quantization():
    siblings = [{"rfilename": "eagle3-gpt-oss-120b-Q8_0.gguf", "size": GIB},
                {"rfilename": "gpt-oss-120b-MXFP4.gguf", "size": 60 * GIB}]
    assert [q["quant"] for q in build.quants(siblings)] == ["MXFP4"]


def model(params, files, experts=0, context=262144):
    a = {"arch": "x", "context": context, "kv_full": 20480, "kv_window": 0, "window": 0,
         "experts": experts, "experts_used": 8 if experts else 0, "mtp": False}
    return {"params": params, "mmproj_size": 0, "a": a,
            "quants": [{"quant": q, "bits": build.bits(q), "size": int(gb * GIB), "file": f"m-{q}.gguf"}
                       for q, gb in files]}


MAC_16 = {"id": "mac-16", "kind": "mac", "memory_gb": 16}
RTX_12 = {"id": "nv-12", "kind": "nvidia", "memory_gb": 12}
H100 = {"id": "nv-80", "kind": "nvidia", "memory_gb": 80, "rent": True}


def test_two_bits_only_for_the_giant_models():
    """A 27B at 2 bits fits a 16 GB Mac and is not worth running; a 300B at
    2 bits is how it runs at all."""
    files = [("UD-Q2_K_XL", 8.5), ("Q3_K_M", 13.0), ("Q4_K_M", 16.5)]
    assert build.advise_gguf(model(27e9, files), MAC_16) is None
    giant = build.advise_gguf(model(300e9, [("UD-Q2_K_XL", 8.5), ("Q4_K_M", 30)]), MAC_16)
    assert giant["quant"] == "UD-Q2_K_XL"


def test_the_most_faithful_file_that_leaves_room():
    m = model(8e9, [("Q4_K_M", 5), ("Q5_K_M", 5.7), ("Q6_K", 6.6), ("Q8_0", 8.5), ("BF16", 16)])
    assert build.advise_gguf(m, H100)["quant"] == "Q8_0"
    assert build.advise_gguf(m, MAC_16)["quant"] == "Q5_K_M"      # 8 and 6 bits leave no margin there


def test_part_on_the_cpu_only_for_a_mixture_of_experts():
    files = [("Q4_K_M", 20)]
    moe = build.advise_gguf(model(35e9, files, experts=256), RTX_12)
    assert moe and moe["offload"]
    assert build.advise_gguf(model(35e9, files), RTX_12) is None
    assert build.advise_gguf(model(35e9, files, experts=256), MAC_16) is None


def test_vllm_never_on_a_mac_and_only_when_the_weights_fit():
    m = model(8e9, [("Q4_K_M", 5)])
    m["base"] = {"repo": "org/m", "size": 16 * GIB, "mtp": False}
    assert build.advise_vllm(m, {"id": "mac-512", "kind": "mac", "memory_gb": 512}) is None
    assert build.advise_vllm(m, RTX_12) is None
    assert build.advise_vllm(m, H100)["model"] == "org/m"


# ---------- what is published ----------

DOC = json.loads((ROOT / "site" / "models" / "models.json").read_text(encoding="utf-8"))
OPTIONS = [(m, o) for f in DOC["families"] for m in f["models"] for v in m["advice"].values() for o in v]
CLI = (ROOT / "sursumai" / "bin" / "sursumai").read_text(encoding="utf-8")


def test_every_command_on_the_pages_is_one_the_cli_takes():
    for _, o in OPTIONS:
        words = o["command"].split()
        assert words[:2] == ["sursumai", "deploy"], o["command"]
        for flag in (w for w in words if w.startswith("--")):
            assert f'"{flag}"' in CLI, flag


def test_every_link_opens_a_model_the_dashboard_accepts():
    """takeDeployLink in web/app.js, openWizardWith in web/wizard.js."""
    wizard = (ROOT / "web" / "wizard.js").read_text(encoding="utf-8")
    pattern = re.search(r"if \(!/(.+?)/\.test\(model\)\) return;", wizard).group(1).replace("\\\\", "\\")
    from urllib.parse import parse_qs, urlsplit
    for _, o in OPTIONS:
        query = parse_qs(o["link"].split("#/new?", 1)[1])
        assert re.match(pattern, query["model"][0]), o["link"]
        assert urlsplit(o["link"]).netloc == "localhost:3000"


def test_no_published_option_runs_a_small_model_at_two_bits():
    for m, o in OPTIONS:
        if o.get("bits") == 2:
            assert (m.get("params") or 0) >= build.TWO_BITS_FROM, m["name"]


def test_the_pages_name_every_family_and_escape_what_they_print():
    index = pages.index(DOC)
    for f in DOC["families"]:
        assert f'href="{f["slug"]}/"' in index
        page = pages.family_page(f, DOC)
        assert page.count('<section class="mp-model"') == len(f["models"])
        assert "<script>" not in page.replace('<script src="/models.js"></script>', "")


# ---------- the daily build ----------

YESTERDAY = {"repo": "org/m-GGUF", "sha": "abc", "a": {"kv_full": 1}, "reader": build.reader_version()}


def test_a_repo_that_fails_today_keeps_yesterdays_entry(monkeypatch):
    monkeypatch.setattr(build, "repo_info", lambda repo: None)
    assert build.build_model("org/m-GGUF", {"org/m-GGUF": YESTERDAY}) is YESTERDAY
    assert build.build_model("org/new-GGUF", {}) is None


def test_the_header_is_read_again_when_the_reader_changes(monkeypatch):
    info = {"sha": "abc", "siblings": [{"rfilename": "m-Q4_K_M.gguf", "size": GIB}]}
    monkeypatch.setattr(build, "repo_info", lambda repo: info)
    read = []
    monkeypatch.setattr(build, "read_header", lambda repo, f: read.append(f) or None)
    build.build_model("org/m-GGUF", {"org/m-GGUF": YESTERDAY})
    assert read == []                                  # same commit, same reader: cached
    build.build_model("org/m-GGUF", {"org/m-GGUF": {**YESTERDAY, "reader": "older"}})
    assert read == ["m-Q4_K_M.gguf"]


def test_the_daily_job_tests_before_it_publishes():
    steps = (ROOT / ".github" / "workflows" / "catalog.yml").read_text(encoding="utf-8")
    assert steps.index("build.py --pages") < steps.index("pytest") < steps.index("pages deploy")
