from __future__ import annotations

import json
import os
import urllib.error
import urllib.request

from core import keys

# The agent on this machine. Every call also takes `agent=<url>`: a deploy can
# live on another machine, and the central is the only process that knows which
# one. Nothing chooses a different agent yet — this is the seam for it.
AGENT_URL = os.environ.get("AGENT_URL", "http://localhost:8010")
AGENT_KEY = keys.load_or_create_agent_key()

# How long to wait for one completion. A reasoning model on a laptop GPU can
# think for minutes on a hard question: the old fixed 180s cut Qwen3-0.6B off on
# roughly half of GSM8K and reported it as "unreachable" while it was still
# working. Generous by default, tunable for slower machines.
CHAT_TIMEOUT = float(os.environ.get("SURSUMAI_CHAT_TIMEOUT", 900))


def _is_timeout(e: BaseException) -> bool:
    reason = getattr(e, "reason", e)
    return (isinstance(e, TimeoutError)
            or isinstance(reason, TimeoutError)
            or "timed out" in str(e))


def _unreachable(endpoint: str, e: BaseException, timeout: float) -> str:
    """Say what actually happened. A model that is busy thinking is not a model
    that is down, and telling the user it is unreachable sends them to debug
    the wrong thing."""
    if _is_timeout(e):
        return (f"the model took longer than {timeout:.0f}s to answer — it is "
                f"still running; raise SURSUMAI_CHAT_TIMEOUT for long reasoning")
    return f"deploy unreachable at {endpoint}: {e}"


class AgentError(Exception):
    pass


def _request(method: str, path: str, body: dict | None = None, timeout: float = 30.0,
             agent: str | None = None) -> dict:
    base = (agent or AGENT_URL).rstrip("/")
    url = base + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    req.add_header("X-Agent-Key", AGENT_KEY)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read().decode()).get("detail", "")
        except Exception:
            detail = ""
        raise AgentError(f"agent {method} {path}: HTTP {e.code} {detail}") from None
    except (urllib.error.URLError, OSError) as e:
        raise AgentError(f"agent unreachable at {base}: {e}") from None


# The preflight waits up to SURSUMAI_PORT_WAIT (90 s) for a port the previous
# model is still letting go of. Asking for 60 s meant a legitimate wait came
# back as "agent unreachable", which sent people to debug a machine that was
# answering perfectly — seen on a real GPU while redeploying.
PREFLIGHT_TIMEOUT = float(os.environ.get("SURSUMAI_PORT_WAIT", 90)) + 30


def start(deploy_id: str, spec: dict, agent: str | None = None) -> dict:
    # starting loads the model and may wait for a port, like the preflight
    return _request("POST", "/deploys", {"deploy_id": deploy_id, "spec": spec},
                    timeout=PREFLIGHT_TIMEOUT, agent=agent)


def preflight(spec: dict, agent: str | None = None, deploy_id: str | None = None) -> dict:
    body: dict = {"spec": spec}
    if deploy_id:
        # lets the agent tell this deploy's own server from a stranger on the
        # port; an older agent ignores the field and behaves as before
        body["deploy_id"] = deploy_id
    return _request("POST", "/preflight", body,
                    timeout=PREFLIGHT_TIMEOUT, agent=agent)


def status(deploy_id: str, agent: str | None = None) -> dict:
    return _request("GET", f"/deploys/{deploy_id}/status", agent=agent)


def install_vllm(agent: str | None = None) -> dict:
    """Ask a machine to install vLLM in its own environment. Returns at once."""
    return _request("POST", "/runtimes/vllm", {}, agent=agent)


def runtimes(agent: str | None = None) -> dict:
    return _request("GET", "/runtimes", agent=agent)


def capabilities(agent: str | None = None) -> dict:
    return _request("GET", "/capabilities", agent=agent)


def model_fit(model: str, runtime: str, agent: str | None = None) -> dict:
    from urllib.parse import quote
    return _request("GET", f"/model_fit?model={quote(model)}&runtime={runtime}", agent=agent)


def logs(deploy_id: str, tail: int = 300, agent: str | None = None) -> str:
    return _request("GET", f"/deploys/{deploy_id}/logs?tail={tail}", agent=agent).get("logs", "")


def metrics(deploy_id: str, agent: str | None = None) -> dict:
    return _request("GET", f"/deploys/{deploy_id}/metrics", agent=agent)


def chat(endpoint: str, payload: dict, timeout: float | None = None,
         api_key: str | None = None) -> dict:
    """POST a chat completion to a deploy's OpenAI-compatible endpoint."""
    timeout = CHAT_TIMEOUT if timeout is None else timeout
    url = endpoint.rstrip("/") + "/chat/completions"
    data = json.dumps(payload).encode()
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    if api_key:
        req.add_header("Authorization", f"Bearer {api_key}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read().decode()).get("error", {}).get("message", "")
        except Exception:
            detail = ""
        raise AgentError(f"chat failed: HTTP {e.code} {detail}") from None
    except (urllib.error.URLError, OSError) as e:
        raise AgentError(_unreachable(endpoint, e, timeout)) from None


def chat_stream(endpoint: str, payload: dict, timeout: float | None = None,
                api_key: str | None = None):
    """Generator that forwards raw SSE bytes from a streaming chat completion.

    Runs inside the central's threadpool (StreamingResponse), so the blocking
    urllib loop does not stall the event loop.
    """
    timeout = CHAT_TIMEOUT if timeout is None else timeout
    url = endpoint.rstrip("/") + "/chat/completions"
    data = json.dumps(payload).encode()
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    if api_key:
        req.add_header("Authorization", f"Bearer {api_key}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            for line in resp:
                yield line
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read().decode()).get("error", {}).get("message", "")
        except Exception:
            detail = ""
        yield f'data: {json.dumps({"error": detail or f"HTTP {e.code}"})}\n\n'.encode()
    except (urllib.error.URLError, OSError) as e:
        yield f'data: {json.dumps({"error": _unreachable(endpoint, e, timeout)})}\n\n'.encode()


def stop(deploy_id: str, agent: str | None = None) -> None:
    _request("POST", f"/deploys/{deploy_id}/stop", agent=agent)
