"""The HTTP surface: what the Lambda Web Adapter, the deploy gate and the live smoke read.

Three paths and three different readers, so each is asserted against the thing that reads it:

* `/` is `AWS_LWA_READINESS_CHECK_PATH`. It must answer from process state alone, which is
  checked by breaking the replay and asserting `/` is still a 200.
* `/api/health` is what `deploy/aws.sh` curls, `exit 3`ing on any non-200. It must be able to
  report failure -- a gate that always returns 200 is worse than no gate -- so the 500 case is
  asserted, not just the happy one.
* `/health` is what `scripts/smoke.sh --url` reads, and the smoke compares `version` against
  the deployed tag, so `APP_VERSION` reaching the body is part of the contract.
"""

from __future__ import annotations

import http.client
import json
import threading
from collections.abc import Iterator

import pytest

from p2p.core.errors import ValidationFailed
from p2p.serve.server import DEFAULT_PORT, build_server, configured_port


class _Response:
    def __init__(self, status: int, body: bytes, content_type: str | None) -> None:
        self.status = status
        self.body = body
        self.content_type = content_type

    def json(self) -> dict[str, str]:
        parsed: dict[str, str] = json.loads(self.body)
        return parsed


@pytest.fixture
def base_url() -> Iterator[str]:
    """A real server on a free port, in a thread, torn down after the test."""
    httpd = build_server(0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"localhost:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=10)


def _get(authority: str, path: str, method: str = "GET") -> _Response:
    connection = http.client.HTTPConnection(authority, timeout=10)
    try:
        connection.request(method, path)
        response = connection.getresponse()
        return _Response(response.status, response.read(), response.getheader("content-type"))
    finally:
        connection.close()


def test_the_readiness_path_answers_html(base_url: str) -> None:
    response = _get(base_url, "/")
    assert response.status == 200
    assert response.content_type is not None
    assert "text/html" in response.content_type
    assert b"Procure-to-Pay" in response.body


@pytest.mark.parametrize("path", ["/health", "/api/health"])
def test_both_health_paths_report_the_payload(base_url: str, path: str) -> None:
    response = _get(base_url, path)
    assert response.status == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["replay"] == "ok"
    assert body["version"] == "0.1.0"


def test_a_query_string_does_not_change_the_route(base_url: str) -> None:
    assert _get(base_url, "/api/health?from=deploy").status == 200


def test_the_deployed_tag_reaches_the_health_body(
    base_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`smoke.sh --version sha-x` fails the deploy if this stops working."""
    monkeypatch.setenv("APP_VERSION", "sha-abc1234")
    assert _get(base_url, "/api/health").json()["version"] == "sha-abc1234"


def test_an_unknown_path_is_a_404(base_url: str) -> None:
    response = _get(base_url, "/nope")
    assert response.status == 404
    assert response.json()["error"] == "not_found"


def test_head_returns_the_status_without_a_body(base_url: str) -> None:
    """The adapter's readiness probe may use HEAD; a hang here would never become ready."""
    response = _get(base_url, "/", method="HEAD")
    assert response.status == 200
    assert response.body == b""


def test_a_failing_replay_is_a_500_but_leaves_the_app_ready(
    base_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gate must be able to fail, and failing it must not unready the function."""

    def boom() -> None:
        raise ValidationFailed("the health replay round-trip did not pass")

    monkeypatch.setattr("p2p.demo.health.replay_round_trip", boom)
    unhealthy = _get(base_url, "/api/health")
    assert unhealthy.status == 500
    body = unhealthy.json()
    assert body["status"] == "error"
    assert body["replay"] == "failed"
    # `/` is the readiness path: a stale recording must not take the function out of service.
    assert _get(base_url, "/").status == 200


def test_the_port_comes_from_the_environment() -> None:
    assert configured_port({}) == DEFAULT_PORT
    assert configured_port({"PORT": "9123"}) == 9123
    assert configured_port({"PORT": "  8080 "}) == 8080


@pytest.mark.parametrize("value", ["three", "0", "70000", "-1", "3000.5"])
def test_a_malformed_port_is_refused_rather_than_ignored(value: str) -> None:
    """Listening on the default after being told otherwise is a silent misconfiguration."""
    with pytest.raises(ValidationFailed):
        configured_port({"PORT": value})
