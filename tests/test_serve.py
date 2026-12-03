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
import re
import socket
import threading
import traceback
from collections.abc import Iterator

import pytest

from p2p.core.errors import ValidationFailed
from p2p.serve import server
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


def test_an_unexpected_failure_is_still_a_500_with_a_body(
    base_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`health_payload` catches two trees. Anything else used to close the connection instead.

    Behind the adapter a dropped connection is a bare 502: `deploy/aws.sh` fails the deploy on
    it and records no reason, so the one failure nobody anticipated is the one that says least.
    """

    def boom() -> None:
        raise RuntimeError("secret-shaped detail that must not reach the client")

    monkeypatch.setattr("p2p.demo.health.replay_round_trip", boom)
    response = _get(base_url, "/api/health")
    assert response.status == 500
    body = response.json()
    assert body["status"] == "error"
    assert body["replay"] == "unavailable", "an unexpected failure must be distinguishable"
    assert body["version"]
    # And it must not unready the function: `/` answers from process state alone.
    assert _get(base_url, "/").status == 200


def test_an_unexpected_failure_leaks_its_message_to_neither_the_body_nor_the_logs(
    base_url: str, capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unclassified exception's message is text nobody reviewed, so it goes nowhere.

    `AGENTS.md`: the logger is JSON lines with fixed fields and never carries document text.
    stderr is not an exception to that -- CloudWatch captures both streams -- so a
    `traceback.print_exc()` beside the structured line put the message straight back into
    the deployed logs, which is what this asserts is no longer true.
    """
    secret = "invoice-shaped-text-nobody-reviewed"  # noqa: S105 - not a credential

    def boom() -> None:
        """Chained deliberately. `traceback.print_exc()` prints the *cause* as well, so a
        chain is the shape a restored traceback would leak by, and the message that would
        reach the logs is then one this test never mentions to the client at all. Raising a
        plain `RuntimeError` left that case passing because the assertions below scan every
        captured line, not because anything pinned the chain.
        """
        try:
            raise ValueError(secret)
        except ValueError as cause:
            raise RuntimeError("the replay round-trip failed") from cause

    monkeypatch.setattr("p2p.demo.health.replay_round_trip", boom)
    response = _get(base_url, "/api/health")
    assert response.status == 500
    captured = capfd.readouterr()
    assert secret not in response.body.decode()
    assert secret not in captured.out
    assert secret not in captured.err, "the traceback is still reaching the logs"
    # Every line, parsed: a multiline traceback among JSON lines fails here as well.
    records = _log_lines(captured.out + captured.err)
    reasons = [record for record in records if record["event"] == "health_unavailable"]
    assert len(reasons) == 1, f"one unexpected failure, {len(reasons)} records: {records}"
    assert reasons[0]["error"] == "RuntimeError"
    # The frame is a fact about this code, and it is what makes the 500 diagnosable at all.
    # A basename and a line, never a full path: the directory is this container's, not news.
    assert re.fullmatch(r"[\w.-]+\.py:\d+", str(reasons[0]["where"])), reasons[0]["where"]


def test_an_exception_escaping_the_handler_thread_logs_one_json_line(
    base_url: str, capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Not every failure reaches `_health_response`. One past it must still be a JSON line.

    A `BrokenPipeError` from `wfile.write` when the adapter hangs up mid-response, or `_log`
    itself failing, escapes the handler *thread* and lands in `socketserver`'s
    `handle_error`, whose default writes a multiline traceback to stderr -- captured by
    CloudWatch like stdout, and unparseable among the lines this process promises.

    Raising from `_respond` is the smallest way to reach that path: nothing has been written
    to the socket yet, so the client sees the connection close, which is exactly the shape
    the adapter turns into a 502 and the reason the log line is the only record there is.
    """
    secret = "invoice-shaped-text-nobody-reviewed"  # noqa: S105 - not a credential

    def boom(self: object, *, body: bool) -> None:
        del self, body
        raise RuntimeError(secret)

    monkeypatch.setattr("p2p.serve.server.Handler._respond", boom)
    # `http.client` reports the close as `RemoteDisconnected`, which is both of these.
    with pytest.raises((http.client.HTTPException, OSError)):
        _get(base_url, "/api/health")
    captured = capfd.readouterr()
    assert "Traceback" not in captured.err, "the stdlib's unstructured block is back"
    assert secret not in captured.out
    assert secret not in captured.err
    # Every line, parsed: a traceback among the JSON lines fails here as well as above.
    records = _log_lines(captured.out + captured.err)
    escaped = [record for record in records if record["event"] == "handler_failed"]
    assert len(escaped) == 1, f"one escaped exception, {len(escaped)} records: {records}"
    assert escaped[0]["error"] == "RuntimeError"
    assert re.fullmatch(r"[\w.-]+\.py:\d+", str(escaped[0]["where"])), escaped[0]["where"]


def _raised(failure: Exception) -> BaseException:
    """The same exception, having actually been raised: `__traceback__` is otherwise `None`."""
    try:
        raise failure
    except Exception as raised:
        return raised


def test_the_frame_of_a_real_failure_is_a_basename_and_a_line() -> None:
    """The companion to the two below: `unknown` for everything would also satisfy them."""
    where = server._raised_at(_raised(RuntimeError("x")))
    assert re.fullmatch(r"[\w.-]+\.py:\d+", where), where


@pytest.mark.parametrize(
    ("filename", "lineno"),
    [("", 12), ("handler.py", None), ("", None)],
)
def test_a_frame_without_a_file_or_a_line_renders_as_unknown(
    monkeypatch: pytest.MonkeyPatch, filename: str, lineno: int | None
) -> None:
    """`FrameSummary.lineno` is `int | None` and `filename` can be empty.

    Neither is reachable from this module's call paths -- both need a synthesised traceback,
    which is why this patches `extract_tb` rather than contriving a raise -- but `:12` and
    `handler.py:None` would each read as a defect in the one field of the line whose job is
    to be a fact about this code.
    """
    frame = traceback.FrameSummary(filename, lineno, "boom")
    # The module under test does `import traceback`, so it looks the name up here at call
    # time: this *is* the object it reads, and `monkeypatch` puts the real one back.
    monkeypatch.setattr(traceback, "extract_tb", lambda _tb: [frame])
    assert server._raised_at(_raised(RuntimeError("x"))) == "unknown"


def _log_lines(captured: str) -> list[dict[str, object]]:
    """Every non-blank line this server writes to stdout, parsed.

    Nothing is filtered on the way: a line that does not parse is precisely the defect a
    log-shape test exists to catch, so `json.loads` is allowed to raise on it.
    """
    lines = [line for line in captured.splitlines() if line.strip()]
    return [json.loads(line) for line in lines]


def test_a_request_logs_exactly_one_parseable_line(
    base_url: str, capfd: pytest.CaptureFixture[str]
) -> None:
    assert _get(base_url, "/api/health?from=deploy").status == 200
    records = _log_lines(capfd.readouterr().out)
    assert len(records) == 1, f"one response, {len(records)} log lines: {records}"
    record = records[0]
    assert record["event"] == "request"
    assert record["method"] == "GET"
    assert record["path"] == "/api/health", "the query string belongs in neither log nor route"
    assert record["status"] == 200
    assert isinstance(record["status"], int), "the status field must hold a number"


def test_an_unsupported_method_logs_one_line_and_no_message_text(
    base_url: str, capfd: pytest.CaptureFixture[str]
) -> None:
    """`send_error` calls `log_error` *and* `log_request`; this used to log twice, the first
    line carrying the stdlib's `Unsupported method ('POST')` where the status belongs."""
    response = _get(base_url, "/api/health", method="POST")
    assert response.status == 501
    captured = capfd.readouterr()
    records = _log_lines(captured.out)
    assert len(records) == 1, f"one response, {len(records)} log lines: {records}"
    assert records[0]["status"] == 501
    assert records[0]["method"] == "POST"
    # The stdlib's message repeats the method it is refusing: parsed input, out of the logs.
    assert "Unsupported" not in captured.out
    assert "Unsupported" not in captured.err


def _raw_exchange(authority: str, request: bytes) -> bytes:
    """Send bytes that `http.client` would refuse to produce, and read until the close."""
    host, _, port = authority.rpartition(":")
    received = bytearray()
    with socket.create_connection((host, int(port)), timeout=10) as sock:
        sock.sendall(request)
        while chunk := sock.recv(4096):
            received += chunk
    return bytes(received)


@pytest.mark.parametrize(
    ("request_line", "expected"),
    [
        (b"GARBAGE\r\n\r\n", 400),
        (b"GET\r\n\r\n", 400),
        (b"GET / HTTP/9.9\r\n\r\n", 505),
    ],
)
def test_a_malformed_request_line_is_answered_and_logged_once(
    base_url: str, capfd: pytest.CaptureFixture[str], request_line: bytes, expected: int
) -> None:
    """`parse_request` can `send_error` before `self.path` exists, and the logger runs inside
    that `send_error`.

    Reaching through `self.path` there raised `AttributeError` *from inside* the error
    response: the client got nothing at all -- measured, zero bytes -- and the only record
    was a socketserver traceback. The adapter only ever sends well-formed requests, which is
    exactly why this would have sat here unnoticed until something else did not.

    There is deliberately no status line asserted. A request line the parser rejects leaves
    `request_version` at `HTTP/0.9`, and the stdlib omits the status line and headers for
    that version, so the body *is* the whole response. That is correct, and a future reader
    who "fixes" the missing `HTTP/1.1 400` is changing the stdlib, not this module.
    """
    received = _raw_exchange(base_url, request_line)
    assert received, "the request was refused by dropping the connection, not by answering"
    assert f"Error code: {expected}".encode() in received, received[:120]
    records = _log_lines(capfd.readouterr().out)
    assert len(records) == 1, f"one response, {len(records)} log lines: {records}"
    assert records[0]["status"] == expected
    # No path was ever parsed, and inventing one would be worse than recording its absence.
    assert records[0]["path"] is None
    assert records[0]["method"] is None


def test_the_port_comes_from_the_environment() -> None:
    assert configured_port({}) == DEFAULT_PORT
    assert configured_port({"PORT": "9123"}) == 9123
    assert configured_port({"PORT": "  8080 "}) == 8080


@pytest.mark.parametrize("value", ["three", "0", "70000", "-1", "3000.5"])
def test_a_malformed_port_is_refused_rather_than_ignored(value: str) -> None:
    """Listening on the default after being told otherwise is a silent misconfiguration."""
    with pytest.raises(ValidationFailed):
        configured_port({"PORT": value})
