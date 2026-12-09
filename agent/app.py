from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from core import keys
from core import logs as logcfg
from core import ports
from core import metrics
from core.spec import Spec, SpecError
from . import executor, executor_llama, runtimes

AGENT_KEY = keys.load_or_create_agent_key()


def _bind_host() -> str:
    """Where uvicorn was told to listen. Only used to decide whether this
    process is reachable from outside the machine."""
    for i, arg in enumerate(sys.argv):
        if arg == "--host" and i + 1 < len(sys.argv):
            return sys.argv[i + 1]
        if arg.startswith("--host="):
            return arg.split("=", 1)[1]
    return os.environ.get("SURSUMAI_BIND", "127.0.0.1")


def _check_key_exposure() -> None:
    host = _bind_host()
    if keys.is_dev_key(AGENT_KEY) and not keys.is_loopback(host):
        raise RuntimeError(
            f"refusing to start: the agent is listening on {host} (reachable from "
            "the network) while still using the built-in development key. "
            "Unset AGENT_KEY so a private key is generated in ~/.sursumai/agent.key, "
            "or set AGENT_KEY to a secret of your own."
        )


@asynccontextmanager
async def lifespan(app: FastAPI):
    logcfg.setup("agent")
    _check_key_exposure()
    yield



# seconds to wait for a just-freed deploy port (see _port_check)
PORT_RELEASE_WAIT = float(os.environ.get("SURSUMAI_PORT_WAIT", 90))

app = FastAPI(title="SursumAI Agent", lifespan=lifespan)


def _executor(runtime: str):
    return executor_llama if runtime == "llama" else executor


class StartRequest(BaseModel):
    deploy_id: str
    spec: dict


class PreflightRequest(BaseModel):
    spec: dict
    # set for a redeploy: the port may then be held by this deploy's own
    # server, which the start replaces
    deploy_id: str | None = None


OPEN_PATHS = {"/health"}


@app.middleware("http")
async def _agent_key_gate(request, call_next):
    """Reject unauthenticated calls before anything else runs — including body
    validation, so an unauthenticated caller gets 401 and never 422."""
    if request.url.path in OPEN_PATHS or request.method == "OPTIONS":
        return await call_next(request)
    if not keys.key_matches(request.headers.get("x-agent-key"), AGENT_KEY):
        return JSONResponse(status_code=401, content={"detail": "invalid agent key"})
    return await call_next(request)


def _require_key(x_agent_key: str | None) -> None:
    if not keys.key_matches(x_agent_key, AGENT_KEY):
        raise HTTPException(status_code=401, detail="invalid agent key")


def _probe(endpoint: str, api_key: str | None = None) -> int | None:
    """HTTP status of GET {endpoint}/models, or None if unreachable."""
    req = urllib.request.Request(f"{endpoint}/models")
    if api_key:
        req.add_header("Authorization", f"Bearer {api_key}")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status
    except urllib.error.HTTPError as e:
        return e.code
    except (urllib.error.URLError, OSError):
        return None


def _probe_healthy(endpoint: str, api_key: str | None = None) -> bool:
    return _probe(endpoint, api_key) == 200


def _auth_enforced(endpoint: str, api_key: str | None) -> bool:
    """Is the deploy actually refusing unauthenticated callers?

    Asking the server instead of trusting the flag: if a runtime ever ignores
    its key, it starts wide open and the authenticated probe still passes, so
    the endpoint would look healthy while being unprotected. A security
    control that silently fails to apply is worse than none.

    Probes /chat/completions, not /models: llama.cpp deliberately leaves the
    model list public, so a 200 there proves nothing. An empty body is enough
    — auth is checked before the request is validated, so an enforcing server
    answers 401 without running any inference.
    """
    if not api_key:
        return True  # nothing to enforce
    req = urllib.request.Request(
        f"{endpoint}/chat/completions", data=b"{}", method="POST")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            resp.read()
            return False  # answered an unauthenticated caller
    except urllib.error.HTTPError as e:
        return e.code in (401, 403)
    except (urllib.error.URLError, OSError):
        return True  # unreachable: the health probe reports that separately


@app.get("/health")
async def health():
    return {"status": "ok"}


def _gpu() -> bool:
    try:
        result = subprocess.run(["nvidia-smi"], capture_output=True, timeout=10)
        return result.returncode == 0
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return False


def _docker() -> bool:
    try:
        result = subprocess.run(["docker", "info"], capture_output=True, timeout=15)
        return result.returncode == 0
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return False


