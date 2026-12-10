"""Pure helpers for reading Gmail messages and building safe replies."""

import base64
import binascii
import re
from collections.abc import Iterator
from email.errors import HeaderParseError
from email.header import decode_header, make_header
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import getaddresses
from html.parser import HTMLParser

MARKER_HEADER = "X-Gmail-Drafts-MCP"
MARKER_VALUE = "v1"
# A msg-id: "<" left "@" right ">", each side printable ASCII without spaces, "<", ">" or "@".
_MSG_ID = re.compile(r"<[!-;=?A-~]+@[!-;=?A-~]+>")
_MAX_MSG_ID = 900  # keeps every header line we write well under the 998-character limit
MAX_REFERENCES = 20
_HIDDEN_LABELS = {"TRASH", "SPAM"}
_MAX_DEPTH = 30  # MIME nesting deeper than this is not read
_MAX_NAME = 100  # longer display names are dropped, keeping the address

# The only texts build_reply_raw raises with; the server passes these through unchanged.
NO_TARGET = "no message to reply to"
NO_ADDRESS = "the message has no usable sender address"
NO_MESSAGE_ID = (
    "the message has no usable Message-ID, so Gmail could not file a reply in this thread"
)
EMPTY_BODY = "reply body is empty"
LONG_BODY = "reply body exceeds 20000 characters"
REPLY_ERRORS = {NO_TARGET, NO_ADDRESS, NO_MESSAGE_ID, EMPTY_BODY, LONG_BODY}
_AUTOMATED_SENDERS = ("mailer-daemon@", "postmaster@")


def header(message: dict, name: str) -> str | None:
    """Find a header without regard to its name's case."""
    for item in message.get("payload", {}).get("headers", []):
        if item["name"].casefold() == name.casefold():
            return item["value"]
    return None


def decode_words(value: str | None) -> str:
    """Decode RFC 2047 words (=?utf-8?...?=) and fold the result onto one line."""
    if not value:
        return ""
    try:
        text = str(make_header(decode_header(value)))
    except (ValueError, LookupError, UnicodeError):
        text = value
    return " ".join(text.split())


