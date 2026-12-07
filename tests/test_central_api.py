"""The central's HTTP surface: auth, ownership and pool validation.

The agent is faked, so no model is ever started. What matters here is that one
user can never see or touch another user's deployments.
"""

import pytest

fastapi_testclient = pytest.importorskip("fastapi.testclient")
TestClient = fastapi_testclient.TestClient

from central import app as central_app  # noqa: E402
from central.db import DeployState, Store  # noqa: E402


@pytest.fixture
def client(tmp_path, monkeypatch):
    """A central with its own database and an agent that never runs anything."""
    store = Store(path=tmp_path / "api.db")
    monkeypatch.setattr(central_app, "store", store)
    monkeypatch.setattr(central_app.router_mod, "Store", Store, raising=False)

    async def _noop_job(deploy_id):
        return None

    monkeypatch.setattr(central_app, "_deploy_job", _noop_job)
    monkeypatch.setattr(central_app, "_reconcile_stale", lambda *a, **kw: None)
    with TestClient(central_app.app) as c:
        c.store = store
        yield c


def _register(client, email="a@b.com", password="hunter2hunter2"):
    resp = client.post("/auth/register", json={"email": email, "password": password})
    assert resp.status_code == 201, resp.text
    return resp.json()["token"]


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def _make_deploy(client, token, model="org/m", healthy=True):
    resp = client.post("/deploys", json={"model": model, "runtime": "llama"},
                       headers=_auth(token))
    assert resp.status_code == 201, resp.text
    deploy_id = resp.json()["id"]
    if healthy:
        deploy = client.store.get(deploy_id)
        deploy.status = DeployState.HEALTHY
        deploy.endpoint = f"http://localhost:{deploy.spec.port}/v1"
        client.store.update(deploy)
    return deploy_id


# ---- registration and login ----

def test_register_returns_a_working_token(client):
    token = _register(client)
    assert client.get("/auth/me", headers=_auth(token)).json()["email"] == "a@b.com"


def test_email_is_normalised(client):
    _register(client, email="A@B.com")
    assert client.post("/auth/login",
                       json={"email": "a@b.com", "password": "hunter2hunter2"}).status_code == 200


@pytest.mark.parametrize("email", ["nope", "a@b", "@b.com", "a b@c.com"])
def test_invalid_emails_are_refused(client, email):
    resp = client.post("/auth/register", json={"email": email, "password": "hunter2hunter2"})
    assert resp.status_code == 422


def test_short_passwords_are_refused(client):
    resp = client.post("/auth/register", json={"email": "a@b.com", "password": "short"})
    assert resp.status_code == 422


def test_an_email_cannot_register_twice(client):
    _register(client)
    resp = client.post("/auth/register", json={"email": "a@b.com", "password": "hunter2hunter2"})
    assert resp.status_code == 409


def test_a_wrong_password_is_rejected(client):
    _register(client)
    resp = client.post("/auth/login", json={"email": "a@b.com", "password": "wrongwrongwrong"})
    assert resp.status_code == 401


def test_logout_invalidates_the_token(client):
    token = _register(client)
    client.post("/auth/logout", headers=_auth(token))
    assert client.get("/auth/me", headers=_auth(token)).status_code == 401


def test_the_plaintext_token_is_never_stored(client):
    token = _register(client)
    rows = client.store._conn.execute("SELECT token_hash FROM sessions").fetchall()
    assert rows and all(r["token_hash"] != token for r in rows)


# ---- everything else needs a token ----

@pytest.mark.parametrize("method,path", [
    ("GET", "/deploys"),
    ("POST", "/deploys"),
    ("GET", "/deploys/x"),
    ("DELETE", "/deploys/x"),
    ("GET", "/deploys/x/logs"),
    ("GET", "/deploys/x/metrics"),
    ("POST", "/deploys/x/chat"),
    ("GET", "/pools"),
    ("POST", "/pools"),
    ("GET", "/auth/me"),
    ("POST", "/v1/chat/completions"),
    ("GET", "/v1/models"),
])
def test_the_api_is_closed_without_a_token(client, method, path):
    assert client.request(method, path, json={}).status_code == 401


def test_a_made_up_token_is_rejected(client):
    assert client.get("/deploys", headers=_auth("not-a-real-token")).status_code == 401


# ---- ownership ----

def test_a_user_only_sees_their_own_deploys(client):
    alice, bob = _register(client, "alice@x.com"), _register(client, "bob@x.com")
    _make_deploy(client, alice)

    assert len(client.get("/deploys", headers=_auth(alice)).json()) == 1
    assert client.get("/deploys", headers=_auth(bob)).json() == []


@pytest.mark.parametrize("method,suffix", [
    ("GET", ""), ("DELETE", ""), ("GET", "/logs"), ("GET", "/metrics"),
])
def test_another_users_deploy_is_not_found(client, method, suffix):
    alice, bob = _register(client, "alice@x.com"), _register(client, "bob@x.com")
    deploy_id = _make_deploy(client, alice)
    resp = client.request(method, f"/deploys/{deploy_id}{suffix}", headers=_auth(bob))
    assert resp.status_code == 404


