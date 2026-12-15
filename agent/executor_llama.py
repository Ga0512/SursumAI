from __future__ import annotations

import hashlib
import functools
import contextlib
import json
import os
import platform
import re
import signal
import subprocess
import sys
import tarfile
import threading
import time
import urllib.request
import zipfile
from pathlib import Path

from huggingface_hub import HfApi, hf_hub_download
from huggingface_hub.errors import RepositoryNotFoundError

from agent import mtp
from core import ports
from core import keys
from core.spec import Spec

# Runtime strategy: NVIDIA GPU -> docker image (CUDA); otherwise -> native binary
# (Metal on macOS, CPU elsewhere). This is a product decision: the official
# llama.cpp releases ship no CUDA build for Linux, so docker is the only way to
# get CUDA without compiling from source; on machines without an NVIDIA GPU the
# tiny native binary is faster to bring up than a multi-GB docker image.
IMAGE = "ghcr.io/ggml-org/llama.cpp:server"            # CPU-only build
# The plain :server image has no CUDA in it: given --gpus all and -ngl it logs
# "no usable GPU found" and runs every layer on the CPU. That is what the
# NVIDIA + Docker path shipped with, so an RTX card sat at 0 MiB.
IMAGE_CUDA = "ghcr.io/ggml-org/llama.cpp:server-cuda"


def _cache_ram_mib() -> int:
    """Cap llama-server's host-RAM prompt cache.

    Its default is 8192 MiB, which is more than a stock WSL has in total: under
    steady traffic the cache fills, the server passes 5 GB of RSS and the OOM
    killer takes it mid-request — even with every layer on the GPU. An eighth
    of the machine keeps the prefix reuse that makes multi-turn chat fast
    without betting the process on it.
    """
    try:
        total = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") // (1024 * 1024)
    except (ValueError, OSError, AttributeError):
        return 512
    return max(256, min(2048, total // 8))


def _image(spec: Spec | None = None) -> str:
    """The llama.cpp image that can actually use this machine's GPU."""
    wants_gpu = spec is None or bool(spec.gpus)
    return IMAGE_CUDA if wants_gpu and _gpu_available() else IMAGE
CONTAINER_KEY = "/run/sursumai/api.key"  # where the key file is mounted
LOGS_DIR = Path(__file__).resolve().parent.parent / "sursumai-logs"
MODELS_DIR = Path(__file__).resolve().parent.parent / "llama-models"

DOWNLOAD_WAIT = float(os.environ.get("SURSUMAI_DOWNLOAD_WAIT", 4 * 3600))
"""How long to wait for another deploy that is downloading the same model
(while that download is alive: the central's own ceiling, MAX_PROVISION)."""


def _lock_stale_after() -> float:
    """A download lock not touched for this long belongs to nobody."""
    return max(8 * PROGRESS_EVERY, 120.0)
BIN_DIR = Path(__file__).resolve().parent.parent / "llama-bin"
# pinned llama.cpp release (security: no silent upgrade). b12977 is the build
# of llama.cpp v1.1.1, the first that loads Qwen4 (architecture `qwen4exp`).
BIN_VERSION = "b12977"
# The official llama.cpp releases ship no CUDA build for Linux. The
# PrismML fork (the Bonsai model vendor) publishes pinned CUDA builds for
# Linux (CUDA 12.4/12.8) that also support the 1-bit Q1_0 GGUF format.
BIN_CUDA_REPO = "PrismML-Eng/llama.cpp"
BIN_CUDA_TAG = "prism-b9570-0ad1dab"
BIN_CUDA_ASSET = "llama-prism-b9570-0ad1dab-bin-linux-cuda-12.8-x64.tar.gz"
BIN_REPO = "ggml-org/llama.cpp"
BIN_API = f"https://api.github.com/repos/{BIN_REPO}/releases/tags/{BIN_VERSION}"
DEFAULT_QUANTS = ["Q4_K_M", "Q5_K_M", "Q6_K", "Q8_0", "Q4_0", "Q1_0"]

MODEL_ID_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(:[A-Za-z0-9_.-]+)?$")


class TransportError(Exception):
    pass


def deploy_port(deploy_id: str, spec: Spec | None = None) -> int:
    """The port this deploy listens on.

    The central allocates it and puts it in the spec. The hash fallback is
    only for deploys created before allocation existed — see core.ports.
    """
    if spec is not None and spec.port:
        return spec.port
    return ports.legacy_port(deploy_id)


def endpoint(deploy_id: str, spec: Spec | None = None) -> str:
    return f"http://localhost:{deploy_port(deploy_id, spec)}/v1"


def _log_file(deploy_id: str) -> Path:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    return LOGS_DIR / f"{deploy_id[:12]}.log"


def _log(deploy_id: str, line: str) -> None:
    with open(_log_file(deploy_id), "a") as f:
        f.write(line.rstrip() + "\n")


@functools.lru_cache(maxsize=1)
def _gpu_available() -> bool:
    """Is there an NVIDIA GPU? Asked once per process: one deploy asks it from
    the preflight, the image choice and the command line, and nvidia-smi can
    take seconds to answer (or the full timeout when it hangs). A GPU does not
    appear mid-run; restarting the agent picks up a newly installed driver."""
    try:
        result = subprocess.run(["nvidia-smi"], capture_output=True, timeout=10)
        return result.returncode == 0
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return False


def _docker_here() -> bool:
    try:
        _docker_info()
        return True
    except TransportError:
        return False


def _runtime_strategy() -> str:
    """docker when an NVIDIA GPU and Docker are both present; CUDA when an
    NVIDIA GPU is present, Docker is missing and libcuda is loadable; Vulkan
    when an NVIDIA GPU is present but neither Docker nor libcuda exist and a
    Vulkan ICD is installed; CPU otherwise."""
    if not _gpu_available():
        return "binary"
    if _docker_here():
        return "docker"
    if _cuda_available():
        return "cuda"
    if platform.system() == "Linux" and _vulkan_loader():
        return "vulkan"
    return "binary-cpu-fallback"


def _cuda_available() -> bool:
    """True when libcuda is reachable: the NVIDIA driver (incl. WSL) exposes
    libcuda.so.1, which is all a CUDA build needs at runtime. No toolkit
    required. Without it the CUDA binary would fail at startup."""
    import ctypes.util

    return ctypes.util.find_library("cuda") is not None


def _vulkan_loader() -> bool:
    """True when a Vulkan runtime is really reachable: libvulkan is loadable
    AND at least one ICD file exists. Without an ICD the GPU can't be used,
    so we must not claim Vulkan is available (the binary would fail at runtime)."""
    import ctypes.util

    if not ctypes.util.find_library("vulkan"):
        return False
    icd_dir = Path("/usr/share/vulkan/icd.d")
    try:
        if not icd_dir.is_dir():
            return False
        if not any(icd_dir.glob("*.json")):
            return False
    except OSError:
        return False
    return True


# ---- docker helpers ----

def _docker_info() -> None:
    try:
        result = subprocess.run(["docker", "info"], capture_output=True, timeout=15)
    except subprocess.TimeoutExpired:
        raise TransportError("Docker is not running or not installed") from None
    except FileNotFoundError:
        raise TransportError("Docker is not installed") from None
    if result.returncode != 0:
        raise TransportError("Docker is not running or not installed")


def _image_present(image: str | None = None) -> bool:
    try:
        result = subprocess.run(["docker", "image", "inspect", image or _image()],
                                capture_output=True, timeout=15)
        return result.returncode == 0
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return False


def _stream_logs(log_path: Path, cmd: list[str],
                 env: dict[str, str] | None = None) -> None:
    with open(log_path, "ab") as f:
        subprocess.run(cmd, stdout=f, stderr=subprocess.STDOUT, env=env)


def _follow_logs(deploy_id: str) -> None:
    log_path = _log_file(deploy_id)
    name = f"deploy-{deploy_id[:12]}"
    with open(log_path, "ab") as f:
        subprocess.Popen(
            ["docker", "logs", "-f", name],
            stdout=f, stderr=subprocess.STDOUT,
            start_new_session=True,
        )


def _docker_name(deploy_id: str) -> str:
    return f"deploy-{deploy_id[:12]}"


def _docker_is_running(deploy_id: str) -> bool:
    try:
        result = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Running}}", _docker_name(deploy_id)],
            capture_output=True, timeout=10,
        )
        return result.returncode == 0 and result.stdout.strip() == b"true"
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return False