class _TextParser(HTMLParser):
    _blocks = {
        "address",
        "article",
        "aside",
        "blockquote",
        "div",
        "dl",
        "dt",
        "dd",
        "fieldset",
        "figcaption",
        "figure",
        "footer",
        "form",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "hr",
        "li",
        "main",
        "nav",
        "ol",
        "p",
        "pre",
        "section",
        "table",
        "tr",
        "ul",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.chunks: list[str] = []
        self.hidden: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.hidden:
            return
        if tag in {"script", "style"}:
            self.hidden = tag
        elif tag in self._blocks or tag == "br":
            self.chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if self.hidden:
            if tag == self.hidden:
                self.hidden = None
        elif tag in self._blocks:
            self.chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if not self.hidden:
            self.chunks.append(data)


def html_to_text(html: str) -> str:
    """Extract visible text, retaining block boundaries."""
    parser = _TextParser()
    try:
        parser.feed(html)
        parser.close()
        text = "".join(parser.chunks)
    except Exception:  # noqa: BLE001  some Python versions raise on malformed declarations
        text = re.sub(r"<[^>]*>", " ", html)
    text = text.replace("\r\n", "\n")
    return re.sub(r"\n(?:[^\S\n]*\n)+", "\n\n", text).strip()


def _is_attachment(part: dict) -> bool:
    disposition = (header({"payload": part}, "Content-Disposition") or "").strip().lower()
    return bool(part.get("filename")) or disposition.startswith("attachment")


def _parts(part: dict, skipped: list[bool], depth: int = 0) -> Iterator[dict]:
    """Body parts in order, skipping attachments and attached (forwarded-as-file) messages.

    A branch nested past the depth limit is skipped (and noted in ``skipped``); its
    siblings are still read.
    """
    if not isinstance(part, dict):
        return
    if depth > _MAX_DEPTH:
        skipped.append(True)
        return
    if _is_attachment(part) or part.get("mimeType", "").lower() == "message/rfc822":
        return
    yield part
    for child in part.get("parts") or []:
        yield from _parts(child, skipped, depth + 1)


def _decode_part(part: dict) -> str:
    content_type = header({"payload": part}, "Content-Type") or part.get("mimeType", "")
    charset = "utf-8"
    try:
        metadata = EmailMessage()
        metadata["Content-Type"] = " ".join(content_type.split())
        charset = metadata.get_content_charset() or "utf-8"
    except (ValueError, HeaderParseError):
        pass
    data = part.get("body", {}).get("data", "")
    try:
        decoded = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
    except (binascii.Error, ValueError):
        return ""
    try:
        return decoded.decode(charset, errors="replace")
    except (LookupError, UnicodeError, ValueError):  # unknown or unusable charset name
        return decoded.decode("utf-8", errors="replace")


def message_text(message: dict, max_chars: int) -> tuple[str, bool]:
    """Read the first plain part, falling back to HTML, and bound its length."""
    skipped: list[bool] = []
    parts = list(_parts(message.get("payload", {}), skipped))
    too_deep = bool(skipped)
    text = ""
    for mime_type in ("text/plain", "text/html"):
        # Every part of the type, in order: a plain-text mail with an inline image arrives as
        # text, image, text, and the words after the image matter too.
        chosen = [
            p
            for p in parts
            if p.get("mimeType", "").lower() == mime_type and p.get("body", {}).get("data")
        ]
        if chosen:
            texts = [_decode_part(p) for p in chosen]
            if mime_type == "text/html":
                texts = [html_to_text(t) for t in texts]
            text = "\n".join(t.strip("\r\n") for t in texts if t.strip())
            if text:  # a blank or unreadable plain part must not hide the HTML one
                break
    text = text.replace("\r\n", "\n")
    if len(text) > max_chars:
        return text[:max_chars] + "\n[truncated]", True
    if too_deep:
        return text + "\n[part of this message is nested too deeply to read]", True
    return text, False


def is_own_message(message: dict) -> bool:
    return "SENT" in message.get("labelIds", [])


def is_draft(message: dict) -> bool:
    return "DRAFT" in message.get("labelIds", [])


def is_hidden(message: dict) -> bool:
    """In the trash or spam: not part of the conversation the assistant should see."""
    return bool(_HIDDEN_LABELS & set(message.get("labelIds", [])))


def is_live_draft(message: dict) -> bool:
    """A draft that is not in the trash (Gmail's draft list leaves those out too)."""
    return is_draft(message) and not is_hidden(message)


def thread_has_label(thread: dict, label_id: str) -> bool:
    return any(
        label_id in message.get("labelIds", []) and not is_hidden(message)
        for message in thread.get("messages", [])
    )


def _message_ids(value: str | None) -> list[str]:
    return [found for found in _MSG_ID.findall(value or "") if len(found) <= _MAX_MSG_ID]


def _automated(message: dict) -> bool:
    _, address = (getaddresses([header(message, "From") or ""]) or [("", "")])[0]
    return address.lower().startswith(_AUTOMATED_SENDERS)


def reply_target(thread: dict) -> dict:
    """Address a reply to the most recent incoming message.

    Skips your own messages (labelled SENT), drafts, trash, spam and bounce notices.
    """
    candidates = [
        (int(message.get("internalDate", "0") or 0), position, message)
        for position, message in enumerate(thread.get("messages", []))
        if not is_own_message(message)
        and not is_draft(message)
        and not is_hidden(message)
        and not _automated(message)
    ]
    if not candidates:
        raise ValueError(NO_TARGET)
    message = max(candidates, key=lambda item: item[:2])[2]

    def raw(name: str) -> str:
        return (header(message, name) or "").replace("\r", " ").replace("\n", " ")

    to = ""
    for source in ("Reply-To", "From"):
        # Parse addresses first and decode only the names, so an encoded name holding a
        # comma ("=?utf-8?q?Doe=2C_Jane?=") stays one name. A Reply-To may list several.
        addresses = []
        for name, address in getaddresses([raw(source)]):
            if "@" not in address:
                continue
            display = decode_words(name)
            if len(display) > _MAX_NAME:
                display = ""  # an absurd name would make an over-long To line
            try:
                addresses.append(str(Address(display_name=display, addr_spec=address)))
            except (ValueError, IndexError, HeaderParseError):
                continue
        if addresses:
            to = ", ".join(addresses)
            break
    if not to:
        raise ValueError(NO_ADDRESS)

    subject = decode_words(raw("Subject"))
    message_ids = _message_ids(raw("Message-ID"))
    in_reply_to = message_ids[0] if message_ids else ""
    references = list(dict.fromkeys(_message_ids(raw("References")) + message_ids[:1]))
    if len(references) > MAX_REFERENCES:  # keep the thread root and the most recent ones
        references = references[:1] + references[-(MAX_REFERENCES - 1) :]
    return {
        "to": to,
        "subject": subject if subject.lower().startswith("re:") else f"Re: {subject}".strip(),
        "in_reply_to": in_reply_to,
        "references": " ".join(references),
        "source_message_id": message["id"],
    }


def build_reply_raw(thread: dict, body: str) -> tuple[str, dict]:
    """Encode a plain-text reply with threading headers and the server-draft marker."""
    if not body.strip():
        raise ValueError(EMPTY_BODY)
    if len(body) > 20000:
        raise ValueError(LONG_BODY)
    target = reply_target(thread)
    if not target["in_reply_to"]:
        # Gmail files a draft in a thread only when its threading headers are valid.
        # Without them it would land on its own, and a re-run would draft again.
        raise ValueError(NO_MESSAGE_ID)
    message = EmailMessage()
    message["To"] = target["to"]
    if target["subject"]:
        message["Subject"] = target["subject"]
    message[MARKER_HEADER] = MARKER_VALUE
    message.set_content(body, subtype="plain", charset="utf-8")
    # Threading headers are written by hand. Before Python 3.13 the email package turns a
    # msg-id of 78+ characters (common from Outlook) into an encoded word, which breaks
    # threading. These values are validated ASCII msg-ids, folded only between ids.
    threading = []
    if target["in_reply_to"]:
        threading.append(f"In-Reply-To: {target['in_reply_to']}")
    if target["references"]:
        threading.append("References: " + "\n ".join(target["references"].split()))
    head = "".join(line + "\n" for line in threading).encode("ascii")
    raw = base64.urlsafe_b64encode(head + message.as_bytes()).decode("ascii")
    return raw, {"to": target["to"], "subject": target["subject"]}


def is_server_draft(message: dict) -> bool:
    """True if this server wrote the draft (it carries the marker header)."""
    return (header(message, MARKER_HEADER) or "").strip() == MARKER_VALUE