def test_another_users_deploy_cannot_be_chatted_with(client):
    alice, bob = _register(client, "alice@x.com"), _register(client, "bob@x.com")
    deploy_id = _make_deploy(client, alice)
    resp = client.post(f"/deploys/{deploy_id}/chat",
                       json={"messages": [{"role": "user", "content": "hi"}]},
                       headers=_auth(bob))
    assert resp.status_code == 404


def test_a_pool_cannot_be_built_from_another_users_deploys(client):
    alice, bob = _register(client, "alice@x.com"), _register(client, "bob@x.com")
    a, b = _make_deploy(client, alice), _make_deploy(client, alice)
    resp = client.post("/pools", json={"name": "p", "model_ids": [a, b]},
                       headers=_auth(bob))
    assert resp.status_code == 422


# ---- deploys ----

def test_a_new_deploy_gets_a_port_and_an_internal_key(client):
    token = _register(client)
    body = client.post("/deploys", json={"model": "org/m", "runtime": "llama"},
                       headers=_auth(token)).json()
    assert 9000 <= body["spec"]["port"] <= 9099
    # internal: it locks the model port, the user holds an account key instead
    assert client.store.get(body["id"]).spec.api_key.startswith("sk-internal-")


def test_the_internal_key_is_never_handed_out(client):
    token = _register(client)
    deploy_id = _make_deploy(client, token)
    for body in (client.get(f"/deploys/{deploy_id}", headers=_auth(token)).json(),
                 client.get("/deploys", headers=_auth(token)).json()[0]):
        assert "api_key" not in body["spec"]
        assert "sk-internal-" not in str(body)


def test_deploys_never_share_a_port(client):
    token = _register(client)
    seen = {client.post("/deploys", json={"model": "org/m", "runtime": "llama"},
                        headers=_auth(token)).json()["spec"]["port"] for _ in range(25)}
    assert len(seen) == 25


def test_an_invalid_spec_is_refused(client):
    token = _register(client)
    resp = client.post("/deploys", json={"model": "org/m", "runtime": "ollama"},
                       headers=_auth(token))
    assert resp.status_code == 422


def test_the_hf_token_is_never_echoed_back(client):
    token = _register(client)
    body = client.post("/deploys",
                       json={"model": "org/m", "runtime": "llama", "hf_token": "hf_secret"},
                       headers=_auth(token)).json()
    assert body["spec"]["hf_token"] == "***"


def test_a_redeploy_keeps_the_port_and_the_key(client):
    token = _register(client)
    deploy_id = _make_deploy(client, token)
    before = client.store.get(deploy_id).spec
    after = client.post(f"/deploys/{deploy_id}/redeploy", json={"max_tokens": 99},
                        headers=_auth(token)).json()["spec"]
    assert after["port"] == before.port
    assert client.store.get(deploy_id).spec.api_key == before.api_key
    assert after["max_tokens"] == 99


def test_destroying_a_deploy_removes_it(client):
    token = _register(client)
    deploy_id = _make_deploy(client, token)
    assert client.delete(f"/deploys/{deploy_id}", headers=_auth(token)).status_code == 200
    assert client.get(f"/deploys/{deploy_id}", headers=_auth(token)).status_code == 404


# ---- pools ----

def test_a_pool_needs_at_least_two_models(client):
    token = _register(client)
    a = _make_deploy(client, token)
    resp = client.post("/pools", json={"name": "p", "model_ids": [a]}, headers=_auth(token))
    assert resp.status_code == 422


def test_a_pool_rejects_the_same_model_twice(client):
    token = _register(client)
    a = _make_deploy(client, token)
    resp = client.post("/pools", json={"name": "p", "model_ids": [a, a]},
                       headers=_auth(token))
    assert resp.status_code == 422


def test_a_pool_rejects_an_unhealthy_model(client):
    token = _register(client)
    a = _make_deploy(client, token)
    b = _make_deploy(client, token, healthy=False)
    resp = client.post("/pools", json={"name": "p", "model_ids": [a, b]},
                       headers=_auth(token))
    assert resp.status_code == 422


def test_a_rejected_pool_is_not_left_behind(client):
    """The pool row is created before its members are checked — a failed
    check must roll it back, not leave a half-built pool in the list."""
    token = _register(client)
    a = _make_deploy(client, token)
    b = _make_deploy(client, token, healthy=False)
    client.post("/pools", json={"name": "p", "model_ids": [a, b]}, headers=_auth(token))
    assert client.get("/pools", headers=_auth(token)).json() == []


