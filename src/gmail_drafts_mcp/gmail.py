"""Restricted Gmail access and consistent error handling."""

import http.client
import json
import re
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

import httplib2
from google.auth.exceptions import RefreshError, TransportError
from google_auth_httplib2 import AuthorizedHttp
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

ALLOWED_CALLS: frozenset[str] = frozenset(
    {
        "users.getProfile",
        "users.labels.list",
        "users.threads.list",
        "users.threads.get",
        "users.drafts.list",
        "users.drafts.create",
    }
)
_TRANSIENT_STATUSES = {429, 500, 502, 503, 504}
# Gmail reports usage limits as 403 with one of these reasons; they are not sign-in problems.
_RATE_LIMIT_REASONS = {"rateLimitExceeded", "userRateLimitExceeded", "dailyLimitExceeded"}
_API_DISABLED_REASONS = {"accessNotConfigured", "SERVICE_DISABLED"}
_REASON_CODE = re.compile(r"[A-Za-z_]{1,40}")
RUN_AUTH = "Run `gmail-drafts-mcp auth` in a terminal to sign in, then try again."
_SIGN_IN_FAILED = f"Gmail sign-in failed, expired or was revoked. {RUN_AUTH}"
_NETWORK_ERRORS = (OSError, http.client.HTTPException, httplib2.HttpLib2Error, TransportError)
HTTP_TIMEOUT_SECONDS = 30
DRAFT_PAGE_LIMIT = 20  # 20 pages of 500 drafts
_METADATA_HEADERS = ["From", "To", "Cc", "Subject", "Date"]


def _error_reasons(exc: HttpError) -> set[str]:
    try:
        error = json.loads(exc.content.decode("utf-8", "replace")).get("error", {})
    except (ValueError, AttributeError):
        return set()
    if not isinstance(error, dict):
        return set()
    items = [*(error.get("errors") or []), *(error.get("details") or [])]  # details: ErrorInfo
    reasons = (item.get("reason") for item in items if isinstance(item, dict))
    return {reason for reason in reasons if isinstance(reason, str)}


def _forbidden_message(exc: HttpError) -> str:
    """Advice for a 403 that is not a rate limit. Signing in again fixes only some of them."""
    reasons = _error_reasons(exc)
    if reasons & _API_DISABLED_REASONS:
        return (
            "The Gmail API is not enabled in this Google Cloud project. Enable it in the Google "
            "Cloud console (APIs & Services, Library, Gmail API), wait a few minutes, then try "
            "again. Signing in again will not fix this."
        )
    if "insufficientPermissions" in reasons:
        return f"The saved Gmail sign-in is missing a permission this server needs. {RUN_AUTH}"
    # Only plain reason codes are shown: the text goes to the assistant and the terminal.
    shown = ", ".join(sorted(r for r in reasons if _REASON_CODE.fullmatch(r))) or "no reason given"
    return (
        f"Google refused access to Gmail (HTTP 403: {shown}). On a Google Workspace account, "
        "an administrator may be blocking this app."
    )


class GmailError(Exception):
    """A Gmail operation failed."""


class NotFound(GmailError):
    """The requested resource does not exist."""


class AuthError(GmailError):
    """Gmail credentials need attention."""


class GmailUnavailable(GmailError):
    """Gmail is temporarily unavailable."""


class CallNotAllowed(GmailError, AttributeError):
    """The restricted client does not expose this operation."""


class GmailRejected(GmailError):
    """Gmail refused the request as invalid (a 4xx other than auth, not-found or rate limit).

    For a write this means nothing was saved.
    """


class NotSent(GmailUnavailable):
    """A write never left: the sign-in refresh before it failed on the network."""


class TooManyDrafts(GmailError):
    """The account has more drafts than can be listed, so "no draft here" can't be confirmed."""


class _ResendBlocked(Exception):
    """httplib2 tried to send a write a second time. Deliberately not a socket or HTTP error."""