def _docker_stop(deploy_id: str) -> None:
    try:
        subprocess.run(["docker", "rm", "-f", _docker_name(deploy_id)], capture_output=True, timeout=10)
    except (subprocess.TimeoutExpired, FileNotFoundError):
        pass


# ---- native binary helpers ----

def _platform_key() -> str:
    system = platform.system()
    machine = platform.machine().lower()
    arch = "arm64" if machine in ("arm64", "aarch64") else "x64"
    if system == "Darwin":
        return f"macos-{arch}"
    if system == "Linux":
        if _runtime_strategy() == "cuda":
            return "ubuntu-cuda-x64"
        if _runtime_strategy() == "vulkan":
            return f"ubuntu-vulkan-{arch}"
        return f"ubuntu-{arch}"
    if system == "Windows":
        return f"win-cpu-{arch}"
    raise TransportError(f"unsupported platform: {system} {machine}")


def _bin_version() -> str:
    return BIN_CUDA_TAG if _runtime_strategy() == "cuda" else BIN_VERSION


def _bin_repo() -> str:
    """The official llama.cpp releases ship no CUDA build for Linux; the
    PrismML fork (the Bonsai model vendor) publishes pinned CUDA builds for
    Linux. Falls back to the official repo for every other strategy."""
    if _runtime_strategy() == "cuda":
        return BIN_CUDA_REPO
    return BIN_REPO


def _asset_name() -> str:
    key = _platform_key()
    if key == "ubuntu-cuda-x64":
        return BIN_CUDA_ASSET
    if key.startswith("win-"):
        return f"llama-{_bin_version()}-bin-{key}.zip"
    return f"llama-{_bin_version()}-bin-{key}.tar.gz"


def _release_sha256() -> str:
    """Fetch the official sha256 digest for the pinned asset from the GitHub API."""
    repo = _bin_repo()
    try:
        with urllib.request.urlopen(
            f"https://api.github.com/repos/{repo}/releases/tags/{_bin_version()}", timeout=30
        ) as resp:
            data = json.load(resp)
    except Exception as e:
        raise TransportError(f"could not reach llama.cpp releases: {e}") from None
    wanted = _asset_name()
    for asset in data.get("assets", []):
        if asset.get("name") == wanted:
            digest = asset.get("digest", "")
            if digest.startswith("sha256:"):
                return digest.split(":", 1)[1]
    raise TransportError(f"release {_bin_version()} has no asset {wanted!r}")


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _binary_path() -> Path:
    key = _platform_key()
    if key == "ubuntu-cuda-x64":
        return BIN_DIR / "llama-prism-b9570-0ad1dab" / "llama-server"
    dirname = f"llama-{_bin_version()}-bin-{key}"
    if key.startswith("win-"):
        return BIN_DIR / dirname / "llama-server.exe"
    return BIN_DIR / dirname / f"llama-{_bin_version()}" / "llama-server"


