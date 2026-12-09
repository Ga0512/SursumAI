from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import urllib.request
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from starlette.exceptions import HTTPException as StarletteHTTPException

from core import account
from core import logs as logcfg
from core import promodule
from core import metrics
from core import ports
from core.spec import Spec, SpecError
from . import agent_client
from . import auth as authmod
from . import bodylimit
from . import images
from . import ratelimit
from . import router as router_mod
from .db import DeployState, Pool, RouterSession, Store

log = logging.getLogger("sursumai.central")

store = Store()

# off on loopback, on when SURSUMAI_BIND exposes the port: see ratelimit.py
limiter = ratelimit.Limiter()


class ProHooks:
    """What the Pro module plugs in. All empty in the free edition.

    The core knows that a deploy may live on an agent that is not the one next
    to it (`machine_id`), and asks these hooks how to reach it. It knows nothing
    about SSH, tunnels or machines: that is the Pro module, which is not in
    this download.
    """
    agent_url = None            # (machine_id) -> agent URL; raises AgentError
    reachable_endpoint = None   # (machine_id, remote endpoint) -> local URL
    check_target = None         # (machine_id, user) -> None, or HTTPException
    on_destroy = None           # (deploy) -> None: close what reached it
    unreachable_reason = None   # (deploy) -> sentence for the user
    machine_name = None         # (machine_id) -> what the user called it
    startup: list = []          # blocking callables run in the background at start
    shutdown: list = []         # callables run when the app stops


pro_hooks = ProHooks()

PRO_REQUIRED = ("running on another machine is part of SursumAI Pro. Click Go Pro "
                "in the dashboard; everything on this machine keeps working as it is.")


def _agent(machine_id: str | None) -> str | None:
    """The agent a deploy lives on, as the URL agent_client takes; None is the
    one next to this central. An unreachable machine is raised as AgentError,
    so every place that already handles "the agent did not answer" handles it."""
    if machine_id is None:
        return None
    if pro_hooks.agent_url is None:
        raise agent_client.AgentError(PRO_REQUIRED)
    return pro_hooks.agent_url(machine_id)


def _load_pro(app: FastAPI) -> bool:
    """Give the Pro module the running app, if this machine is entitled to it.

    Everything Pro adds registers itself here: the routes, the background work
    and the reconnection of machines. In the free edition this does nothing at
    all — there is no module on disk to load.
    """
    return promodule.load(app, store=store, hooks=pro_hooks,
                          current_user=_current_user, agent_client=agent_client)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logcfg.setup("central")
    store.purge_expired_sessions()
    # deploys elsewhere are left alone here: their connections are not open
    # yet, and a server that is down must not hold the start of the dashboard
    # hostage
    await asyncio.to_thread(_reconcile_stale, None, False)
    # before loading, so a fixed module is the one that runs; short, because
    # our server being slow must not hold the dashboard's start hostage
    await asyncio.to_thread(promodule.update, 8)
    _load_pro(app)
    tasks = [asyncio.create_task(_metrics_loop()),
             asyncio.create_task(_reconcile_loop()),
             asyncio.create_task(_account_loop())]
    tasks += [asyncio.create_task(asyncio.to_thread(fn)) for fn in pro_hooks.startup]
    try:
        yield
    finally:
        # stop the background loops with the app, so a reload does not leave
        # two of each running against the same database
        for task in tasks:
            task.cancel()
        for fn in pro_hooks.shutdown:
            try:
                fn()
            except Exception:
                log.exception("a Pro shutdown hook failed")


app = FastAPI(title="SursumAI Central", lifespan=lifespan)

# Added before CORS on purpose: Starlette makes the last middleware added the
# outermost, and CORS has to wrap this one -- a 413 without CORS headers reaches
# a browser on another origin as an opaque "CORS error" instead of the reason.
app.add_middleware(bodylimit.BodyLimit)

app.add_middleware(
    CORSMiddleware,
    # read from one place, and it follows SURSUMAI_BIND and the configured web
    # port: the pair hardcoded here served nobody once the dashboard moved to
    # a LAN address, and a client's own front-end had no way in at all
    allow_origins=ports.cors_origins(),
    allow_methods=["*"],
    allow_headers=["*"],
)


# An OpenAI client reads `error.message`; FastAPI writes `{"detail": …}`. So
# every refusal we were careful to word — "model not ready: provisioning",
# "no pool named X" — arrived at the SDK as an exception with an EMPTY
# message, and the caller had to print the raw body to learn anything. The
# shape is only rewritten under /v1: `web/app.js` reads `data.detail`
# everywhere, and the management API is ours, not OpenAI's.
_ERROR_TYPES = {
    400: "invalid_request_error", 401: "authentication_error",
    402: "invalid_request_error", 403: "permission_error",
    404: "not_found_error", 409: "invalid_request_error",
    413: "invalid_request_error", 422: "invalid_request_error",
    429: "rate_limit_error",
}


def _openai_error(status: int, message: str, code: str | None = None,
                  headers: dict | None = None) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"error": {"message": message,
                           "type": _ERROR_TYPES.get(status, "api_error"),
                           "param": None,
                           "code": code}},
        # a 401 without WWW-Authenticate is a 401 a client cannot retry:
        # HTTPBearer sets that header on the exception, and rewriting the body
        # must not drop it
        headers=headers,
    )


@app.exception_handler(StarletteHTTPException)
async def _http_error(request, exc: StarletteHTTPException):
    # Starlette's class, not FastAPI's: FastAPI's subclasses it, so this also
    # catches the 404 and 405 the router raises before any handler runs.
    detail = exc.detail
    message = detail if isinstance(detail, str) else json.dumps(detail)
    headers = getattr(exc, "headers", None)
    if not request.url.path.startswith("/v1"):
        return JSONResponse(status_code=exc.status_code, content={"detail": detail},
                            headers=headers)
    return _openai_error(exc.status_code, message, headers=headers)


@app.exception_handler(RequestValidationError)
async def _validation_error(request, exc: RequestValidationError):
    if not request.url.path.startswith("/v1"):
        return JSONResponse(status_code=422, content={"detail": exc.errors()})
    # a body the SDK built and we rejected: say which field, in one line
    first = exc.errors()[0] if exc.errors() else {}
    where = ".".join(str(p) for p in first.get("loc", ()) if p != "body")
    reason = first.get("msg", "invalid request body")
    return _openai_error(422, f"{where}: {reason}" if where else reason)


EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class RegisterRequest(BaseModel):
    email: str
    password: str
    name: str = ""


class LoginRequest(BaseModel):
    email: str
    password: str


class UninstallRequest(BaseModel):
    password: str


class DeployRequest(BaseModel):
    model: str
    runtime: str = "vllm"
    target: str = "local"
    gpus: int = 1
    nodes: int = 1
    gpu_memory_utilization: float = 0.50
    max_model_len: int = 300
    max_tokens: int = 2048
    temperature: float = 0.0
    hf_token: str = ""
    # Advanced: unset means the runtime decides, which is how most deploys run
    name: str = ""
    kv_cache: str = ""
    thinking: str = ""
    mtp: bool = False
    parallel: int | None = None
    top_p: float | None = None
    repeat_penalty: float | None = None
    gpu_layers: str = ""
    threads: int | None = None
    flash_attn: bool | None = None
    quantization: str = ""
    trust_remote_code: bool = False
    max_num_seqs: int | None = None
    cpu_offload_gb: int | None = None
    # None runs on this machine; anything else needs SursumAI Pro
    machine_id: str | None = None