def test_pool_names_are_unique_per_user(client):
    token = _register(client)
    a, b = _make_deploy(client, token), _make_deploy(client, token)
    client.post("/pools", json={"name": "p", "model_ids": [a, b]}, headers=_auth(token))
    resp = client.post("/pools", json={"name": "p", "model_ids": [a, b]},
                       headers=_auth(token))
    assert resp.status_code == 422


def test_an_unknown_pool_mode_is_refused(client):
    token = _register(client)
    a, b = _make_deploy(client, token), _make_deploy(client, token)
    resp = client.post("/pools", json={"name": "p", "model_ids": [a, b], "mode": "magic"},
                       headers=_auth(token))
    assert resp.status_code == 422


def test_a_pool_keeps_every_model_it_was_given(client):
    """A pool of 4 must stay a pool of 4 — not collapse to weak/strong."""
    token = _register(client)
    ids = [_make_deploy(client, token, model=f"org/m{i}") for i in range(4)]
    body = client.post("/pools", json={"name": "p", "model_ids": ids, "mode": "classifier"},
                       headers=_auth(token)).json()
    assert body["model_ids"] == ids


def test_a_pool_can_be_renamed_and_remoded(client):
    token = _register(client)
    ids = [_make_deploy(client, token, model=f"org/m{i}") for i in range(3)]
    pool_id = client.post("/pools", json={"name": "p", "model_ids": ids},
                          headers=_auth(token)).json()["id"]
    body = client.put(f"/pools/{pool_id}",
                      json={"name": "renamed", "model_ids": ids, "mode": "stage"},
                      headers=_auth(token)).json()
    assert body["name"] == "renamed" and body["mode"] == "stage"


def test_another_users_pool_is_not_found(client):
    alice, bob = _register(client, "alice@x.com"), _register(client, "bob@x.com")
    ids = [_make_deploy(client, alice), _make_deploy(client, alice)]
    pool_id = client.post("/pools", json={"name": "p", "model_ids": ids},
                          headers=_auth(alice)).json()["id"]
    assert client.delete(f"/pools/{pool_id}", headers=_auth(bob)).status_code == 404
    assert client.get(f"/pools/{pool_id}/log", headers=_auth(bob)).status_code == 404


# ---- router endpoint ----

def test_the_router_needs_a_pool(client):
    token = _register(client)
    resp = client.post("/v1/chat/completions",
                       json={"model": "router", "messages": [{"role": "user", "content": "hi"}]},
                       headers=_auth(token))
    assert resp.status_code == 422


def test_the_router_needs_messages(client):
    token = _register(client)
    resp = client.post("/v1/chat/completions", json={"model": "router", "messages": []},
                       headers=_auth(token))
    assert resp.status_code == 422


def test_an_unknown_pool_is_not_found(client):
    token = _register(client)
    a, b = _make_deploy(client, token), _make_deploy(client, token)
    client.post("/pools", json={"name": "p", "model_ids": [a, b]}, headers=_auth(token))
    resp = client.post("/v1/chat/completions",
                       json={"model": "nope", "messages": [{"role": "user", "content": "hi"}]},
                       headers=_auth(token))
    assert resp.status_code == 404


def test_an_oversized_session_id_is_refused(client):
    token = _register(client)
    a, b = _make_deploy(client, token), _make_deploy(client, token)
    client.post("/pools", json={"name": "p", "model_ids": [a, b]}, headers=_auth(token))
    resp = client.post("/v1/chat/completions",
                       json={"model": "router", "session_id": "x" * 500,
                             "messages": [{"role": "user", "content": "hi"}]},
                       headers=_auth(token))
    assert resp.status_code == 422


def test_models_lists_deployments_pools_and_the_router(client):
    token = _register(client)
    ids = [_make_deploy(client, token, model=f"org/m{i}") for i in range(3)]
    client.post("/pools", json={"name": "p", "model_ids": ids}, headers=_auth(token))
    data = client.get("/v1/models", headers=_auth(token)).json()["data"]
    listed = [d["id"] for d in data]
    # addressable by model name, like any OpenAI client expects
    assert {"org/m0", "org/m1", "org/m2"} <= set(listed)
    assert "p" in listed and "router" in listed
    pool_entry = next(d for d in data if d["id"] == "p")
    assert [m["model"] for m in pool_entry["models"]] == ["org/m0", "org/m1", "org/m2"]


def test_health_needs_no_token(client):
    assert client.get("/health").json() == {"status": "ok"}


# ---- account API keys ----

def _api_key(client, token, name="test key"):
    resp = client.post("/api-keys", json={"name": name}, headers=_auth(token))
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_a_key_belongs_to_the_account_not_to_a_model(client):
    """One key, every deployment — the way OpenAI and Anthropic work."""
    token = _register(client)
    for i in range(3):
        _make_deploy(client, token, model=f"org/m{i}")
    key = _api_key(client, token)["key"]
    listed = client.get("/v1/models", headers=_auth(key)).json()["data"]
    assert {"org/m0", "org/m1", "org/m2"} <= {d["id"] for d in listed}