def _ensure_binary() -> str:
    """Download, verify (sha256) and extract the pinned llama.cpp binary. Returns path."""
    BIN_DIR.mkdir(parents=True, exist_ok=True)
    exe = _binary_path()
    if exe.exists():
        return str(exe)

    asset = _asset_name()
    archive = BIN_DIR / asset
    repo = _bin_repo()
    url = f"https://github.com/{repo}/releases/download/{_bin_version()}/{asset}"
    expected = _release_sha256()

    if archive.exists():
        if _sha256(archive) == expected:
            pass
        else:
            archive.unlink()

    if not archive.exists():
        try:
            urllib.request.urlretrieve(url, archive)
        except Exception as e:
            raise TransportError(f"failed to download llama.cpp binary: {e}") from None

    actual = _sha256(archive)
    if actual != expected:
        archive.unlink()
        raise TransportError(
            f"checksum mismatch for llama.cpp binary (got {actual[:12]}…, expected {expected[:12]}…) — refusing to run"
        )

    if _platform_key() == "ubuntu-cuda-x64":
        dirname = BIN_DIR  # the PrismML tarball already contains llama-prism-b9570-0ad1dab/
    else:
        dirname = BIN_DIR / f"llama-{_bin_version()}-bin-{_platform_key()}"
    dirname.mkdir(parents=True, exist_ok=True)
    if str(archive).endswith(".zip"):
        with zipfile.ZipFile(archive) as zf:
            zf.extractall(dirname)
    else:
        with tarfile.open(archive, "r:gz") as tf:
            tf.extractall(dirname)

    if not exe.exists():
        raise TransportError(f"llama-server not found after extracting {asset}")
    os.chmod(exe, 0o755)
    return str(exe)


def _key_file(deploy_id: str) -> Path:
    """Where this deploy's API key lives while it is running.

    llama-server reads it with --api-key-file, so the secret never appears in
    a command line (readable by any local user via /proc) nor in the deploy log
    (which users are told to open, and paste, when something fails).
    """
    return keys.KEY_DIR / "deploys" / f"{deploy_id}.key"


