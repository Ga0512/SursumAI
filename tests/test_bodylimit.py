"""The body ceiling on the central (central/bodylimit.py).

The web proxy refused oversized bodies and the central read anything into
memory -- and SURSUMAI_BIND exposes both ports. These run against the real
central app: a refusal "before reading" is checked by handing the app a
receive channel that fails the test if it is ever touched.
"""

import asyncio
import json

import pytest

fastapi_testclient = pytest.importorskip("fastapi.testclient")
TestClient = fastapi_testclient.TestClient

from central import app as central_app  # noqa: E402
from central.db import Store  # noqa: E402
from core import limits  # noqa: E402

CEILING = 64 * 1024


@pytest.fixture(autouse=True)
def small_ceiling(monkeypatch):
    monkeypatch.setattr(limits, "MAX_BODY", CEILING)


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(central_app, "store", Store(path=tmp_path / "limit.db"))
    monkeypatch.setattr(central_app, "_reconcile_stale", lambda *a, **kw: None)
    with TestClient(central_app.app) as c:
        yield c


def _call_raw(path, headers, receive):
    """Drive the real ASGI app directly; returns (status, headers, body)."""
    sent = []

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": "POST", "scheme": "http", "path": path, "raw_path": path.encode(),
        "query_string": b"", "root_path": "", "headers": headers,
        "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 8001),
    }
    asyncio.run(central_app.app(scope, receive, send))
    start = next(m for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return start["status"], dict(start["headers"]), body


async def _must_not_read():
    raise AssertionError("the body was read before the declared size was refused")


def test_a_declared_oversized_body_is_refused_without_reading_it():
    status, headers, body = _call_raw(
        "/v1/chat/completions",
        [(b"content-type", b"application/json"),
         (b"content-length", str(CEILING + 1).encode())],
        _must_not_read)
    assert status == 413
    assert headers[b"connection"] == b"close", \
        "the unread body would be parsed as the next request on keep-alive"
    error = json.loads(body)["error"]
    assert "too large" in error["message"]
    assert error["type"] == "invalid_request_error"


def test_outside_v1_the_refusal_is_detail():
    """The dashboard reads `detail`; OpenAI's shape is only for /v1."""
    status, _, body = _call_raw(
        "/deploys",
        [(b"content-length", str(CEILING * 10).encode())],
        _must_not_read)
    assert status == 413
    assert "too large" in json.loads(body)["detail"]


def test_a_malformed_length_is_a_400_not_a_crash():
    status, _, body = _call_raw(
        "/v1/chat/completions", [(b"content-length", b"twelve")], _must_not_read)
    assert status == 400
    assert "Content-Length" in json.loads(body)["error"]["message"]


def test_a_chunked_upload_over_the_ceiling_is_refused(client):
    """Declaring nothing must not be the way around the ceiling."""
    def chunks():
        for _ in range(10):
            yield b"x" * (CEILING // 4)

    resp = client.post("/v1/chat/completions", content=chunks(),
                       headers={"Content-Type": "application/json"})
    assert resp.status_code == 413, resp.text
    assert "too large" in resp.json()["error"]["message"]


def test_a_chunked_upload_under_the_ceiling_still_works(client):
    """The body read for counting is handed to the route intact: registering
    with a chunked body creates the account."""
    payload = json.dumps({"email": "chunk@x.com", "password": "hunter2hunter2"}).encode()

    def chunks():
        for i in range(0, len(payload), 7):
            yield payload[i:i + 7]

    resp = client.post("/auth/register", content=chunks(),
                       headers={"Content-Type": "application/json"})
    assert resp.status_code == 201, resp.text
    assert resp.json()["token"]


def test_a_normal_request_is_unaffected(client):
    resp = client.post("/auth/register", json={
        "email": "plain@x.com", "password": "hunter2hunter2"})
    assert resp.status_code == 201


def test_the_refusal_carries_cors_headers(client):
    """CORS has to wrap the ceiling. The other way round a 413 reaches a
    browser on another origin as an opaque CORS error, and the reason is
    lost exactly where a front-end developer needs it."""
    resp = client.post("/v1/chat/completions", content=b"x" * (CEILING + 1),
                       headers={"Content-Type": "application/json",
                                "Origin": "http://localhost:3000"})
    assert resp.status_code == 413
    assert resp.headers.get("access-control-allow-origin") == "http://localhost:3000"
