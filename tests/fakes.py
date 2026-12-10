"""In-memory Gmail requests with realistic MIME and HTTP errors."""

import base64
import json
from collections.abc import Callable, Iterator
from copy import deepcopy
from email import policy
from email.message import Message
from email.parser import BytesParser
from typing import Any

import httplib2
import pytest
from googleapiclient.errors import HttpError

from gmail_drafts_mcp.gmail import ALLOWED_CALLS


@pytest.fixture
def fake() -> Iterator["FakeGmailService"]:
    """Check the allowlist after every test using the fake gateway service."""
    service = FakeGmailService()
    yield service
    assert set(service.calls) <= ALLOWED_CALLS


def encoded_body(data: bytes) -> dict:
    return {"data": base64.urlsafe_b64encode(data).decode("ascii").rstrip("="), "size": len(data)}


def make_message(
    message_id: str = "m1",
    *,
    thread_id: str = "t1",
    text: str | bytes | None = "Hello",
    html: str | None = None,
    charset: str = "utf-8",
    label_ids: list[str] | None = None,
    internal_date: int = 1000,
    sender: str = "Alice <alice@example.com>",
    subject: str = "Question",
    reply_to: str | None = None,
    rfc_message_id: str | None = "<m1@example.com>",
    references: str | None = None,
    headers: dict[str, str] | None = None,
) -> dict:
    """Build a text, HTML, or multipart Gmail message."""
    values = {"From": sender, "Subject": subject}
    for name, value in (
        ("Reply-To", reply_to),
        ("Message-ID", rfc_message_id),
        ("References", references),
    ):
        if value is not None:
            values[name] = value
    values.update(headers or {})
    parts = []
    for mime_type, content in (("text/plain", text), ("text/html", html)):
        if content is not None:
            data = content if isinstance(content, bytes) else content.encode(charset)
            parts.append(
                {
                    "mimeType": mime_type,
                    "headers": [
                        {"name": "Content-Type", "value": f"{mime_type}; charset={charset}"}
                    ],
                    "body": encoded_body(data),
                    "parts": [],
                }
            )
    if len(parts) == 1:
        payload = parts[0]
    else:
        payload = {
            "mimeType": "multipart/alternative",
            "headers": [],
            "body": encoded_body(b""),
            "parts": parts,
        }
    payload["headers"].extend({"name": name, "value": value} for name, value in values.items())
    return {
        "id": message_id,
        "threadId": thread_id,
        "labelIds": list(label_ids or []),
        "internalDate": str(internal_date),
        "snippet": "Example message",
        "payload": payload,
    }


def _payload(message: Message) -> dict:
    return {
        "mimeType": message.get_content_type(),
        "headers": [{"name": name, "value": str(value)} for name, value in message.items()],
        "body": encoded_body(message.get_payload(decode=True) or b""),
        "parts": [_payload(part) for part in message.get_payload()]
        if message.is_multipart()
        else [],
    }


def _metadata_only(thread: dict, wanted: list[str]) -> dict:
    """Like Gmail's format=metadata: no bodies or parts, only the requested headers."""
    names = {name.lower() for name in wanted}
    thread = deepcopy(thread)
    for message in thread.get("messages", []):
        payload = message.get("payload", {})
        message["payload"] = {
            "mimeType": payload.get("mimeType", ""),
            "headers": [h for h in payload.get("headers", []) if h["name"].lower() in names],
        }
    return thread


def _http_error(status: int) -> HttpError:
    reason = {404: "Not Found", 401: "Unauthorized", 403: "Forbidden"}.get(status, "Backend Error")
    content = json.dumps(
        {
            "error": {
                "code": status,
                "message": reason,
                "errors": [{"domain": "global", "reason": reason}],
            }
        }
    ).encode()
    return HttpError(httplib2.Response({"status": status}), content, uri="https://gmail.test/")


class _Request:
    def __init__(self, execute: Callable[[], dict]) -> None:
        self._execute = execute

    def execute(self) -> dict:
        return self._execute()


class _Resource:
    def __init__(self, service: "FakeGmailService", path: str) -> None:
        self._service = service
        self._path = path

    def __getattr__(self, name: str) -> Callable[..., Any]:
        path = f"{self._path}.{name}"
        if name in {"labels", "threads", "drafts", "messages"}:
            return lambda: _Resource(self._service, path)
        return lambda **kwargs: _Request(lambda: self._service._execute(path, kwargs))


