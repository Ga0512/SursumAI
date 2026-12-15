"""The model catalog (catalog/): which models get in, the memory each needs,
the advice per machine on llama.cpp and vLLM, and the pages built from it.
Nothing here talks to Hugging Face; the last part reads the committed
site/models/models.json."""
import json
import re
from pathlib import Path
from urllib.parse import parse_qs

import pytest

from catalog import advice, build, memory, pages

ROOT = Path(__file__).resolve().parent.parent
GIB = 2 ** 30


# ---------- memory: the GGUF header ----------

def header(arch, **keys):
    return {"general.architecture": arch, **{f"{arch}.{k}": v for k, v in keys.items()}}


def test_a_hybrid_model_keeps_a_cache_only_in_its_attention_layers():
    """Qwen4 35B-A3B: 40 layers, one in four is full attention, 2 KV heads of
    256. 20 KB per token, not the 80 KB that counting every layer gives."""
    a = memory.architecture(header("qwen4moe", block_count=40, **{
        "attention.head_count": 16, "attention.head_count_kv": 2, "attention.key_length": 256,
        "attention.value_length": 256, "full_attention_interval": 4, "context_length": 1048576,
        "expert_count": 256, "expert_used_count": 8}))
    assert a["kv_full"] == 10 * 2 * 512 * 2 == 20480
    assert a["kv_window"] == 0 and a["experts"] == 256 and not a["mtp"]


def test_the_mtp_layer_is_found_and_holds_no_cache():
    a = memory.architecture(header("qwen4moe", block_count=41, nextn_predict_layers=1, **{
        "attention.head_count": 16, "attention.head_count_kv": 2, "attention.key_length": 128}))
    assert a["mtp"] and a["kv_full"] == 40 * 2 * 256 * 2


def test_window_layers_with_their_own_head_size():
    """Gemma 4: a bool per layer says which keep only a window, and those
    layers have smaller heads (key_length_swa). The pattern used to be skipped,
    which counted every layer as full and made Gemma look three times bigger."""
    a = memory.architecture(header("gemma4", block_count=6, **{
        "attention.head_count": 32, "attention.head_count_kv": [16, 16, 16, 16, 16, 4],
        "attention.key_length": 512, "attention.value_length": 512,
        "attention.key_length_swa": 256, "attention.value_length_swa": 256,
        "attention.sliding_window": 1024,
        "attention.sliding_window_pattern": [True, True, True, True, True, False]}))
    assert a["kv_window"] == 5 * 16 * 512 * 2
    assert a["kv_full"] == 4 * 1024 * 2
    assert memory.kv_bytes(a, 32768) == a["kv_full"] * 32768 + a["kv_window"] * 1024


def test_mla_keeps_one_latent_per_layer():
    a = memory.architecture(header("deepseek2", block_count=2, **{
        "attention.head_count": 128, "attention.head_count_kv": 128,
        "attention.kv_lora_rank": 512, "rope.dimension_count": 64}))
    assert a["kv_full"] == 2 * 576 * 2


def test_numbers_written_once_per_layer():
    """Nemotron-H writes expert_used_count per layer: the build stopped on it."""
    a = memory.architecture(header("nemotron_h_moe", block_count=3, expert_count=[0, 128, 128],
                                   expert_used_count=[0, 6, 6], **{"attention.head_count": 8,
                                   "attention.head_count_kv": [0, 0, 2], "attention.key_length": 128}))
    assert (a["experts"], a["experts_used"], a["kv_full"]) == (128, 6, 2 * 256 * 2)


# ---------- memory: config.json, for what has no GGUF ----------

def test_config_of_a_dense_model():
    a = memory.from_config({"model_type": "qwen3", "num_hidden_layers": 36, "num_attention_heads": 32,
                            "num_key_value_heads": 8, "head_dim": 128, "max_position_embeddings": 40960})
    assert a["kv_full"] == 36 * 8 * 128 * 2 * 2 == 147456    # what the GGUF of Qwen3-8B says too
    assert a["context"] == 40960 and not a["mtp"]


def test_config_layer_types_and_the_vision_wrapper():
    """A vision model keeps its language model under text_config; layer_types
    say which layers attend to everything, to a window, or keep no cache."""
    a = memory.from_config({"model_type": "x", "text_config": {
        "num_hidden_layers": 4, "num_attention_heads": 8, "num_key_value_heads": 2, "head_dim": 64,
        "sliding_window": 512,
        "layer_types": ["sliding_attention", "full_attention", "linear_attention", "full_attention"]}})
    per = 2 * 64 * 2 * 2
    assert (a["kv_full"], a["kv_window"], a["window"]) == (2 * per, per, 512)


