"""The llama runtime: model resolution, GGUF handling, and the command lines.

Nothing here starts a process or touches the network — these are the decisions
made before anything is launched, which is where a wrong answer costs the user
a multi-gigabyte download or a server that silently never comes up.
"""

import hashlib
import json
import os
import stat
from pathlib import Path

import pytest

from agent import executor_llama as ex
from core.spec import Spec


def _spec(model="org/model", **kw):
    return Spec(model=model, runtime="llama", **kw)


# ---- model ids ----

@pytest.mark.parametrize("model", [
    "Qwen/Qwen3-8B",
    "unsloth/Qwen3-30B-A3B-GGUF",
    "org_1/model.name-v2",
])
def test_valid_model_ids_pass(model):
    assert ex._validate_model_id(model) == model


@pytest.mark.parametrize("model", [
    "",
    "noslash",
    "org/model/extra",
    "../../etc/passwd",
    "org/model;rm -rf /",
    "org/model$(whoami)",
    "org /model",
])
def test_dangerous_or_malformed_model_ids_are_rejected(model):
    with pytest.raises(ex.TransportError, match="invalid model id"):
        ex._validate_model_id(model)


# ---- picking the GGUF ----

def test_the_preferred_quant_wins_over_file_order():
    files = ["model-Q8_0.gguf", "model-Q4_K_M.gguf", "model-Q2_K.gguf"]
    assert ex._pick_gguf(files) == ["model-Q4_K_M.gguf"]


def test_quant_preference_is_ordered():
    assert ex._pick_gguf(["m-Q6_K.gguf", "m-Q5_K_M.gguf"]) == ["m-Q5_K_M.gguf"]


def test_an_unknown_quant_still_gets_picked():
    assert ex._pick_gguf(["model-IQ3_XXS.gguf"]) == ["model-IQ3_XXS.gguf"]


def test_the_vision_encoder_is_never_picked_as_the_model():
    files = ["mmproj-F16.gguf", "model-Q4_K_M.gguf"]
    assert ex._pick_gguf(files) == ["model-Q4_K_M.gguf"]


def test_a_repo_with_only_an_mmproj_has_no_model():
    assert ex._pick_gguf(["mmproj-F16.gguf"]) is None


def test_a_repo_with_no_gguf_has_no_model():
    assert ex._pick_gguf(["config.json", "model.safetensors"]) is None


def test_the_mmproj_is_found_whatever_its_case():
    assert ex._pick_mmproj(["MMPROJ-F16.GGUF"]) == "MMPROJ-F16.GGUF"


def test_no_mmproj_means_no_vision():
    assert ex._pick_mmproj(["model-Q4_K_M.gguf"]) is None


# ---- resolve_model ----

class _FakeSibling:
    def __init__(self, name):
        self.rfilename = name


class _FakeInfo:
    def __init__(self, files):
        self.siblings = [_FakeSibling(f) for f in files]
        self.sha = "abc123"


def _fake_api(files, monkeypatch):
    class _Api:
        def __init__(self, token=None):
            pass

        def model_info(self, model, **kw):
            return _FakeInfo(files)

    monkeypatch.setattr(ex, "HfApi", _Api)


def test_a_vision_repo_resolves_to_model_plus_mmproj(monkeypatch):
    _fake_api(["model-Q4_K_M.gguf", "mmproj-F16.gguf"], monkeypatch)
    resolved = ex.resolve_model(_spec())
    assert resolved["gguf"] == "model-Q4_K_M.gguf"
    assert resolved["mmproj"] == "mmproj-F16.gguf"
    assert resolved["vision"] is True


def test_a_text_repo_resolves_without_vision(monkeypatch):
    _fake_api(["model-Q4_K_M.gguf"], monkeypatch)
    assert ex.resolve_model(_spec())["vision"] is False


def test_a_repo_without_gguf_fails_with_a_readable_reason(monkeypatch):
    _fake_api(["model.safetensors"], monkeypatch)
    with pytest.raises(ex.TransportError, match="no GGUF file found"):
        ex.resolve_model(_spec())


def test_a_missing_repo_says_so_plainly(monkeypatch):
    from huggingface_hub.errors import RepositoryNotFoundError

    # built without going through __init__: the signature of this exception
    # has changed across huggingface_hub versions and is not what is under test
    missing = RepositoryNotFoundError.__new__(RepositoryNotFoundError)

    class _Api:
        def __init__(self, token=None):
            pass

        def model_info(self, model, **kw):
            raise missing

    monkeypatch.setattr(ex, "HfApi", _Api)
    with pytest.raises(ex.TransportError, match="not found on Hugging Face"):
        ex.resolve_model(_spec())


def test_an_unreachable_hub_is_reported_separately(monkeypatch):
    class _Api:
        def __init__(self, token=None):
            pass

        def model_info(self, model, **kw):
            raise OSError("network down")

    monkeypatch.setattr(ex, "HfApi", _Api)
    with pytest.raises(ex.TransportError, match="could not reach Hugging Face"):
        ex.resolve_model(_spec())


# ---- GGUF validation ----

def test_a_real_gguf_is_accepted(tmp_path):
    path = tmp_path / "m.gguf"
    path.write_bytes(b"GGUF" + b"\x00" * 32)
    assert ex._is_gguf(path)


def test_an_html_error_page_is_not_a_gguf(tmp_path):
    """A failed CDN download often lands as HTML with a .gguf name."""
    path = tmp_path / "m.gguf"
    path.write_bytes(b"<!DOCTYPE html><html>404</html>")
    assert not ex._is_gguf(path)


def test_a_missing_file_is_not_a_gguf(tmp_path):
    assert not ex._is_gguf(tmp_path / "nope.gguf")


def test_sha256_matches_hashlib(tmp_path):
    path = tmp_path / "blob"
    path.write_bytes(b"some bytes" * 10_000)  # bigger than one read chunk
    assert ex._sha256(path) == hashlib.sha256(path.read_bytes()).hexdigest()


# ---- release assets ----

def _on(monkeypatch, system, machine="x86_64", strategy="cpu"):
    """Pretend we are on another OS — these tests must give the same answer
    whatever machine CI happens to run on."""
    monkeypatch.setattr(ex.platform, "system", lambda: system)
    monkeypatch.setattr(ex.platform, "machine", lambda: machine)
    monkeypatch.setattr(ex, "_runtime_strategy", lambda: strategy)


