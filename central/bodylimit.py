"""The request-body ceiling on the central.

The web proxy had one and the central had none: uvicorn reads the whole body
into memory before any route runs, so 2 GB sent to port 8001 was 2 GB held
by the process that owns the database, the auth and every routing decision.
Once SURSUMAI_BIND exposes that port, that is one request away from taking
the whole control plane down -- the models stay up on 9000-9099 and nothing
can reach them.

Pure ASGI rather than a FastAPI dependency: a dependency runs after the body
has been read, which is the thing this exists to prevent.
"""

from __future__ import annotations

import json

from core import limits


class BodyLimit:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        # read per request, not at construction: the middleware stack is built
        # once, and a limit frozen there could never be changed by a test
        ceiling = limits.MAX_BODY
        path = scope.get("path", "")

        declared = None
        for name, value in scope.get("headers", []):
            if name == b"content-length":
                declared = value
                break
        if declared is not None:
            try:
                length = int(declared)
            except ValueError:
                await _refuse(send, path, 400, "malformed Content-Length")
                return
            if length < 0:
                await _refuse(send, path, 400, "malformed Content-Length")
                return
            if length > ceiling:
                # refused from the declaration alone: not one byte is read
                await _refuse(send, path, 413, _too_large(ceiling))
                return
            # uvicorn frames the body by the declared length, so what the app
            # reads can never exceed what was just checked
            await self.app(scope, receive, send)
            return

        # A chunked upload declares nothing, so read it here, counting, and
        # hand it to the app only if it fits. Raising from inside `receive`
        # does not work: FastAPI turns any error while reading the body into
        # a 400 "error parsing the body", so the caller would get the wrong
        # status and the reason would be lost. Buffering is bounded by the
        # same ceiling every declared request already gets.
        chunks: list[bytes] = []
        total = 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return                                 # the client is gone
            if message["type"] != "http.request":
                continue
            body = message.get("body", b"")
            total += len(body)
            if total > ceiling:
                await _refuse(send, path, 413, _too_large(ceiling))
                return
            chunks.append(body)
            if not message.get("more_body", False):
                break

        buffered = b"".join(chunks)
        delivered = False

        async def replay():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": buffered, "more_body": False}
            # after the body, the real channel: a streaming response listens
            # here for the client hanging up
            return await receive()

        await self.app(scope, replay, send)


def _too_large(ceiling: int) -> str:
    return (f"request body too large (limit {ceiling // (1024 * 1024)} MB) "
            f"-- raise SURSUMAI_MAX_BODY_MB to allow more")


async def _refuse(send, path: str, status: int, message: str) -> None:
    """The same two shapes the exception handlers use: OpenAI's under /v1,
    FastAPI's `detail` everywhere else, which is what web/app.js reads."""
    if path.startswith("/v1"):
        error_type = "invalid_request_error"
        body = {"error": {"message": message, "type": error_type,
                          "param": None, "code": None}}
    else:
        body = {"detail": message}
    payload = json.dumps(body).encode()
    await send({
        "type": "http.response.start",
        "status": status,
        "headers": [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(payload)).encode()),
            # the unread body is still in the socket; keep-alive would parse
            # it as the next request
            (b"connection", b"close"),
        ],
    })
    await send({"type": "http.response.body", "body": payload})