class RedeployRequest(BaseModel):
    model: str | None = None
    runtime: str | None = None
    target: str | None = None
    gpus: int | None = None
    nodes: int | None = None
    gpu_memory_utilization: float | None = None
    max_model_len: int | None = None
    max_tokens: int | None = None
    temperature: float | None = None
    hf_token: str | None = None
    name: str | None = None
    kv_cache: str | None = None
    thinking: str | None = None
    mtp: bool | None = None
    parallel: int | None = None
    top_p: float | None = None
    repeat_penalty: float | None = None
    gpu_layers: str | None = None
    threads: int | None = None
    flash_attn: bool | None = None
    quantization: str | None = None
    trust_remote_code: bool | None = None
    max_num_seqs: int | None = None
    cpu_offload_gb: int | None = None


class ChatRequest(BaseModel):
    messages: list[dict]
    max_tokens: int = 512
    temperature: float | None = None
    stream: bool = False
    chat_template_kwargs: dict | None = None
    reasoning_effort: str | None = None
    response_format: dict | None = None
    stop: list[str] | str | None = None
    top_p: float | None = None
    frequency_penalty: float | None = None
    presence_penalty: float | None = None
    seed: int | None = None


class ApiKeyRequest(BaseModel):
    name: str = ""


class PoolRequest(BaseModel):
    name: str
    weak_id: str | None = None
    strong_id: str | None = None
    judge_id: str | None = None
    model_ids: list[str] | None = None
    mode: str = "escalation"


class RouterChatRequest(BaseModel):
    model: str = "router"
    messages: list[dict]
    max_tokens: int = 512
    temperature: float | None = None
    stream: bool = False
    session_id: str | None = None
    # the two ways a client asks for an answer without the model thinking first
    chat_template_kwargs: dict | None = None
    reasoning_effort: str | None = None
    # standard OpenAI fields that used to be dropped on the floor here.
    # response_format is the big one: with a schema the runtime generates only
    # the JSON, which on a parsing job is most of the tokens — and most of the
    # time — saved.
    response_format: dict | None = None
    stop: list[str] | str | None = None
    top_p: float | None = None
    frequency_penalty: float | None = None
    presence_penalty: float | None = None
    seed: int | None = None
    # A coding agent is nothing without these. An undeclared field is
    # discarded by Pydantic without a word, so the tool list never reached
    # the runtime: the model was never told it had tools, answered in prose
    # about what it would do, and the client waited for a call that could
    # not come.
    tools: list[dict] | None = None
    tool_choice: str | dict | None = None
    parallel_tool_calls: bool | None = None


# Asking a Qwen-style model not to think has two halves, and only one of them
# works on its own. Measured on a 27B through llama.cpp, same prompt:
#   nothing                       5280 chars of reasoning, 67 s
#   chat_template_kwargs          8216 chars, 99 s   (the runtime ignored it)
#   /no_think in the message       677 chars, 10 s
# So a client that sends the flag gets the flag passed through AND the words
# the model actually obeys. The message the user wrote is not rewritten
# anywhere else: this is the last thing done before it leaves.
NO_THINK = "/no_think"

# What we hand to the runtime untouched when the caller sends it. Everything
# here is standard OpenAI and understood by both vLLM and llama.cpp; a field we
# do not list is a field the caller silently loses, which is how
# `response_format` was being ignored.
PASSTHROUGH = ("response_format", "stop", "top_p",
               "frequency_penalty", "presence_penalty", "seed",
               # these two were being read to decide about /no_think and then
               # thrown away. Qwen3.8's template has no /no_think at all: it
               # reads `enable_thinking` and `reasoning_effort` (xhigh default,
               # also medium and low), so dropping them left the model at
               # maximum reasoning no matter what the client asked for.
               "chat_template_kwargs", "reasoning_effort",
               # tools go to the runtime untouched; llama.cpp needs the
               # model's own template for the call grammar, which is what
               # jinja mode gives it, and vLLM reads them directly.
               "tools", "tool_choice", "parallel_tool_calls")


def _passthrough(req) -> dict:
    return {f: getattr(req, f) for f in PASSTHROUGH if getattr(req, f, None) is not None}


def _wants_no_thinking(req) -> bool:
    """Whether to also say it in the prompt.

    `/no_think` is the Qwen3 (2025) soft switch and is still what those models
    obey. Qwen3.8 does not know the words — its template reads the kwargs
    instead — so both go out: the kwargs for the templates that read them, the
    words for the templates that do not. Neither harms the other."""
    kwargs = req.chat_template_kwargs or {}
    if kwargs.get("enable_thinking") is False or kwargs.get("thinking") is False:
        return True
    return (req.reasoning_effort or "").lower() in ("none", "minimal", "low")


def _add_no_think(messages: list[dict]) -> list[dict]:
    """Put /no_think on the last thing the user said."""
    out = [dict(m) for m in messages]
    for m in reversed(out):
        if m.get("role") != "user":
            continue
        content = m.get("content")
        if isinstance(content, str):
            if NO_THINK not in content:
                m["content"] = f"{content} {NO_THINK}".strip()
        elif isinstance(content, list):
            # a vision message: the text part is the one that carries it
            parts = [dict(p) for p in content]
            for part in parts:
                if part.get("type") == "text" and NO_THINK not in (part.get("text") or ""):
                    part["text"] = f"{part.get('text', '')} {NO_THINK}".strip()
                    break
            else:
                parts.append({"type": "text", "text": NO_THINK})
            m["content"] = parts
        break
    return out


bearer = HTTPBearer(auto_error=False)


def _current_user(creds: HTTPAuthorizationCredentials | None = Depends(bearer)):
    """Management access: only a browser/CLI session.

    Deliberately NOT accepting an API key: a key that leaks out of somebody's
    inference script must not be able to destroy their deployments.
    """
    if creds is None:
        raise HTTPException(status_code=401, detail="authentication required")
    if authmod.looks_like_api_key(creds.credentials):
        raise HTTPException(
            status_code=403,
            detail="an API key can call /v1 only — log in for this",
        )
    user = store.get_user_by_token(creds.credentials)
    if user is None:
        raise HTTPException(status_code=401, detail="invalid or expired token")
    return user


def _api_user(creds: HTTPAuthorizationCredentials | None = Depends(bearer)):
    """Inference access: an account API key, or a logged-in session."""
    if creds is None:
        raise HTTPException(status_code=401, detail="authentication required")
    if authmod.looks_like_api_key(creds.credentials):
        user = store.get_user_by_api_key(creds.credentials)
        if user is None:
            raise HTTPException(status_code=401, detail="invalid or revoked API key")
        _rate_check(creds.credentials)
        return user
    user = store.get_user_by_token(creds.credentials)
    if user is None:
        raise HTTPException(status_code=401, detail="invalid or expired token")
    _rate_check(creds.credentials)
    return user


async def _sized_images(messages):
    """Inline images checked and sized to OpenAI's `detail` rules
    (central/images.py) before they reach a model.

    A text-only chat skips this entirely. The work runs in a worker thread:
    decoding a photo is CPU and memory, and on the event loop it would stall
    every other request the central is serving, streams included.
    """
    if not images.has_inline_images(messages):
        return messages
    try:
        return await asyncio.to_thread(images.prepare, messages)
    except images.ImageError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from None


