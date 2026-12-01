"""Redeploying a model that is running.

On a real Mac the redeploy of a healthy model was refused: "port 9000 is
already in use -- something outside SursumAI is listening on it". The thing
on the port was the model itself. Three faults made that:

- the preflight checked the port before anything stopped the old server, so
  a redeploy only ever worked on a model that had already died;
- the start launched a new llama-server without stopping the old one and
  overwrote the pid file, leaving the old one alive on the port and
  invisible -- an orphan;
- the pid file was the only way to find a server, so the orphan made the
  deploy read `failed` while it answered requests.
"""

import asyncio
import socket
import subprocess
import sys
import time
import uuid

import pytest

from agent import app as agent_app
from agent import executor, executor_llama
from core import ports
from core.spec import Spec

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="needs ps and POSIX signals")


@pytest.fixture
def logs_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(executor_llama, "LOGS_DIR", tmp_path)
    return tmp_path


def _fake_server(deploy_id):
    """A real process whose command line looks like this deploy's
    llama-server: the binary's name and its --api-key-file path."""
    key = str(executor_llama._key_file(deploy_id))
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)",
                             "llama-server", "--api-key-file", key])
    time.sleep(0.3)
    return proc


def _gone(proc, within=5.0):
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return True
        time.sleep(0.05)
    return False


# ---- an orphan is found, adopted and stopped ----

@posix_only
def test_an_orphan_is_found_by_its_command_line(logs_dir):
    deploy_id = uuid.uuid4().hex
    proc = _fake_server(deploy_id)
    try:
        assert proc.pid in executor_llama._binary_find(deploy_id)
    finally:
        proc.kill()


@posix_only
def test_a_lost_pid_file_no_longer_reads_as_dead(logs_dir):
    """The deploy read `failed` while it served requests."""
    deploy_id = uuid.uuid4().hex
    proc = _fake_server(deploy_id)
    try:
        assert not executor_llama._pid_file(deploy_id).exists()
        assert executor_llama.is_running(deploy_id)
        assert executor_llama._pid_from_file(deploy_id) == proc.pid, "the orphan was not adopted"
    finally:
        proc.kill()


@posix_only
def test_stop_reaches_the_orphan_behind_a_stale_pid_file(logs_dir):
    """The pid file names a newer server that died; the old one still holds
    the port."""
    deploy_id = uuid.uuid4().hex
    proc = _fake_server(deploy_id)
    executor_llama._pid_file(deploy_id).write_text("999999")
    try:
        executor_llama._binary_stop(deploy_id)
        assert _gone(proc), "the orphan survived the stop"
    finally:
        proc.kill()


@posix_only
def test_another_deploys_server_is_left_alone(logs_dir):
    """The signature is the full deploy id: a server of another deploy, or
    any other llama-server, is never touched."""
    mine, theirs = uuid.uuid4().hex, uuid.uuid4().hex
    proc = _fake_server(theirs)
    try:
        assert executor_llama._binary_find(mine) == []
        executor_llama._binary_stop(mine)
        assert proc.poll() is None, "stopped a server that belongs to another deploy"
    finally:
        proc.kill()


# ---- the preflight of a redeploy ----

@pytest.fixture
def held_port(monkeypatch):
    """A deploy-range port with something really listening on it."""
    monkeypatch.setattr(agent_app, "PORT_RELEASE_WAIT", 0.3)
    for port in range(ports.PORT_MAX, ports.PORT_MIN - 1, -1):
        sock = socket.socket()
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            sock.close()
            continue
        sock.listen()
        yield port
        sock.close()
        return
    pytest.skip("no free port in the deploy range")


def test_a_redeploy_may_find_its_own_server_on_the_port(held_port, monkeypatch):
    monkeypatch.setattr(agent_app, "_serving", lambda deploy_id: deploy_id == "d1")
    spec = Spec(model="org/m", runtime="llama", port=held_port)
    started = time.monotonic()
    check = agent_app._port_check(spec, "d1")
    assert check["ok"], check["detail"]
    assert time.monotonic() - started < 0.25, "waited for a port it already knew was its own"


