"""The HTTP surface of the deployed image: a readiness page and the health payload.

`30-apps-infra/stacks/aws` runs this image as a `package_type = "Image"` Lambda behind the
**Lambda Web Adapter**, which implements the Lambda Runtime API and proxies each invoke to an
HTTP server inside the container. So the deployed entry point is a *server*, not a handler:
the image's `CMD` is `serve`, and this module is what answers.

Three paths, and each one exists because something in the fleet reads it:

* `/` — `AWS_LWA_READINESS_CHECK_PATH` in `stacks/aws/main.tf`. The adapter polls it before it
  will forward anything, so it must answer from process state alone: no database, no replay.
  A readiness page that ran the replay round-trip would make the whole function unready
  whenever a recording went stale, which is a different failure than "not ready yet".
* `/api/health` — `deploy/aws.sh` curls exactly this path for every app and, under
  `DEPLOY_STRICT_HEALTH=1` (which `deploy/lambda/deployer.sh` sets), `exit 3`s on any non-200.
  That exit skips the deployer's `last_sha` write, so the "nothing changed" short-circuit never
  matches again and **every later commit re-deploys all AWS apps**. `30-apps-infra#101` would
  make the path configurable; until it lands, this path is not optional.
* `/health` — what `scripts/smoke.sh --url` reads, and what `p2p/demo/health.py` documents.

The last two are the same body function, not two implementations: a gate wired to a path that
cannot report failure is worse than no gate, so neither is a stub that always returns 200.
`health_payload` reports `status: error` with a 500 when the replay round-trip fails, and
`_health_response` turns anything it did not expect into the same shape with
`replay: "unavailable"` rather than letting the connection drop.
"""

from __future__ import annotations

import json
import os
import sys
import traceback
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Final

from p2p.core.errors import ValidationFailed
from p2p.demo.health import health_payload, reported_version

#: Every interface, because the adapter reaches this server across the container's loopback and
#: binding to a single resolved address is what breaks that. Not a public listener: nothing
#: publishes this port, and Lambda gives the container no inbound route of its own.
BIND_HOST: Final = "0.0.0.0"  # noqa: S104

#: `main.tf` sets `AWS_LWA_PORT = "3000"` and no `PORT`, so the image's own `ENV PORT=3000` is
#: what this reads. The Dockerfile's `EXPOSE` and this default are asserted equal by a test.
DEFAULT_PORT: Final = 3000

PORT_VAR: Final = "PORT"

HEALTH_PATHS: Final = frozenset({"/health", "/api/health"})

READY_PATHS: Final = frozenset({"/", "/index.html"})

_READY_PAGE: Final = """<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>Procure-to-Pay</title>
<meta name="viewport" content="width=device-width, initial-scale=1"></head>
<body style="font-family:system-ui,sans-serif;margin:2rem;max-width:40rem">
<h1>Procure-to-Pay</h1>
<p>A simulated ERP, an MCP gateway and a staged-approval invoice workflow.
The demo runs on recorded replies; this deployment serves its health check.</p>
<p><a href="/api/health">/api/health</a></p>
</body>
</html>
"""


def configured_port(env: Mapping[str, str] | None = None) -> int:
    """The port to listen on: `PORT`, else 3000.

    A malformed value is a validation failure rather than a silent fall back to the default:
    a container told to listen somewhere it then ignored would come up, pass nothing, and
    report no reason why.
    """
    values = os.environ if env is None else env
    raw = values.get(PORT_VAR, "").strip()
    if not raw:
        return DEFAULT_PORT
    try:
        port = int(raw)
    except ValueError:
        raise ValidationFailed(f"{PORT_VAR} is not a whole number") from None
    if not 1 <= port <= 65535:
        raise ValidationFailed(f"{PORT_VAR} is outside 1-65535")
    return port