def _write_key_file(deploy_id: str, api_key: str) -> str:
    path = _key_file(deploy_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        # one key per line; the server ignores lines starting with '#'
        os.write(fd, (api_key + "\n").encode())
    finally:
        os.close(fd)
    return str(path)


def _remove_key_file(deploy_id: str) -> None:
    try:
        _key_file(deploy_id).unlink()
    except OSError:
        pass


def _pid_file(deploy_id: str) -> Path:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    return LOGS_DIR / f"{deploy_id[:12]}.pid"


def _binary_find(deploy_id: str) -> list[int]:
    """Every llama-server serving this deploy, found by its command line.

    The pid file is the normal way, and it lost track: a redeploy started a
    new server without stopping the old one and overwrote the file, so the
    old process stayed on the port, invisible -- the deploy read `failed`
    while it answered requests, and the next redeploy was refused for its
    own port as "something outside SursumAI". The --api-key-file path names
    the deploy in full, so a match is this deploy's server and nothing else.
    """
    if sys.platform == "win32":
        return []
    signature = str(_key_file(deploy_id))
    try:
        # -A and -o args mean the same on macOS and Linux (-e does not: on
        # macOS it prints the environment); -ww so a long command line is not
        # cut before the signature
        out = subprocess.run(["ps", "-A", "-ww", "-o", "pid=", "-o", "args="],
                             capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    found = []
    for line in out.splitlines():
        pid, _, command = line.strip().partition(" ")
        if signature in command and "llama-server" in command:
            try:
                found.append(int(pid))
            except ValueError:
                continue
    return found


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ProcessLookupError):
        return False


def _pid_from_file(deploy_id: str) -> int | None:
    try:
        return int(_pid_file(deploy_id).read_text().strip())
    except (ValueError, OSError):
        return None


def _binary_is_running(deploy_id: str) -> bool:
    pid = _pid_from_file(deploy_id)
    if pid is not None and _alive(pid):
        return True
    found = _binary_find(deploy_id)
    if found:
        # adopt it: from here on status, stop and redeploy see it again
        _pid_file(deploy_id).write_text(str(found[0]))
        return True
    return False


def _binary_stop(deploy_id: str) -> None:
    pids = set(_binary_find(deploy_id))
    pid = _pid_from_file(deploy_id)
    if pid is not None:
        pids.add(pid)
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except (OSError, ProcessLookupError):
            continue
    for pid in pids:
        for _ in range(20):
            if not _alive(pid):
                break
            time.sleep(0.1)
        else:
            try:
                os.kill(pid, signal.SIGKILL)
            except (OSError, ProcessLookupError):
                pass
    try:
        _pid_file(deploy_id).unlink()
    except OSError:
        pass


# ---- HF resolution ----

def _validate_model_id(model: str) -> str:
    if not MODEL_ID_RE.match(model):
        raise TransportError(
            f"invalid model id '{model}': expected 'org/name' or 'org/name:QUANT' "
            "(letters, digits, '-', '_', '.')"
        )
    return model


def split_quant(model: str) -> tuple[str, str | None]:
    """`org/name:Q4_K_S` -> ("org/name", "Q4_K_S"), the way llama.cpp's own
    `-hf` names a file inside a repo. No suffix: we pick (DEFAULT_QUANTS)."""
    repo, _, quant = model.partition(":")
    return repo, (quant or None)


_SPLIT_RE = re.compile(r"-(\d{5})-of-(\d{5})\.gguf$", re.I)


# small models published next to the real one for speculative decoding: they
# guess tokens for it and are useless alone (ggml-org/gpt-oss-120b-GGUF ships
# eagle3-*, unsloth's DeepSeek and Inkling repos dspark-*, Qwen4 dflash-*)
_DRAFTS = ("mtp", "eagle", "eagle3", "dspark", "dflash", "draft")


def _is_auxiliary(filename: str) -> bool:
    """GGUF files in a model repo that are not a model on their own: the
    vision encoder (mmproj), the multi-token-prediction heads (MTP) and the
    draft models for speculative decoding.

    An MTP head is a small GGUF named like the model, with the same
    quantization suffixes. Before this was checked, a repo whose real model is
    split into parts (unsloth/Qwen4-35B-A3B-GGUF) offered only its 1.5 GB MTP
    heads as quantizations, and the deploy died loading one. A draft model is
    the same trap: in ggml-org/gpt-oss-120b-GGUF the 1 GB eagle3 files were the
    only ones with a quantization name the agent knew."""
    low = filename.lower()
    folders, name = low.split("/")[:-1], low.rsplit("/", 1)[-1]
    return ("mmproj" in low or any(d in folders for d in _DRAFTS)
            or name.startswith(tuple(d + "-" for d in _DRAFTS)))


def gguf_quant(filename: str) -> str | None:
    """The quantization a GGUF file name ends with: `Qwen3.6-27B-UD-Q4_K_XL.gguf`
    -> "UD-Q4_K_XL". A part of a split model counts as the model it belongs to:
    `UD-Q4_K_M/Qwen4-35B-A3B-UD-Q4_K_M-00001-of-00002.gguf` -> "UD-Q4_K_M"."""
    name = filename.rsplit("/", 1)[-1]
    stem = _SPLIT_RE.sub("", name)
    if stem == name:
        stem = name[:-len(".gguf")]
    # MXFP4 is how gpt-oss is published; TQ1_0/TQ2_0 are ternary quants
    m = re.search(r"((?:UD-)?(?:MXFP4(?:_MOE)?|[IT]?Q\d[A-Z0-9_]*|BF16|F16|F32))$", stem, re.I)
    return m.group(1) if m else None


def gguf_sets(filenames: list[str]) -> list[list[str]]:
    """Every loadable model in a repo, as the files it takes, in repo order.

    A single file is `[file]`. A split model is all of its parts in order:
    llama-server is given the first and finds the others next to it, so every
    part has to be downloaded into the same folder. Big models are published
    this way (anything past ~50 GB has to be), and unsloth splits even a
    33 GB Q4 — refusing split files left those repos with nothing to deploy.
    A split with a part missing does not load, so it is not offered."""
    order: list[tuple] = []
    parts: dict[tuple, dict[int, str]] = {}
    for f in filenames:
        if not f.lower().endswith(".gguf") or _is_auxiliary(f):
            continue
        m = _SPLIT_RE.search(f)
        key = ("single", f) if m is None else ("split", f[:m.start()], int(m.group(2)))
        if key not in parts:
            order.append(key)
            parts[key] = {}
        parts[key][int(m.group(1)) if m else 1] = f
    sets = []
    for key in order:
        total = key[2] if key[0] == "split" else 1
        if total >= 1 and sorted(parts[key]) == list(range(1, total + 1)):
            sets.append([parts[key][i] for i in range(1, total + 1)])
    return sets


def _pick_gguf(filenames: list[str], quant: str | None = None) -> list[str] | None:
    """The files of the model to run (see gguf_sets), or None."""
    sets = gguf_sets(filenames)
    if not sets:
        return None
    if quant:
        chosen = [s for s in sets if (gguf_quant(s[0]) or "").lower() == quant.lower()]
        return min(chosen, key=lambda s: len(s[0])) if chosen else None
    for q in DEFAULT_QUANTS:
        for s in sets:
            if q in s[0]:
                return s
    return sets[0]


def _pick_mmproj(filenames: list[str]) -> str | None:
    for f in filenames:
        if f.lower().endswith(".gguf") and "mmproj" in f.lower():
            return f
    return None


def resolve_model(spec: Spec) -> dict:
    """Inspect the HF repo and return GGUF + optional mmproj (vision encoder)."""
    model, quant = split_quant(_validate_model_id(spec.model))
    api = HfApi(token=spec.hf_token or None)
    try:
        # files_metadata: the sizes, so the download can say "of 22.0 GB"
        info = api.model_info(model, files_metadata=True)
    except RepositoryNotFoundError:
        raise TransportError(f"model '{model}' not found on Hugging Face")
    except Exception as e:
        raise TransportError(f"could not reach Hugging Face: {e}") from None
    files = [s.rfilename for s in info.siblings]
    parts = _pick_gguf(files, quant)
    mmproj = _pick_mmproj(files)
    if parts is None and quant:
        have = sorted({q for s in gguf_sets(files) for q in [gguf_quant(s[0])] if q})
        raise TransportError(
            f"'{model}' has no {quant} file" + (f" — it has {', '.join(have)}" if have else ""))
    if parts is None:
        raise TransportError(
            f"no GGUF file found in '{model}' — llama runtime needs a GGUF (quantized) repo"
        )
    return {
        "model": model,
        "gguf": parts[0],          # what llama-server is given
        "gguf_parts": parts,       # what has to be downloaded, next to each other
        "sizes": {s.rfilename: getattr(s, "size", None) for s in info.siblings},
        "mmproj": mmproj,
        "vision": mmproj is not None,
        "revision": info.sha,
    }


def preflight(spec: Spec) -> list[dict]:
    """Return structured checks. Never raises: each check is a dict with ok/name/detail."""
    checks: list[dict] = []
    strategy = _runtime_strategy()
    gpu = _gpu_available()

    if strategy == "docker":
        checks.append({
            "name": "strategy", "ok": True,
            "detail": "running via Docker (NVIDIA GPU detected — best performance)",
        })
    elif strategy == "cuda":
        if _cuda_available():
            checks.append({
                "name": "strategy", "ok": True,
                "detail": "running via native llama.cpp binary using GPU (CUDA) — Docker not available",
            })
        else:
            checks.append({
                "name": "strategy", "ok": False,
                "detail": "GPU detected but libcuda is not reachable. Install the NVIDIA driver or enable Docker.",
            })
    elif strategy == "vulkan":
        if _vulkan_loader():
            checks.append({
                "name": "strategy", "ok": True,
                "detail": "running via native llama.cpp binary using GPU (Vulkan) — Docker not available",
            })
        else:
            checks.append({
                "name": "strategy", "ok": False,
                "detail": "GPU detected but the Vulkan runtime is missing (no libvulkan1 or no Vulkan ICD). "
                "Install the Vulkan loader (e.g. 'sudo apt install libvulkan1' + your vendor's ICD) or enable Docker.",
            })
    else:
        detail = "running via native llama.cpp binary (CPU)"
        if gpu:
            detail += " — NVIDIA GPU detected but neither Docker nor a Vulkan runtime is available, so the GPU can't be used. Install Docker or upgrade the NVIDIA WSL driver to unlock it."
        checks.append({"name": "strategy", "ok": True, "detail": detail})

    if strategy == "docker":
        try:
            _docker_info()
            checks.append({"name": "docker", "ok": True, "detail": "Docker available"})
        except TransportError as e:
            checks.append({"name": "docker", "ok": False, "detail": str(e)})

        image = _image(spec)
        if _image_present(image):
            checks.append({"name": "image", "ok": True, "detail": f"image cached ({image})"})
        else:
            checks.append({"name": "image", "ok": True, "detail": f"image will be pulled ({image})"})
    else:
        try:
            exe = _ensure_binary()
            checks.append({
                "name": "binary", "ok": True,
                "detail": f"llama.cpp {BIN_VERSION} ({_platform_key()}) ready: {Path(exe).name}",
            })
        except TransportError as e:
            checks.append({"name": "binary", "ok": False, "detail": str(e)})

    try:
        resolved = resolve_model(spec)
        checks.append({"name": "model", "ok": True, "detail": f"{resolved['model']} found on HF"})
        n_parts = len(resolved["gguf_parts"])
        checks.append({
            "name": "gguf", "ok": True,
            "detail": f"{resolved['gguf']}" + (f" ({n_parts} parts)" if n_parts > 1 else "")
                      + (f" + mmproj {resolved['mmproj']} (VLM)" if resolved["vision"] else " (LLM)"),
        })
        checks.append({"name": "vision", "ok": True, "detail": "VLM — mmproj detected" if resolved["vision"] else "LLM only"})
        if spec.mtp:
            checks.append(_mtp_preflight(spec, resolved, strategy))
    except TransportError as e:
        checks.append({"name": "model", "ok": False, "detail": str(e)})
        checks.append({"name": "gguf", "ok": False, "detail": "n/a"})
        checks.append({"name": "vision", "ok": False, "detail": "n/a"})
    return checks


# ---- GGUF download ----

@contextlib.contextmanager
def _one_download_at_a_time(local_dir: Path, deploy_id: str):
    """Hold the folder while downloading, and make anyone else wait.

    Two deploys of the same model start two downloads into the same folder, and
    the second one tried to load a file the first had not finished writing:
    "failed to load model ... No such file or directory", on a real GPU, with
    nothing wrong except the timing."""
    lock = local_dir / ".downloading"
    waited = 0.0
    while True:
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(fd)
            break
        except FileExistsError:
            if waited == 0:
                _log(deploy_id, "=== waiting for another deploy to finish downloading ===")
            elif waited % 60 == 0:
                # the central gives up on a deploy whose log stops moving; a
                # waiter has nothing of its own to say, so it says that
                _log(deploy_id, "    still waiting for the other download")
            if waited > DOWNLOAD_WAIT:
                raise TransportError(
                    "another deploy has been downloading this model for too long") from None
            # a crash or an agent restart leaves the file behind. A running
            # download touches it every PROGRESS_EVERY (_download_progress),
            # so one that has not moved for a few of those is nobody's — the
            # old rule (an hour) left a deploy waiting an hour for a download
            # an agent restart had killed
            with contextlib.suppress(FileNotFoundError):
                if time.time() - lock.stat().st_mtime > _lock_stale_after():
                    lock.unlink(missing_ok=True)
                    continue
            time.sleep(5)
            waited += 5
    try:
        yield
    finally:
        lock.unlink(missing_ok=True)


PROGRESS_EVERY = float(os.environ.get("SURSUMAI_PROGRESS_EVERY", 15))
"""Seconds between progress lines in the deploy log while a GGUF downloads."""


def _dir_bytes(folder: Path, partials: bool = True) -> int:
    """Bytes under the folder. partials=False leaves out huggingface_hub's
    own folder (.cache), where the file being downloaded is kept."""
    total = 0
    for base, dirs, files in os.walk(folder):
        if not partials:
            dirs[:] = [d for d in dirs if d != ".cache"]
        for name in files:
            try:
                total += os.stat(os.path.join(base, name)).st_size
            except OSError:
                pass        # moved from .incomplete to its place in between
    return total


@contextlib.contextmanager
def _download_progress(deploy_id: str, local_dir: Path, filename: str, total: int | None):
    """Write how far a download has got into the deploy log, while it runs.

    hf_hub_download writes nothing there, and the central gives up on a deploy
    whose log stops moving for 15 minutes (STALL_TIMEOUT). The first part of
    Qwen4-35B-A3B UD-Q4_K_M is 22 GB: on a Mac it was failed as "did not start
    in time" in the middle of the download — which went on, unseen. Counted as
    bytes under the model folder, so it does not depend on where
    huggingface_hub keeps the partial file. A download that resumes (the hub
    continues a partial file) counts what was already there: the start leaves
    the partial files out.

    It also touches the download lock, which is how a waiter tells a running
    download from one an agent restart left behind (_lock_stale_after)."""
    stop = threading.Event()
    start = _dir_bytes(local_dir, partials=False)
    name = filename.rsplit("/", 1)[-1]

    def human(n: int) -> str:
        return f"{n / 2**30:.1f} GB" if n >= 2**30 else f"{n / 2**20:.0f} MB"

    of = f" of {human(total)}" if total else ""

    def report():
        done = 0
        while not stop.wait(PROGRESS_EVERY):
            # never backwards: a walk that lands while the partial file is
            # being moved into place sees it in neither folder
            done = max(done, _dir_bytes(local_dir) - start)
            if total:
                # partial files of other parts, left by an earlier attempt,
                # are counted too: never say more than the file is
                done = min(done, total)
            _log(deploy_id, f"    {name}: {human(done)}{of}")
            with contextlib.suppress(OSError):
                os.utime(local_dir / ".downloading")

    thread = threading.Thread(target=report, daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=5)


def _download_gguf(spec: Spec, resolved: dict, deploy_id: str) -> dict[str, str]:
    """Download GGUF (+ mmproj) into a per-model dir, verifying GGUF magic bytes."""
    model = resolved["model"]
    safe_repo = model.replace("/", "--")
    local_dir = MODELS_DIR / safe_repo
    local_dir.mkdir(parents=True, exist_ok=True)
    sizes = resolved.get("sizes") or {}

    def _fetch(filename: str) -> str:
        if (not filename or not re.fullmatch(r"[A-Za-z0-9._/-]+", filename)
                or filename.startswith("/") or ".." in filename.split("/")):
            raise TransportError(f"unsafe file name rejected: {filename!r}")
        # hf_hub_download keeps the repo's folders under local_dir, which is
        # what puts the parts of a split model next to each other
        target = local_dir / filename
        if target.exists() and _is_gguf(target):
            _log(deploy_id, f"=== {filename} already downloaded ===")
            return str(target)
        _log(deploy_id, f"=== downloading {model}/{filename} ===")
        try:
            with _download_progress(deploy_id, local_dir, filename, sizes.get(filename)):
                path = hf_hub_download(
                    repo_id=model, filename=filename,
                    token=spec.hf_token or None, local_dir=str(local_dir),
                )
        except Exception as e:
            raise TransportError(f"download failed for {filename}: {e}") from None
        target = Path(path)
        if not _is_gguf(target):
            raise TransportError(f"downloaded file is not a valid GGUF: {filename}")
        return str(target)

    with _one_download_at_a_time(local_dir, deploy_id):
        parts = resolved.get("gguf_parts") or [resolved["gguf"]]
        fetched = [_fetch(f) for f in parts]
        paths = {"gguf": fetched[0]}
        if resolved["mmproj"]:
            paths["mmproj"] = _fetch(resolved["mmproj"])
    return paths


def _is_gguf(path: Path) -> bool:
    try:
        with open(path, "rb") as f:
            return f.read(4) == b"GGUF"
    except OSError:
        return False


# ---- commands ----

def _advanced_args(spec: Spec) -> list[str]:
    """The Advanced overrides, as llama.cpp flags. Empty when nothing was set,
    which is how nearly every deploy runs."""
    args: list[str] = []
    if spec.kv_cache:
        # both halves of the cache, so 32k of context fits where 16k did
        args += ["--cache-type-k", spec.kv_cache, "--cache-type-v", spec.kv_cache]
    if spec.parallel:
        args += ["--parallel", str(spec.parallel)]
    if spec.top_p is not None:
        args += ["--top-p", str(spec.top_p)]
    if spec.repeat_penalty is not None:
        args += ["--repeat-penalty", str(spec.repeat_penalty)]
    if spec.flash_attn:
        args += ["--flash-attn", "on"]
    if spec.mtp:
        # the MTP layer inside the model file drafts the next tokens; no extra
        # file, the GGUFs that have it carry it (Unsloth's Qwen4 does)
        args += mtp.LLAMA_ARGS
    if spec.thinking:
        # Applied where the prompt is actually built, so every client gets it
        # without knowing. Qwen3.8's template closes `<think></think>` itself
        # when enable_thinking is false — the model never starts. The levels go
        # to reasoning_effort, which that template defaults to "xhigh".
        kwargs = ({"enable_thinking": False} if spec.thinking == "off"
                  else {"reasoning_effort": spec.thinking})
        args += ["--chat-template-kwargs", json.dumps(kwargs)]
    return args


def _threads(spec: Spec) -> str:
    return str(spec.threads) if spec.threads else str(max(2, min(spec.gpus * 4, 16)))


def _gpu_layers(spec: Spec) -> str:
    """`auto` unless the user pinned a number — see the note in the docker
    command: a fixed count turns llama.cpp's fitting off."""
    return spec.gpu_layers or "auto"


def _docker_build_cmd(spec: Spec, deploy_id: str, paths: dict[str, str]) -> list[str]:
    port = deploy_port(deploy_id, spec)
    # the folder holding every file the server reads: a split model lives in
    # a subfolder of the repo (UD-Q4_K_M/…) and its mmproj at the root, and
    # mounting only the model's folder left the mmproj outside the container
    files = [Path(paths["gguf"])] + ([Path(paths["mmproj"])] if paths.get("mmproj") else [])
    model_dir = Path(os.path.commonpath([str(f.parent) for f in files]))

    def inside(path: str) -> str:
        return "/models/" + Path(path).relative_to(model_dir).as_posix()

    on_gpu = bool(spec.gpus) and _gpu_available()
    cmd = [
        "docker", "run", "-d", "--rm",
        "--name", _docker_name(deploy_id),
        "-p", f"{ports.bind_host()}:{port}:8080",
        "-v", f"{model_dir}:/models:ro",
    ]
    if on_gpu:
        cmd += ["--runtime", "nvidia", "--gpus", "all"]
    # the key is mounted as a read-only file; only its path reaches argv
    if spec.api_key:
        cmd += ["-v", f"{_write_key_file(deploy_id, spec.api_key)}:{CONTAINER_KEY}:ro"]
    cmd += [
        IMAGE_CUDA if on_gpu else IMAGE,
        "--model", inside(paths["gguf"]),
        "--host", "0.0.0.0",          # inside the container; the -p above is what is published
        "--port", "8080",
        "--ctx-size", str(max(spec.max_model_len, 128)),
        "-n", str(spec.max_tokens),
        "-t", _threads(spec),
        "--metrics",
        "--cache-reuse", "1",
        "--cache-ram", str(_cache_ram_mib()),
    ] + _advanced_args(spec)
    # Offload as many layers as the card holds and no more. "auto" leaves
    # llama.cpp's --fit free to size the offload to free VRAM, so a model
    # bigger than the card (an 8B on 6 GB) runs split across GPU and CPU
    # instead of failing to load. A fixed count like 999 pins the value and
    # switches that fitting off.
    if on_gpu:
        cmd += ["-ngl", _gpu_layers(spec)]
    if spec.api_key:
        cmd += ["--api-key-file", CONTAINER_KEY]
    if paths.get("mmproj"):
        cmd += ["--mmproj", inside(paths["mmproj"])]
    return cmd


def _binary_build_cmd(spec: Spec, deploy_id: str, paths: dict[str, str], exe: str) -> list[str]:
    port = deploy_port(deploy_id, spec)
    cmd = [
        exe,
        "--model", paths["gguf"],
        "--host", ports.bind_host(),
        "--port", str(port),
        "--ctx-size", str(max(spec.max_model_len, 128)),
        "-n", str(spec.max_tokens),
        "-t", _threads(spec),
        "--metrics",
        "--cache-reuse", "1",
        "--cache-ram", str(_cache_ram_mib()),
    ] + _advanced_args(spec)
    if _runtime_strategy() in ("vulkan", "cuda"):
        cmd += ["-ngl", _gpu_layers(spec)]   # fit to free VRAM, see _docker_build_cmd
    # only the path reaches argv; the key itself stays in a 0600 file
    if spec.api_key:
        cmd += ["--api-key-file", _write_key_file(deploy_id, spec.api_key)]
    if paths.get("mmproj"):
        cmd += ["--mmproj", paths["mmproj"]]
    return cmd


def _binary_env(exe: str, spec: Spec | None = None) -> dict[str, str]:
    """Make sure llama.cpp finds its bundled shared libs (Linux).

    The API key is NOT here: it goes through --api-key-file, so it is not in
    this process's environment either.
    """
    env = dict(os.environ)
    lib_dir = Path(exe).resolve().parent
    if lib_dir.exists():
        env["LD_LIBRARY_PATH"] = str(lib_dir) + os.pathsep + env.get("LD_LIBRARY_PATH", "")
    return env


# ---- MTP ----

def _mtp_preflight(spec: Spec, resolved: dict, strategy: str) -> dict:
    """Whether Faster replies (MTP) can work here, before anything starts."""
    if strategy == "cuda":
        # the PrismML build (BIN_CUDA_TAG) predates draft-mtp
        return {"name": "mtp", "ok": False, "detail": mtp.OLD_CUDA_BUILD}
    if strategy == "docker":
        image = _image(spec)
        if mtp.image_knows_mtp(image) is False:
            return {"name": "mtp", "ok": False, "detail": mtp.OLD_IMAGE.format(image=image)}
    local = MODELS_DIR / resolved["model"].replace("/", "--") / resolved["gguf"]
    layers = (mtp.gguf_local(str(local)) if local.exists()
              else mtp.gguf_remote(resolved["model"], resolved["gguf"], spec.hf_token,
                                   resolved.get("revision") or "main"))
    return mtp.llama_check(layers)


def _refuse(deploy_id: str, sentence: str) -> None:
    """Stop a start with a reason the card can show (see START_ERRORS in
    agent/app.py): written to the log, where Logs shows it too."""
    _log(deploy_id, f"=== not starting: {sentence} ===")
    raise TransportError(sentence)


# ---- lifecycle ----

# The start that currently owns each deploy. A download runs in a thread
# nothing can interrupt, so deleting the deploy (stop) left it going, and when
# it finished the start went on to launch a server for a deploy that no
# longer existed: seen on a Mac with a 33 GB Qwen4, deleted mid-download —
# the orphan would have held the port and the memory with nothing knowing.
# stop() takes the deploy away from its start, and a start that no longer
# owns its deploy launches nothing. A redeploy stops first, so an older start
# still downloading gives way to the new one.
_STARTS: dict[str, object] = {}
_STARTS_LOCK = threading.Lock()


def _still_wanted(deploy_id: str, token: object) -> bool:
    with _STARTS_LOCK:
        return _STARTS.get(deploy_id) is token


def start(spec: Spec, deploy_id: str) -> str:
    token = object()
    with _STARTS_LOCK:
        _STARTS[deploy_id] = token
    log_path = _log_file(deploy_id)
    resolved = resolve_model(spec)
    _log(deploy_id, f"=== model: {resolved['model']} ({'VLM' if resolved['vision'] else 'LLM'}) ===")
    paths = _download_gguf(spec, resolved, deploy_id)
    if not _still_wanted(deploy_id, token):
        _log(deploy_id, "=== deploy was stopped while downloading — not starting it ===")
        raise TransportError("deploy was stopped while downloading")
    if spec.mtp and mtp.gguf_local(paths["gguf"]) == 0:
        # the preflight could not always tell from the first megabytes; the
        # file on disk can, and a server asked for a layer it lacks dies
        _refuse(deploy_id, mtp.NO_LAYER)

    if _runtime_strategy() == "docker":
        _docker_info()
        image = _image(spec)
        if _image_present(image):
            _log(deploy_id, f"=== using local image {image} ===")
        else:
            _log(deploy_id, f"=== pulling image {image} (first run may take a while) ===")
            _stream_logs(log_path, ["docker", "pull", image])
            _log(deploy_id, "=== image ready, starting container ===")
        if spec.mtp and mtp.image_knows_mtp(image) is False:
            _refuse(deploy_id, mtp.OLD_IMAGE.format(image=image))
        cmd = _docker_build_cmd(spec, deploy_id, paths)
        _log(deploy_id, ">>> " + " ".join(cmd))
        _stream_logs(log_path, cmd)
        _log(deploy_id, "=== container started, following container logs ===")
        _follow_logs(deploy_id)
    else:
        if _runtime_strategy() == "cuda":
            _log(deploy_id, "=== NVIDIA GPU detected but Docker is not available — using GPU via CUDA ===")
        elif _runtime_strategy() == "vulkan":
            _log(deploy_id, "=== NVIDIA GPU detected but Docker is not available — using GPU via Vulkan ===")
        elif _gpu_available():
            _log(deploy_id, "=== NVIDIA GPU detected but Docker is not available — using CPU fallback ===")
        else:
            _log(deploy_id, "=== no NVIDIA GPU — using native llama.cpp binary ===")
        exe = _ensure_binary()
        cmd = _binary_build_cmd(spec, deploy_id, paths, exe)
        _log(deploy_id, ">>> " + " ".join(cmd))
        proc = subprocess.Popen(
            cmd,
            stdout=open(log_path, "ab"),
            stderr=subprocess.STDOUT,
            env=_binary_env(exe, spec),
            start_new_session=True,
        )
        _pid_file(deploy_id).write_text(str(proc.pid))
        _log(deploy_id, f"=== llama-server started (pid {proc.pid}), logging to {log_path.name} ===")

    return endpoint(deploy_id, spec)


def is_running(deploy_id: str) -> bool:
    return _binary_is_running(deploy_id) or _docker_is_running(deploy_id)


def stage(deploy_id: str) -> str:
    """Last human-readable '=== ... ===' marker from the deploy log (progress)."""
    log_path = _log_file(deploy_id)
    if not log_path.exists():
        return "starting"
    for line in reversed(log_path.read_text(errors="replace").splitlines()):
        line = line.strip()
        if line.startswith("==="):
            return _friendly_stage(line.strip("= ").lower())
    return "starting"


def _friendly_stage(marker: str) -> str:
    if "already downloaded" in marker:
        return "model already downloaded"
    if "downloading" in marker:
        return "downloading model"
    if "pulling image" in marker:
        return "preparing runtime (first run downloads it)"
    if "image ready" in marker:
        return "starting container"
    if "container started" in marker:
        return "starting inference server"
    if "llama-server started" in marker:
        return "starting inference server"
    if "no nvidia gpu" in marker:
        return "running on CPU (no NVIDIA GPU)"
    if "docker is not available" in marker:
        return "running on CPU (GPU detected, but Docker is not installed)"
    if "via vulkan" in marker:
        return "running on GPU via Vulkan (no Docker)"
    if "via cuda" in marker:
        return "running on GPU via CUDA (no Docker)"
    if "model:" in marker:
        return "preparing model"
    return marker


def stop(deploy_id: str) -> None:
    with _STARTS_LOCK:
        _STARTS.pop(deploy_id, None)
    _remove_key_file(deploy_id)
    _binary_stop(deploy_id)
    _docker_stop(deploy_id)


def logs(deploy_id: str, tail: int = 300) -> str:
    log_path = _log_file(deploy_id)
    if not log_path.exists():
        return "(no log yet)"
    content = log_path.read_text(errors="replace").replace("\r", "\n")
    lines = [l for l in content.splitlines() if l.strip()]
    return "\n".join(lines[-tail:]) + "\n"