def test_you_can_hold_several_keys(client):
    token = _register(client)
    first, second = _api_key(client, token, "laptop"), _api_key(client, token, "ci")
    assert first["key"] != second["key"]
    assert {k["name"] for k in client.get("/api-keys", headers=_auth(token)).json()} == {
        "laptop", "ci"}


def test_the_plaintext_key_is_returned_once_and_never_stored(client):
    token = _register(client)
    key = _api_key(client, token)["key"]
    listed = client.get("/api-keys", headers=_auth(token)).json()
    assert all("key" not in k for k in listed)
    rows = client.store._conn.execute("SELECT key_hash, display FROM api_keys").fetchall()
    assert all(r["key_hash"] != key for r in rows)
    assert all(key not in r["display"] for r in rows)


def test_a_listed_key_is_recognisable_without_being_readable(client):
    token = _register(client)
    key = _api_key(client, token)["key"]
    shown = client.get("/api-keys", headers=_auth(token)).json()[0]["display"]
    assert shown.startswith("sk-sursum-") and shown.endswith(key[-4:])
    assert shown != key


def test_a_revoked_key_stops_working(client):
    token = _register(client)
    created = _api_key(client, token)
    key = created["key"]
    assert client.get("/v1/models", headers=_auth(key)).status_code == 200
    assert client.delete(f"/api-keys/{created['id']}",
                         headers=_auth(token)).status_code == 200
    assert client.get("/v1/models", headers=_auth(key)).status_code == 401


def test_a_revoked_key_disappears_from_the_list(client):
    token = _register(client)
    created = _api_key(client, token)
    client.delete(f"/api-keys/{created['id']}", headers=_auth(token))
    assert client.get("/api-keys", headers=_auth(token)).json() == []


def test_a_made_up_key_is_rejected(client):
    _register(client)
    assert client.get("/v1/models",
                      headers=_auth("sk-sursum-nonsense")).status_code == 401


def test_another_users_key_cannot_be_revoked(client):
    alice, bob = _register(client, "alice@x.com"), _register(client, "bob@x.com")
    created = _api_key(client, alice)
    assert client.delete(f"/api-keys/{created['id']}",
                         headers=_auth(bob)).status_code == 404


def test_a_key_sees_only_its_own_account(client):
    alice, bob = _register(client, "alice@x.com"), _register(client, "bob@x.com")
    _make_deploy(client, alice, model="alice/model")
    bob_key = _api_key(client, bob)["key"]
    listed = client.get("/v1/models", headers=_auth(bob_key)).json()["data"]
    assert "alice/model" not in {d["id"] for d in listed}


# ---- what a key may do ----

@pytest.mark.parametrize("method,path", [
    ("GET", "/deploys"),
    ("POST", "/deploys"),
    ("DELETE", "/deploys/x"),
    ("GET", "/api-keys"),
    ("POST", "/api-keys"),
    ("POST", "/pools"),
])
def test_an_api_key_cannot_manage_the_account(client, method, path):
    """A key that leaks out of an inference script must not be able to destroy
    deployments or mint more keys."""
    token = _register(client)
    key = _api_key(client, token)["key"]
    assert client.request(method, path, json={}, headers=_auth(key)).status_code == 403


def test_a_session_still_works_for_inference(client):
    """The browser has no API key; it uses the session it already has."""
    token = _register(client)
    _make_deploy(client, token, model="org/m")
    assert client.get("/v1/models", headers=_auth(token)).status_code == 200


# ---- addressing a model by name ----

def test_a_deployment_is_addressable_by_its_model_name(client, monkeypatch):
    token = _register(client)
    _make_deploy(client, token, model="Qwen/Qwen3-0.6B-GGUF")
    key = _api_key(client, token)["key"]

    seen = {}

    def _chat(endpoint, payload, timeout=180.0, api_key=None):
        seen.update(endpoint=endpoint, api_key=api_key, model=payload["model"])
        return {"choices": [{"message": {"role": "assistant", "content": "hi"}}],
                "usage": {"total_tokens": 2}}

    monkeypatch.setattr(central_app.agent_client, "chat", _chat)
    body = client.post("/v1/chat/completions",
                       json={"model": "Qwen/Qwen3-0.6B-GGUF",
                             "messages": [{"role": "user", "content": "hi"}]},
                       headers=_auth(key)).json()
    assert body["choices"][0]["message"]["content"] == "hi"
    assert seen["model"] == "Qwen/Qwen3-0.6B-GGUF"
    # the deployment's own key is internal and added by the central
    assert seen["api_key"].startswith("sk-internal-")