def test_config_of_a_mamba_hybrid():
    a = memory.from_config({"num_hidden_layers": 6, "num_attention_heads": 8, "num_key_value_heads": 2,
                            "head_dim": 128, "hybrid_override_pattern": "M-M*M*"})
    assert a["kv_full"] == 2 * (2 * 128 * 2 * 2)


def test_a_config_it_does_not_understand_counts_too_much_never_too_little():
    a = memory.from_config({"num_hidden_layers": 10, "num_attention_heads": 8, "hidden_size": 1024,
                            "sliding_window": 4096})                     # a window, but on which layers?
    assert a["kv_full"] == 10 * 8 * 128 * 2 * 2 and a["kv_window"] == 0


@pytest.mark.parametrize("quant,b", [("MXFP4", 4), ("UD-TQ1_0", 1), ("BF16", 16), ("UD-IQ4_XS", 4),
                                     ("Q8_0", 8), ("UD-Q2_K_XL", 2)])
def test_bits(quant, b):
    assert memory.bits(quant) == b


def test_a_draft_model_is_not_a_quantization():
    siblings = [{"rfilename": "eagle3-gpt-oss-120b-Q8_0.gguf", "size": GIB},
                {"rfilename": "gpt-oss-120b-MXFP4.gguf", "size": 60 * GIB}]
    assert [q["quant"] for q in memory.quants(siblings)] == ["MXFP4"]


# ---------- advice ----------

def model(params, files=(), experts=0, context=262144, weights=None, mtp=False):
    a = {"arch": "x", "context": context, "kv_full": 20480, "kv_window": 0, "window": 0,
         "experts": experts, "experts_used": 8 if experts else 0, "mtp": mtp}
    gguf = {"repo": "org/m-GGUF", "mmproj": 0, "mtp": mtp,
            "quants": [{"quant": q, "bits": memory.bits(q), "size": int(gb * GIB)} for q, gb in files]} if files else None
    vllm = {"weights": [{"repo": r, "label": lab, "size": int(gb * GIB)} for r, lab, gb in weights],
            "mtp": mtp} if weights else None
    return {"params": params, "a": a, "gguf": gguf, "vllm": vllm}


MAC_16 = {"id": "mac-16", "kind": "mac", "memory_gb": 16}
RTX_12 = {"id": "nv-12", "kind": "nvidia", "memory_gb": 12}
RTX_24 = {"id": "nv-24", "kind": "nvidia", "memory_gb": 24}
H100 = {"id": "nv-80", "kind": "nvidia", "memory_gb": 80, "rent": True}


def test_two_bits_only_for_the_giant_models():
    """A 27B at 2 bits fits a 16 GB Mac and is not worth running; a 300B at
    2 bits is how it runs at all."""
    files = [("UD-Q2_K_XL", 8.5), ("Q3_K_M", 13.0), ("Q4_K_M", 16.5)]
    assert advice.advise_gguf(model(27e9, files), MAC_16) is None
    giant = advice.advise_gguf(model(300e9, [("UD-Q2_K_XL", 8.5), ("Q4_K_M", 30)]), MAC_16)
    assert giant["quant"] == "UD-Q2_K_XL"


def test_the_most_faithful_file_that_leaves_room():
    m = model(8e9, [("Q4_K_M", 5), ("Q5_K_M", 5.7), ("Q6_K", 6.6), ("Q8_0", 8.5), ("BF16", 16)])
    assert advice.advise_gguf(m, H100)["quant"] == "Q8_0"
    assert advice.advise_gguf(m, MAC_16)["quant"] == "Q5_K_M"      # 8 and 6 bits leave no margin there


def test_part_on_the_cpu_only_for_a_mixture_of_experts():
    files = [("Q4_K_M", 20)]
    moe = advice.advise_gguf(model(35e9, files, experts=256), RTX_12)
    assert moe and moe["offload"]
    assert advice.advise_gguf(model(35e9, files), RTX_12) is None
    assert advice.advise_gguf(model(35e9, files, experts=256), MAC_16) is None


def test_vllm_takes_the_original_when_it_fits_and_the_smaller_upload_when_not():
    m = model(8e9, weights=[("Qwen/Qwen3-8B", "original", 15.3), ("Qwen/Qwen3-8B-FP8", "FP8", 8.8)])
    m["a"]["kv_full"] = 147456                                # Qwen3-8B's own: 4.5 GB at 32K
    assert advice.advise_vllm(m, H100)["repo"] == "Qwen/Qwen3-8B"
    on_4090 = advice.advise_vllm(m, RTX_24)
    assert on_4090["repo"] == "Qwen/Qwen3-8B-FP8" and on_4090["weights"] == "FP8"
    assert advice.advise_vllm(m, RTX_12) is None
    assert advice.advise_vllm(m, {"id": "mac-512", "kind": "mac", "memory_gb": 512}) is None