def _rate_check(credential: str) -> None:
    """The ceiling on /v1, counted per credential.

    Checked after the credential is known to be valid, so a wrong key cannot
    use up a real one's allowance, and here rather than per route because
    every /v1 endpoint depends on `_api_user` — one choke point instead of a
    decorator somebody forgets.

    The bucket is keyed by the same one-way digest the database stores, never
    the key itself: this structure lives in memory for the life of the
    process, and a plaintext key in it would be one more place to leak from.
    """
    wait = limiter.check(authmod.hash_token(credential))
    if wait <= 0:
        return
    raise HTTPException(
        status_code=429,
        detail=(f"rate limit of {limiter.limit} requests per minute reached — "
                f"retry in {wait:.0f}s, or raise SURSUMAI_RATE_LIMIT"),
        headers={"Retry-After": str(max(int(wait + 0.5), 1))},
    )


# Advanced numbers where 0 means "back to automatic". Without this a redeploy
# could raise a value but never clear it: None means "keep what it had".
_AUTO_AT_ZERO = ("parallel", "threads", "max_num_seqs", "top_p", "repeat_penalty",
                 "cpu_offload_gb")


def _spec_from_request(req: DeployRequest | RedeployRequest, base: Spec | None = None) -> Spec:
    data = req.model_dump(exclude_none=True)
    for field in _AUTO_AT_ZERO:
        if data.get(field) == 0:
            data[field] = None
    merged = {**base.to_dict(), **data} if base else data
    spec = Spec.from_dict(merged)
    spec.validate()
    return spec


# What a runtime says when it gives up, and what that means for the person who
# clicked Deploy. The log is a Python traceback or a line of C++; the card gets
# a sentence and the next thing to try. Nothing here guesses: each pattern was
# seen in a real failure.
_DEATHS = (
    ("cannot find the config file for",
     "this model was not published quantized that way — set Quantization back to "
     "None, or pick a repository that is already quantized"),
    ("unrecognized arguments",
     "this version of the runtime does not accept one of the tuning options — "
     "try again with Tuning reset to automatic"),
    ("torch.outofmemoryerror",
     "the model did not fit in the GPU — lower Max model len, or use llama.cpp "
     "with a GGUF, which splits the model between GPU and CPU"),
    ("cuda out of memory",
     "the model did not fit in the GPU — lower Max model len, or use llama.cpp "
     "with a GGUF, which splits the model between GPU and CPU"),
    ("gated repo",
     "this model is gated on Hugging Face — accept its terms there and paste a "
     "Hugging Face token in Advanced options"),
    ("401 client error",
     "Hugging Face refused the download — this model needs a Hugging Face token "
     "in Advanced options"),
    ("does not appear to have a file named config.json",
     "this repository has no model in it — check the model id"),
    # the words alone appear in vLLM's config dump even when it is ON, and this
    # message was shown for a deploy that had it enabled: match what the error
    # itself says, not the setting's name
    ("requires you to execute the configuration file",
     "this model ships its own code and only loads with Trust remote code turned "
     "on, in Advanced options"),
    ("set `trust_remote_code=true`",
     "this model ships its own code and only loads with Trust remote code turned "
     "on, in Advanced options"),
    ("no supported device detected",
     "the runtime could not see your GPU — check that the NVIDIA driver and the "
     "container toolkit are installed"),
    # seen on a Mac: Qwen4 (`qwen4exp`) on a llama.cpp from before it existed
    ("unknown model architecture",
     "the llama.cpp on this machine is older than this model — update SursumAI "
     "(`sursumai update`) and deploy again"),
)


def _why_it_died(deploy_id: str, deploy) -> str:
    """The reason, in one sentence: what the agent says stopped the start,
    else what the runtime wrote before dying."""
    fallback = "the model did not start in time — open Logs to see what it said"
    try:
        agent = _agent(deploy.machine_id)
    except agent_client.AgentError as e:
        log.debug("no agent to explain the failure of %s: %s", deploy_id, e)
        return fallback
    # first: a start the agent refused, or that failed before any runtime ran
    # (an older agent does not report it). It is about THIS start; the log
    # also holds the ones before it.
    try:
        reason = agent_client.status(deploy_id, agent).get("start_error")
    except agent_client.AgentError as e:
        log.debug("could not ask %s why its start failed: %s", deploy_id, e)
        reason = None
    if reason:
        return reason
    try:
        tail = agent_client.logs(deploy_id, tail=200, agent=agent).lower()
    except agent_client.AgentError as e:
        log.debug("could not read the log of %s to explain the failure: %s", deploy_id, e)
        return fallback
    for needle, sentence in _DEATHS:
        if needle in tail:
            return sentence
    return fallback


def _machine_name(deploy) -> str:
    """The name the user gave the machine, for a message about it."""
    if pro_hooks.machine_name and deploy.machine_id:
        try:
            return pro_hooks.machine_name(deploy.machine_id) or "the other machine"
        except Exception:  # noqa: BLE001 - naming it is a nicety, not the point
            log.debug("could not name machine %s", deploy.machine_id)
    return "the other machine"


def _no_endpoint(deploy) -> str:
    """A healthy deploy with no address: here, it is still coming up; on
    another machine, its connection is not open yet."""
    if deploy.machine_id is None:
        return "deploy has no endpoint yet"
    if pro_hooks.unreachable_reason is not None:
        return pro_hooks.unreachable_reason(deploy)
    return PRO_REQUIRED


def _get_owned_deploy(deploy_id: str, user_id: str):
    deploy = store.get(deploy_id)
    if deploy is None or deploy.user_id != user_id:
        raise HTTPException(status_code=404, detail="deploy not found")
    return deploy


# A deploy is given up on when it STOPS MOVING, not when a clock runs out. A
# 4 GiB download on a home connection took 27 minutes here and was failed at 30
# as "not healthy in time", with the log writing progress the whole way. The
# absolute cap is only there so a wedged deploy is not provisioning forever.
STALL_TIMEOUT = int(os.environ.get("SURSUMAI_STALL_TIMEOUT", 900))     # 15 min silent
MAX_PROVISION = int(os.environ.get("SURSUMAI_MAX_PROVISION", 4 * 3600))


async def _wait_healthy(deploy_id: str, machine_id: str | None = None,
                        timeout: int = MAX_PROVISION) -> bool:
    started = time.time()
    last_move = started
    progress = None
    while time.time() - started < timeout:
        try:
            agent = await asyncio.to_thread(_agent, machine_id)
            st = await asyncio.to_thread(agent_client.status, deploy_id, agent)
            if st.get("healthy"):
                return True
            if st.get("start_error"):
                # the agent gave up before any server ran: nothing will move
                return False
            now_progress = (st.get("stage"), st.get("log_bytes"))
            if now_progress != progress:
                progress, last_move = now_progress, time.time()
        except agent_client.AgentError:
            pass
        if time.time() - last_move > STALL_TIMEOUT:
            log.info("deploy %s stopped moving for %ss — giving up", deploy_id, STALL_TIMEOUT)
            return False
        await asyncio.sleep(5)
    return False


async def _run_preflight(spec: Spec, machine_id: str | None = None,
                         deploy_id: str | None = None) -> list[dict] | None:
    try:
        agent = await asyncio.to_thread(_agent, machine_id)
        # by keyword: every agent_client call takes the agent last, and the
        # Pro module's machines are routed by that position
        result = await asyncio.to_thread(agent_client.preflight, spec.to_dict(), agent,
                                         deploy_id=deploy_id)
        return result.get("checks")
    except agent_client.AgentError as e:
        if machine_id is not None:
            # here a missing agent is not fatal (it may be starting); another
            # machine that cannot be reached is simply not usable
            return [{"name": "machine", "ok": False, "detail": str(e)}]
        log.warning("preflight could not reach the agent: %s", e)
        return None