def test_a_stranger_on_the_port_is_still_refused(held_port, monkeypatch):
    """Only this deploy's own server is excused: the check still protects
    against anything else listening there."""
    monkeypatch.setattr(agent_app, "_serving", lambda deploy_id: False)
    spec = Spec(model="org/m", runtime="llama", port=held_port)
    assert not agent_app._port_check(spec, "d1")["ok"]


def test_a_new_deploy_is_never_excused(held_port, monkeypatch):
    """A first deploy has no deploy_id in the preflight, so nothing on its
    port can be its own."""
    monkeypatch.setattr(agent_app, "_serving", lambda deploy_id: True)
    spec = Spec(model="org/m", runtime="llama", port=held_port)
    assert not agent_app._port_check(spec)["ok"]


# ---- the start replaces, in that order ----

@pytest.fixture
def recorded(monkeypatch):
    order = []

    def slow_stop(name):
        def _stop(deploy_id):
            time.sleep(0.3)      # a real stop waits for the process to exit
            order.append(name)
        return _stop

    monkeypatch.setattr(executor, "stop", slow_stop("stop vllm"))
    monkeypatch.setattr(executor_llama, "stop", slow_stop("stop llama"))
    monkeypatch.setattr(executor_llama, "start", lambda spec, d: order.append("start"))
    monkeypatch.setattr(agent_app, "_persist_spec", lambda d, s: None)
    monkeypatch.setattr(agent_app.ports, "wait_until_free", lambda *a, **kw: True)
    return order


def test_the_old_server_is_gone_before_the_agent_answers(recorded):
    """The 1.0.32 bug, on a real Mac: the stop ran in the background after
    the agent had answered, the central's first poll found the OLD server
    healthy and called the redeploy done, and the reconcile then caught the
    gap before the new one and marked the deploy failed -- while the new
    server came up healthy."""
    from fastapi.testclient import TestClient

    spec = Spec(model="org/m", runtime="llama", port=9000)
    with TestClient(agent_app.app) as client:
        resp = client.post("/deploys", json={"deploy_id": "d1", "spec": spec.to_dict()},
                           headers={"X-Agent-Key": "test-agent-key"})
        recorded.append("answered")
        time.sleep(0.2)          # let the background start run
    assert resp.status_code == 202, resp.text
    assert recorded.index("stop llama") < recorded.index("answered"), \
        "the central was told to start polling while the old server still answered"
    assert recorded.index("stop vllm") < recorded.index("answered"), \
        "a redeploy that changed runtime would leave the old one running"
    assert recorded.index("start") > recorded.index("stop llama")


# ---- the central says which deploy it is ----

def test_the_central_names_the_deploy_in_its_preflight(tmp_path, monkeypatch):
    from central import app as central_app
    from central.db import Store

    store = Store(path=tmp_path / "r.db")
    monkeypatch.setattr(central_app, "store", store)
    deploy = store.create(Spec(model="org/m", runtime="llama", port=9000), "u1")
    seen = {}

    async def preflight(spec, machine_id=None, deploy_id=None):
        seen["deploy_id"] = deploy_id
        return [{"name": "stop-here", "ok": False, "detail": "test"}]

    monkeypatch.setattr(central_app, "_run_preflight", preflight)
    asyncio.run(central_app._deploy_job(deploy.id))
    assert seen["deploy_id"] == deploy.id


def test_the_agent_client_sends_it(monkeypatch):
    from central import agent_client
    sent = {}
    monkeypatch.setattr(agent_client, "_request",
                        lambda method, path, body=None, **kw: sent.update(body=body) or {})
    agent_client.preflight({"model": "m"}, None, deploy_id="d1")
    assert sent["body"]["deploy_id"] == "d1"
    agent_client.preflight({"model": "m"})
    assert "deploy_id" not in sent["body"], "a new deploy must not claim a port as its own"
