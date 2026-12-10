"""The real HTTP stack (google-auth, googleapiclient, httplib2) against local servers.

Both servers close keep-alive connections after a short idle time, as Google's do. This is
where a token refresh and a dropped connection meet the no-resend guard.
"""

from __future__ import annotations

import contextlib
import datetime
import json
import socket
import struct
import threading
import time

import pytest
from google.oauth2.credentials import Credentials

import gmail_drafts_mcp.gmail as gmail
from gmail_drafts_mcp.gmail import GmailGateway

IDLE = 0.4


class _Server:
    """A tiny HTTP/1.1 server that answers JSON and drops idle connections."""

    def __init__(self, answer, reset_idle: bool = False) -> None:
        self.answer = answer
        self.reset_idle = reset_idle
        self.requests: list[tuple[str, str]] = []
        self.connections = 0
        self.open = 0
        self._lock = threading.Lock()
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen()
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with self._lock:
                self.connections += 1
                self.open += 1
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket) -> None:
        try:
            self._serve(conn)
        finally:
            with self._lock:
                self.open -= 1

    def _serve(self, conn: socket.socket) -> None:
        conn.settimeout(IDLE)
        buf = b""
        while True:
            try:
                data = conn.recv(65536)
            except (TimeoutError, OSError):
                if self.reset_idle:  # close with a reset (RST) instead of a clean FIN
                    conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                conn.close()  # idle keep-alive connection: close it, as Google does
                return
            if not data:
                conn.close()
                return
            buf += data
            while b"\r\n\r\n" in buf:
                head, rest = buf.split(b"\r\n\r\n", 1)
                length = 0
                for line in head.split(b"\r\n"):
                    if line.lower().startswith(b"content-length:"):
                        length = int(line.split(b":")[1])
                if len(rest) < length:
                    break
                buf = rest[length:]
                method, path = head.split(b"\r\n")[0].decode().split(" ")[:2]
                self.requests.append((method, path))
                body = json.dumps(self.answer(method, path)).encode()
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                    + str(len(body)).encode()
                    + b"\r\n\r\n"
                    + body
                )

    def close(self) -> None:
        self.sock.close()


def _token_answer(method, path):
    return {"access_token": f"tok-{time.monotonic()}", "expires_in": 3600}


def _gmail_answer(method, path):
    if "/labels" in path:
        return {"labels": [{"id": "L1", "name": "Support", "type": "user"}]}
    if method == "POST" and path.split("?")[0].endswith("/drafts"):
        return {"id": "d1", "message": {"id": "m1", "threadId": "t1"}}
    return {}


@contextlib.contextmanager
def _running(monkeypatch, reset: bool):
    token, api = _Server(_token_answer, reset), _Server(_gmail_answer, reset)
    real_build = gmail.build
    monkeypatch.setattr(
        gmail,
        "build",
        lambda *a, **k: real_build(
            *a, client_options={"api_endpoint": f"http://127.0.0.1:{api.port}"}, **k
        ),
    )
    try:
        yield token, api
    finally:
        token.close()
        api.close()


@pytest.fixture(params=["clean-close", "reset"])
def servers(monkeypatch, request):
    """Servers that drop idle connections, with the client's idle rule scaled to match."""
    monkeypatch.setattr(gmail._NoResendHttp, "IDLE_REUSE_SECONDS", IDLE / 2)
    with _running(monkeypatch, request.param == "reset") as pair:
        yield pair


@pytest.fixture
def clean_close_servers(monkeypatch):
    with _running(monkeypatch, False) as pair:
        yield pair


def _wait_until_dropped(*servers: _Server) -> None:
    """Wait until every server has dropped its idle connections (a fact, not a guess)."""
    deadline = time.monotonic() + 10
    while any(server.open for server in servers):
        assert time.monotonic() < deadline, "the servers never dropped their connections"
        time.sleep(0.02)
    time.sleep(0.05)  # let the close reach the client side


def _expired_credentials(token_port: int) -> Credentials:
    past = datetime.datetime.now(datetime.UTC).replace(tzinfo=None) - datetime.timedelta(minutes=5)
    return Credentials(
        token="old",
        refresh_token="r",
        token_uri=f"http://127.0.0.1:{token_port}/token",
        client_id="c",
        client_secret="s",
        expiry=past,
    )


def _expire(creds: Credentials) -> None:
    now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
    creds.expiry = now - datetime.timedelta(minutes=1)