@pytest.mark.parametrize("system,machine,strategy,expected", [
    ("Linux", "x86_64", "cpu", "ubuntu-x64"),
    ("Linux", "aarch64", "cpu", "ubuntu-arm64"),
    ("Linux", "x86_64", "cuda", "ubuntu-cuda-x64"),
    ("Linux", "x86_64", "vulkan", "ubuntu-vulkan-x64"),
    ("Darwin", "arm64", "cpu", "macos-arm64"),
    ("Darwin", "x86_64", "cpu", "macos-x64"),
    ("Windows", "AMD64", "cpu", "win-cpu-x64"),
])
def test_platform_key(monkeypatch, system, machine, strategy, expected):
    _on(monkeypatch, system, machine, strategy)
    assert ex._platform_key() == expected


def test_an_unsupported_platform_is_refused(monkeypatch):
    _on(monkeypatch, "Plan9")
    with pytest.raises(ex.TransportError, match="unsupported platform"):
        ex._platform_key()


def test_the_cuda_build_comes_from_the_pinned_fork(monkeypatch):
    _on(monkeypatch, "Linux", "x86_64", "cuda")
    assert ex._bin_repo() == ex.BIN_CUDA_REPO
    assert ex._bin_version() == ex.BIN_CUDA_TAG
    assert ex._asset_name() == ex.BIN_CUDA_ASSET


def test_every_other_build_comes_from_the_official_repo(monkeypatch):
    _on(monkeypatch, "Linux", "x86_64", "cpu")
    assert ex._bin_repo() == ex.BIN_REPO
    assert ex._bin_version() == ex.BIN_VERSION


def test_the_asset_name_carries_the_pinned_version(monkeypatch):
    monkeypatch.setattr(ex, "_runtime_strategy", lambda: "cpu")
    monkeypatch.setattr(ex, "_platform_key", lambda: "ubuntu-x64")
    assert ex._asset_name() == f"llama-{ex.BIN_VERSION}-bin-ubuntu-x64.tar.gz"


def test_windows_assets_are_zips(monkeypatch):
    monkeypatch.setattr(ex, "_runtime_strategy", lambda: "cpu")
    monkeypatch.setattr(ex, "_platform_key", lambda: "win-cpu-x64")
    assert ex._asset_name().endswith(".zip")


def test_the_release_digest_is_read_from_the_api(monkeypatch):
    monkeypatch.setattr(ex, "_asset_name", lambda: "wanted.tar.gz")
    monkeypatch.setattr(ex, "_bin_repo", lambda: "org/repo")
    monkeypatch.setattr(ex, "_bin_version", lambda: "b1")
    payload = {"assets": [
        {"name": "other.tar.gz", "digest": "sha256:" + "0" * 64},
        {"name": "wanted.tar.gz", "digest": "sha256:" + "a" * 64},
    ]}
    _fake_urlopen(monkeypatch, payload)
    assert ex._release_sha256() == "a" * 64


def test_a_release_without_our_asset_is_an_error(monkeypatch):
    monkeypatch.setattr(ex, "_asset_name", lambda: "wanted.tar.gz")
    monkeypatch.setattr(ex, "_bin_repo", lambda: "org/repo")
    monkeypatch.setattr(ex, "_bin_version", lambda: "b1")
    _fake_urlopen(monkeypatch, {"assets": []})
    with pytest.raises(ex.TransportError, match="has no asset"):
        ex._release_sha256()


def _fake_urlopen(monkeypatch, payload):
    class _Resp:
        def read(self):
            return json.dumps(payload).encode()

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(ex.urllib.request, "urlopen", lambda *a, **kw: _Resp())


# ---- command lines ----

@pytest.fixture
def paths(tmp_path):
    gguf = tmp_path / "model-Q4_K_M.gguf"
    gguf.write_bytes(b"GGUF")
    return {"gguf": str(gguf)}


def test_the_binary_command_binds_the_allocated_port(paths):
    cmd = ex._binary_build_cmd(_spec(port=9042), "id", paths, "llama-server")
    assert cmd[cmd.index("--port") + 1] == "9042"


def test_the_docker_command_maps_the_allocated_port(paths):
    cmd = ex._docker_build_cmd(_spec(port=9042), "id", paths)
    assert cmd[cmd.index("-p") + 1].endswith(":9042:8080")


def test_metrics_are_always_enabled(paths):
    """The dashboard has nothing to show without them."""
    assert "--metrics" in ex._binary_build_cmd(_spec(), "id", paths, "llama-server")
    assert "--metrics" in ex._docker_build_cmd(_spec(), "id", paths)


def test_the_context_size_never_drops_below_the_floor(paths):
    cmd = ex._binary_build_cmd(_spec(max_model_len=1), "id", paths, "llama-server")
    assert int(cmd[cmd.index("--ctx-size") + 1]) >= 128


def test_a_vision_model_passes_its_mmproj(paths, tmp_path):
    mmproj = tmp_path / "mmproj-F16.gguf"
    mmproj.write_bytes(b"GGUF")
    with_vision = {**paths, "mmproj": str(mmproj)}
    cmd = ex._binary_build_cmd(_spec(), "id", with_vision, "llama-server")
    assert cmd[cmd.index("--mmproj") + 1] == str(mmproj)


def test_a_text_model_passes_no_mmproj(paths):
    assert "--mmproj" not in ex._binary_build_cmd(_spec(), "id", paths, "llama-server")


def test_gpu_layers_are_offloaded_only_when_the_gpu_can_be_used(paths, monkeypatch):
    monkeypatch.setattr(ex, "_runtime_strategy", lambda: "cuda")
    assert "-ngl" in ex._binary_build_cmd(_spec(), "id", paths, "llama-server")
    monkeypatch.setattr(ex, "_runtime_strategy", lambda: "cpu")
    assert "-ngl" not in ex._binary_build_cmd(_spec(), "id", paths, "llama-server")


def test_the_model_directory_is_mounted_read_only(paths):
    cmd = ex._docker_build_cmd(_spec(), "id", paths)
    assert any(arg.endswith(":/models:ro") for arg in cmd)


def test_container_names_are_derived_from_the_deploy_id():
    assert ex._docker_name("deadbeefcafe1234") == "deploy-deadbeefcafe"


def test_the_key_never_appears_in_a_command_line(paths):
    """A secret in argv is readable by any local user through
    /proc/<PID>/cmdline, and this command is also written into the deploy log
    that users are told to open when something fails."""
    spec = _spec(api_key="sk-sursum-secret")
    for cmd in (ex._binary_build_cmd(spec, "id", paths, "llama-server"),
                ex._docker_build_cmd(spec, "id", paths)):
        assert "sk-sursum-secret" not in " ".join(cmd)
        assert "--api-key" not in cmd


