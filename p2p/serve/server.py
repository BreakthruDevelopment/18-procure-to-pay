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
`health_payload` reports `status: error` with a 500 when the replay round-trip fails.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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
            payload = health_payload()
            status = 200 if payload["status"] == "ok" else 500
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

    def log_message(self, format: str, *args: object) -> None:
        """One JSON line per request, on stdout. Never the body, never a header."""
        record = {
            "level": "info",
            "event": "request",
            "method": self.command,
            "path": self.path.split("?", 1)[0],
            "status": args[1] if len(args) > 1 else None,
        }
        print(json.dumps(record, separators=(",", ":")), flush=True)


def _json(payload: Mapping[str, str]) -> bytes:
    return json.dumps(payload, separators=(",", ":")).encode()


def build_server(port: int) -> ThreadingHTTPServer:
    """A server bound to `port`. Port 0 picks a free one, which is how the tests bind."""
    return ThreadingHTTPServer((BIND_HOST, port), Handler)


def serve(port: int | None = None) -> int:
    """Listen until the process is stopped. Returns an exit status for the CLI."""
    resolved = configured_port() if port is None else port
    httpd = build_server(resolved)
    print(
        json.dumps(
            {
                "level": "info",
                "event": "listening",
                "port": httpd.server_address[1],
                "version": reported_version(),
            },
            separators=(",", ":"),
        ),
        flush=True,
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print(json.dumps({"level": "info", "event": "stopping"}), flush=True)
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