def test_a_direct_answer_names_the_model_that_was_asked_for(client, monkeypatch):
    """llama-server reports the file it loaded as `model` — a container path
    like /models/Qwen3-0.6B-Q8_0.gguf. The client gets the name it used."""
    token = _register(client)
    _make_deploy(client, token, model="Qwen/Qwen3-0.6B-GGUF")
    key = _api_key(client, token)["key"]

    def _chat(endpoint, payload, timeout=180.0, api_key=None):
        return {"model": "/models/Qwen3-0.6B-Q8_0.gguf",
                "choices": [{"message": {"role": "assistant", "content": "hi"}}]}

    def _chat_stream(endpoint, payload, timeout=180.0, api_key=None):
        yield b'data: {"model": "/models/Qwen3-0.6B-Q8_0.gguf", "choices": []}\n'
        yield b"data: [DONE]\n"

    monkeypatch.setattr(central_app.agent_client, "chat", _chat)
    monkeypatch.setattr(central_app.agent_client, "chat_stream", _chat_stream)
    ask = {"model": "Qwen/Qwen3-0.6B-GGUF", "messages": [{"role": "user", "content": "hi"}]}

    body = client.post("/v1/chat/completions", json=ask, headers=_auth(key)).json()
    assert body["model"] == "Qwen/Qwen3-0.6B-GGUF"

    streamed = client.post("/v1/chat/completions", json={**ask, "stream": True},
                           headers=_auth(key)).text
    assert "/models/" not in streamed
    assert '"model": "Qwen/Qwen3-0.6B-GGUF"' in streamed
    assert "data: [DONE]" in streamed


def test_an_unknown_model_says_what_is_available(client):
    token = _register(client)
    _make_deploy(client, token, model="org/real")
    key = _api_key(client, token)["key"]
    resp = client.post("/v1/chat/completions",
                       json={"model": "org/nope",
                             "messages": [{"role": "user", "content": "hi"}]},
                       headers=_auth(key))
    assert resp.status_code == 404
    # under /v1 the wording lives in error.message, where an OpenAI client
    # actually looks for it
    assert "org/real" in resp.json()["error"]["message"]


def test_a_model_that_is_not_ready_says_so(client):
    token = _register(client)
    _make_deploy(client, token, model="org/slow", healthy=False)
    key = _api_key(client, token)["key"]
    resp = client.post("/v1/chat/completions",
                       json={"model": "org/slow",
                             "messages": [{"role": "user", "content": "hi"}]},
                       headers=_auth(key))
    assert resp.status_code == 422
    # the state AND what to do about it: "not ready" alone sent people to the logs
    detail = resp.json()["error"]["message"]
    assert "not running right now" in detail and "Redeploy" in detail


def test_a_pool_is_addressable_by_its_name(client, monkeypatch):
    token = _register(client)
    ids = [_make_deploy(client, token, model=f"org/m{i}") for i in range(2)]
    client.post("/pools", json={"name": "meu-pool", "model_ids": ids},
                headers=_auth(token))
    key = _api_key(client, token)["key"]

    monkeypatch.setattr(central_app.router_mod, "route_turn",
                        lambda *a, **kw: {"served": ids[0], "served_model": "org/m0",
                                          "served_endpoint": "", "decision": "weak_ok",
                                          "content": "pooled", "reasoning": "",
                                          "usage": {"total_tokens": 1}, "latched": False})
    body = client.post("/v1/chat/completions",
                       json={"model": "meu-pool",
                             "messages": [{"role": "user", "content": "hi"}]},
                       headers=_auth(key)).json()
    assert body["choices"][0]["message"]["content"] == "pooled"


# ---- uninstall from the page ----

def test_uninstalling_from_the_page_asks_for_the_password(client, monkeypatch):
    import subprocess
    started = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: started.append(a))
    token = _register(client)

    resp = client.post("/meta/uninstall", json={"password": "wrongwrongwrong"}, headers=_auth(token))
    assert resp.status_code == 403 and started == []

    resp = client.post("/meta/uninstall", json={"password": "hunter2hunter2"}, headers=_auth(token))
    assert resp.status_code == 200
    assert "uninstall" in started[0][0][2] and "--yes" in started[0][0][2]


def test_uninstall_and_update_need_a_session(client):
    assert client.post("/meta/uninstall", json={"password": "x"}).status_code == 401
    assert client.post("/meta/update").status_code == 401


# ---- a dead runtime explains itself in one sentence ----

@pytest.mark.parametrize("log_line,expected", [
    ("Value error, Cannot find the config file for awq", "not published quantized"),
    ("vllm: error: unrecognized arguments: --swap-space 0", "does not accept one of the tuning"),
    ("torch.OutOfMemoryError: CUDA out of memory. Tried to allocate 2 GiB", "did not fit in the GPU"),
    ("OSError: You are trying to access a gated repo", "gated on Hugging Face"),
    ("ValueError: Loading Qwen requires you to execute the configuration file", "Trust remote code"),
    # the Mac, Qwen4 on llama.cpp b10327
    ("0.00.214.244 E llama_model_load: error loading model: unknown model architecture: "
     "'qwen4exp'", "older than this model"),
    ("Segmentation fault (core dumped)", "open Logs"),
])
def test_a_runtime_that_dies_is_explained_not_quoted(client, monkeypatch, log_line, expected):
    """The log is a traceback or a line of C++; the card gets a sentence and
    the next thing to try."""
    from central import agent_client, app as central_app

    monkeypatch.setattr(agent_client, "logs",
                        lambda deploy_id, tail=300, agent=None: f"blah\n{log_line}\nblah")
    deploy = type("D", (), {"machine_id": None})()
    assert expected in central_app._why_it_died("d1", deploy)