def test_the_key_file_holds_the_key_and_nothing_else(paths):
    ex._binary_build_cmd(_spec(api_key="sk-sursum-secret"), "kf1", paths, "llama-server")
    path = ex._key_file("kf1")
    # one key per line, which is the format llama-server documents
    assert path.read_text() == "sk-sursum-secret\n"
    ex._remove_key_file("kf1")


@pytest.mark.skipif(os.name != "posix", reason="file modes are POSIX-only")
def test_the_key_file_is_readable_only_by_its_owner(paths):
    ex._binary_build_cmd(_spec(api_key="sk-sursum-secret"), "kf2", paths, "llama-server")
    path = ex._key_file("kf2")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    ex._remove_key_file("kf2")


def test_the_binary_is_told_where_the_key_file_is(paths):
    cmd = ex._binary_build_cmd(_spec(api_key="sk-sursum-secret"), "kf3", paths, "llama-server")
    assert cmd[cmd.index("--api-key-file") + 1] == str(ex._key_file("kf3"))
    ex._remove_key_file("kf3")


def test_the_container_mounts_the_key_file_read_only(paths):
    cmd = ex._docker_build_cmd(_spec(api_key="sk-sursum-secret"), "kf4", paths)
    assert f"{ex._key_file('kf4')}:{ex.CONTAINER_KEY}:ro" in cmd
    assert cmd[cmd.index("--api-key-file") + 1] == ex.CONTAINER_KEY
    ex._remove_key_file("kf4")


@pytest.mark.parametrize("gpu", [True, False])
def test_mounts_come_before_the_image(paths, monkeypatch, gpu):
    """Everything after the image name is an argument to llama-server, not to
    docker -- a `-v` there would be handed to the model server and rejected.
    Pinned both ways: whether this machine has a GPU must not decide the test."""
    monkeypatch.setattr(ex, "_gpu_available", lambda: gpu)
    cmd = ex._docker_build_cmd(_spec(api_key="sk-sursum-secret"), "kf5", paths)
    image_at = cmd.index(ex.IMAGE_CUDA if gpu else ex.IMAGE)
    assert "-v" not in cmd[image_at:]
    ex._remove_key_file("kf5")


def test_stopping_a_deploy_removes_its_key_file(paths, monkeypatch):
    monkeypatch.setattr(ex, "_docker_stop", lambda did: None)
    monkeypatch.setattr(ex, "_binary_stop", lambda did: None)
    ex._binary_build_cmd(_spec(api_key="sk-sursum-secret"), "kf6", paths, "llama-server")
    assert ex._key_file("kf6").exists()
    ex.stop("kf6")
    assert not ex._key_file("kf6").exists()


def test_no_api_key_means_no_file_and_no_flag(paths):
    spec = _spec()
    assert "--api-key-file" not in ex._binary_build_cmd(spec, "kf7", paths, "llama-server")
    assert "--api-key-file" not in ex._docker_build_cmd(spec, "kf7", paths)
    assert not ex._key_file("kf7").exists()


def test_the_key_never_reaches_the_process_environment(paths):
    """--api-key-file means the secret is not in argv AND not in the env."""
    env = ex._binary_env("llama-server", _spec(api_key="sk-sursum-secret"))
    assert not any("sk-sursum-secret" in v for v in env.values())


# ---- logs ----

def test_logs_reports_plainly_when_there_is_nothing_yet(monkeypatch, tmp_path):
    monkeypatch.setattr(ex, "LOGS_DIR", tmp_path)
    assert ex.logs("never-started") == "(no log yet)"


def test_logs_returns_the_tail(monkeypatch, tmp_path):
    monkeypatch.setattr(ex, "LOGS_DIR", tmp_path)
    (tmp_path / "abc.log").write_text("\n".join(f"line {i}" for i in range(100)))
    out = ex.logs("abc", tail=5)
    assert out.strip().splitlines() == [f"line {i}" for i in range(95, 100)]


def test_the_vllm_container_also_keeps_its_secrets_out_of_argv():
    from agent import executor

    spec = Spec(model="org/m", api_key="sk-sursum-secret", hf_token="hf_secret")
    cmd = executor.build_cmd(spec, "id")
    joined = " ".join(cmd)
    assert "sk-sursum-secret" not in joined
    assert "hf_secret" not in joined

    image_at = cmd.index(executor.IMAGE)
    assert "-e" not in cmd[image_at:]

    env = executor.runtime_env(spec)
    assert env["VLLM_API_KEY"] == "sk-sursum-secret"
    assert env["HF_TOKEN"] == "hf_secret"


def test_the_docker_command_offloads_layers_when_it_hands_over_the_gpu(paths, monkeypatch):
    """--gpus all alone gives the container the card; llama-server still keeps
    every layer on the CPU unless it is told otherwise. Both or neither."""
    monkeypatch.setattr(ex, "_gpu_available", lambda: True)
    cmd = ex._docker_build_cmd(_spec(), "id", paths)
    assert "--gpus" in cmd and "-ngl" in cmd
    # the plain :server image has no CUDA; -ngl on it is silently ignored
    assert ex.IMAGE_CUDA in cmd and ex.IMAGE not in cmd
    assert cmd.index("-ngl") > cmd.index(ex.IMAGE_CUDA),         "-ngl is a llama-server flag: it goes after the image"
    # a fixed layer count disables --fit; a model bigger than the card must
    # be split, not refused
    assert cmd[cmd.index("-ngl") + 1] == "auto"

    monkeypatch.setattr(ex, "_gpu_available", lambda: False)
    cmd = ex._docker_build_cmd(_spec(), "id", paths)
    assert "--gpus" not in cmd and "-ngl" not in cmd
    assert ex.IMAGE in cmd and ex.IMAGE_CUDA not in cmd


@pytest.mark.parametrize("gpu", [True, False])
def test_the_host_prompt_cache_is_bounded(paths, monkeypatch, gpu):
    """llama-server defaults to an 8 GiB host-RAM prompt cache — more than a
    stock WSL has. Left alone it grows until the OOM killer takes the server."""
    monkeypatch.setattr(ex, "_gpu_available", lambda: gpu)
    for cmd in (ex._docker_build_cmd(_spec(), "id", paths),
                ex._binary_build_cmd(_spec(), "id", paths, "llama-server")):
        mib = int(cmd[cmd.index("--cache-ram") + 1])
        assert 256 <= mib <= 2048