def test_commands_name_the_runtime_when_the_repo_does_not():
    vllm = advice.command({"runtime": "vllm", "repo": "Qwen/Qwen3-8B", "context": 32768})
    assert "--runtime vllm" in vllm
    plain = advice.command({"runtime": "llama", "repo": "unsloth/Qwen3-8B-GGUF", "quant": "Q8_0", "context": 8192})
    odd = advice.command({"runtime": "llama", "repo": "someone/qwen-quants", "quant": "Q8_0", "context": 8192})
    assert "--runtime" not in plain and "--runtime llama" in odd
    link = advice.deploy_link({"runtime": "llama", "repo": "someone/qwen-quants", "quant": "Q8_0", "context": 8192})
    assert parse_qs(link.split("?", 1)[1])["rt"] == ["llama"]


# ---------- who gets in ----------

def item(repo, downloads=100000, tags=(), gguf=None, arch="Qwen3ForCausalLM", created="2026-01-01T00:00:00Z",
         quant=None, pipeline="text-generation", params=8e9):
    config = {"architectures": [arch]} if arch else {}
    if quant:
        config["quantization_config"] = quant
    return {"id": repo, "downloads": downloads, "tags": ["conversational", *tags], "gguf": gguf,
            "config": config, "createdAt": created, "sha": "abc", "pipeline_tag": pipeline,
            "safetensors": None if gguf else {"total": params}}


RULES = json.loads((ROOT / "catalog" / "rules.json").read_text(encoding="utf-8"))
RT = {"vllm": {"Qwen3ForCausalLM"}, "llama": {"qwen3"}}


def chosen(items, trending=()):
    return {o["id"]: o for o in build.select(items, set(trending), RULES, RT, lookup=lambda b: None)}


def test_uploads_belong_to_the_model_they_came_from():
    out = chosen([
        item("Qwen/Qwen3-8B", 50000),
        item("unsloth/Qwen3-8B-GGUF", 40000, ["base_model:quantized:Qwen/Qwen3-8B"],
             gguf={"architecture": "qwen3"}),
        item("Qwen/Qwen3-8B-FP8", 30000, ["base_model:quantized:Qwen/Qwen3-8B"], quant={"quant_method": "fp8"}),
        item("unsloth/Qwen3-8B", 20000, ["base_model:finetune:Qwen/Qwen3-8B"]),          # a copy
        item("bartowski/Qwen_Qwen3-8B-GGUF", 10000, gguf={"architecture": "qwen3"}),       # says nothing
    ])
    assert list(out) == ["Qwen/Qwen3-8B"]
    o = out["Qwen/Qwen3-8B"]
    assert o["downloads"] == 150000
    assert {g["id"] for g in o["gguf"]} == {"unsloth/Qwen3-8B-GGUF", "bartowski/Qwen_Qwen3-8B-GGUF"}
    assert [q["id"] for q in o["quant"]] == ["Qwen/Qwen3-8B-FP8"]


def test_what_stays_out():
    out = chosen([
        item("Qwen/Qwen3-8B", 50000),
        item("hf-internal-testing/tiny-random-Qwen3", 900000),     # CI pulls it, nobody runs it
        item("someone/old-model", 900000, created="2023-03-01T00:00:00Z"),
        item("someone/unused", 900),
        item("someone/strange", 900000, arch="NothingLoadsThis"),
        item("someone/strange-GGUF", 900000, ["base_model:quantized:someone/strange"],
             gguf={"architecture": "nothingloadsthis"}),
        item("someone/m-lora", 900000, ["base_model:adapter:Qwen/Qwen3-8B"]),
        item("someone/small", 900000, params=1e8),
    ])
    assert list(out) == ["Qwen/Qwen3-8B"]


def test_someone_elses_finetune_needs_more_downloads():
    out = chosen([item("lab/Model-8B", 50000),
                  item("fan/Model-8B-Roleplay", 50000, ["base_model:finetune:lab/Model-8B"]),
                  item("fan/Model-8B-Coder", 500000, ["base_model:finetune:lab/Model-8B"])])
    assert set(out) == {"lab/Model-8B", "fan/Model-8B-Coder"}


def test_a_new_trending_model_gets_in_before_its_month_of_downloads():
    from datetime import datetime, timedelta, timezone
    yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    out = chosen([item("lab/Fresh-9B", 5000, created=yesterday), item("lab/Quiet-9B", 5000, created=yesterday)],
                 trending=["lab/Fresh-9B"])
    assert list(out) == ["lab/Fresh-9B"]