class Handler(BaseHTTPRequestHandler):
    """Routes the three paths above. Every other path is a 404."""

    server_version = "p2p"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    # Named by BaseHTTPRequestHandler, which dispatches on the method name.
    def do_GET(self) -> None:
        self._respond(body=True)

    def do_HEAD(self) -> None:
        self._respond(body=False)

    def _respond(self, *, body: bool) -> None:
        path = self.path.split("?", 1)[0].split("#", 1)[0]
        if path in READY_PATHS:
            self._send(200, "text/html; charset=utf-8", _READY_PAGE.encode(), body=body)
            return
        if path in HEALTH_PATHS:
            payload, status = _health_response()
            self._send(status, "application/json", _json(payload), body=body)
            return
        self._send(404, "application/json", _json({"error": "not_found"}), body=body)

    def _send(self, status: int, content_type: str, payload: bytes, *, body: bool) -> None:
        self.send_response(status)
        self.send_header("content-type", content_type)
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        if body:
            self.wfile.write(payload)

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        """One JSON line per response, on stdout. Never the body, never a header.

        This lived in `log_message`, which the stdlib calls from *two* places, so every
        `send_error` path logged twice: `send_error` calls `log_error` and then
        `send_response` calls `log_request`. The first of those two lines put the stdlib's
        message text in the `status` field -- and that text repeats parsed input (a POST
        logs `Unsupported method ('POST')`), so it was not merely the wrong field.

        `log_request` is the only hook handed a real status, which is why the line is built
        here now. `code` arrives as an `HTTPStatus`, an `int` subclass; the `"-"` default is
        the stdlib's and reaches this only if something logs without a response.
        """
        del size
        # `parse_request` sets `command` to None and `path` not at all before it can
        # `send_error` on a malformed request line, so neither attribute is safe to touch
        # here. Reaching through them raised `AttributeError` *inside* `send_error`: the 400
        # was never written, the connection dropped and the only record was a traceback.
        requested = getattr(self, "path", None)
        _log(
            {
                "level": "info",
                "event": "request",
                "method": getattr(self, "command", None),
                "path": requested.split("?", 1)[0] if requested is not None else None,
                "status": int(code) if isinstance(code, int) else None,
            }
        )

    def log_error(self, format: str, *args: object) -> None:
        """Nothing. `send_error` always pairs this with a `log_request` for the same response.

        The format string here is the stdlib's `"code %d, message %s"`, whose message is
        built from the request it is refusing; there is no field of it worth keeping, and the
        status it reports is already on the line above. Overridden rather than inherited
        because the default writes an unstructured line to stderr.
        """
        del format, args

    def log_message(self, format: str, *args: object) -> None:
        """Nothing, and unreachable: both stdlib callers are overridden above.

        Kept and silent so that a future stdlib path which logs through here cannot put an
        unparseable line among the JSON ones -- in CloudWatch that is worse than no line.
        """
        del format, args


def _json(payload: Mapping[str, str]) -> bytes:
    return json.dumps(payload, separators=(",", ":")).encode()


def _log(record: Mapping[str, object]) -> None:
    """One JSON line on stdout. Every line this process writes there must parse as JSON."""
    print(json.dumps(record, separators=(",", ":")), flush=True)


def _health_response() -> tuple[dict[str, str], int]:
    """The health body and its status, with nothing left able to escape as an exception.

    `health_payload` deliberately catches two trees -- this app's `P2PError` and app 17's
    `AgentContainerError` -- and reports them as `replay: failed` with a 500. Anything
    outside them (a bug here, a changed app 17 signature, an `OSError` from reading a
    fixture) used to escape `_respond`; the stdlib handler then closed the connection with
    nothing written, which behind the adapter is a bare 502. `deploy/aws.sh` counts that as
    unhealthy and `exit 3`s, so the deploy fails having recorded no reason anywhere.

    The unexpected case therefore gets a value of its own, `replay: "unavailable"`, a 500,
    and one log line naming the exception *type* and the frame that raised it. Both are facts
    about this code; the message is not, and neither the body nor the log carries it.
    """
    try:
        payload = health_payload()
    except Exception as failure:
        _log(
            {
                "level": "error",
                "event": "health_unavailable",
                "error": type(failure).__name__,
                "where": _raised_at(failure),
            }
        )
        return {"status": "error", "version": _version_or_unknown(), "replay": "unavailable"}, 500
    return payload, 200 if payload["status"] == "ok" else 500