@pytest.mark.parametrize("gpu", [True, False])
def test_the_model_port_is_not_published_to_the_network(paths, monkeypatch, gpu):
    """A deploy's port used to be published on 0.0.0.0 — on a cloud VM that is
    the public internet, with only the deploy's key in front of the model. It
    follows the same rule as the rest of SursumAI: loopback unless the operator
    opts in with SURSUMAI_BIND (and some hosts refuse a 0.0.0.0 bind outright)."""
    monkeypatch.setattr(ex, "_gpu_available", lambda: gpu)
    monkeypatch.delenv("SURSUMAI_BIND", raising=False)

    cmd = ex._binary_build_cmd(_spec(), "id", paths, "llama-server")
    assert cmd[cmd.index("--host") + 1] == "127.0.0.1"

    published = ex._docker_build_cmd(_spec(), "id", paths)[
        ex._docker_build_cmd(_spec(), "id", paths).index("-p") + 1]
    assert published.startswith("127.0.0.1:")

    monkeypatch.setenv("SURSUMAI_BIND", "0.0.0.0")
    assert ex._binary_build_cmd(_spec(), "id", paths, "llama-server")[
        ex._binary_build_cmd(_spec(), "id", paths, "llama-server").index("--host") + 1] == "0.0.0.0"
    cmd = ex._docker_build_cmd(_spec(), "id", paths)
    assert cmd[cmd.index("-p") + 1].startswith("0.0.0.0:")


def test_the_vllm_container_publishes_on_loopback_too(monkeypatch):
    from agent import executor

    monkeypatch.delenv("SURSUMAI_BIND", raising=False)
    cmd = executor.build_cmd(_spec(), "id")
    assert cmd[cmd.index("-p") + 1].startswith("127.0.0.1:")


# ---- choosing the quantization: org/name:QUANT ----

QWEN36 = ["Qwen3.6-27B-Q4_K_S.gguf", "Qwen3.6-27B-Q4_K_M.gguf", "Qwen3.6-27B-UD-Q4_K_XL.gguf",
          "Qwen3.6-27B-IQ4_XS.gguf", "BF16/Qwen3.6-27B-BF16-00001-of-00002.gguf",
          "BF16/Qwen3.6-27B-BF16-00002-of-00002.gguf", "mmproj-F16.gguf"]


def test_the_quantization_after_a_colon_picks_that_file():
    assert ex.split_quant("unsloth/Qwen3.6-27B-GGUF:Q4_K_S") == \
        ("unsloth/Qwen3.6-27B-GGUF", "Q4_K_S")
    assert ex._pick_gguf(QWEN36, "Q4_K_S") == ["Qwen3.6-27B-Q4_K_S.gguf"]
    assert ex._pick_gguf(QWEN36, "ud-q4_k_xl") == ["Qwen3.6-27B-UD-Q4_K_XL.gguf"]


def test_without_a_colon_the_default_is_still_picked():
    assert ex.split_quant("unsloth/Qwen3.6-27B-GGUF") == ("unsloth/Qwen3.6-27B-GGUF", None)
    assert ex._pick_gguf(QWEN36) == ["Qwen3.6-27B-Q4_K_M.gguf"]


def test_a_prefix_of_a_quantization_does_not_match_another():
    """Q4_K must not quietly become Q4_K_S or Q4_K_M."""
    assert ex._pick_gguf(QWEN36, "Q4_K") is None


def test_a_split_model_is_picked_with_every_part():
    """It used to be refused: only the first part would have been downloaded,
    and it does not load alone. Now all of them are, first one first."""
    assert ex._pick_gguf(QWEN36, "BF16") == [
        "BF16/Qwen3.6-27B-BF16-00001-of-00002.gguf", "BF16/Qwen3.6-27B-BF16-00002-of-00002.gguf"]


# unsloth/Qwen4-35B-A3B-GGUF as Hugging Face lists it (a part of it). Every
# model is split in its own folder; the only single files are the MTP heads
# and the mmproj. Deployed on a Mac as `:Q4_K`, the agent took
# MTP/mtp-Qwen4-35B-A3B-Q4_K.gguf — the only file it could — and the server
# died: "unknown model architecture".
QWEN4 = ["MTP/mtp-Qwen4-35B-A3B-BF16.gguf", "MTP/mtp-Qwen4-35B-A3B-Q4_K.gguf",
         "MTP/mtp-Qwen4-35B-A3B-Q8_0.gguf",
         "UD-IQ1_S/Qwen4-35B-A3B-UD-IQ1_S-00001-of-00002.gguf",
         "UD-IQ1_S/Qwen4-35B-A3B-UD-IQ1_S-00002-of-00002.gguf",
         "UD-Q4_K_M/Qwen4-35B-A3B-UD-Q4_K_M-00002-of-00002.gguf",
         "UD-Q4_K_M/Qwen4-35B-A3B-UD-Q4_K_M-00001-of-00002.gguf",
         "UD-Q6_K/Qwen4-35B-A3B-UD-Q6_K-00001-of-00002.gguf",
         "mmproj-BF16.gguf", "mmproj-F16.gguf"]
QWEN4_Q4 = ["UD-Q4_K_M/Qwen4-35B-A3B-UD-Q4_K_M-00001-of-00002.gguf",
            "UD-Q4_K_M/Qwen4-35B-A3B-UD-Q4_K_M-00002-of-00002.gguf"]


def test_an_mtp_head_is_never_taken_for_the_model():
    assert ex._pick_gguf(QWEN4, "Q4_K") is None
    assert ex._pick_gguf(QWEN4, "Q8_0") is None
    # each mark alone is enough: the folder, or the name
    assert ex._pick_gguf(["MTP/m-Q4_K_M.gguf"]) is None
    assert ex._pick_gguf(["mtp-m-Q4_K_M.gguf"]) is None


# ggml-org/gpt-oss-120b-GGUF and unsloth/Inkling-2-Mini-GGUF as listed: the
# real model next to the draft models published for speculative decoding.
GPT_OSS = ["eagle3-gpt-oss-120b-BF16.gguf", "eagle3-gpt-oss-120b-Q8_0.gguf", "gpt-oss-120b-MXFP4.gguf"]
INKLING = ["Inkling-2-Mini-UD-Q4_K_M.gguf", "dspark-Inkling-2-Mini-Q8_0.gguf",
           "dspark/dspark-Inkling-2-Mini-BF16.gguf", "mmproj-BF16.gguf"]