class FakeGmailService:
    """Record executed requests, inject failures, and store parsed drafts."""

    def __init__(
        self,
        *,
        labels: list[dict] | None = None,
        threads: dict[str, dict] | None = None,
        drafts: dict[str, dict] | None = None,
        email: str = "me@example.com",
        draft_page_size: int = 500,
    ) -> None:
        self.labels = deepcopy(labels or [])
        self.threads = deepcopy(threads or {})
        self.drafts = deepcopy(drafts or {})
        self.email = email
        self.draft_page_size = draft_page_size
        self.calls: list[str] = []
        self.requests: list[tuple[str, dict]] = []
        self.status_sequences: dict[str, list[int | Exception | None]] = {}
        self._next_draft = 1
        self.misfile = False  # file the next draft in a new thread, as Gmail may

    def users(self) -> _Resource:
        return _Resource(self, "users")

    def inject(self, method: str, *statuses: int | Exception | None) -> None:
        self.status_sequences[method] = list(statuses)

    def _execute(self, path: str, params: dict) -> dict:
        self.calls.append(path)
        self.requests.append((path, deepcopy(params)))
        sequence = self.status_sequences.get(path, [])
        if sequence:
            status = sequence.pop(0)
            if isinstance(status, Exception):
                raise status
            if status is not None and status >= 400:
                raise _http_error(status)
        return deepcopy(self._result(path, params))

    def _result(self, path: str, params: dict) -> dict:
        if path == "users.getProfile":
            return {"emailAddress": self.email}
        if path == "users.labels.list":
            return {"labels": self.labels}
        if path == "users.threads.list":
            matches = []
            for thread in self.threads.values():
                messages = thread.get("messages", [])
                labels = {label for message in messages for label in message.get("labelIds", [])}
                if not set(params.get("labelIds", [])).issubset(labels):
                    continue
                if params.get("q") == "is:unread" and "UNREAD" not in labels:
                    continue
                matches.append({"id": thread["id"]})
            return {"threads": matches[: params.get("maxResults", 100)]}
        if path in {"users.threads.get", "users.drafts.get"}:
            store = self.threads if path == "users.threads.get" else self.drafts
            if params["id"] not in store:
                raise _http_error(404)
            if params.get("format") == "metadata":
                return _metadata_only(store[params["id"]], params.get("metadataHeaders") or [])
            return store[params["id"]]
        if path == "users.drafts.list":
            start = int(params.get("pageToken", "0"))
            size = min(params.get("maxResults", 500), self.draft_page_size)
            drafts = list(self.drafts.values())
            page = {
                "drafts": [
                    {
                        "id": d["id"],
                        "message": {
                            "id": d["message"]["id"],
                            "threadId": d["message"]["threadId"],
                        },
                    }
                    for d in drafts[start : start + size]
                ]
            }
            if start + size < len(drafts):
                page["nextPageToken"] = str(start + size)
            return page
        if path in {"users.drafts.create", "users.drafts.update"}:
            if path == "users.drafts.update":
                draft_id = params["id"]
                if draft_id not in self.drafts:
                    raise _http_error(404)
            else:
                while f"d{self._next_draft}" in self.drafts:
                    self._next_draft += 1
                draft_id = f"d{self._next_draft}"
                self._next_draft += 1
            message = dict(params["body"]["message"])
            raw = message["raw"]
            parsed = BytesParser(policy=policy.default).parsebytes(
                base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
            )
            # Like Gmail: without threading headers a draft starts its own conversation.
            if self.misfile or not (parsed["In-Reply-To"] or parsed["References"]):
                message["threadId"] = f"new-{draft_id}"
            self.drafts[draft_id] = {
                "id": draft_id,
                "message": {
                    "id": f"draft-message-{draft_id}",
                    "threadId": message["threadId"],
                    "labelIds": ["DRAFT"],
                    "internalDate": "0",
                    "snippet": "",
                    "payload": _payload(parsed),
                },
            }
            # Like Gmail, a draft also appears as a DRAFT message inside its thread.
            thread = self.threads.get(message["threadId"])
            if thread is not None:
                draft_message_id = self.drafts[draft_id]["message"]["id"]
                thread["messages"] = [
                    m for m in thread.get("messages", []) if m.get("id") != draft_message_id
                ] + [deepcopy(self.drafts[draft_id]["message"])]
            return self.drafts[draft_id]
        # These methods exist on the real client but must never reach it through the wrapper.
        return {}
