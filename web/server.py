from __future__ import annotations

import argparse
import functools
import http.server
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

WEB_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from core import limits, ports  # noqa: E402

CENTRAL_URL = os.environ.get("SURSUMAI_CENTRAL", f"http://localhost:{ports.CENTRAL_PORT}")

# A proxy has to outlive what it proxies. The central waits
# SURSUMAI_CHAT_TIMEOUT (900 s) for a model that reasons; this was a hard
# 300 s, and the timeout applies to every read, so on a slow machine the
# proxy gave up first. The TimeoutError is neither HTTPError nor URLError,
# so it escaped uncaught after the headers had already been sent, the
# connection died mid-response, and the page reported "Could not reach
# server" while the model was alive and still answering.
UPSTREAM_TIMEOUT = float(os.environ.get("SURSUMAI_CHAT_TIMEOUT", 900)) + 60

# Content-Length is read straight off the wire and the body goes to memory.
# On loopback that is a non-issue; SURSUMAI_BIND makes this port reachable
# from the network, and then an unbounded read is the whole attack. The
# number lives in core/limits.py so the central enforces the same one.
MAX_BODY = limits.MAX_BODY


def _json_error(headers: http.server.BaseHTTPRequestHandler, status: int,
                message: str) -> None:
    """Fail with a body both readers understand.

    This used to write a bare `backend unreachable: …` string under
    `Content-Type: application/json`. `web/app.js` calls `res.json()` on it,
    which throws, so the catch replaced the reason the proxy already knew
    with a generic "could not connect" — the one case where we had the
    answer and threw it away. `detail` is what the dashboard reads; `error`
    is what an OpenAI client reads.
    """
    payload = json.dumps({
        "detail": message,
        "error": {"message": message, "type": "api_error", "param": None, "code": None},
    }).encode()
    # A refusal that never read the body leaves those bytes in the socket, and
    # on a keep-alive connection the next read parses the leftover body as a
    # new request line — the client gets our 413 followed by a bogus 400.
    # Closing is also what makes a 413 safe to send early at all.
    headers.close_connection = True
    headers.send_response(status)
    headers.send_header("Content-Type", "application/json")
    headers.send_header("Content-Length", str(len(payload)))
    headers.send_header("Connection", "close")
    headers.end_headers()
    try:
        headers.wfile.write(payload)
    except (BrokenPipeError, ConnectionResetError):
        pass


def _stream_error(headers: http.server.BaseHTTPRequestHandler, ctype: str,
                  message: str) -> None:
    """Report a failure that happened after the response already started.

    web/app.js acts on a `data:` frame carrying `error`, so this reaches the
    user as a sentence. A truncated body can only reach them as a guess.
    """
    if "event-stream" not in ctype:
        return                  # a plain JSON body: truncation is all we have
    frame = ("data: " + json.dumps({"error": message}) + "\n\n").encode()
    try:
        headers.wfile.write(f"{len(frame):X}\r\n".encode() + frame + b"\r\n")
        headers.wfile.flush()
    except (BrokenPipeError, ConnectionResetError):
        pass


