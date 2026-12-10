"""Gateway behavior, including its restricted API boundary."""

import http.client as http_client

import httplib2
import pytest
from fakes import FakeGmailService, make_message
from fakes import fake as fake
from google.auth.exceptions import RefreshError
from googleapiclient.errors import HttpError

from gmail_drafts_mcp.gmail import (
    ALLOWED_CALLS,
    AuthError,
    CallNotAllowed,
    GmailError,
    GmailGateway,
    GmailUnavailable,
    NotFound,
    NotSent,
    RestrictedService,
    TooManyDrafts,
)
from gmail_drafts_mcp.mime import build_reply_raw, message_text


@pytest.fixture
def thread() -> dict:
    return {"id": "t1", "messages": [make_message(label_ids=["support", "UNREAD"])]}


def test_restricted_service_blocks_unapproved_access(fake: FakeGmailService) -> None:
    restricted = RestrictedService(fake)
    for resource, name in (
        (restricted.users(), "messages"),
        (restricted.users().drafts(), "send"),
        (restricted.users().threads(), "modify"),
        (restricted, "anything"),
        (restricted.users().labels(), "delete"),
    ):
        with pytest.raises(CallNotAllowed):
            getattr(resource, name)
    assert callable(fake.users().messages)
    assert callable(fake.users().drafts().send)
    assert fake.calls == []


def test_all_allowed_chains_return_requests(fake: FakeGmailService, thread: dict) -> None:
    fake.threads["t1"] = thread
    raw, _ = build_reply_raw(thread, "Reply")
    users = RestrictedService(fake).users()
    assert users.getProfile(userId="me").execute()["emailAddress"] == fake.email
    assert users.labels().list(userId="me").execute() == {"labels": []}
    assert users.threads().list(userId="me").execute()["threads"] == [{"id": "t1"}]
    assert users.threads().get(userId="me", id="t1", format="full").execute() == thread
    body = {"message": {"raw": raw, "threadId": "t1"}}
    draft = users.drafts().create(userId="me", body=body).execute()
    assert users.drafts().list(userId="me").execute()["drafts"][0]["id"] == draft["id"]
    assert set(fake.calls) == ALLOWED_CALLS
    for removed in ("get", "update", "send", "delete"):
        with pytest.raises(CallNotAllowed):
            getattr(users.drafts(), removed)


def test_profile_labels_and_user_id(fake: FakeGmailService) -> None:
    fake.labels = [{"id": "lower", "name": "support"}, {"id": "exact", "name": "Support"}]
    gateway = GmailGateway(fake, user_id="custom@example.com")
    assert gateway.get_profile_email() == "me@example.com"
    assert gateway.resolve_label_id("Support") == "exact"
    assert gateway.resolve_label_id("SUPPORT") == "lower"
    with pytest.raises(NotFound, match="^label not found: Missing$"):
        gateway.resolve_label_id("Missing")
    assert all(params["userId"] == "custom@example.com" for _, params in fake.requests)


def test_thread_reads_and_filters(fake: FakeGmailService, thread: dict) -> None:
    fake.threads = {
        "t1": thread,
        "t2": {"id": "t2", "messages": [make_message(label_ids=["support"])]},
        "t3": {"id": "t3", "messages": [make_message(label_ids=["other", "UNREAD"])]},
    }
    gateway = GmailGateway(fake)
    assert gateway.list_thread_ids("support", 10, True) == ["t1"]
    assert fake.requests[-1][1] == {
        "userId": "me",
        "labelIds": ["support"],
        "maxResults": 10,
        "q": "is:unread",
    }
    assert gateway.list_thread_ids("support", 1, False) == ["t1"]
    assert "q" not in fake.requests[-1][1]
    assert gateway.list_thread_ids("support", 10, False) == ["t1", "t2"]
    assert gateway.list_thread_ids("missing", 10, False) == []
    assert gateway.get_thread("t1") == thread
    assert fake.requests[-1][1] == {"userId": "me", "id": "t1", "format": "full"}