@pytest.mark.parametrize("repo,s", [("bartowski/Qwen_Qwen3-8B-GGUF", "qwen3-8b"),
                                    ("unsloth/Qwen3-8B-unsloth-bnb-4bit", "qwen3-8b"),
                                    ("RedHatAI/Qwen3-8B-FP8-dynamic", "qwen3-8b"),
                                    ("google/gemma-4-31B-it", "gemma-4-31b-it")])
def test_stem(repo, s):
    assert build.stem(repo) == s


@pytest.mark.parametrize("name,family", [("Qwen3-30B-A3B-Instruct-2507", "Qwen3"), ("gemma-4-E4B-it", "gemma-4"),
                                         ("Llama-3.1-8B-Instruct", "Llama-3.1"), ("gpt-oss-120b", "gpt-oss"),
                                         ("Qwen3-VL-8B-Instruct", "Qwen3-VL"), ("Qwen4-35B-A3B", "Qwen4"),
                                         ("gemma-4-31b-it-qat-q4_0-unquantized", "gemma-4")])
def test_family_of(name, family):
    assert build.family_of(name) == family


def test_family_names_read_like_names():
    assert build.pretty("gemma-4") == "Gemma 4" and build.pretty("Llama-3.1") == "Llama 3.1"
    assert build.pretty("gpt-oss") == "gpt-oss"


def test_weight_labels():
    assert build.weight_label({"config": {"quantization_config": {"quant_method": "fp8"}}}) == "FP8"
    ct = {"quant_method": "compressed-tensors", "config_groups": {"g": {"weights": {"num_bits": 8, "type": "float"}}}}
    assert build.weight_label({"config": {"quantization_config": ct}}) == "FP8"
    nvfp4 = {"quant_method": "compressed-tensors", "config_groups": {"g": {"weights": {"num_bits": 4, "type": "float"}}}}
    assert build.weight_label({"config": {"quantization_config": nvfp4}}) is None      # Blackwell only
    assert build.weight_label({"config": {}}) is None


def test_the_cache_reads_again_when_the_version_moves(tmp_path):
    cache = build.Cache(tmp_path / "c.json")
    made = []
    make = lambda: made.append(1) or {"x": 1}                    # noqa: E731
    cache.get("files:r", "sha1", make)
    cache.get("files:r", "sha1", make)
    cache.get("files:r", "sha2", make)
    assert len(made) == 2


# ---------- what is published ----------

DOC = json.loads((ROOT / "site" / "models" / "models.json").read_text(encoding="utf-8"))
MODELS = [m for f in DOC["families"] for m in f["models"]]
OPTIONS = [(m, o) for m in MODELS for v in m["advice"].values() for o in v]
CLI = (ROOT / "sursumai" / "bin" / "sursumai").read_text(encoding="utf-8")


def test_the_catalog_is_not_a_handful():
    assert len(MODELS) > 200 and any(o["runtime"] == "vllm" for _, o in OPTIONS)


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
    for _, o in OPTIONS:
        assert o["link"].startswith("http://localhost:3000/#/new?")
        query = parse_qs(o["link"].split("#/new?", 1)[1])
        assert re.match(pattern, query["model"][0]), o["link"]
        assert query["rt"] == [o["runtime"]]


def test_vllm_is_offered_only_where_the_pinned_vllm_loads_it():
    for m, o in OPTIONS:
        if o["runtime"] == "vllm":
            assert m["vllm"] and not m.get("no_vllm")


def test_no_published_option_runs_a_small_model_at_two_bits():
    for m, o in OPTIONS:
        if o.get("bits") == 2:
            assert (m.get("params") or 0) >= memory.TWO_BITS_FROM, m["name"]


def test_slugs_are_unique():
    slugs = [f["slug"] for f in DOC["families"]]
    assert len(slugs) == len(set(slugs)) and all(re.fullmatch(r"[a-z0-9][a-z0-9.-]*", s) for s in slugs)


def test_the_pages_name_every_family_and_escape_what_they_print():
    index = pages.index(DOC)
    for f in DOC["families"][:40]:
        assert f'href="{f["slug"]}/"' in index
        page = pages.family_page(f, DOC)
        assert page.count('<section class="mp-model"') == len(f["models"])
        assert "<script>" not in page.replace('<script src="/models.js"></script>', "")


def test_the_daily_job_tests_before_it_publishes():
    steps = (ROOT / ".github" / "workflows" / "catalog.yml").read_text(encoding="utf-8")
    assert steps.index("build.py --pages") < steps.index("pytest") < steps.index("pages deploy")
    assert "catalog/cache.json" in steps