async def _deploy_job(deploy_id: str) -> None:
    deploy = store.get(deploy_id)
    if deploy is None:
        return

    deploy.status = DeployState.CHECKING
    store.update(deploy)
    checks = await _run_preflight(deploy.spec, deploy.machine_id, deploy.id)
    deploy = store.get(deploy_id)
    if deploy is None:
        return
    deploy.preflight = checks
    failed = [c for c in checks or [] if not c.get("ok")]
    if failed:
        deploy.status = DeployState.FAILED
        deploy.error = "; ".join(f"{c['name']}: {c['detail']}" for c in failed)
        store.update(deploy)
        return

    deploy.status = DeployState.PROVISIONING
    store.update(deploy)
    try:
        agent = await asyncio.to_thread(_agent, deploy.machine_id)
        await asyncio.to_thread(agent_client.start, deploy.id, deploy.spec.to_dict(), agent)
        deploy = store.get(deploy_id)
        if deploy is None:
            return
        ok = await _wait_healthy(deploy_id, deploy.machine_id)
        deploy.status = DeployState.HEALTHY if ok else DeployState.FAILED
        if ok:
            try:
                st = await asyncio.to_thread(agent_client.status, deploy_id, agent)
                # the address as the agent sees it is what gets stored; for a
                # deploy elsewhere, Pro opens what makes it reachable from here
                deploy.remote_endpoint = st.get("endpoint")
                deploy.endpoint = deploy.remote_endpoint
                if deploy.machine_id is not None and pro_hooks.reachable_endpoint:
                    deploy.endpoint = await asyncio.to_thread(
                        pro_hooks.reachable_endpoint, deploy.machine_id, deploy.remote_endpoint)
                if st.get("auth_enforced") is False:
                    # the runtime came up ignoring its key file: the endpoint is
                    # reachable by anyone who finds the port
                    log.error(
                        "deploy %s is serving WITHOUT authentication — the runtime "
                        "did not apply its API key. Endpoint %s is open to anything "
                        "that can reach the port.", deploy_id, deploy.endpoint,
                    )
            except agent_client.AgentError as e:
                deploy.endpoint = None
                if deploy.machine_id is not None:
                    deploy.status = DeployState.FAILED
                    deploy.error = f"the model started but cannot be reached: {e}"
        else:
            deploy.error = await asyncio.to_thread(_why_it_died, deploy_id, deploy)
    except agent_client.AgentError as e:
        deploy = store.get(deploy_id)
        if deploy is None:
            return
        deploy.status = DeployState.FAILED
        deploy.error = str(e)
    store.update(deploy)


def _latest_metrics(deploy_id: str) -> dict | None:
    latest = store.latest_metrics(deploy_id)
    if latest is None:
        return None
    return metrics.derive(latest, None)


def _spark(deploy_id: str, limit: int = 30) -> list[float] | None:
    snaps = store.list_metrics(deploy_id, limit=limit + 1)
    if len(snaps) < 2:
        return None
    out = []
    for cur, prev in zip(snaps[1:], snaps[:-1]):
        dt = cur["ts"] - prev["ts"]
        if dt > 0 and cur["generation_tokens_total"] >= prev["generation_tokens_total"]:
            out.append(round((cur["generation_tokens_total"] - prev["generation_tokens_total"]) / dt, 1))
        else:
            out.append(0.0)
    return out


async def _metrics_loop() -> None:
    while True:
        await asyncio.sleep(10)
        for d in store.list():
            if d.status not in (DeployState.HEALTHY, DeployState.REDEPLOYING, DeployState.PROVISIONING):
                continue
            if not d.endpoint:
                continue
            try:
                agent = await asyncio.to_thread(_agent, d.machine_id)
                snap = await asyncio.to_thread(agent_client.metrics, d.id, agent)
                store.save_metrics(d.id, snap)
            except agent_client.AgentError as e:
                # expected while a model is still warming up or already gone
                log.debug("metrics unavailable for %s: %s", d.id, e)
            except Exception:
                log.exception("unexpected error scraping metrics for %s", d.id)


def _reconcile_stale(statuses: set[str] | None = None, remote: bool = True) -> None:
    """Mark deploys as failed when the underlying process/container is gone.

    `remote=False` skips deploys on other machines: at startup their
    connections are not open yet, and opening one per deploy here would hold
    the dashboard hostage to every server that happens to be down."""
    if statuses is None:
        statuses = {DeployState.HEALTHY, DeployState.REDEPLOYING, DeployState.PROVISIONING}
    for d in store.list():
        if d.status not in statuses:
            continue
        if not remote and d.machine_id is not None:
            continue
        try:
            st = agent_client.status(d.id, _agent(d.machine_id))
        except agent_client.AgentError:
            # an unanswered agent, or a machine whose network dropped, says
            # nothing about the model; only "not running" does
            continue
        if not st.get("running"):
            d.status = DeployState.FAILED
            # it used to say "Container is no longer running on the agent":
            # the wrong word for llama.cpp, a thing the user never saw, and
            # nothing to do about it
            d.error = ("the model stopped running"
                       + (f" on {_machine_name(d)}" if d.machine_id else " on this machine")
                       + " — press Redeploy to start it again")
            store.update(d)


async def _reconcile_loop() -> None:
    while True:
        await asyncio.sleep(10)
        try:
            await asyncio.to_thread(_reconcile_stale, {DeployState.HEALTHY})
        except Exception:
            log.exception("reconcile pass failed")


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/meta/capabilities")
async def meta_capabilities():
    """Proxy the agent's capabilities so the UI can pre-select a runtime."""
    try:
        return await asyncio.to_thread(agent_client.capabilities)
    except agent_client.AgentError:
        return {"gpu": False, "docker": False, "vllm": False,
                "recommended_runtime": "llama"}


@app.get("/meta/runtimes")
async def meta_runtimes(machine_id: str | None = None, user=Depends(_current_user)):
    """What a machine already has — vLLM, PyTorch, Docker, free disk."""
    try:
        return await asyncio.to_thread(agent_client.runtimes, _agent(machine_id))
    except agent_client.AgentError as e:
        raise HTTPException(status_code=502, detail=str(e)) from None


@app.post("/meta/runtimes/vllm")
async def meta_install_vllm(machine_id: str | None = None, user=Depends(_current_user)):
    """Install vLLM on a machine that has a GPU but no way to run it. Minutes
    and gigabytes, so it only ever happens because someone asked."""
    try:
        return await asyncio.to_thread(agent_client.install_vllm, _agent(machine_id))
    except agent_client.AgentError as e:
        raise HTTPException(status_code=502, detail=str(e)) from None


@app.get("/meta/model_fit")
async def meta_model_fit(model: str, runtime: str = "llama"):
    """Proxy the agent's VRAM/model fit suggestion for the deploy form."""
    try:
        return await asyncio.to_thread(agent_client.model_fit, model, runtime)
    except agent_client.AgentError:
        return {"ok": False, "reason": "unavailable"}


VERSION_FILE = Path(__file__).resolve().parent.parent / "VERSION"
# One build for everyone: there is a single repository to update from. What Pro
# adds is downloaded separately, by the account that paid for it.
REPO = "Ga0512/SursumAI"
REPO_BASE = f"https://github.com/{REPO}"


def _local_version() -> str:
    try:
        return VERSION_FILE.read_text().strip() or "?"
    except OSError:
        return "?"


def _latest_version() -> str:
    """The newest published release tag (v1.2.3 -> 1.2.3). Releases, not the
    branch tip: the installer only ever installs a tag."""
    url = f"https://api.github.com/repos/{REPO}/releases/latest"
    req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json",
                                               "User-Agent": "sursumai"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            tag = (json.load(resp).get("tag_name") or "").strip()
            return tag.lstrip("v") or "?"
    except Exception as e:
        log.info("could not check for updates: %s", e)
        return "?"