def test_draft_create(fake: FakeGmailService, thread: dict) -> None:
    gateway = GmailGateway(fake)
    raw, _ = build_reply_raw(thread, "First reply")
    draft = gateway.create_draft(raw, "t1")
    assert fake.requests[-1][1] == {
        "userId": "me",
        "body": {"message": {"raw": raw, "threadId": "t1"}},
    }
    assert message_text(fake.drafts[draft["id"]]["message"], 100) == ("First reply", False)
    assert not hasattr(gateway, "update_draft") and not hasattr(gateway, "get_draft")


@pytest.mark.parametrize("count, expected_pages", [(0, 1), (3, 3), (20, 20)])
def test_draft_pagination_and_limit(
    fake: FakeGmailService,
    count: int,
    expected_pages: int,
) -> None:
    fake.draft_page_size = 1
    fake.drafts = {
        f"d{i}": {
            "id": f"d{i}",
            "message": make_message(f"m{i}", thread_id="t1" if i % 2 == 0 else "other"),
        }
        for i in range(count)
    }
    matches = GmailGateway(fake).list_drafts_in_thread("t1")
    assert [draft["id"] for draft in matches] == [f"d{i}" for i in range(count) if i % 2 == 0]
    assert len(fake.calls) == expected_pages
    assert all(params["maxResults"] == 500 for _, params in fake.requests)
    assert "pageToken" not in fake.requests[0][1]
    assert [params["pageToken"] for _, params in fake.requests[1:]] == [
        str(i) for i in range(1, expected_pages)
    ]


@pytest.mark.parametrize(
    "method",
    [
        "users.getProfile",
        "users.labels.list",
        "users.threads.list",
        "users.threads.get",
        "users.drafts.list",
    ],
)
def test_all_reads_retry(fake: FakeGmailService, thread: dict, method: str) -> None:
    fake.threads["t1"] = thread
    fake.labels = [{"name": "Support", "id": "support"}]
    fake.drafts["d1"] = {"id": "d1", "message": make_message()}
    fake.inject(method, 503, 503, 200)
    sleeps = []
    gateway = GmailGateway(fake, sleep=sleeps.append)
    operations = {
        "users.getProfile": gateway.get_profile_email,
        "users.labels.list": lambda: gateway.resolve_label_id("Support"),
        "users.threads.list": lambda: gateway.list_thread_ids("support", 10, False),
        "users.threads.get": lambda: gateway.get_thread("t1"),
        "users.drafts.list": lambda: gateway.list_drafts_in_thread("t1"),
    }
    assert operations[method]()
    assert sleeps == [1, 2]
    assert fake.calls == [method] * 3


@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
def test_read_retry_exhaustion(fake: FakeGmailService, status: int) -> None:
    fake.inject("users.getProfile", status, status, status, status, 200)
    sleeps = []
    with pytest.raises(GmailUnavailable):
        GmailGateway(fake, sleep=sleeps.append).get_profile_email()
    assert sleeps == [1, 2, 4]
    assert len(fake.calls) == 4


@pytest.mark.parametrize("status", [429, 500, 501, 502, 503, 504, 505])
def test_writes_never_retry(fake: FakeGmailService, status: int) -> None:
    fake.inject("users.drafts.create", status, 200)
    sleeps = []
    gateway = GmailGateway(fake, sleep=sleeps.append)
    with pytest.raises(GmailUnavailable):
        gateway.create_draft("raw", "t1")
    assert sleeps == []
    assert fake.calls == ["users.drafts.create"]


def test_draft_listing_past_the_limit_refuses(fake: FakeGmailService) -> None:
    """With more drafts than can be listed, "no draft here" must not be assumed."""
    fake.draft_page_size = 1
    fake.drafts = {
        f"d{i}": {"id": f"d{i}", "message": make_message(f"m{i}", thread_id="other")}
        for i in range(21)
    }
    with pytest.raises(TooManyDrafts):
        GmailGateway(fake).list_drafts_in_thread("t1")


@pytest.mark.parametrize(
    "status, error", [(404, NotFound), (401, AuthError), (403, AuthError), (400, GmailError)]
)
def test_http_error_mapping(fake: FakeGmailService, status: int, error: type[Exception]) -> None:
    fake.inject("users.getProfile", status)
    sleeps = []
    with pytest.raises(error):
        GmailGateway(fake, sleep=sleeps.append).get_profile_email()
    assert fake.calls == ["users.getProfile"]
    assert sleeps == []