def _gpu_vram_mb() -> tuple[int, int] | None:
    """(total_mb, free_mb) of the first NVIDIA GPU, or None."""
    try:
        result = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.total,memory.free", "--format=csv,noheader,nounits"],
            capture_output=True, timeout=10,
        )
        if result.returncode != 0:
            return None
        parts = result.stdout.decode(errors="replace").splitlines()
        if not parts or "," not in parts[0]:
            return None
        total, free = parts[0].split(",")
        return int(total.strip()), int(free.strip())
    except (subprocess.TimeoutExpired, FileNotFoundError, ValueError):
        return None


def _hf_sizes(model: str) -> dict[str, int] | None:
    """Map of file name -> size in bytes for a HF repo (None if unreachable)."""
    url = f"https://huggingface.co/api/models/{model}?blobs=true"
    try:
        with urllib.request.urlopen(url, timeout=15) as resp:
            data = json.load(resp)
            return {
                s.get("rfilename", ""): (s.get("size") or 0)
                for s in data.get("siblings", [])
            }
    except (urllib.error.HTTPError, urllib.error.URLError, ValueError):
        return None


@app.get("/capabilities")
async def capabilities():
    """What can this machine run? Used by the UI to pre-select the runtime."""
    gpu = _gpu()
    docker = _docker()
    vram = _gpu_vram_mb()
    # vLLM needs a container OR the package already installed here: a RunPod pod
    # is itself a container, so Docker is not an option there, but the image
    # often ships vLLM
    installed = runtimes.report()
    vllm = installed["vllm"]["present"]
    return {
        "gpu": gpu,
        "docker": docker,
        "vllm": vllm,
        # what is already on this machine, so nothing is downloaded twice and
        # the dashboard can say what it would cost to fill a gap
        "runtimes": {**installed, "docker": {"present": docker},
                     "installing_vllm": runtimes.installing()},
        "vram_total_mb": vram[0] if vram else None,
        "vram_free_mb": vram[1] if vram else None,
        "recommended_runtime": "vllm" if (gpu and (docker or vllm)) else "llama",
    }


@app.post("/runtimes/vllm")
async def install_vllm(x_agent_key: str | None = Header(None)):
    """Install vLLM here, in our own environment. Returns at once: it takes
    minutes, and the dashboard follows it through /runtimes."""
    _require_key(x_agent_key)
    if runtimes.vllm_command():
        return {"status": "already installed"}
    if runtimes.installing():
        return {"status": "installing"}
    asyncio.get_running_loop().run_in_executor(None, runtimes.install)
    return {"status": "started"}


@app.get("/runtimes")
async def runtimes_here(x_agent_key: str | None = Header(None)):
    _require_key(x_agent_key)
    return {**runtimes.report(), "installing_vllm": runtimes.installing(),
            "log": runtimes.install_log(tail=40)}


@app.get("/model_fit")
async def model_fit(model: str, runtime: str = "llama"):
    """Suggest gpu_memory_utilization / max_model_len so a model fits in VRAM.

    Pure suggestion: the user may override the values in the UI."""
    vram = _gpu_vram_mb()
    repo, quant = executor_llama.split_quant(model)
    sizes = _hf_sizes(repo)
    if vram is None or sizes is None:
        return {"ok": False, "reason": "unavailable"}
    total_mb, free_mb = vram

    if runtime == "vllm":
        weights_bytes = sum(v for name, v in sizes.items() if name.endswith(".safetensors"))
    else:
        # the files that will actually be downloaded (every part of a split
        # model), not the biggest in the repo
        chosen = executor_llama._pick_gguf(list(sizes), quant) or []
        weights_bytes = sum(sizes.get(f, 0) for f in chosen)
    weights_mb = weights_bytes / (1024 * 1024)

    # heuristic: weights + ~15% headroom should fit in the utilization budget
    if total_mb <= 0:
        return {"ok": False, "reason": "no gpu"}
    budget = weights_mb * 1.15
    if weights_mb <= 0:
        return {"ok": False, "reason": "no weights found"}
    if budget > total_mb:
        return {
            "ok": True,
            "fits": False,
            "weights_mb": round(weights_mb),
            "vram_total_mb": total_mb,
            "vram_free_mb": free_mb,
            "message": f"weights need ~{weights_mb / 1024:.1f}GB of VRAM but this GPU has {total_mb / 1024:.1f}GB — it will not fit. Pick a smaller model or a lower-quant GGUF.",
        }
    util = round(min(max(budget / total_mb, 0.25), 0.95), 2)

    # naive KV-cache room guess: leave ~30% of free VRAM for context
    room_mb = max(free_mb - weights_mb * 0.85, 0)
    suggested_len = int(max(min(room_mb * 0.3 * (1024 / 16), 16384), 128))

    return {
        "ok": True,
        "fits": True,
        "weights_mb": round(weights_mb),
        "vram_total_mb": total_mb,
        "vram_free_mb": free_mb,
        "suggest": {"gpu_memory_utilization": util, "max_model_len": suggested_len},
    }