class _SendOnce:
    """A connection proxy that lets a request be sent once and refuses any resend."""

    def __init__(self, conn: Any) -> None:
        self._conn = conn
        self._sent = False

    def request(self, *args: Any, **kwargs: Any) -> Any:
        if self._sent:
            raise _ResendBlocked("refused to resend a Gmail write")
        self._sent = True
        return self._conn.request(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


_GMAIL_HOST = "gmail.googleapis.com"


def _token_target(url: str) -> tuple[str, int, str] | None:
    """(host, port, path) of the sign-in token endpoint; None if it is unusable or is Gmail."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    if not host or host == _GMAIL_HOST:
        return None
    return (host, parts.port or (443 if parts.scheme == "https" else 80), parts.path or "/")


class _NoResendHttp(httplib2.Http):
    """httplib2 resends a request when a connection drops before the reply, even a POST.

    For a Gmail write that could save the same draft twice, so a write gets exactly one send;
    if it fails, the caller is told the result is unknown. The sign-in token refresh (also a
    POST, on the same transport) is exempt: repeating it is harmless.

    Connections are also kept from going stale. A server that drops an idle connection may
    close it cleanly (httplib2 reconnects) or reset it (httplib2 raises, and keeps the dead
    socket for the next request). So a connection idle longer than ``IDLE_REUSE_SECONDS`` is
    reopened, every POST gets a fresh one, and one that failed is never reused.
    """

    IDLE_REUSE_SECONDS = 60.0

    def __init__(self, *args: Any, token_uri: str = "", **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._token_target = _token_target(token_uri) if token_uri else None
        # Gmail's API does not redirect; following one would send a write a second time.
        self.follow_redirects = False
        self.follow_all_redirects = False

    def _conn_request(self, conn: Any, request_uri: str, method: str, body: Any, headers: Any):
        write = method not in ("GET", "HEAD")
        idle = time.monotonic() - getattr(conn, "_idle_since", float("inf"))
        if getattr(conn, "sock", None) is not None and (write or idle > self.IDLE_REUSE_SECONDS):
            conn.close()  # on a fresh connection, a lost reply is a real "unknown"
        sent = conn
        target = (getattr(conn, "host", ""), getattr(conn, "port", None), request_uri.split("?")[0])
        if write and target != self._token_target:
            sent = _SendOnce(conn)  # a Gmail write is never resent
        try:
            return super()._conn_request(sent, request_uri, method, body, headers)
        except BaseException:
            conn.close()  # never reuse a connection that failed mid-request
            raise
        finally:
            conn._idle_since = time.monotonic()


class _RestrictedResource:
    def __init__(self, resource: Any) -> None:
        self._resource = resource

    def __getattr__(self, name: str) -> Any:
        raise CallNotAllowed(f"Gmail access not allowed: {name}")


class _Labels(_RestrictedResource):
    def list(self, **kwargs: Any) -> Any:
        return self._resource.list(**kwargs)


class _Threads(_RestrictedResource):
    def list(self, **kwargs: Any) -> Any:
        return self._resource.list(**kwargs)

    def get(self, **kwargs: Any) -> Any:
        return self._resource.get(**kwargs)


class _Drafts(_RestrictedResource):
    def list(self, **kwargs: Any) -> Any:
        return self._resource.list(**kwargs)

    def create(self, **kwargs: Any) -> Any:
        return self._resource.create(**kwargs)


class _Users(_RestrictedResource):
    def getProfile(self, **kwargs: Any) -> Any:
        return self._resource.getProfile(**kwargs)

    def labels(self) -> _Labels:
        return _Labels(self._resource.labels())

    def threads(self) -> _Threads:
        return _Threads(self._resource.threads())

    def drafts(self) -> _Drafts:
        return _Drafts(self._resource.drafts())


class RestrictedService(_RestrictedResource):
    """Expose only the six approved Gmail request methods."""

    def users(self) -> _Users:
        return _Users(self._resource.users())


class GmailGateway:
    """Read Gmail and save drafts, without sending or modifying messages."""

    def __init__(
        self, service: Any, *, user_id: str = "me", sleep: Callable[[float], None] = time.sleep
    ) -> None:
        self._service = RestrictedService(service)
        self._user_id = user_id
        self._sleep = sleep

    @classmethod
    def from_credentials(cls, credentials: Any) -> "GmailGateway":
        """Build the real Gmail client (bundled discovery document, 30 s timeout)."""
        token_uri = getattr(credentials, "token_uri", "") or ""
        transport = _NoResendHttp(timeout=HTTP_TIMEOUT_SECONDS, token_uri=token_uri)
        http = AuthorizedHttp(credentials, http=transport)
        service = build("gmail", "v1", http=http, cache_discovery=False, static_discovery=True)
        return cls(service)

    def _execute(self, request: Callable[[], Any], *, read: bool = True) -> dict:
        for attempt in range(4):
            transient: Exception | None = None
            try:
                return request().execute()
            except RefreshError as exc:
                # google-auth marks an outage at Google's token endpoint as retryable; only a
                # refusal (revoked, expired) needs a new sign-in. Like TransportError below, a
                # failed refresh means the write was not sent.
                if not getattr(exc, "retryable", False):
                    raise AuthError(_SIGN_IN_FAILED) from exc
                if not read:
                    raise NotSent("the sign-in refresh failed; nothing was sent") from exc
                transient = exc
            except TransportError as exc:
                # google-auth raises this only from the token refresh. That runs before the
                # Gmail request is sent, or after Gmail refused it with 401: either way the
                # write was not saved. (A raw socket error during the refresh is not wrapped
                # this way, so it is reported as unknown, which is the safe direction.)
                if not read:
                    raise NotSent("the sign-in refresh failed; nothing was sent") from exc
                transient = exc
            except HttpError as exc:
                status = int(exc.resp.status)
                if status == 404:
                    raise NotFound("Gmail resource not found") from exc
                rate_limited = status == 403 and bool(_error_reasons(exc) & _RATE_LIMIT_REASONS)
                if status == 401:
                    raise AuthError(_SIGN_IN_FAILED) from exc
                if status == 403 and not rate_limited:
                    raise AuthError(_forbidden_message(exc)) from exc
                if rate_limited or status in _TRANSIENT_STATUSES or 500 <= status < 600:
                    transient = exc
                elif 400 <= status < 500 and status != 408:
                    raise GmailRejected(f"Gmail rejected the request (HTTP {status})") from exc
                else:
                    transient = exc
            except _ResendBlocked as exc:
                if not read:
                    raise GmailUnavailable("Gmail did not confirm the write") from exc
                transient = exc
            except _NETWORK_ERRORS as exc:
                transient = exc
            # Only reads are retried: a retried create could leave two drafts.
            if read and attempt < 3:
                self._sleep(2**attempt)
                continue
            raise GmailUnavailable("Gmail is temporarily unavailable") from transient
        raise AssertionError("retry loop exhausted")

    def get_profile_email(self) -> str:
        return self._execute(lambda: self._service.users().getProfile(userId=self._user_id))[
            "emailAddress"
        ]

    def resolve_label_id(self, name: str) -> str:
        """Find a label you created. System labels (INBOX, SENT, ...) are never matched."""
        labels = [
            label
            for label in self._execute(
                lambda: self._service.users().labels().list(userId=self._user_id)
            ).get("labels", [])
            if label.get("type") != "system"
        ]
        for label in labels:
            if label["name"] == name:
                return label["id"]
        for label in labels:
            if label["name"].casefold() == name.casefold():
                return label["id"]
        raise NotFound(f"label not found: {name}")

    def list_thread_ids(self, label_id: str, max_results: int, unread_only: bool) -> list[str]:
        params: dict[str, Any] = {
            "userId": self._user_id,
            "labelIds": [label_id],
            "maxResults": max_results,
        }
        if unread_only:
            params["q"] = "is:unread"
        result = self._execute(lambda: self._service.users().threads().list(**params))
        return [thread["id"] for thread in result.get("threads", [])]

    def get_thread(self, thread_id: str, *, metadata_only: bool = False) -> dict:
        params: dict[str, Any] = {"userId": self._user_id, "id": thread_id, "format": "full"}
        if metadata_only:
            params = {**params, "format": "metadata", "metadataHeaders": _METADATA_HEADERS}
        return self._execute(lambda: self._service.users().threads().get(**params))

    def list_all_drafts(self) -> list[dict]:
        """Every draft's id, message id and thread id. Raises TooManyDrafts past the page limit."""
        drafts: list[dict] = []
        params: dict[str, Any] = {"userId": self._user_id, "maxResults": 500}
        for _ in range(DRAFT_PAGE_LIMIT):
            page = self._execute(lambda: self._service.users().drafts().list(**params))
            drafts.extend(page.get("drafts", []))
            if not page.get("nextPageToken"):
                return drafts
            params["pageToken"] = page["nextPageToken"]
        raise TooManyDrafts(f"more than {DRAFT_PAGE_LIMIT * 500} drafts")

    def list_drafts_in_thread(self, thread_id: str) -> list[dict]:
        return [
            draft
            for draft in self.list_all_drafts()
            if draft.get("message", {}).get("threadId") == thread_id
        ]

    def create_draft(self, raw: str, thread_id: str) -> dict:
        return self._execute(
            lambda: (
                self._service.users()
                .drafts()
                .create(userId=self._user_id, body={"message": {"raw": raw, "threadId": thread_id}})
            ),
            read=False,
        )