def test_refresh_error_mapping(fake: FakeGmailService) -> None:
    fake.inject("users.getProfile", RefreshError("revoked"))
    sleeps = []
    with pytest.raises(AuthError):
        GmailGateway(fake, sleep=sleeps.append).get_profile_email()
    assert fake.calls == ["users.getProfile"]
    assert sleeps == []


def test_unknown_ids(fake: FakeGmailService) -> None:
    gateway = GmailGateway(fake)
    with pytest.raises(NotFound):
        gateway.get_thread("missing")


def _http_403(reason: str) -> HttpError:
    content = (
        '{"error": {"code": 403, "message": "x", "errors": [{"domain": "usageLimits", '
        f'"reason": "{reason}"}}]}}}}'
    ).encode()
    return HttpError(httplib2.Response({"status": 403}), content, uri="https://gmail.test/")


def test_rate_limit_403_is_retried_not_an_auth_error(fake: FakeGmailService) -> None:
    sleeps: list[float] = []
    fake.inject("users.getProfile", _http_403("userRateLimitExceeded"), None)
    assert GmailGateway(fake, sleep=sleeps.append).get_profile_email() == "me@example.com"
    assert sleeps == [1]


def test_rate_limit_403_on_create_is_not_retried(fake: FakeGmailService) -> None:
    fake.inject("users.drafts.create", _http_403("rateLimitExceeded"))
    raw, _ = build_reply_raw({"messages": [make_message()]}, "Hi")
    with pytest.raises(GmailUnavailable):
        GmailGateway(fake, sleep=lambda _: None).create_draft(raw, "t1")
    assert fake.calls.count("users.drafts.create") == 1


def test_permission_403_is_an_auth_error(fake: FakeGmailService) -> None:
    fake.inject("users.getProfile", _http_403("insufficientPermissions"))
    with pytest.raises(AuthError):
        GmailGateway(fake, sleep=lambda _: None).get_profile_email()


def test_network_errors_retry_reads_but_not_writes(fake: FakeGmailService) -> None:
    sleeps: list[float] = []
    fake.inject("users.getProfile", TimeoutError("timed out"), ConnectionResetError(), None)
    assert GmailGateway(fake, sleep=sleeps.append).get_profile_email() == "me@example.com"
    assert sleeps == [1, 2]
    fake.inject("users.drafts.create", TimeoutError("timed out"))
    raw, _ = build_reply_raw({"messages": [make_message()]}, "Hi")
    with pytest.raises(GmailUnavailable):
        GmailGateway(fake, sleep=sleeps.append).create_draft(raw, "t1")
    assert fake.calls.count("users.drafts.create") == 1


def test_metadata_thread_read(fake: FakeGmailService) -> None:
    fake.threads = {"t1": {"id": "t1", "messages": [make_message()]}}
    GmailGateway(fake).get_thread("t1", metadata_only=True)
    params = fake.requests[-1][1]
    assert params["format"] == "metadata"
    assert "Subject" in params["metadataHeaders"]


def test_real_client_is_restricted() -> None:
    """Build the real discovery client (bundled document, no network) and probe the wrapper."""
    from google.oauth2.credentials import Credentials

    gateway = GmailGateway.from_credentials(Credentials(token="not-a-real-token"))
    users = gateway._service.users()
    for blocked in (
        lambda: users.messages(),
        lambda: users.drafts().send,
        lambda: users.drafts().delete,
        lambda: users.drafts().update,
        lambda: users.drafts().get,
        lambda: users.threads().modify,
        lambda: users.threads().trash,
        lambda: users.labels().create,
        lambda: users.settings(),
    ):
        with pytest.raises(CallNotAllowed):
            blocked()
    # The allowed chains build real request objects without executing them.
    request = users.drafts().list(userId="me", maxResults=1)
    assert "gmail/v1/users/me/drafts" in request.uri