def _serving(deploy_id: str) -> bool:
    return executor.is_running(deploy_id) or executor_llama.is_running(deploy_id)


def _port_check(spec: Spec, deploy_id: str | None = None) -> dict:
    """The central allocates the port, but only the agent's machine knows
    whether something else is already sitting on it."""
    port = executor_llama.deploy_port("", spec) if spec.port else None
    if port is None:
        return {"name": "port", "ok": True,
                "detail": "port will be assigned automatically"}
    if not ports.in_range(port):
        return {"name": "port", "ok": False,
                "detail": f"port {port} is outside the deploy range "
                          f"{ports.PORT_MIN}-{ports.PORT_MAX}"}
    # A redeploy of a model that is running: its port is taken by the very
    # server being replaced. This was refused as "something outside
    # SursumAI", so a redeploy only ever worked on a model that had died.
    # The old server is stopped in the start, after this check passes, so a
    # redeploy with a setting that fails here never takes the model down.
    if deploy_id and not ports.is_free(port) and _serving(deploy_id):
        return {"name": "port", "ok": True,
                "detail": f"port {port} is held by this deployment's current "
                          "server — it is replaced when the new one starts"}
    # A deploy created right after destroying another is handed the port that
    # was just freed. The old server can take a while to let go of it — Docker
    # Desktop's port proxy regularly needs 30s+ after the container is gone —
    # so wait long enough to cover that before calling the port taken.
    if ports.wait_until_free(port, timeout=PORT_RELEASE_WAIT):
        return {"name": "port", "ok": True, "detail": f"port {port} is free"}
    return {
        "name": "port", "ok": False,
        "detail": f"port {port} is already in use on this machine — "
                  "something outside SursumAI is listening on it. "
                  "Stop it, or destroy the deployment that owns this port.",
    }


@app.post("/preflight")
async def preflight(req: PreflightRequest, x_agent_key: str | None = Header(None)):
    _require_key(x_agent_key)
    try:
        spec = Spec.from_dict(req.spec)
        spec.validate()
    except SpecError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    checks = await asyncio.to_thread(_executor(spec.runtime).preflight, spec)
    checks.insert(0, await asyncio.to_thread(_port_check, spec, req.deploy_id))
    return {"runtime": spec.runtime, "checks": checks}


@app.post("/deploys", status_code=202)
async def start_deploy(req: StartRequest, x_agent_key: str | None = Header(None)):
    _require_key(x_agent_key)
    try:
        spec = Spec.from_dict(req.spec)
        spec.validate()
    except SpecError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    # The old server is stopped BEFORE this answers, not in the background
    # job. The central starts polling the moment it gets the answer, and
    # while the old server was still up its first poll read "healthy" and
    # marked the redeploy done; the reconcile then saw the gap before the new
    # server started (model resolution, the GGUF check) and marked it failed
    # -- with the new server coming up healthy right after. Seen on a real
    # Mac. The central waits PREFLIGHT_TIMEOUT for this call, which covers
    # the stop and the port release.
    await asyncio.to_thread(_replace_running, req.deploy_id, spec)
    asyncio.create_task(_deploy_job(req.deploy_id, spec))
    return {"deploy_id": req.deploy_id, "status": "started"}


SPECS: dict[str, Spec] = {}

# Specs carry secrets (hf_token, api_key) and must survive an agent restart —
# without them the health probe and the metrics scrape cannot authenticate
# against a deploy that is still running.
SPEC_DIR = keys.KEY_DIR / "specs"


def _spec_file(deploy_id: str) -> Path:
    return SPEC_DIR / f"{deploy_id}.json"


def _persist_spec(deploy_id: str, spec: Spec) -> None:
    try:
        SPEC_DIR.mkdir(parents=True, exist_ok=True)
        fd = os.open(_spec_file(deploy_id), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, json.dumps(spec.to_dict()).encode())
        finally:
            os.close(fd)
    except OSError:
        pass


def _forget_spec(deploy_id: str) -> None:
    try:
        _spec_file(deploy_id).unlink()
    except OSError:
        pass


def _spec_for(deploy_id: str) -> Spec | None:
    spec = SPECS.get(deploy_id)
    if spec is not None:
        return spec
    try:
        spec = Spec.from_dict(json.loads(_spec_file(deploy_id).read_text()))
    except (OSError, ValueError, TypeError):
        return None
    SPECS[deploy_id] = spec
    return spec