def test_a_draft_model_is_never_taken_for_the_model():
    """Before, gpt-oss-120b offered only its 1 GB eagle3 drafts: MXFP4 was not
    a quantization name the agent knew, and the drafts' Q8_0 and BF16 were."""
    assert ex._pick_gguf(GPT_OSS) == ["gpt-oss-120b-MXFP4.gguf"]
    assert ex._pick_gguf(GPT_OSS, "Q8_0") is None
    assert ex._pick_gguf(INKLING, "Q8_0") is None
    assert ex._pick_gguf(INKLING, "BF16") is None
    assert ex._pick_gguf(INKLING) == ["Inkling-2-Mini-UD-Q4_K_M.gguf"]
    for name in ("dflash-Qwen4-Q4_K_M.gguf", "draft/m-Q4_K_M.gguf", "eagle-m-Q8_0.gguf"):
        assert ex._pick_gguf([name]) is None, name


@pytest.mark.parametrize("name,quant", [
    ("gpt-oss-120b-MXFP4.gguf", "MXFP4"),
    ("gpt-oss-20b-MXFP4_MOE.gguf", "MXFP4_MOE"),
    ("UD-TQ1_0/Kimi-K3-UD-TQ1_0-00001-of-00012.gguf", "UD-TQ1_0"),
    ("m-IQ4_XS.gguf", "IQ4_XS"),
])
def test_quantization_names_beyond_q_and_iq(name, quant):
    assert ex.gguf_quant(name) == quant


def test_the_split_model_comes_with_its_parts_in_order():
    """Listed part 2 first; llama-server has to be given part 1."""
    assert ex._pick_gguf(QWEN4, "UD-Q4_K_M") == QWEN4_Q4
    assert ex.gguf_quant(QWEN4_Q4[1]) == "UD-Q4_K_M"


def test_without_a_quantization_a_split_repo_gets_the_default():
    assert ex._pick_gguf(QWEN4) == QWEN4_Q4


def test_a_split_model_with_a_part_missing_is_not_offered():
    """Half a model downloads fine and never loads."""
    assert ex._pick_gguf(QWEN4, "UD-Q6_K") is None


def test_the_refusal_lists_real_models_not_mtp_heads(monkeypatch):
    _fake_api(QWEN4, monkeypatch)
    with pytest.raises(ex.TransportError) as e:
        ex.resolve_model(_spec("unsloth/Qwen4-35B-A3B-GGUF:Q4_K"))
    assert "it has UD-IQ1_S, UD-Q4_K_M" in str(e.value)


def test_a_split_repo_resolves_to_every_part(monkeypatch):
    _fake_api(QWEN4, monkeypatch)
    resolved = ex.resolve_model(_spec("unsloth/Qwen4-35B-A3B-GGUF:UD-Q4_K_M"))
    assert resolved["gguf"] == QWEN4_Q4[0]
    assert resolved["gguf_parts"] == QWEN4_Q4
    assert resolved["mmproj"] == "mmproj-BF16.gguf"


def _fake_hub(tmp_path, monkeypatch):
    """hf_hub_download as it behaves with local_dir: the repo's folders are
    kept under it. Records what was asked for."""
    asked = []

    def download(repo_id, filename, token, local_dir):
        asked.append(filename)
        target = Path(local_dir) / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"GGUF" + b"\0" * 8)
        return str(target)

    monkeypatch.setattr(ex, "MODELS_DIR", tmp_path)
    monkeypatch.setattr(ex, "hf_hub_download", download)
    return asked


def test_every_part_is_downloaded_next_to_the_first(tmp_path, monkeypatch):
    asked = _fake_hub(tmp_path, monkeypatch)
    resolved = {"model": "unsloth/Qwen4-35B-A3B-GGUF", "gguf": QWEN4_Q4[0],
                "gguf_parts": QWEN4_Q4, "mmproj": "mmproj-BF16.gguf", "vision": True}
    paths = ex._download_gguf(_spec(), resolved, "d" * 32)
    assert asked == QWEN4_Q4 + ["mmproj-BF16.gguf"]
    first = Path(paths["gguf"])
    assert first.name == QWEN4_Q4[0].split("/")[-1]
    assert (first.parent / QWEN4_Q4[1].split("/")[-1]).exists(), "part 2 is not next to part 1"


def test_parts_already_on_disk_are_not_downloaded_again(tmp_path, monkeypatch):
    asked = _fake_hub(tmp_path, monkeypatch)
    resolved = {"model": "o/m", "gguf": QWEN4_Q4[0], "gguf_parts": QWEN4_Q4,
                "mmproj": None, "vision": False}
    ex._download_gguf(_spec(), resolved, "d" * 32)
    asked.clear()
    ex._download_gguf(_spec(), resolved, "d" * 32)
    assert asked == []


def test_a_long_download_keeps_the_log_moving(tmp_path, monkeypatch):
    """The Mac: Qwen4 UD-Q4_K_M part 1 is 22 GB, hf_hub_download writes
    nothing to the deploy log, and the central gives up on a log that stops
    moving for 15 minutes — "did not start in time", mid-download. The
    download is played slowly here, into the partial file where
    huggingface_hub keeps it, and has to be narrated while it runs."""
    import threading
    import time as real_time

    monkeypatch.setattr(ex, "MODELS_DIR", tmp_path / "models")
    monkeypatch.setattr(ex, "LOGS_DIR", tmp_path / "logs")
    (tmp_path / "logs").mkdir()
    monkeypatch.setattr(ex, "PROGRESS_EVERY", 0.05)
    deploy_id = "d" * 32
    log_sizes = []

    def slow_download(repo_id, filename, token, local_dir):
        partial = Path(local_dir) / ".cache" / "huggingface" / "download" / (filename + ".incomplete")
        partial.parent.mkdir(parents=True, exist_ok=True)
        with open(partial, "wb") as f:
            f.write(b"GGUF")
            for _ in range(6):
                f.write(b"\0" * 1024 * 1024)
                f.flush()
                real_time.sleep(0.1)
                log_sizes.append(ex._log_file(deploy_id).stat().st_size
                                 if ex._log_file(deploy_id).exists() else 0)
        target = Path(local_dir) / filename
        partial.replace(target)
        return str(target)

    monkeypatch.setattr(ex, "hf_hub_download", slow_download)
    resolved = {"model": "o/m", "gguf": "m-Q4_K_M.gguf", "gguf_parts": ["m-Q4_K_M.gguf"],
                "sizes": {"m-Q4_K_M.gguf": 6 * 1024 * 1024}, "mmproj": None}
    ex._download_gguf(_spec(), resolved, deploy_id)

    assert len(set(log_sizes)) >= 3, f"the log did not move during the download: {log_sizes}"
    progress = [l for l in ex._log_file(deploy_id).read_text().splitlines()
                if l.strip().startswith("m-Q4_K_M.gguf:")]
    assert progress and all(l.strip().endswith(" of 6 MB") for l in progress), progress
    done = [int(l.split(": ")[1].split(" MB")[0]) for l in progress]
    assert done == sorted(done) and done[-1] >= 3, done
    # the reporter stops with the download: nothing more after it returns
    size = ex._log_file(deploy_id).stat().st_size
    real_time.sleep(0.2)
    assert ex._log_file(deploy_id).stat().st_size == size
    assert not any(t.name != "MainThread" and t.is_alive() and "report" in t.name
                   for t in threading.enumerate())