def test_http_layer_never_resends_a_write() -> None:
    """httplib2 resends after a dropped connection; for a POST that could save two drafts."""
    import http.client

    from gmail_drafts_mcp.gmail import GmailUnavailable as _Unavailable
    from gmail_drafts_mcp.gmail import _NoResendHttp, _ResendBlocked

    class DroppingConnection:
        """Accepts the request, then the reply is lost, as on a stale keep-alive connection."""

        def __init__(self) -> None:
            self.sent: list[str] = []
            self.sock = object()

        def connect(self) -> None:
            self.sock = object()

        def close(self) -> None:
            self.sock = None

        def request(self, method, uri, body=None, headers=None) -> None:
            self.sent.append(method)

        def getresponse(self):
            raise http.client.BadStatusLine("")

    assert hasattr(httplib2.Http, "_conn_request")  # the hook this relies on still exists
    conn = DroppingConnection()
    with pytest.raises(_ResendBlocked):
        _NoResendHttp()._conn_request(conn, "/drafts", "POST", b"{}", {})
    assert conn.sent == ["POST"]

    # A GET keeps httplib2's normal reconnect-and-resend behaviour.
    conn = DroppingConnection()
    with pytest.raises(http.client.BadStatusLine):
        _NoResendHttp()._conn_request(conn, "/threads", "GET", None, {})
    assert conn.sent == ["GET", "GET"]

    # The gateway turns a blocked resend into "not confirmed", without retrying.
    class Request:
        def execute(self):
            raise _ResendBlocked("x")

    gateway = GmailGateway(FakeGmailService(), sleep=lambda _: None)
    with pytest.raises(_Unavailable):
        gateway._execute(lambda: Request(), read=False)


def test_system_labels_are_never_matched(fake: FakeGmailService) -> None:
    """GMAIL_DRAFTS_LABEL=Inbox must not open the whole inbox."""
    fake.labels = [
        {"id": "INBOX", "name": "INBOX", "type": "system"},
        {"id": "SENT", "name": "SENT", "type": "system"},
        {"id": "Label_1", "name": "Support", "type": "user"},
    ]
    gateway = GmailGateway(fake)
    for name in ("Inbox", "INBOX", "sent"):
        with pytest.raises(NotFound):
            gateway.resolve_label_id(name)
    assert gateway.resolve_label_id("support") == "Label_1"


def test_writes_follow_no_redirects() -> None:
    from gmail_drafts_mcp.gmail import _NoResendHttp

    http = _NoResendHttp()
    assert http.follow_redirects is False and http.follow_all_redirects is False