@app.get("/meta/config")
async def meta_config():
    """What the page needs to build the URL people copy.

    The dashboard is served by the web process and talks through its proxy, so
    it cannot know which port the central is on — and that port is the host's
    decision when SursumAI runs as a service."""
    return {"central_port": ports.CENTRAL_PORT}


@app.get("/meta/update")
async def meta_update():
    """Check whether a newer SursumAI version is available."""
    current = _local_version()
    latest = await asyncio.to_thread(_latest_version)
    return {
        "current": current,
        "latest": latest,
        "update_available": latest not in ("?", current),
    }


@app.post("/meta/update")
async def meta_update_apply(user=Depends(_current_user)):
    """Re-run the installer in the background, then restart on the new code."""
    import subprocess as sp
    latest = await asyncio.to_thread(_latest_version)
    if latest == "?":
        raise HTTPException(status_code=502, detail="could not find a published release to update to")
    tag = f"v{latest}"
    # the installer comes from the tag being installed, never from a branch
    fetch = f"curl -fsSL {REPO_BASE}/raw/{tag}/install.sh"
    env = {**os.environ, "SURSUMAI_VERSION": tag}
    try:
        sp.Popen(
            # the installer only replaces the code; the restart is what makes
            # the processes serve it (the CLI would otherwise see them up)
            ["bash", "-c", f'{fetch} | bash && exec "$HOME/.local/bin/sursumai" restart'], env=env,
            stdout=sp.DEVNULL, stderr=sp.DEVNULL,
            start_new_session=True,
        )
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"update failed to start: {e}") from e
    return {"status": "started", "version": latest,
            "note": "SursumAI will restart after the update"}


@app.post("/meta/uninstall")
async def meta_uninstall(req: UninstallRequest, user=Depends(_current_user)):
    """Remove SursumAI from this computer (`sursumai uninstall`), from the page.

    The password again, not just the session: this deletes the database and
    the downloaded models. Started detached and a moment later, so this answer
    reaches the page before the CLI stops the process sending it."""
    import subprocess as sp
    import sys
    if not authmod.verify_password(req.password, user.password_hash):
        raise HTTPException(status_code=403, detail="wrong password")
    cli = Path(__file__).resolve().parent.parent / "sursumai" / "bin" / "sursumai"
    try:
        sp.Popen(["bash", "-c", 'sleep 2; exec "$0" "$1" uninstall --yes', sys.executable, str(cli)],
                 stdout=sp.DEVNULL, stderr=sp.DEVNULL, start_new_session=True)
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"could not start the uninstall: {e}") from e
    return {"status": "started"}


# ---- the SursumAI account (Pro) ----
# Free needs no account. Buying Pro creates one on sursumai.com; the token from
# that account, pasted here, is what turns the Pro features on. The account
# belongs to the person, this endpoint belongs to the machine — anyone logged
# into this dashboard can connect or disconnect it, because a dashboard that
# runs on your own computer has no "admin".

class AccountRequest(BaseModel):
    token: str


@app.get("/meta/account")
async def meta_account(user=Depends(_current_user)):
    return account.status()


@app.post("/meta/account")
async def meta_account_connect(req: AccountRequest, user=Depends(_current_user)):
    try:
        ent = await asyncio.to_thread(account.connect, req.token)
    except account.AccountError as e:
        # the buyer reads this exact sentence, so it is theirs, not a stack trace
        raise HTTPException(status_code=422, detail=str(e)) from None
    log.info("account connected: %s (%s)", ent.email, ent.plan)

    status = account.status()
    if ent.plan == "pro":
        # download and turn Pro on now, so nothing has to be restarted
        try:
            await asyncio.to_thread(promodule.install)
            status["loaded"] = await asyncio.to_thread(_load_pro, app)
        except promodule.ProModuleError as e:
            # the account is fine; only the download failed, and it retries
            status["module_error"] = str(e)
    return status


async def _account_loop() -> None:
    """Ask the account service once a day whether this account is still Pro.

    Quiet by design: a failure changes nothing until the last signed answer
    actually expires, so our being down is invisible here.
    """
    while True:
        await asyncio.sleep(6 * 3600)
        try:
            await asyncio.to_thread(account.refresh)
            # used from the next start: the running one is already imported
            await asyncio.to_thread(promodule.update)
        except Exception:
            log.exception("checking the account failed")


@app.delete("/meta/account")
async def meta_account_disconnect(user=Depends(_current_user)):
    """Sign this machine out — how you move Pro to another computer."""
    account.disconnect()
    return account.status()


# ---- auth ----

@app.post("/auth/register", status_code=201)
async def register(req: RegisterRequest):
    email = req.email.strip().lower()
    if not EMAIL_RE.match(email):
        raise HTTPException(status_code=422, detail="invalid email")
    if len(req.password) < 8:
        raise HTTPException(status_code=422, detail="password must be at least 8 characters")
    if store.get_user_by_email(email):
        raise HTTPException(status_code=409, detail="email already registered")
    name = req.name.strip() or email.split("@")[0]
    user = store.create_user(email, name, authmod.hash_password(req.password))
    token = authmod.new_token()
    store.create_session(token, user.id, authmod.session_expiry())
    return {"token": token, "user": user.to_dict()}


@app.post("/auth/login")
async def login(req: LoginRequest):
    email = req.email.strip().lower()
    user = store.get_user_by_email(email)
    if user is None or not authmod.verify_password(req.password, user.password_hash):
        raise HTTPException(status_code=401, detail="invalid email or password")
    token = authmod.new_token()
    store.create_session(token, user.id, authmod.session_expiry())
    return {"token": token, "user": user.to_dict()}


@app.post("/auth/logout")
async def logout(creds: HTTPAuthorizationCredentials | None = Depends(bearer)):
    if creds is not None:
        store.delete_session(creds.credentials)
    return {"status": "logged out"}


@app.get("/auth/me")
async def me(user=Depends(_current_user)):
    return user.to_dict()


# ---- account API keys ----

@app.get("/api-keys")
async def list_api_keys(user=Depends(_current_user)):
    return store.list_api_keys(user.id)


@app.post("/api-keys", status_code=201)
async def create_api_key(req: ApiKeyRequest, user=Depends(_current_user)):
    name = (req.name or "").strip() or "API key"
    if len(name) > 60:
        raise HTTPException(status_code=422, detail="name too long")
    if len(store.list_api_keys(user.id)) >= 20:
        raise HTTPException(status_code=422, detail="too many keys — revoke one first")
    row, key = store.create_api_key(user.id, name)
    # the only time the plaintext ever leaves this process
    return {**row, "key": key}


@app.delete("/api-keys/{key_id}")
async def revoke_api_key(key_id: str, user=Depends(_current_user)):
    if not store.revoke_api_key(key_id, user.id):
        raise HTTPException(status_code=404, detail="API key not found")
    return {"status": "revoked"}


# ---- deploys ----

@app.post("/deploys", status_code=201)
async def create_deploy(req: DeployRequest, user=Depends(_current_user)):
    try:
        spec = _spec_from_request(req)
    except SpecError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    # every deploy gets its own bearer key; the runtime is started with
    # --api-key so the model endpoint is not open to whoever finds the port
    spec.api_key = authmod.new_deploy_key()
    if req.machine_id is not None:
        # checked by the API, not only hidden in the interface
        if pro_hooks.check_target is None:
            raise HTTPException(status_code=402, detail=PRO_REQUIRED)
        pro_hooks.check_target(req.machine_id, user)
    try:
        # store.create allocates the port under a lock; the UNIQUE index is
        # the last word, so two simultaneous creates cannot share one
        deploy = store.create(spec, user.id, machine_id=req.machine_id)
    except ports.NoPortAvailable as e:
        raise HTTPException(status_code=409, detail=str(e)) from None
    asyncio.create_task(_deploy_job(deploy.id))
    return deploy.to_dict()