def test_the_sizes_come_from_the_hub(monkeypatch):
    """Hugging Face only sends sizes when asked (files_metadata), and without
    them the progress has no "of 22.0 GB"."""
    class _Sized:
        def __init__(self, name, size):
            self.rfilename, self.size = name, size

    class _Api:
        def __init__(self, token=None):
            pass

        def model_info(self, model, files_metadata=False):
            size = 22 * 2**30 if files_metadata else None
            return type("I", (), {"sha": "x", "siblings": [_Sized(f, size) for f in QWEN4]})()

    monkeypatch.setattr(ex, "HfApi", _Api)
    resolved = ex.resolve_model(_spec("unsloth/Qwen4-35B-A3B-GGUF:UD-Q4_K_M"))
    assert resolved["sizes"][QWEN4_Q4[0]] == 22 * 2**30


def test_a_long_download_keeps_its_lock_fresh(tmp_path, monkeypatch):
    """A waiter takes a lock older than DOWNLOAD_WAIT for a crash's leftover;
    a download longer than that must keep saying it is alive."""
    import time as real_time

    monkeypatch.setattr(ex, "MODELS_DIR", tmp_path / "models")
    monkeypatch.setattr(ex, "LOGS_DIR", tmp_path / "logs")
    (tmp_path / "logs").mkdir()
    monkeypatch.setattr(ex, "PROGRESS_EVERY", 0.05)
    seen = []

    def download(repo_id, filename, token, local_dir):
        lock = Path(local_dir) / ".downloading"
        os.utime(lock, (1, 1))                    # as if taken long ago
        real_time.sleep(0.3)
        seen.append(lock.stat().st_mtime)
        target = Path(local_dir) / filename
        target.write_bytes(b"GGUF")
        return str(target)

    monkeypatch.setattr(ex, "hf_hub_download", download)
    resolved = {"model": "o/m", "gguf": "m.gguf", "gguf_parts": ["m.gguf"], "mmproj": None}
    ex._download_gguf(_spec(), resolved, "d" * 32)
    assert seen[0] > real_time.time() - 60


def test_waiting_for_another_download_is_not_silence(tmp_path, monkeypatch):
    """The waiter's log has to move too, or the central fails it as stalled."""
    monkeypatch.setattr(ex, "LOGS_DIR", tmp_path / "logs")
    (tmp_path / "logs").mkdir()
    monkeypatch.setattr(ex, "DOWNLOAD_WAIT", 200)
    monkeypatch.setattr(ex.time, "sleep", lambda s: None)
    (tmp_path / ".downloading").write_text("")       # someone else is downloading
    with pytest.raises(ex.TransportError, match="too long"):
        with ex._one_download_at_a_time(tmp_path, "d" * 32):
            pass
    text = ex._log_file("d" * 32).read_text()
    assert text.count("still waiting for the other download") >= 3


@pytest.mark.parametrize("name", ["../escape.gguf", "/etc/escape.gguf", "a/../../escape.gguf"])
def test_a_file_name_that_leaves_the_model_folder_is_refused(tmp_path, monkeypatch, name):
    _fake_hub(tmp_path, monkeypatch)
    resolved = {"model": "o/m", "gguf": name, "gguf_parts": [name], "mmproj": None}
    with pytest.raises(ex.TransportError, match="unsafe file name"):
        ex._download_gguf(_spec(), resolved, "d" * 32)


def test_the_container_sees_a_split_model_and_the_mmproj_beside_it(monkeypatch):
    """The model in a subfolder, the mmproj at the root: mounting only the
    model's folder left the mmproj outside the container."""
    monkeypatch.setattr(ex, "_gpu_available", lambda: False)
    root = Path("/srv/llama-models/unsloth--Qwen4-35B-A3B-GGUF")
    paths = {"gguf": str(root / QWEN4_Q4[0]), "mmproj": str(root / "mmproj-BF16.gguf")}
    cmd = ex._docker_build_cmd(_spec(), "d" * 32, paths)
    assert f"{root}:/models:ro" in cmd
    assert cmd[cmd.index("--model") + 1] == "/models/" + QWEN4_Q4[0]
    assert cmd[cmd.index("--mmproj") + 1] == "/models/mmproj-BF16.gguf"


def test_the_size_check_counts_every_part(monkeypatch):
    """A 33 GB model is not the 22 GB of its first part."""
    from fastapi.testclient import TestClient

    from agent import app as agent_app

    sizes = {f: 0 for f in QWEN4}
    sizes[QWEN4_Q4[0]], sizes[QWEN4_Q4[1]] = 22 * 2**30, 11 * 2**30
    monkeypatch.setattr(agent_app, "_hf_sizes", lambda repo: sizes)
    monkeypatch.setattr(agent_app, "_gpu_vram_mb", lambda: (48 * 1024, 47 * 1024))
    data = TestClient(agent_app.app).get(
        "/model_fit", params={"model": "unsloth/Qwen4-35B-A3B-GGUF:UD-Q4_K_M"},
        headers={"X-Agent-Key": agent_app.AGENT_KEY}).json()
    assert data["weights_mb"] == 33 * 1024


@pytest.mark.parametrize("model", ["org/m:Q4_K_S", "org/m:UD-Q4_K_XL", "org/m"])
def test_model_ids_with_a_quantization_are_valid(model):
    assert ex._validate_model_id(model) == model


@pytest.mark.parametrize("model", ["org/m:", "org/m:Q4 K", "org/m:a:b", "org/m:../x"])
def test_malformed_quantizations_are_refused(model):
    with pytest.raises(ex.TransportError):
        ex._validate_model_id(model)


# ---- Advanced: the overrides reach the command line, and only when set ----