def _raised_at(failure: BaseException) -> str:
    """`file:line` of the frame that raised, which is as much as a log line may carry.

    Not the formatted traceback and not the message. `AGENTS.md` says the logger is JSON
    lines with fixed fields and never carries document text, and an unclassified exception's
    message is the one piece of text here nobody has reviewed: a pydantic or sqlite3 message
    quotes the value or the statement that caused it, so an invoice's contents can reach a
    log by this route and no other. **stderr is not a safer place for it** -- CloudWatch
    captures both streams and `traceback.print_exc()` is also not a JSON line -- which is
    what an earlier version of this function got wrong.

    A frame missing its file or its line renders as `unknown` rather than half-built.

    `p2p.core.adapter.log_internal_failure` reached the same conclusion for tool failures and
    records the same two fields. It is not reused here because `p2p/core/` is a wave-1 path
    this slice does not own, and because its line is shaped for a tool call, not a request.
    """
    frames = traceback.extract_tb(failure.__traceback__)
    if not frames:
        return "unknown"
    last = frames[-1]
    # `FrameSummary.lineno` is `int | None` and `filename` can be empty, which would render
    # `handler.py:None` or `:12`. Neither is reachable from the call paths here -- both need a
    # synthesised traceback -- but a field whose whole job is to be a fact about this code
    # should not have a shape that reads like the bug it is reporting.
    if not last.filename or last.lineno is None:
        return "unknown"
    return f"{Path(last.filename).name}:{last.lineno}"


def _version_or_unknown() -> str:
    """Inside the guard, not beside it: `reported_version` reads the environment too.

    A label is not worth losing a body over, so this answers rather than raising -- but it
    says so, because an exception swallowed in silence is how a health check starts lying.
    """
    try:
        return reported_version()
    except Exception as failure:
        _log(
            {
                "level": "error",
                "event": "version_unavailable",
                "error": type(failure).__name__,
                "where": _raised_at(failure),
            }
        )
        return "unknown"


class Server(ThreadingHTTPServer):
    """`ThreadingHTTPServer`, with its one unstructured log line replaced.

    An exception that escapes a handler *thread* rather than `_respond` -- a `BrokenPipeError`
    from `wfile.write` when the adapter hangs up mid-response, or `_log` itself failing --
    never reaches `_health_response`. It reaches `socketserver.BaseServer.handle_error`, whose
    default writes a multiline traceback to stderr. CloudWatch captures stderr too, so that
    block lands among the JSON lines this process promises (`AGENTS.md`: the logger is JSON
    lines), and an unparseable block there is worse than a line.

    The replacement carries the same two facts as every other failure line in this module, the
    exception *type* and the frame that raised, and nothing built from the request. That is not
    because the default leaks document text -- its text is errno text and the client address --
    but because a reader of these logs should not have to tell one shape from another.
    """

    def handle_error(self, request: object, client_address: object) -> None:
        """Named by `socketserver`, which calls this from inside its own `except` block.

        Hence `sys.exc_info()` rather than an argument: the exception is not passed in. The
        two arguments are the socket and the peer, and neither is logged.
        """
        del request, client_address
        failure = sys.exc_info()[1]
        _log(
            {
                "level": "error",
                "event": "handler_failed",
                "error": type(failure).__name__ if failure is not None else "unknown",
                "where": _raised_at(failure) if failure is not None else "unknown",
            }
        )


def build_server(port: int) -> Server:
    """A server bound to `port`. Port 0 picks a free one, which is how the tests bind."""
    return Server((BIND_HOST, port), Handler)


def serve(port: int | None = None) -> int:
    """Listen until the process is stopped. Returns an exit status for the CLI."""
    resolved = configured_port() if port is None else port
    httpd = build_server(resolved)
    _log(
        {
            "level": "info",
            "event": "listening",
            "port": httpd.server_address[1],
            "version": reported_version(),
        }
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        _log({"level": "info", "event": "stopping"})
    finally:
        httpd.server_close()
    return 0


def main(argv: list[str] | None = None) -> int:
    """Not the console script: `p2p serve` routes here through `p2p.serve.command`."""
    del argv
    try:
        return serve()
    except ValidationFailed as failure:
        print(f"{failure.category.value}: {failure}", file=sys.stderr)
        return 1