@app.get("/deploys")
async def list_deploys(user=Depends(_current_user)):
    return [
        {**d.to_dict(), "metrics": _latest_metrics(d.id), "spark": _spark(d.id)}
        for d in store.list(user.id)
    ]


@app.get("/deploys/{deploy_id}")
async def get_deploy(deploy_id: str, user=Depends(_current_user)):
    deploy = _get_owned_deploy(deploy_id, user.id)
    out = {**deploy.to_dict(), "metrics": _latest_metrics(deploy_id), "spark": _spark(deploy_id)}
    if deploy.status in (DeployState.CHECKING, DeployState.PROVISIONING, DeployState.REDEPLOYING):
        try:
            agent = await asyncio.to_thread(_agent, deploy.machine_id)
            st = await asyncio.to_thread(agent_client.status, deploy_id, agent)
            out["stage"] = st.get("stage")
        except agent_client.AgentError:
            pass
    return out


@app.get("/deploys/{deploy_id}/metrics")
async def get_deploy_metrics(deploy_id: str, limit: int = 60, user=Depends(_current_user)):
    _get_owned_deploy(deploy_id, user.id)
    return {
        "deploy_id": deploy_id,
        "latest": _latest_metrics(deploy_id),
        "history": store.list_metrics(deploy_id, limit=min(max(limit, 1), 500)),
    }


@app.post("/deploys/{deploy_id}/redeploy")
async def redeploy(deploy_id: str, req: RedeployRequest, user=Depends(_current_user)):
    deploy = _get_owned_deploy(deploy_id, user.id)
    try:
        spec = _spec_from_request(req, base=deploy.spec)
    except SpecError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    spec.api_key = deploy.spec.api_key or authmod.new_deploy_key()
    # keep the port across a redeploy (the endpoint URL must not move); a
    # legacy deploy without one gets a real port now
    if ports.in_range(deploy.spec.port):
        spec.port = deploy.spec.port
    else:
        try:
            spec.port = store.allocate_port(exclude_id=deploy.id)
        except ports.NoPortAvailable as e:
            raise HTTPException(status_code=409, detail=str(e)) from None
    deploy.spec = spec
    deploy.status = DeployState.REDEPLOYING
    deploy.error = None
    store.update(deploy)
    store.clear_metrics(deploy_id)
    asyncio.create_task(_deploy_job(deploy.id))
    return deploy.to_dict()


@app.get("/deploys/{deploy_id}/logs")
async def get_logs(deploy_id: str, tail: int = 300, user=Depends(_current_user)):
    deploy = _get_owned_deploy(deploy_id, user.id)
    try:
        agent = await asyncio.to_thread(_agent, deploy.machine_id)
        content = await asyncio.to_thread(
            agent_client.logs, deploy_id, min(max(tail, 10), 5000), agent)
    except agent_client.AgentError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    return {"logs": content}


@app.get("/deploys/{deploy_id}/events")
async def get_events(deploy_id: str, limit: int = 100, user=Depends(_current_user)):
    """What happened to this deploy, newest first.

    Logs are the runtime's output and live on the machine; this is the
    deploy's own history, and it survives the log being trimmed, the agent
    restarting and the container being replaced. It answers the question a
    single overwritten `error` column never could: not "what is wrong now"
    but "what happened at 3am".
    """
    _get_owned_deploy(deploy_id, user.id)      # 404 unless it is theirs
    return {"events": store.list_events(deploy_id, min(max(limit, 1), 500))}