def _replace_running(deploy_id: str, spec: Spec) -> None:
    """Stop whatever still serves this deploy before its new server starts.

    The start never did: a redeploy launched a second llama-server next to
    the first, which kept the port, and overwrote the pid file -- the first
    became an orphan the agent could no longer see or stop. Both executors'
    stops are called because the runtime may have changed in the redeploy.
    """
    executor.stop(deploy_id)
    executor_llama.stop(deploy_id)
    port = executor_llama.deploy_port("", spec) if spec.port else None
    if port is not None and ports.in_range(port):
        ports.wait_until_free(port, timeout=PORT_RELEASE_WAIT)


# Why a start gave up before any server ran: a refusal (Faster replies on a
# model without the layer), a failed download. It was swallowed, so the
# central saw a log that stopped moving and waited STALL_TIMEOUT -- 15 minutes
# -- before calling it "did not start in time". Status reports it, and the
# central stops waiting the moment it does.
START_ERRORS: dict[str, str] = {}


async def _deploy_job(deploy_id: str, spec: Spec) -> None:
    SPECS[deploy_id] = spec
    _persist_spec(deploy_id, spec)
    START_ERRORS.pop(deploy_id, None)
    try:
        await asyncio.to_thread(_executor(spec.runtime).start, spec, deploy_id)
    except (executor.TransportError, executor_llama.TransportError) as e:
        START_ERRORS[deploy_id] = str(e)


@app.get("/deploys/{deploy_id}/status")
async def deploy_status(deploy_id: str, x_agent_key: str | None = Header(None)):
    _require_key(x_agent_key)
    spec = _spec_for(deploy_id)
    running = executor.is_running(deploy_id) or executor_llama.is_running(deploy_id)
    ep = executor_llama.endpoint(deploy_id, spec)
    key = spec.api_key if spec else None
    healthy = _probe_healthy(ep, key) if running else False
    return {
        "deploy_id": deploy_id,
        "running": running,
        "healthy": healthy,
        "auth_enforced": _auth_enforced(ep, key) if healthy else True,
        "endpoint": ep if running else None,
        "stage": executor_llama.stage(deploy_id) if running else executor.stage(deploy_id),
        # how far the log has got: the central uses the fact that it MOVES to
        # know a slow start is still a start. A 4 GiB download on a home
        # connection took 27 minutes and the deploy was failed as "not healthy
        # in time" while it was writing progress every second.
        "log_bytes": _log_size(deploy_id),
        "start_error": None if running else START_ERRORS.get(deploy_id),
    }


def _log_size(deploy_id: str) -> int:
    """The log's size, and the one place that keeps it from growing forever.

    The central polls this every 10 s for every live deploy, so it is where a
    cap costs nothing: `trim` reads one `stat` and returns when the file is
    below the ceiling. A trim makes the number go *down*, which the central
    reads as movement just like a rise — it watches `(stage, log_bytes)` for
    change, not for growth — so a capped log never looks like a stalled start.
    """
    for module in (executor_llama, executor):
        try:
            path = module._log_file(deploy_id)
            if not path.exists():
                continue
            return logcfg.trim(path)
        except OSError:
            continue
    return 0


@app.get("/deploys/{deploy_id}/logs")
async def deploy_logs(deploy_id: str, tail: int = 300, x_agent_key: str | None = Header(None)):
    _require_key(x_agent_key)
    return {"logs": executor_llama.logs(deploy_id, tail=min(max(tail, 10), 5000))}


@app.get("/deploys/{deploy_id}/metrics")
async def deploy_metrics(deploy_id: str, x_agent_key: str | None = Header(None)):
    _require_key(x_agent_key)
    if not (executor.is_running(deploy_id) or executor_llama.is_running(deploy_id)):
        raise HTTPException(status_code=404, detail="deploy not running")
    spec = _spec_for(deploy_id)
    try:
        return await asyncio.to_thread(
            metrics.scrape, executor_llama.endpoint(deploy_id, spec),
            spec.api_key if spec else None,
        )
    except Exception as e:
        raise HTTPException(status_code=422, detail=f"metrics unavailable: {e}") from e


@app.post("/deploys/{deploy_id}/stop")
async def deploy_stop(deploy_id: str, x_agent_key: str | None = Header(None)):
    _require_key(x_agent_key)
    await asyncio.to_thread(executor.stop, deploy_id)
    await asyncio.to_thread(executor_llama.stop, deploy_id)
    SPECS.pop(deploy_id, None)
    START_ERRORS.pop(deploy_id, None)
    _forget_spec(deploy_id)
    return {"deploy_id": deploy_id, "status": "stopped"}