def _llama_cmd(**kw):
    spec = Spec(model="org/m-GGUF", runtime="llama", **kw)
    spec.validate()
    return ex._binary_build_cmd(spec, "d" * 32, {"gguf": "/m/x.gguf"}, "llama-server")


def test_a_deploy_with_no_overrides_looks_exactly_as_before():
    cmd = " ".join(_llama_cmd())
    for flag in ("--cache-type-k", "--parallel", "--top-p", "--repeat-penalty", "--flash-attn"):
        assert flag not in cmd


def test_the_kv_cache_choice_shrinks_both_halves():
    """Only k would leave v in f16 and save half of what the user asked for."""
    cmd = _llama_cmd(kv_cache="q8_0")
    assert cmd[cmd.index("--cache-type-k") + 1] == "q8_0"
    assert cmd[cmd.index("--cache-type-v") + 1] == "q8_0"


def test_threads_and_parallel_go_through():
    cmd = _llama_cmd(threads=12, parallel=4)
    assert cmd[cmd.index("-t") + 1] == "12"
    assert cmd[cmd.index("--parallel") + 1] == "4"


def test_threads_default_to_the_machine_when_unset():
    assert "-t" in _llama_cmd()


def test_gpu_layers_stay_auto_unless_pinned():
    """`auto` is what lets a model bigger than the card run split; a number
    turns that off, so it has to be the user's decision."""
    assert ex._gpu_layers(Spec(model="a/b", runtime="llama")) == "auto"
    assert ex._gpu_layers(Spec(model="a/b", runtime="llama", gpu_layers="20")) == "20"


def test_flash_attention_is_only_asked_for_when_it_was_asked_for():
    assert "--flash-attn" in _llama_cmd(flash_attn=True)
    assert "--flash-attn" not in " ".join(_llama_cmd(flash_attn=False))


@pytest.mark.parametrize("kw,message", [
    ({"kv_cache": "q3_k"}, "KV cache"),
    ({"parallel": 0}, "parallel"),
    ({"threads": 999}, "threads"),
    ({"gpu_layers": "most"}, "GPU layers"),
    ({"top_p": 2}, "top_p"),
])
def test_a_value_that_would_break_the_server_is_refused_here(kw, message):
    with pytest.raises(Exception, match=message):
        _llama_cmd(**kw)


def test_no_flag_we_send_is_unknown_to_the_pinned_llama_server():
    """Same guard as the vLLM one: the list is `--help` of the pinned image."""
    from pathlib import Path
    known = {line.strip() for line
             in (Path(__file__).parent / "flags_llama.txt").read_text().splitlines()
             if line.strip()}
    cmd = _llama_cmd(kv_cache="q8_0", parallel=4, top_p=0.9, repeat_penalty=1.1,
                     threads=8, flash_attn=True, gpu_layers="auto", mtp=True)
    sent = {a for a in cmd if a.startswith("--")}
    assert sent <= known, sent - known


# ---- two deploys of the same model do not race for the file ----

def test_the_second_deploy_waits_instead_of_loading_half_a_file(tmp_path, monkeypatch):
    """Seen on a real GPU: two deploys of the same model started two downloads
    into one folder, and the second tried to load a file that was not there
    yet — "failed to load model ... No such file or directory"."""
    import threading

    monkeypatch.setattr(ex, "DOWNLOAD_WAIT", 5)
    monkeypatch.setattr(ex.time, "sleep", lambda s: None)
    order = []

    def hold(name):
        with ex._one_download_at_a_time(tmp_path, "d" * 32):
            order.append("entrou " + name)
            order.append("saiu " + name)

    first = threading.Thread(target=hold, args=("a",))
    first.start()
    first.join()
    hold("b")

    assert order == ["entrou a", "saiu a", "entrou b", "saiu b"]
    assert not (tmp_path / ".downloading").exists()      # the lock is let go


def test_a_lock_left_by_a_crash_does_not_block_forever(tmp_path, monkeypatch):
    monkeypatch.setattr(ex.time, "sleep", lambda s: None)
    (tmp_path / ".downloading").write_text("")       # nobody is downloading
    os.utime(tmp_path / ".downloading", (1, 1))

    with ex._one_download_at_a_time(tmp_path, "d" * 32):
        pass

    assert not (tmp_path / ".downloading").exists()


def test_a_lock_an_agent_restart_left_is_taken_in_minutes_not_an_hour(tmp_path, monkeypatch):
    """The Mac: a Qwen4 deploy deleted mid-download, the agent restarted to
    kill the download, and its lock stayed. The old rule took a lock as
    abandoned only after an hour; a running download now touches it every
    PROGRESS_EVERY, so a few minutes of no touching says nobody is there."""
    monkeypatch.setattr(ex, "LOGS_DIR", tmp_path / "logs")
    (tmp_path / "logs").mkdir()
    lock = tmp_path / ".downloading"
    lock.write_text("")
    old = ex.time.time() - 10 * 60                     # killed ten minutes ago
    os.utime(lock, (old, old))
    sleeps = []
    monkeypatch.setattr(ex.time, "sleep", sleeps.append)

    with ex._one_download_at_a_time(tmp_path, "d" * 32):
        pass
    assert sleeps == [], "waited for a download that nobody is running"


def test_a_lock_being_touched_is_never_taken(tmp_path, monkeypatch):
    """The other side: a live download, however long, keeps its lock."""
    monkeypatch.setattr(ex, "LOGS_DIR", tmp_path / "logs")
    (tmp_path / "logs").mkdir()
    monkeypatch.setattr(ex, "DOWNLOAD_WAIT", 60)
    lock = tmp_path / ".downloading"
    lock.write_text("")
    monkeypatch.setattr(ex.time, "sleep", lambda s: os.utime(lock))   # the holder's heartbeat
    with pytest.raises(ex.TransportError, match="too long"):
        with ex._one_download_at_a_time(tmp_path, "d" * 32):
            pass
    assert lock.exists()


# ---- a deploy stopped while it downloads never starts ----