def test_an_unreachable_agent_does_not_hide_the_failure(client, monkeypatch):
    from central import agent_client, app as central_app

    def _boom(deploy_id, tail=300, agent=None):
        raise agent_client.AgentError("agent unreachable")

    monkeypatch.setattr(agent_client, "logs", _boom)
    reason = central_app._why_it_died("d1", type("D", (), {"machine_id": None})())
    assert "open Logs" in reason


def test_the_words_trust_remote_code_in_a_config_dump_are_not_a_failure(client, monkeypatch):
    """vLLM prints its whole config, `trust_remote_code=True` included, on a
    deploy that HAS it on. Matching the setting's name told someone to turn on
    what they had already turned on."""
    from central import agent_client, app as central_app

    dump = "non-default args: {'model': 'x', 'trust_remote_code': True, 'max_model_len': 16384}"
    monkeypatch.setattr(agent_client, "logs", lambda deploy_id, tail=300, agent=None: dump)
    reason = central_app._why_it_died("d1", type("D", (), {"machine_id": None})())
    assert "Trust remote code" not in reason


def test_a_slow_start_is_not_a_failed_start(client, monkeypatch):
    """The download of a 4 GiB model took 27 minutes on a home connection and
    the old 30-minute clock failed it while it was still writing progress."""
    import asyncio

    from central import agent_client, app as central_app

    monkeypatch.setattr(central_app, "STALL_TIMEOUT", 0.3)
    monkeypatch.setattr(central_app, "MAX_PROVISION", 5)
    async def _no_wait(_seconds):
        return None

    monkeypatch.setattr(central_app.asyncio, "sleep", _no_wait)

    moving = iter([
        *({"healthy": False, "stage": "downloading model", "log_bytes": n} for n in range(1, 40)),
        {"healthy": True},
    ])
    monkeypatch.setattr(agent_client, "status", lambda deploy_id, agent=None: next(moving))
    assert asyncio.run(central_app._wait_healthy("d1")) is True


def test_a_deploy_that_stops_moving_is_given_up_on(client, monkeypatch):
    import asyncio

    from central import agent_client, app as central_app

    monkeypatch.setattr(central_app, "STALL_TIMEOUT", 0.3)
    monkeypatch.setattr(central_app, "MAX_PROVISION", 5)
    async def _no_wait(_seconds):
        return None

    monkeypatch.setattr(central_app.asyncio, "sleep", _no_wait)
    monkeypatch.setattr(agent_client, "status",
                        lambda deploy_id, agent=None: {"healthy": False, "stage": "stuck",
                                                       "log_bytes": 10})
    assert asyncio.run(central_app._wait_healthy("d1")) is False


# ---- "do not think": the flag and the words the model obeys ----

@pytest.mark.parametrize("body", [
    {"chat_template_kwargs": {"enable_thinking": False}},
    {"chat_template_kwargs": {"thinking": False}},
    {"reasoning_effort": "none"},
    {"reasoning_effort": "minimal"},
])
def test_asking_for_no_reasoning_also_says_it_in_the_prompt(client, body):
    """Measured on a 27B through llama.cpp: the flag alone changed nothing
    (8216 chars of reasoning), `/no_think` in the message took it to 677."""
    from central import app as central_app

    req = central_app.RouterChatRequest(
        messages=[{"role": "user", "content": "oi"}], **body)
    assert central_app._wants_no_thinking(req) is True
    assert central_app._add_no_think(req.messages)[-1]["content"] == "oi /no_think"


def test_a_normal_request_is_not_touched(client):
    from central import app as central_app

    req = central_app.RouterChatRequest(messages=[{"role": "user", "content": "oi"}])
    assert central_app._wants_no_thinking(req) is False
    req = central_app.RouterChatRequest(
        messages=[{"role": "user", "content": "oi"}],
        chat_template_kwargs={"enable_thinking": True})
    assert central_app._wants_no_thinking(req) is False


def test_it_lands_on_the_last_thing_the_user_said(client):
    from central import app as central_app

    out = central_app._add_no_think([
        {"role": "user", "content": "primeira"},
        {"role": "assistant", "content": "resposta"},
        {"role": "user", "content": "segunda"},
    ])
    assert out[0]["content"] == "primeira"          # history is left alone
    assert out[2]["content"] == "segunda /no_think"


def test_it_is_not_said_twice(client):
    from central import app as central_app

    out = central_app._add_no_think([{"role": "user", "content": "oi /no_think"}])
    assert out[0]["content"] == "oi /no_think"