def _gateway(token_port: int) -> tuple[GmailGateway, Credentials, list[float]]:
    creds = _expired_credentials(token_port)
    gateway = GmailGateway.from_credentials(creds)
    sleeps: list[float] = []
    gateway._sleep = sleeps.append
    return gateway, creds, sleeps


def test_token_refresh_over_a_stale_connection_still_works(servers):
    """An hour later the servers have dropped the idle connections; nothing may fail.

    (With the idle rule the client reopens before reusing them; the test below turns the
    rule off to cover a server that drops connections sooner than the rule expects.)
    """
    token, api = servers
    gateway, creds, sleeps = _gateway(token.port)
    assert gateway.resolve_label_id("Support") == "L1"
    _wait_until_dropped(token, api)  # both servers have dropped the idle connections
    _expire(creds)  # an hour has passed
    assert gateway.resolve_label_id("Support") == "L1"
    assert sleeps == []  # no retry was needed
    assert sum(1 for m, _ in token.requests if m == "POST") == 2


def test_draft_after_a_stale_refresh_is_sent_once(servers):
    token, api = servers
    gateway, creds, sleeps = _gateway(token.port)
    gateway.resolve_label_id("Support")
    _wait_until_dropped(token, api)
    _expire(creds)
    saved = gateway.create_draft("eA", "t1")
    assert saved["id"] == "d1"
    posts = [p for m, p in api.requests if m == "POST"]
    assert len(posts) == 1 and posts[0].split("?")[0].endswith("/drafts")
    assert sleeps == []


def test_connections_are_reused_while_fresh_and_reopened_when_idle(servers):
    token, api = servers
    gateway, creds, sleeps = _gateway(token.port)
    for _ in range(3):
        gateway.resolve_label_id("Support")
    assert api.connections == 1  # back-to-back reads share one connection
    time.sleep(IDLE * 0.75)  # past the client's idle rule, before the server drops it
    gateway.resolve_label_id("Support")
    assert api.connections == 2
    assert sleeps == []


def test_without_the_idle_rule_a_dropped_connection_costs_at_most_one_retry(servers, monkeypatch):
    """If a server drops connections sooner than the idle rule expects, reads still recover.

    A reset connection is closed after the failure, so the one retry gets a fresh one.
    Without that, httplib2 kept the dead socket and the read needed two retries.
    """
    monkeypatch.setattr(gmail._NoResendHttp, "IDLE_REUSE_SECONDS", 1e9)
    token, api = servers
    gateway, creds, sleeps = _gateway(token.port)
    gateway.resolve_label_id("Support")
    _wait_until_dropped(token, api)
    _expire(creds)
    assert gateway.resolve_label_id("Support") == "L1"
    assert len(sleeps) <= 1
    _wait_until_dropped(token, api)
    assert gateway.create_draft("eA", "t1")["id"] == "d1"  # writes always go out fresh
    assert len([m for m, _ in api.requests if m == "POST"]) == 1


def test_the_old_transport_fails_these_checks(clean_close_servers, monkeypatch):
    """Control: the transport as first written (every POST send-once, on reused connections).

    After an idle hour it needed a retry for the token refresh and failed the first draft
    save, which is what the tests above rule out.
    """
    token, api = clean_close_servers

    class OldTransport(gmail._NoResendHttp):
        def _conn_request(self, conn, request_uri, method, body, headers):
            if method not in ("GET", "HEAD"):
                conn = gmail._SendOnce(conn)
            return gmail.httplib2.Http._conn_request(self, conn, request_uri, method, body, headers)

    monkeypatch.setattr(gmail, "_NoResendHttp", OldTransport)
    gateway, creds, sleeps = _gateway(token.port)
    gateway.resolve_label_id("Support")
    _wait_until_dropped(token, api)
    _expire(creds)
    assert gateway.resolve_label_id("Support") == "L1"
    assert sleeps != []  # the blocked refresh cost at least one retry
    _wait_until_dropped(token, api)
    with pytest.raises(gmail.GmailUnavailable):
        gateway.create_draft("eA", "t1")  # sent on a stale connection, resend blocked


def test_a_failed_refresh_before_a_write_is_reported_as_not_sent():
    """The mapping only: google-auth raises TransportError only from the token refresh.

    (Raw socket errors during the refresh are not wrapped by google-auth and stay "unknown".)
    """
    from google.auth.exceptions import TransportError

    class Request:
        def execute(self):
            raise TransportError("connection reset")

    gateway = GmailGateway(object(), sleep=lambda _: None)
    with pytest.raises(gmail.NotSent):
        gateway._execute(lambda: Request(), read=False)