def _start_without_running(monkeypatch, tmp_path, download):
    """start() with everything after the download recorded instead of run."""
    launched = []
    monkeypatch.setattr(ex, "LOGS_DIR", tmp_path / "logs")
    monkeypatch.setattr(ex, "resolve_model", lambda spec: {
        "model": "o/m", "gguf": "m.gguf", "gguf_parts": ["m.gguf"], "mmproj": None,
        "vision": False})
    monkeypatch.setattr(ex, "_download_gguf", download)
    monkeypatch.setattr(ex, "_runtime_strategy", lambda: "cpu")
    monkeypatch.setattr(ex, "_gpu_available", lambda: False)
    monkeypatch.setattr(ex, "_ensure_binary", lambda: "llama-server")
    monkeypatch.setattr(ex, "_binary_stop", lambda deploy_id: None)
    monkeypatch.setattr(ex, "_docker_stop", lambda deploy_id: None)

    class _Launched(Exception):
        pass

    def popen(cmd, **kw):
        launched.append(cmd)
        raise _Launched()

    monkeypatch.setattr(ex.subprocess, "Popen", popen)
    return launched, _Launched


def test_a_deploy_deleted_while_downloading_launches_nothing(tmp_path, monkeypatch):
    """The Mac: Qwen4 deleted mid-download. The download thread cannot be
    interrupted; when it finished, start() launched a server for a deploy
    that no longer existed, holding the port and 33 GB of memory."""
    deploy_id = "d" * 32

    def download(spec, resolved, did):
        ex.stop(did)                       # the user deletes it meanwhile
        return {"gguf": "/m/m.gguf"}

    launched, _ = _start_without_running(monkeypatch, tmp_path, download)
    with pytest.raises(ex.TransportError, match="stopped while downloading"):
        ex.start(_spec(), deploy_id)
    assert launched == []
    assert "not starting it" in ex._log_file(deploy_id).read_text()


def test_a_deploy_that_was_not_deleted_still_starts(tmp_path, monkeypatch):
    launched, started = _start_without_running(
        monkeypatch, tmp_path, lambda spec, resolved, did: {"gguf": "/m/m.gguf"})
    with pytest.raises(started):
        ex.start(_spec(), "d" * 32)
    assert len(launched) == 1


def test_a_redeploy_mid_download_starts_only_the_new_one(tmp_path, monkeypatch):
    """A redeploy stops first: the older start, still downloading, gives way."""
    import threading

    deploy_id = "d" * 32
    release, downloading = threading.Event(), threading.Event()
    calls = []

    def download(spec, resolved, did):
        calls.append(did)
        if len(calls) == 1:                # the first start: a long download
            downloading.set()
            release.wait(5)
        return {"gguf": "/m/m.gguf"}

    launched, started = _start_without_running(monkeypatch, tmp_path, download)
    outcome = {}

    def first():
        try:
            ex.start(_spec(), deploy_id)
        except Exception as e:  # noqa: BLE001
            outcome["first"] = e

    t = threading.Thread(target=first)
    t.start()
    downloading.wait(5)
    ex.stop(deploy_id)                     # the redeploy, as agent/app.py does it
    with pytest.raises(started):
        ex.start(_spec(), deploy_id)       # the new start launches
    release.set()
    t.join(5)
    assert isinstance(outcome["first"], ex.TransportError)
    assert len(launched) == 1


def test_starting_a_deploy_again_launches_it_again(tmp_path, monkeypatch):
    """A start that finished leaves its claim behind; the next start of the
    same deploy has to take it over, not be refused as stopped."""
    launched, started = _start_without_running(
        monkeypatch, tmp_path, lambda spec, resolved, did: {"gguf": "/m/m.gguf"})
    for _ in range(2):
        with pytest.raises(started):
            ex.start(_spec(), "d" * 32)
    assert len(launched) == 2


def test_progress_never_says_more_than_the_file(tmp_path, monkeypatch):
    """A partial file of another part, left by an earlier attempt, sits in the
    same folder and is counted with this one."""
    import time as real_time

    monkeypatch.setattr(ex, "MODELS_DIR", tmp_path / "models")
    monkeypatch.setattr(ex, "LOGS_DIR", tmp_path / "logs")
    monkeypatch.setattr(ex, "PROGRESS_EVERY", 0.05)
    deploy_id = "d" * 32
    cache = tmp_path / "models" / "o--m" / ".cache" / "huggingface" / "download"
    cache.mkdir(parents=True)
    (cache / "other-part.etag.incomplete").write_bytes(b"\0" * 8 * 1024 * 1024)

    def download(repo_id, filename, token, local_dir):
        real_time.sleep(0.3)
        target = Path(local_dir) / filename
        target.write_bytes(b"GGUF" + b"\0" * (2 * 1024 * 1024 - 4))
        return str(target)

    monkeypatch.setattr(ex, "hf_hub_download", download)
    resolved = {"model": "o/m", "gguf": "m.gguf", "gguf_parts": ["m.gguf"],
                "sizes": {"m.gguf": 2 * 1024 * 1024}, "mmproj": None}
    ex._download_gguf(_spec(), resolved, deploy_id)
    progress = [l.strip() for l in ex._log_file(deploy_id).read_text().splitlines()
                if l.strip().startswith("m.gguf:")]
    assert progress and all(l == "m.gguf: 2 MB of 2 MB" for l in progress), progress


def test_a_resumed_download_counts_what_was_already_there(tmp_path, monkeypatch):
    """The hub continues a partial file; "0 MB" for a download half done
    would read as one that started over."""
    import time as real_time

    monkeypatch.setattr(ex, "MODELS_DIR", tmp_path / "models")
    monkeypatch.setattr(ex, "LOGS_DIR", tmp_path / "logs")
    monkeypatch.setattr(ex, "PROGRESS_EVERY", 0.05)
    deploy_id = "d" * 32
    local = tmp_path / "models" / "o--m"
    partial = local / ".cache" / "huggingface" / "download" / "abc.etag.incomplete"
    partial.parent.mkdir(parents=True)
    partial.write_bytes(b"GGUF" + b"\0" * (4 * 1024 * 1024 - 4))   # 4 MB from before

    def resume(repo_id, filename, token, local_dir):
        with open(partial, "ab") as f:
            for _ in range(4):
                f.write(b"\0" * 512 * 1024)
                f.flush()
                real_time.sleep(0.1)
        target = Path(local_dir) / filename
        partial.replace(target)
        return str(target)

    monkeypatch.setattr(ex, "hf_hub_download", resume)
    resolved = {"model": "o/m", "gguf": "m.gguf", "gguf_parts": ["m.gguf"],
                "sizes": {"m.gguf": 6 * 1024 * 1024}, "mmproj": None}
    ex._download_gguf(_spec(), resolved, deploy_id)
    progress = [l.strip() for l in ex._log_file(deploy_id).read_text().splitlines()
                if l.strip().startswith("m.gguf:")]
    assert progress and int(progress[0].split(": ")[1].split(" MB")[0]) >= 4, progress