def _forward(headers: http.server.BaseHTTPRequestHandler, central_url: str, method: str, path: str):
    """Forward a request to the central backend and stream the response back.

    Keeps the browser on a single origin (the web server) so the UI works even
    when the whole app is served through a proxy on a different host/machine.

    Streaming (SSE) requires HTTP/1.1 + Transfer-Encoding: chunked — HTTP/1.0
    close-delimited responses make browsers buffer until EOF (the whole reply
    arrives at once instead of token by token). It also requires reading the
    upstream with read1 and not sending Connection: close, both below.

    Returns True if the request was proxied (matched /api), False otherwise.
    """
    target = central_url.rstrip("/") + path[4:]  # strip leading "/api"
    body = None
    length = headers.headers.get("Content-Length")
    if length:
        try:
            size = int(length)
        except ValueError:
            # a header we cannot parse used to raise ValueError out of the
            # handler: traceback in the log, dropped socket, no status code
            _json_error(headers, 400, "malformed Content-Length")
            return
        if size < 0 or size > MAX_BODY:
            _json_error(headers, 413,
                        f"request body too large (limit {MAX_BODY // (1024 * 1024)} MB)")
            return
        body = headers.rfile.read(size)
    req = urllib.request.Request(target, data=body, method=method)
    for h in ("Content-Type", "Authorization", "Accept"):
        if headers.headers.get(h):
            req.add_header(h, headers.headers[h])
    try:
        with urllib.request.urlopen(req, timeout=UPSTREAM_TIMEOUT) as upstream:
            status = upstream.status
            ctype = upstream.headers.get("Content-Type", "application/json")
            headers.send_response(status)
            headers.send_header("Content-Type", ctype)
            headers.send_header("Cache-Control", "no-cache")
            headers.send_header("Transfer-Encoding", "chunked")
            headers.end_headers()
            while True:
                # read1, never read: HTTPResponse.read(n) blocks until it
                # has n bytes or the body ends, so every token of a
                # streamed reply sat here until the model finished.
                # Measured against a backend emitting one token a second
                # for five seconds: read(65536) returned nothing for 5.0 s
                # and then 255 bytes at once, while read1 handed over each
                # token as it arrived. On a fast GPU the whole answer lands
                # in two seconds and the bug is invisible; on a laptop it
                # is minutes of a blank screen.
                try:
                    chunk = upstream.read1(65536)
                except TimeoutError:
                    # The headers are long gone, so there is no status code
                    # left to send. Say it in the stream the page is already
                    # reading; dropping the socket is what made a slow model
                    # indistinguishable from an unreachable server.
                    _stream_error(headers, ctype, "the model took too long"
                                  " to answer - raise SURSUMAI_CHAT_TIMEOUT")
                    break
                if not chunk:
                    break
                try:
                    headers.wfile.write(f"{len(chunk):X}\r\n".encode() + chunk + b"\r\n")
                    headers.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    break
            try:
                headers.wfile.write(b"0\r\n\r\n")
                headers.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
    except urllib.error.HTTPError as e:
        payload = e.read()
        headers.send_response(e.code)
        headers.send_header("Content-Type", e.headers.get("Content-Type", "application/json"))
        headers.send_header("Content-Length", str(len(payload)))
        headers.end_headers()
        try:
            headers.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            pass
    except urllib.error.URLError as e:
        _json_error(headers, 502, f"backend unreachable: {e.reason}")
    except TimeoutError:
        # The comment at the top of this file says TimeoutError is neither
        # HTTPError nor URLError, and the read loop below handles it — but
        # `urlopen` itself was covered by those two clauses only. A central
        # that accepts the connection and then stalls before the first byte
        # escaped every handler: traceback, dropped socket, and a page that
        # said "could not reach server" about a server that answered.
        _json_error(headers, 504, "the backend did not answer in time"
                                  " - raise SURSUMAI_CHAT_TIMEOUT")
    except OSError as e:
        # URLError is an OSError subclass, so it is already handled above;
        # this catches the rest (a socket error, a refused connection raised
        # outside urllib) which otherwise took down the request with a
        # traceback and no response at all.
        _json_error(headers, 502, f"backend unreachable: {e}")


class ProxyHandler(http.server.SimpleHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def end_headers(self):
        # The dashboard's own files. /api responses are left alone: _forward
        # already sends its own no-cache there, and adding it here would send
        # the header twice. Without a Cache-Control the browser
        # applies heuristic freshness and reuses a stored copy without asking
        # -- and `sursumai update` stops this server, so a copy cut short
        # mid-download, or one from the previous version next to a new
        # index.html, rendered as a page half styled with no hint why.
        # `no-cache` is not "no store": the browser keeps its copy and asks
        # first, and SimpleHTTPRequestHandler already answers that with a
        # 304 from Last-Modified, so an unchanged file costs one tiny round
        # trip and a changed one is never served stale.
        # getattr: a malformed request line is refused by send_error() before
        # parse_request() has assigned self.path at all
        if not getattr(self, "path", "").startswith("/api"):
            self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def _maybe_proxy(self, method: str):
        if self.path.startswith("/api"):
            _forward(self, CENTRAL_URL, method, self.path)
        else:
            super().do_GET()

    def do_GET(self):
        self._maybe_proxy("GET")

    def do_POST(self):
        if self.path.startswith("/api"):
            _forward(self, CENTRAL_URL, "POST", self.path)
        else:
            self.send_error(404, "only /api/* is accepted on POST")

    def _api_only(self, method: str):
        if self.path.startswith("/api"):
            _forward(self, CENTRAL_URL, method, self.path)
        else:
            self.send_error(404, f"only /api/* is accepted on {method}")

    def do_DELETE(self):
        self._api_only("DELETE")

    # Editing a router is a PUT. Without these the server answered 501 with an
    # HTML page, and saving an edited router never worked from the dashboard.
    def do_PUT(self):
        self._api_only("PUT")

    def do_PATCH(self):
        self._api_only("PATCH")


def _utf8_output() -> None:
    """Never die printing a status line.

    stdout is redirected to a log file by start.sh, so its encoding comes from
    the locale — under LANG=C (or a Windows console) an arrow or a check mark
    raises UnicodeEncodeError and takes the whole process down at boot.
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):  # not a reconfigurable stream
            pass


def main() -> None:
    parser = argparse.ArgumentParser(description="SursumAI web static server + /api proxy")
    parser.add_argument("--port", type=int, default=ports.WEB_PORT)
    # loopback by default: the UI is for this machine. Exposing it on the
    # network is opt-in via SURSUMAI_BIND (or an explicit --host).
    parser.add_argument("--host", default=os.environ.get("SURSUMAI_BIND", "127.0.0.1"))
    args = parser.parse_args()

    _utf8_output()
    os.chdir(WEB_DIR)
    handler = functools.partial(ProxyHandler, directory=str(WEB_DIR))
    with http.server.ThreadingHTTPServer((args.host, args.port), handler) as httpd:
        print(f"SursumAI web on http://{args.host}:{args.port} (api → {CENTRAL_URL})")
        httpd.serve_forever()


if __name__ == "__main__":
    main()