@app.post("/deploys/{deploy_id}/chat")
async def chat_with_deploy(deploy_id: str, req: ChatRequest, user=Depends(_current_user)):
    """Proxy a chat completion to the deploy's OpenAI-compatible endpoint.
    Supports streaming (SSE) when req.stream is true."""
    deploy = _get_owned_deploy(deploy_id, user.id)
    if not deploy.endpoint:
        raise HTTPException(status_code=409, detail=_no_endpoint(deploy))
    messages = await _sized_images(req.messages)
    payload: dict = {
        "model": deploy.spec.model,
        "messages": _add_no_think(messages) if _wants_no_thinking(req) else messages,
        "max_tokens": req.max_tokens,
        "stream": req.stream,
    }
    if req.temperature is not None:
        payload["temperature"] = req.temperature
    payload.update(_passthrough(req))
    if req.stream:
        return StreamingResponse(
            agent_client.chat_stream(deploy.endpoint, payload,
                                     api_key=deploy.spec.api_key),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
    try:
        result = await asyncio.to_thread(
            agent_client.chat, deploy.endpoint, payload, None, deploy.spec.api_key,
        )
    except agent_client.AgentError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e
    return result


@app.delete("/deploys/{deploy_id}")
async def destroy_deploy(deploy_id: str, user=Depends(_current_user)):
    deploy = _get_owned_deploy(deploy_id, user.id)
    deploy.status = DeployState.DESTROYING
    store.update(deploy)
    try:
        agent = await asyncio.to_thread(_agent, deploy.machine_id)
        await asyncio.to_thread(agent_client.stop, deploy.id, agent)
    except agent_client.AgentError as e:
        log.warning("could not stop %s on its agent: %s", deploy.id, e)
    if deploy.machine_id is not None and pro_hooks.on_destroy is not None:
        pro_hooks.on_destroy(deploy)
    store.delete(deploy_id)
    return {"status": "deleted"}


# ---- pools (model routing) ----

def _get_owned_pool(pool_id: str, user_id: str) -> Pool:
    pool = store.get_pool(pool_id)
    if pool is None or pool.user_id != user_id:
        raise HTTPException(status_code=404, detail="pool not found")
    return pool


def _check_pool_members(pool: Pool, user_id: str) -> None:
    deploy_ids = store.get_pool_models(pool.id)
    if not deploy_ids:
        deploy_ids = [d for d in (pool.weak_id, pool.strong_id, pool.judge_id) if d]
    for deploy_id in deploy_ids:
        deploy = store.get(deploy_id)
        if deploy is None or deploy.user_id != user_id:
            raise HTTPException(status_code=422, detail=f"deploy {deploy_id} not found")
        if deploy.status != DeployState.HEALTHY or not deploy.endpoint:
            raise HTTPException(status_code=422, detail=f"deploy {deploy_id} is not healthy")


@app.get("/pools")
async def list_pools(user=Depends(_current_user)):
    out = []
    for p in store.list_pools(user.id):
        d = p.to_dict()
        d["model_ids"] = store.get_pool_models(p.id) or [p.weak_id, p.strong_id]
        out.append(d)
    return out


def _resolve_pool_args(req: PoolRequest, user: object, for_update: bool = False):
    """Validate PoolRequest and return (name, model_ids, judge_id, mode)."""
    if req.mode not in ("escalation", "advisor", "stage", "round_robin", "classifier"):
        raise HTTPException(status_code=422, detail="invalid pool mode")
    name = (req.name or "").strip()
    if not name:
        raise HTTPException(status_code=422, detail="pool name required")
    if any(p.name == name and p.id != getattr(req, "_pool_id", None)
           for p in store.list_pools(user.id)):
        raise HTTPException(status_code=422, detail=f"pool name '{name}' already in use")
    if req.model_ids:
        model_ids = req.model_ids
        if len(model_ids) < 2:
            raise HTTPException(status_code=422, detail="pool needs at least 2 models")
        if len(set(model_ids)) != len(model_ids):
            raise HTTPException(status_code=422, detail="duplicate models in pool")
    else:
        if not req.weak_id or not req.strong_id:
            raise HTTPException(status_code=422, detail="model_ids or weak_id+strong_id required")
        if req.weak_id == req.strong_id:
            raise HTTPException(status_code=422, detail="weak and strong must be different deploys")
        model_ids = [req.weak_id, req.strong_id]
    return name, model_ids, req.judge_id, req.mode


@app.post("/pools", status_code=201)
async def create_pool(req: PoolRequest, user=Depends(_current_user)):
    name, model_ids, judge_id, mode = _resolve_pool_args(req, user)
    weak_id, strong_id = model_ids[0], model_ids[1]

    pool = store.create_pool(user.id, name, weak_id, strong_id, judge_id, mode)
    try:
        store.replace_pool_models(pool.id, model_ids)
        _check_pool_members(pool, user.id)
    except HTTPException:
        store.delete_pool(pool.id)
        raise
    out = pool.to_dict()
    out["model_ids"] = store.get_pool_models(pool.id)
    return out


@app.put("/pools/{pool_id}")
async def update_pool(pool_id: str, req: PoolRequest, user=Depends(_current_user)):
    pool = _get_owned_pool(pool_id, user.id)
    req._pool_id = pool_id
    name, model_ids, judge_id, mode = _resolve_pool_args(req, user)
    weak_id, strong_id = model_ids[0], model_ids[1]

    pool.name = name
    pool.weak_id = weak_id
    pool.strong_id = strong_id
    pool.judge_id = judge_id
    pool.mode = mode
    store.update_pool(pool)
    store.replace_pool_models(pool.id, model_ids)
    try:
        _check_pool_members(pool, user.id)
    except HTTPException:
        raise
    out = pool.to_dict()
    out["model_ids"] = store.get_pool_models(pool.id)
    return out


@app.delete("/pools/{pool_id}")
async def destroy_pool(pool_id: str, user=Depends(_current_user)):
    _get_owned_pool(pool_id, user.id)
    store.delete_pool(pool_id)
    return {"status": "deleted"}


@app.get("/pools/{pool_id}/log")
async def pool_log(pool_id: str, user=Depends(_current_user)):
    _get_owned_pool(pool_id, user.id)
    return store.list_router_log(pool_id=pool_id)


# ---- OpenAI-compatible router endpoint ----

def _openai_chunk(created: int, model: str, content: str | None = None,
                  reasoning: str | None = None,
                  finish: str | None = None) -> dict:
    delta: dict = {"role": "assistant"}
    if reasoning is not None:
        delta["reasoning_content"] = reasoning
    if content is not None:
        delta["content"] = content
    chunk: dict = {
        "id": f"chatcmpl-{uuid.uuid4().hex}",
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }
    return chunk


def _served_label(pool: Pool, model: str, decision: str) -> str:
    """What the client sees in `model`: the pool, the model that actually
    answered, and why it was picked."""
    return f"{pool.name} → {model} ({decision})"


CHUNK_SIZE = 80


def _replay_chunks(text: str, created: int, label: str, reasoning: bool = False):
    """Emit an already-generated answer as SSE deltas. Each chunk is the next
    slice of the text — never a growing prefix, which would make the client
    render the answer over and over."""
    for i in range(0, len(text), CHUNK_SIZE):
        piece = text[i:i + CHUNK_SIZE]
        chunk = (_openai_chunk(created, label, reasoning=piece) if reasoning
                 else _openai_chunk(created, label, piece))
        yield f"data: {json.dumps(chunk)}\n\n"


def _relabel_upstream(raw: bytes, label: str, session_id: str | None) -> bytes | None:
    """Rewrite `model` on a chunk coming straight from the chosen deploy so
    the client always sees which model answered. Returns None for [DONE],
    which the caller emits itself after the trailer."""
    line = raw.decode("utf-8", errors="replace")
    if not line.strip():
        return b"\n"
    if not line.startswith("data: "):
        return raw
    body = line[6:].strip()
    if body == "[DONE]":
        return None
    try:
        obj = json.loads(body)
    except ValueError:
        return raw
    obj["model"] = label
    if session_id is not None:
        obj["session_id"] = session_id
    return f"data: {json.dumps(obj)}\n\n".encode()


def _iter_router_stream(store: Store, pool: Pool, session: RouterSession,
                        user_id: str, messages: list[dict], created: int,
                        max_tokens: int, temperature: float | None,
                        extra: dict | None = None):
    """Stream a routed answer.

    When the mode can decide who answers before generating (stage,
    round_robin, classifier, or a latched session), tokens are forwarded live
    from the chosen deploy. The escalation/advisor modes have to read a first
    reply before they can route, so their answer is already complete by the
    time we get here and is replayed in chunks.
    """
    try:
        target = router_mod.pick_target(store, pool, session, messages)
    except Exception as e:
        yield f"data: {json.dumps({'error': str(e)})}\n\n"
        return

    if target is not None:
        deploy, decision = target
        label = _served_label(pool, deploy.spec.model, decision)
        payload: dict = {
            "model": deploy.spec.model,
            "messages": messages,
            "max_tokens": max_tokens,
            "stream": True,
        }
        if temperature is not None:
            payload["temperature"] = temperature
        payload.update(extra or {})
        for raw in agent_client.chat_stream(deploy.endpoint, payload,
                                            api_key=deploy.spec.api_key):
            out = _relabel_upstream(raw, label, session.id)
            if out is None:
                break
            yield out
        yield "data: [DONE]\n\n"
        store.log_router(session.id, pool.id, user_id, deploy.id, decision, 0, 0)
        return

    try:
        outcome = router_mod.route_turn(
            store, pool, session, user_id, messages, max_tokens, temperature, extra,
        )
    except Exception as e:
        yield f"data: {json.dumps({'error': str(e)})}\n\n"
        return

    label = _served_label(pool, outcome["served_model"], outcome["decision"])
    reasoning = outcome.get("reasoning") or ""
    if reasoning:
        yield from _replay_chunks(reasoning, created, label, reasoning=True)
    yield from _replay_chunks(outcome["content"], created, label)
    final = _openai_chunk(created, label, finish="stop")
    final["usage"] = outcome["usage"]
    final["session_id"] = session.id
    final["sursumai"] = {
        "pool": pool.name,
        "served_deploy": outcome["served"],
        "served_model": outcome["served_model"],
        "decision": outcome["decision"],
    }
    final["choices"][0]["delta"] = {}
    yield f"data: {json.dumps(final)}\n\n"
    yield "data: [DONE]\n\n"
    store.log_router(session.id, pool.id, user_id, outcome["served"],
                     outcome["decision"], outcome["usage"].get("total_tokens", 0), 0)


def _resolve_target(user: object, model: str):
    """What should answer this request?

    Returns ("deploy", deploy) or ("pool", pool). Resolution order, so a
    request is never ambiguous: the router, then an exact id, then a pool
    name, then a model name.
    """
    if model in ("router", "auto"):
        return "pool", _resolve_pool(user, "router")

    deploy = store.get(model)
    if deploy is not None and deploy.user_id == user.id:
        return "deploy", deploy

    pool = store.get_pool(model)
    if pool is not None and pool.user_id == user.id:
        return "pool", pool

    for candidate in store.list_pools(user.id):
        if candidate.name == model:
            return "pool", candidate

    # a model name, the way OpenAI clients address things
    matches = [d for d in store.list(user.id) if d.spec.model == model]
    healthy = [d for d in matches if d.status == DeployState.HEALTHY and d.endpoint]
    if healthy:
        return "deploy", healthy[0]
    if matches:
        # a healthy deploy with no address is not "not ready": it runs on
        # another machine whose connection is not open at this moment, and
        # "not ready (healthy)" sends the user to debug the model
        waiting = next((d for d in matches if d.status == DeployState.HEALTHY), None)
        raise HTTPException(
            status_code=422,
            detail=_no_endpoint(waiting) if waiting is not None
            else f"'{model}' is not running right now ({matches[0].status})"
                 " — open it in the dashboard and press Redeploy",
        )

    known = sorted({d.spec.model for d in store.list(user.id)
                    if d.status == DeployState.HEALTHY})
    raise HTTPException(
        status_code=404,
        detail=f"no model or pool called '{model}'"
               + (f" — you have: {', '.join(known)}" if known else
                  " — deploy a model first"),
    )


def _resolve_pool(user: object, model: str) -> Pool:
    if model == "router":
        pools = store.list_pools(user.id)
        if not pools:
            raise HTTPException(status_code=422, detail="no pool configured")
        return pools[0]
    pool = store.get_pool(model)
    if pool is None or pool.user_id != user.id:
        for candidate in store.list_pools(user.id):
            if candidate.name == model:
                pool = candidate
                break
    if pool is None or pool.user_id != user.id:
        raise HTTPException(status_code=404, detail=f"pool '{model}' not found")
    return pool


SESSION_TTL_SECONDS = 3600
SESSION_ID_MAX = 128


async def _chat_with_deploy(deploy, req: RouterChatRequest):
    """Serve one deployment directly, in OpenAI shape.

    The caller authenticated with their account key; the deployment's own key
    is internal and added here.
    """
    if deploy.status != DeployState.HEALTHY or not deploy.endpoint:
        raise HTTPException(
            status_code=422,
            detail=_no_endpoint(deploy) if deploy.status == DeployState.HEALTHY
            else f"{deploy.spec.model} is not ready ({deploy.status})")
    payload: dict = {
        "model": deploy.spec.model,
        "messages": req.messages,
        "max_tokens": req.max_tokens,
        "stream": req.stream,
    }
    if req.temperature is not None:
        payload["temperature"] = req.temperature
    payload.update(_passthrough(req))
    # llama-server answers with the file it loaded ("/models/Qwen3-1.7B-Q8_0.gguf")
    # as `model`. A client asked for a model by name and gets that name back.
    if req.stream:
        def as_requested():
            for raw in agent_client.chat_stream(deploy.endpoint, payload,
                                                api_key=deploy.spec.api_key):
                line = _relabel_upstream(raw, deploy.spec.model, None)
                yield b"data: [DONE]\n\n" if line is None else line
        return StreamingResponse(
            as_requested(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
    try:
        result = await asyncio.to_thread(
            agent_client.chat, deploy.endpoint, payload, None, deploy.spec.api_key)
    except agent_client.AgentError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e
    if isinstance(result, dict):
        result["model"] = deploy.spec.model
    return result


def _session_expired(session: RouterSession) -> bool:
    try:
        from datetime import datetime
        updated = datetime.fromisoformat(session.updated_at)
        if updated.tzinfo is None:
            from datetime import timezone
            updated = updated.replace(tzinfo=timezone.utc)
        age = time.time() - updated.timestamp()
        return age > SESSION_TTL_SECONDS
    except (ValueError, TypeError, OSError) as e:
        log.warning("unreadable router session timestamp %r: %s", session.updated_at, e)
        return False


@app.post("/v1/chat/completions")
async def openai_chat(req: RouterChatRequest, user=Depends(_api_user)):
    """OpenAI-compatible router endpoint. model="router" uses the user's
    default pool; model="<pool_id>" targets a specific pool.

    session_id may be any stable string (e.g. "harness:meu-pipeline"); the
    central keeps the routing state (streak/latch) under that key, scoped to
    the user + pool. Sessions expire after inactivity (latch resets)."""
    if not req.messages:
        raise HTTPException(status_code=422, detail="messages required")
    if _wants_no_thinking(req):
        req.messages = _add_no_think(req.messages)
    if req.session_id is not None and len(req.session_id) > SESSION_ID_MAX:
        raise HTTPException(status_code=422, detail="session_id too long")

    kind, target = _resolve_target(user, req.model)
    # after the target resolves: an unknown model is a cheap 404, and should
    # not cost a photo decode first
    req.messages = await _sized_images(req.messages)
    if kind == "deploy":
        return await _chat_with_deploy(target, req)

    pool = target
    session_id = req.session_id or uuid.uuid4().hex
    session = store.get_router_session(session_id)
    if session is None or session.pool_id != pool.id or session.user_id != user.id:
        session = RouterSession(id=session_id, pool_id=pool.id, user_id=user.id)
        store.upsert_router_session(session)
    elif _session_expired(session):
        session.streak = 0
        session.latched = False
        store.upsert_router_session(session)
    store.touch_router_session(session.id)
    created = int(time.time())
    if req.stream:
        return StreamingResponse(
            _iter_router_stream(store, pool, session, user.id, req.messages,
                                created, req.max_tokens, req.temperature,
                                _passthrough(req)),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
    try:
        outcome = await asyncio.to_thread(
            router_mod.route_turn, store, pool, session, user.id, req.messages,
            req.max_tokens, req.temperature, _passthrough(req),
        )
    except Exception as e:
        log.exception("router turn failed for pool %s", pool.id)
        raise HTTPException(status_code=502, detail=str(e)) from e
    store.log_router(session.id, pool.id, user.id, outcome["served"],
                     outcome["decision"], outcome["usage"].get("total_tokens", 0), 0)
    message: dict = {"role": "assistant", "content": outcome["content"]}
    if outcome.get("reasoning"):
        message["reasoning_content"] = outcome["reasoning"]
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex}",
        "object": "chat.completion",
        "created": created,
        "model": _served_label(pool, outcome["served_model"], outcome["decision"]),
        "choices": [{"index": 0, "message": message,
                     "finish_reason": "stop"}],
        "usage": outcome["usage"],
        "session_id": session.id,
        "sursumai": {
            "pool": pool.name,
            "served_deploy": outcome["served"],
            "served_model": outcome["served_model"],
            "decision": outcome["decision"],
        },
    }


@app.get("/v1/models")
async def openai_models(user=Depends(_api_user)):
    """Everything this account can address by name: the deployments, the
    pools, and the router."""
    data = []
    for d in store.list(user.id):
        if d.status == DeployState.HEALTHY and d.endpoint:
            data.append({
                "id": d.spec.model,
                "object": "model",
                "owned_by": "sursumai",
                "deploy_id": d.id,
                "runtime": d.spec.runtime,
            })
    pools = store.list_pools(user.id)
    for p in pools:
        members = []
        for deploy_id in (store.get_pool_models(p.id) or [p.weak_id, p.strong_id]):
            deploy = store.get(deploy_id)
            if deploy is not None:
                members.append({"deploy_id": deploy.id, "model": deploy.spec.model})
        data.append({
            "id": p.name,
            "object": "model",
            "owned_by": "sursumai",
            "pool_id": p.id,
            "mode": p.mode,
            "models": members,
        })
    if pools:
        data.append({"id": "router", "object": "model", "owned_by": "sursumai",
                     "pool_id": pools[0].id})
    return {"object": "list", "data": data}