def test_a_vision_message_carries_it_in_its_text_part(client):
    """The content is a list there; appending to the list would make a second
    text part, and the image must stay where it is."""
    from central import app as central_app

    out = central_app._add_no_think([{"role": "user", "content": [
        {"type": "text", "text": "o que e isto?"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}},
    ]}])
    parts = out[0]["content"]
    assert parts[0]["text"] == "o que e isto? /no_think"
    assert parts[1]["type"] == "image_url"


def test_an_image_with_no_text_still_gets_it(client):
    from central import app as central_app

    out = central_app._add_no_think([{"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}},
    ]}])
    assert out[0]["content"][-1] == {"type": "text", "text": "/no_think"}


# ---- standard OpenAI fields reach the model ----

def test_response_format_and_friends_are_forwarded(client):
    """They used to be dropped here: a client asking for JSON got prose, and
    paid for every token of it."""
    from central import app as central_app

    req = central_app.RouterChatRequest(
        messages=[{"role": "user", "content": "extract"}],
        response_format={"type": "json_schema", "json_schema": {"name": "f", "schema": {}}},
        stop=["\n\n"], top_p=0.9, seed=7)
    sent = central_app._passthrough(req)

    assert sent["response_format"]["type"] == "json_schema"
    assert sent["stop"] == ["\n\n"] and sent["top_p"] == 0.9 and sent["seed"] == 7


def test_tools_reach_the_runtime(client):
    """Dropping these made the API useless to any coding agent: it sends the
    tool list on every turn and waits for a call back."""
    from central import app as central_app

    tools = [{"type": "function", "function": {"name": "read_file",
                                               "parameters": {"type": "object"}}}]
    req = central_app.RouterChatRequest(
        messages=[{"role": "user", "content": "read main.py"}],
        tools=tools, tool_choice="auto", parallel_tool_calls=False)
    sent = central_app._passthrough(req)

    assert sent["tools"] == tools
    assert sent["tool_choice"] == "auto"
    # False is a real answer, not an absent one: _passthrough drops None only
    assert sent["parallel_tool_calls"] is False


def test_a_tool_call_comes_back_through_a_deploy(client, monkeypatch):
    """The answer carries tool_calls instead of content, and nothing on the way
    back may flatten that into prose."""
    import asyncio

    from central import agent_client
    from central import app as central_app

    seen = {}
    call = {"id": "c1", "type": "function",
            "function": {"name": "read_file", "arguments": '{"path": "main.py"}'}}

    def _chat(endpoint, payload, api_key=None, timeout=None):
        seen.update(payload)
        return {"choices": [{"message": {"role": "assistant", "content": None,
                                         "tool_calls": [call]},
                             "finish_reason": "tool_calls"}], "usage": {}}

    monkeypatch.setattr(agent_client, "chat", _chat)
    deploy = type("D", (), {
        "status": central_app.DeployState.HEALTHY,
        "endpoint": "http://x/v1",
        "spec": type("S", (), {"model": "org/m", "api_key": "k"})(),
    })()
    req = central_app.RouterChatRequest(
        messages=[{"role": "user", "content": "read main.py"}],
        tools=[{"type": "function", "function": {"name": "read_file"}}])

    # asyncio.run, not get_event_loop(): by the time the whole suite reaches
    # here another test has closed the loop and 3.10 raises instead of making
    # a new one -- the test passed alone and failed in company.
    out = asyncio.run(central_app._chat_with_deploy(deploy, req))

    assert seen["tools"], "the tool list did not reach the runtime"
    assert out["choices"][0]["message"]["tool_calls"] == [call]
    assert out["choices"][0]["finish_reason"] == "tool_calls"


def test_what_was_not_asked_for_is_not_invented(client):
    from central import app as central_app

    req = central_app.RouterChatRequest(messages=[{"role": "user", "content": "oi"}])
    assert central_app._passthrough(req) == {}


def test_a_pool_passes_them_to_whoever_answers(client, monkeypatch):
    """A schema has to survive the router, or the same request gives JSON on a
    model and prose on a pool."""
    from central import agent_client, router as router_mod

    seen = {}

    def _chat(endpoint, payload, api_key=None, timeout=None):
        seen.update(payload)
        return {"choices": [{"message": {"content": "{}"}}], "usage": {}}

    monkeypatch.setattr(agent_client, "chat", _chat)
    deploy = type("D", (), {"endpoint": "http://x/v1",
                            "spec": type("S", (), {"model": "org/m", "api_key": "k"})()})()
    router_mod._chat(deploy, [{"role": "user", "content": "hi"}], 100, None,
                     {"response_format": {"type": "json_object"}})
    assert seen["response_format"] == {"type": "json_object"}


# ---- the shape of a refusal ----