class _DroppingConnection:
    """Takes the request, then the reply is lost (a stale keep-alive connection)."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self.sock = object()
        self.timeout = 30

    def connect(self) -> None:
        self.sock = object()

    def close(self) -> None:
        self.sock = None

    def request(self, method, uri, body=None, headers=None) -> None:
        self.sent.append((method, uri))

    def getresponse(self):
        import http.client

        raise http.client.BadStatusLine("")


def _real_gateway_with(conn: _DroppingConnection) -> GmailGateway:
    from google.oauth2.credentials import Credentials

    gateway = GmailGateway.from_credentials(Credentials(token="not-a-real-token"))
    transport = gateway._service._resource._http.http
    transport.connections["https:gmail.googleapis.com"] = conn
    return gateway


def test_real_client_sends_a_draft_once_over_a_dropped_connection() -> None:
    """End to end through from_credentials, googleapiclient and httplib2, not the fake."""
    conn = _DroppingConnection()
    with pytest.raises(GmailUnavailable):
        _real_gateway_with(conn).create_draft("eA", "t1")
    assert conn.sent == [("POST", "/gmail/v1/users/me/drafts?alt=json")]


def test_the_resend_test_can_fail(monkeypatch) -> None:
    """Control: with stock httplib2 the same dropped connection sends the POST twice."""
    monkeypatch.setattr(
        "gmail_drafts_mcp.gmail._NoResendHttp",
        lambda timeout, token_uri: httplib2.Http(timeout=timeout),
    )
    conn = _DroppingConnection()
    with pytest.raises(Exception):  # noqa: B017  any failure; the count is the point
        _real_gateway_with(conn).create_draft("eA", "t1")
    assert [method for method, _ in conn.sent] == ["POST", "POST"]


def test_token_exemption_matches_only_the_exact_token_address() -> None:
    from gmail_drafts_mcp.gmail import _NoResendHttp, _ResendBlocked, _token_target

    assert _token_target("https://gmail.googleapis.com/token") is None
    assert _token_target("https://oauth2.googleapis.com/token") == (
        "oauth2.googleapis.com",
        443,
        "/token",
    )

    def post(path: str, host: str = "oauth2.googleapis.com") -> list[str]:
        conn = _DroppingConnection()
        conn.host, conn.port = host, 443
        http = _NoResendHttp(token_uri="https://oauth2.googleapis.com/token")
        with pytest.raises((_ResendBlocked, http_client.BadStatusLine)):
            http._conn_request(conn, path, "POST", b"{}", {})
        return [m for m, _ in conn.sent]

    assert post("/token") == ["POST", "POST"]  # the refresh may be repeated
    assert post("/other") == ["POST"]  # anything else on that host is not
    assert post("/token", host="gmail.googleapis.com") == ["POST"]


@pytest.mark.parametrize(
    "injected, says, run_auth",
    [
        (RefreshError("invalid_grant"), "revoked", True),
        (401, "revoked", True),
        (_http_403("insufficientPermissions"), "missing a permission", True),
        (_http_403("accessNotConfigured"), "Gmail API is not enabled", False),
        (_http_403("domainPolicy"), "HTTP 403: domainPolicy", False),
        (_http_403("<b>odd reason</b>"), "HTTP 403: no reason given", False),
    ],
)
def test_auth_error_says_the_fix_that_works(fake, injected, says, run_auth) -> None:
    """Review of the 2026-12-09 live-run fixes: a disabled Gmail API (403 accessNotConfigured)
    must not tell the person to sign in again, which cannot fix it."""
    from gmail_drafts_mcp.gmail import RUN_AUTH

    fake.inject("users.getProfile", injected)
    with pytest.raises(AuthError) as caught:
        GmailGateway(fake, sleep=lambda _: None).get_profile_email()
    assert says in str(caught.value)
    assert (RUN_AUTH in str(caught.value)) is run_auth


def test_reason_only_in_error_details_is_read(fake) -> None:
    content = (
        b'{"error": {"code": 403, "message": "x", "errors": null, "details": '
        b'[{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "SERVICE_DISABLED"}]}}'
    )
    fake.inject(
        "users.getProfile",
        HttpError(httplib2.Response({"status": 403}), content, uri="https://gmail.test/"),
    )
    with pytest.raises(AuthError, match="Gmail API is not enabled"):
        GmailGateway(fake, sleep=lambda _: None).get_profile_email()


@pytest.mark.parametrize(
    "body",
    [
        b'{"error": {"code": 403, "errors": [{"reason": null}], "details": null}}',
        b'{"error": {"code": 403, "errors": null}}',
        b'{"error": {"code": 403, "details": [{"reason": 7}]}}',
    ],
)
def test_odd_403_bodies_do_not_crash(fake, body) -> None:
    fake.inject(
        "users.getProfile",
        HttpError(httplib2.Response({"status": 403}), body, uri="https://gmail.test/"),
    )
    with pytest.raises(AuthError, match="no reason given"):
        GmailGateway(fake, sleep=lambda _: None).get_profile_email()


def test_retryable_refresh_error_is_an_outage_not_a_sign_in_problem(fake) -> None:
    """An outage at Google's token endpoint must not tell the person to sign in again."""
    sleeps: list[float] = []
    fake.inject("users.getProfile", RefreshError("token endpoint 503", retryable=True), None)
    assert GmailGateway(fake, sleep=sleeps.append).get_profile_email() == "me@example.com"
    assert sleeps == [1]

    fake.inject("users.drafts.create", RefreshError("token endpoint 503", retryable=True))
    raw, _ = build_reply_raw({"messages": [make_message()]}, "Hi")
    with pytest.raises(NotSent):
        GmailGateway(fake, sleep=lambda _: None).create_draft(raw, "t1")
    assert fake.calls.count("users.drafts.create") == 1