def test_v1_errors_carry_an_openai_error_object(client):
    """An OpenAI client reads `error.message`. FastAPI writes `{"detail": …}`,
    so every refusal this project words carefully -- "model not ready",
    "no pool" -- reached the SDK as an exception with an EMPTY message, and
    the caller had to print the raw body to learn anything."""
    token = _register(client)
    resp = client.post("/v1/chat/completions",
                       json={"model": "nope", "messages": [{"role": "user", "content": "hi"}]},
                       headers=_auth(token))
    assert resp.status_code == 404
    err = resp.json()["error"]
    assert err["type"] == "not_found_error"
    assert err["message"], "an empty message is the bug"
    assert "nope" in err["message"] or "model" in err["message"].lower()


def test_v1_validation_errors_name_the_field(client):
    """A 422 from pydantic is a list of dicts under `detail`; an SDK shows the
    user nothing. One sentence naming the field is the whole point."""
    token = _register(client)
    resp = client.post("/v1/chat/completions", json={"messages": "not-a-list"},
                       headers=_auth(token))
    assert resp.status_code == 422
    err = resp.json()["error"]
    assert err["type"] == "invalid_request_error"
    assert isinstance(err["message"], str) and err["message"]


def test_v1_unauthenticated_is_an_authentication_error(client):
    """A missing key has to arrive as something a client can branch on.

    Note: this 401 carries no WWW-Authenticate header -- `_api_user` raises
    its own HTTPException rather than letting HTTPBearer do it. Adding the
    header is correct per RFC 7235 and the handler already forwards whatever
    the exception carries, but changing how auth answers is not a change to
    smuggle into a patch release."""
    resp = client.get("/v1/models")
    assert resp.status_code == 401
    assert resp.json()["error"]["type"] == "authentication_error"
    assert resp.json()["error"]["message"]


def test_the_management_api_keeps_detail(client):
    """web/app.js reads `data.detail` on every management call. The OpenAI
    shape is for /v1 only -- rewriting it everywhere would blank out every
    error message in the dashboard."""
    token = _register(client)
    resp = client.get("/deploys/does-not-exist", headers=_auth(token))
    assert resp.status_code == 404
    assert isinstance(resp.json()["detail"], str)
    assert "error" not in resp.json()


def test_management_validation_errors_keep_the_detail_list(client):
    token = _register(client)
    resp = client.post("/pools", json={"name": 5}, headers=_auth(token))
    assert resp.status_code == 422
    assert isinstance(resp.json()["detail"], list)


# ---- the ceiling per credential ----

def test_a_key_over_its_limit_gets_a_429_it_can_act_on(client, monkeypatch):
    """A leaked key was free inference: the key was the only thing in front
    of the models and nothing counted how often it was used."""
    from central import ratelimit

    monkeypatch.setattr(central_app, "limiter", ratelimit.Limiter(limit=2))
    token = _register(client)
    key = _api_key(client, token)["key"]
    assert client.get("/v1/models", headers=_auth(key)).status_code == 200
    assert client.get("/v1/models", headers=_auth(key)).status_code == 200
    resp = client.get("/v1/models", headers=_auth(key))
    assert resp.status_code == 429
    # an OpenAI client branches on this, and retries on the header
    assert resp.json()["error"]["type"] == "rate_limit_error"
    assert int(resp.headers["retry-after"]) >= 1


def test_the_limit_is_per_credential_not_per_account(client, monkeypatch):
    """Revoking one noisy key must not be the only way to get service back,
    and one script must not be able to starve another."""
    from central import ratelimit

    monkeypatch.setattr(central_app, "limiter", ratelimit.Limiter(limit=1))
    token = _register(client)
    first = _api_key(client, token, name="one")["key"]
    second = _api_key(client, token, name="two")["key"]
    assert client.get("/v1/models", headers=_auth(first)).status_code == 200
    assert client.get("/v1/models", headers=_auth(first)).status_code == 429
    assert client.get("/v1/models", headers=_auth(second)).status_code == 200


def test_a_rejected_key_does_not_spend_a_real_ones_allowance(client, monkeypatch):
    """The check runs after the credential is known to be valid. Otherwise
    anyone could exhaust a limit by guessing keys they do not have."""
    from central import ratelimit

    monkeypatch.setattr(central_app, "limiter", ratelimit.Limiter(limit=1))
    token = _register(client)
    key = _api_key(client, token)["key"]
    for _ in range(5):
        assert client.get("/v1/models",
                          headers=_auth("sk-sursum-not-a-real-key")).status_code == 401
    assert client.get("/v1/models", headers=_auth(key)).status_code == 200


def test_management_routes_are_not_rate_limited(client, monkeypatch):
    """The dashboard polls /deploys every five seconds. A ceiling meant for
    inference must not log the user out of their own machine."""
    from central import ratelimit

    monkeypatch.setattr(central_app, "limiter", ratelimit.Limiter(limit=1))
    token = _register(client)
    for _ in range(10):
        assert client.get("/deploys", headers=_auth(token)).status_code == 200
