"""MIME extraction, reply headers and the server-draft marker."""

import base64
from email import policy
from email.parser import BytesParser
from email.utils import getaddresses, parseaddr

import pytest
from fakes import FakeGmailService, encoded_body, make_message
from fakes import fake as fake

from gmail_drafts_mcp.gmail import GmailGateway
from gmail_drafts_mcp.mime import (
    MARKER_HEADER,
    MARKER_VALUE,
    build_reply_raw,
    header,
    html_to_text,
    is_draft,
    is_own_message,
    is_server_draft,
    message_text,
    reply_target,
    thread_has_label,
)


def test_header_lookup() -> None:
    message = make_message(headers={"X-Custom": "value"})
    assert header(message, "x-cUsToM") == "value"
    assert header(message, "Missing") is None
    assert header({}, "From") is None


def test_html_only_and_visible_blocks() -> None:
    html = (
        "<style>hidden</style><div>Hello &amp; goodbye<br>Next</div>"
        "<p>Last</p><script>bad()</script>"
    )
    assert html_to_text(html) == "Hello & goodbye\nNext\n\nLast"
    assert message_text(make_message(text=None, html=html), 100) == (
        "Hello & goodbye\nNext\n\nLast",
        False,
    )
    assert "\n\n\n" not in html_to_text("<div><p>First</p></div>\n\n<p>Second</p>")
    assert html_to_text("<p>&lt;tag&gt; &#169; &#x1f600;</p>") == "<tag> © 😀"


def test_nested_alternative_prefers_plain() -> None:
    message = make_message(text="Plain\r\nbody", html="<p>HTML</p>")
    message["payload"]["parts"].reverse()
    message["payload"] = {"mimeType": "multipart/mixed", "parts": [message["payload"]]}
    assert message_text(message, 100) == ("Plain\nbody", False)


@pytest.mark.parametrize(
    "text, charset, expected",
    [
        ("café", "iso-8859-1", "café"),
        (b"broken \xff", "utf-8", "broken \ufffd"),
        ("日本語", "utf-8", "日本語"),
    ],
)
def test_charsets_and_replacement(text: str | bytes, charset: str, expected: str) -> None:
    assert message_text(make_message(text=text, charset=charset), 100) == (expected, False)


def test_unknown_charset_falls_back_to_utf8() -> None:
    message = make_message(text="café")
    message["payload"]["headers"][0]["value"] = "text/plain; charset=unknown-charset"
    assert message_text(message, 100) == ("café", False)


def test_truncation_and_empty_messages() -> None:
    message = make_message(text="abcde")
    assert message_text(message, 3) == ("abc\n[truncated]", True)
    assert message_text(message, 5) == ("abcde", False)
    assert message_text(message, 0) == ("\n[truncated]", True)
    assert message_text({}, 100) == ("", False)
    # An empty plain part does not hide a real HTML body.
    assert message_text(make_message(text="", html="<p>Fallback</p>"), 100) == ("Fallback", False)
    assert message_text(make_message(text="", html=None), 100) == ("", False)


def test_message_labels() -> None:
    own = make_message(label_ids=["SENT"])
    draft = make_message(label_ids=["DRAFT"])
    incoming = make_message(label_ids=["support"])
    assert is_own_message(own)
    assert not is_own_message(incoming)
    assert is_draft(draft)
    assert not is_draft(own)
    assert thread_has_label({"messages": [own, incoming, draft]}, "support")
    assert not thread_has_label({"messages": [own]}, "support")
    assert not thread_has_label({}, "support")


def test_reply_to_and_threading() -> None:
    message = make_message(
        reply_to="Support Person <support@example.com>",
        references="<old@example.com>",
    )
    assert reply_target({"messages": [message]}) == {
        "to": "Support Person <support@example.com>",
        "subject": "Re: Question",
        "in_reply_to": "<m1@example.com>",
        "references": "<old@example.com> <m1@example.com>",
        "source_message_id": "m1",
    }


@pytest.mark.parametrize("sender", ["Me <me@example.com>", "Alias <alias@example.com>"])
def test_reply_skips_own_messages_and_drafts(sender: str) -> None:
    messages = [
        make_message("incoming", internal_date=1000),
        make_message("own", sender=sender, label_ids=["SENT"], internal_date=2000),
        make_message("draft", label_ids=["DRAFT"], internal_date=3000),
    ]
    target = reply_target({"messages": messages})
    assert target["source_message_id"] == "incoming"
    assert target["to"] == "Alice <alice@example.com>"


def test_reply_orders_by_numeric_date_then_position() -> None:
    messages = [make_message("newest", internal_date=100), make_message("older", internal_date=99)]
    assert reply_target({"messages": messages})["source_message_id"] == "newest"
    messages.append(make_message("last-tie", internal_date=100))
    assert reply_target({"messages": messages})["source_message_id"] == "last-tie"


@pytest.mark.parametrize("subject", ["Re: x", "RE: x", "rE: x"])
def test_reply_subject_not_doubled(subject: str) -> None:
    assert reply_target({"messages": [make_message(subject=subject)]})["subject"] == subject


def test_reply_sanitizes_incoming_headers() -> None:
    message = make_message(
        sender="Alice\r\nExample <alice@example.com>",
        subject="Question\r\nBcc: other@example.com",
        rfc_message_id="<m1@example.com>\r\nX-Test: value",
        references="<old@example.com>\r\n",
    )
    target = reply_target({"messages": [message]})
    assert parseaddr(target["to"]) == ("Alice Example", "alice@example.com")
    assert target["subject"] == "Re: Question Bcc: other@example.com"
    assert all(
        "\r" not in target[key] and "\n" not in target[key]
        for key in ("to", "subject", "in_reply_to", "references")
    )
    raw, _ = build_reply_raw({"messages": [message]}, "Reply")
    parsed = BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(raw))
    assert parsed["Bcc"] is None
    assert parsed["X-Test"] is None
    message["payload"]["headers"].append(
        {
            "name": "Reply-To",
            "value": "Reply\r\nPerson <reply@example.com>",
        }
    )
    assert parseaddr(reply_target({"messages": [message]})["to"]) == (
        "Reply Person",
        "reply@example.com",
    )


@pytest.mark.parametrize(
    "messages",
    [
        [],
        [make_message(label_ids=["SENT"])],
        [make_message(label_ids=["DRAFT"])],
        [make_message(label_ids=["SENT", "DRAFT"])],
    ],
)
def test_no_reply_target(messages: list[dict]) -> None:
    with pytest.raises(ValueError, match="^no message to reply to$"):
        reply_target({"messages": messages})


def test_missing_threading_headers() -> None:
    target = reply_target({"messages": [make_message(rfc_message_id=None)]})
    assert target["in_reply_to"] == ""
    assert target["references"] == ""


def test_build_reply_round_trip() -> None:
    thread = {
        "messages": [
            make_message(
                sender="André <andre@example.com>",
                subject="Café",
                references="<previous@example.com>",
            )
        ]
    }
    body = "Merci, André.\nÀ bientôt!"
    raw, summary = build_reply_raw(thread, body)
    parsed = BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(raw))
    assert summary == {"to": reply_target(thread)["to"], "subject": "Re: Café"}
    assert parseaddr(str(parsed["To"])) == ("André", "andre@example.com")
    assert str(parsed["Subject"]) == summary["subject"]
    assert str(parsed["In-Reply-To"]) == "<m1@example.com>"
    assert str(parsed["References"]) == "<previous@example.com> <m1@example.com>"
    assert str(parsed[MARKER_HEADER]).strip() == MARKER_VALUE
    assert parsed.get_content_type() == "text/plain"
    assert parsed.get_content_charset() == "utf-8"
    assert parsed.get_content() == body + "\n"


@pytest.mark.parametrize("body", ["", " \t\r\n", "x" * 20001])
def test_build_reply_rejects_invalid_body(body: str) -> None:
    with pytest.raises(ValueError):
        build_reply_raw({"messages": [make_message()]}, body)


def test_build_reply_accepts_limit() -> None:
    raw, _ = build_reply_raw({"messages": [make_message()]}, "x" * 20000)
    parsed = BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(raw))
    assert parsed.get_content() == "x" * 20000 + "\n"


@pytest.mark.parametrize("sender", ["", "Just A Name", "undisclosed-recipients:;"])
def test_reply_needs_a_usable_address(sender: str) -> None:
    with pytest.raises(ValueError, match="usable sender address"):
        reply_target({"messages": [make_message(sender=sender)]})


def test_reply_falls_back_to_from_when_reply_to_is_unusable() -> None:
    message = make_message(sender="Alice <alice@example.com>", reply_to="nobody")
    assert parseaddr(reply_target({"messages": [message]})["to"])[1] == "alice@example.com"


def test_encoded_headers_are_decoded() -> None:
    message = make_message(
        sender="=?utf-8?b?QW5kcsOp?= <andre@example.com>", subject="=?utf-8?q?Caf=C3=A9?="
    )
    target = reply_target({"messages": [message]})
    assert parseaddr(target["to"]) == ("André", "andre@example.com")
    assert target["subject"] == "Re: Café"


@pytest.mark.parametrize("message_id", [None, "<not-an-id>", "<" + "a" * 980 + "@example.com>"])
def test_no_usable_message_id_means_no_draft(message_id) -> None:
    """Gmail can't thread a reply without valid threading headers; a stray draft would repeat."""
    with pytest.raises(ValueError, match="Message-ID"):
        build_reply_raw({"messages": [make_message(rfc_message_id=message_id)]}, "Hi")


def test_server_draft_marker(fake: FakeGmailService) -> None:
    raw, _ = build_reply_raw({"messages": [make_message()]}, "Hello")
    draft = GmailGateway(fake).create_draft(raw, "t1")
    assert is_server_draft(fake.drafts[draft["id"]]["message"])
    assert not is_server_draft(make_message())
    assert not is_server_draft(make_message(headers={MARKER_HEADER: "v2"}))


def test_encoded_name_with_comma_stays_one_address() -> None:
    """Parse the address before decoding the name: the decoded comma must not split it."""
    for source in ("sender", "reply_to"):
        message = make_message(**{source: "=?utf-8?q?Doe=2C_Jane?= <jane@example.com>"})
        assert parseaddr(reply_target({"messages": [message]})["to"]) == (
            "Doe, Jane",
            "jane@example.com",
        )


def _attachment_part(mime_type: str, data: bytes, filename: str = "notes.txt") -> dict:
    return {
        "mimeType": mime_type,
        "filename": filename,
        "headers": [{"name": "Content-Disposition", "value": f'attachment; filename="{filename}"'}],
        "body": encoded_body(data),
        "parts": [],
    }


def test_attachments_are_never_read_as_the_body() -> None:
    message = make_message(text=None, html="<p>See the attached file.</p>")
    html_part = message["payload"]
    message["payload"] = {
        "mimeType": "multipart/mixed",
        "headers": html_part["headers"],
        "body": encoded_body(b""),
        "parts": [
            _attachment_part("text/plain", b"SECRET attachment text"),
            html_part,
        ],
    }
    text, _ = message_text(message, 1000)
    assert text == "See the attached file."
    assert "SECRET" not in text


def test_forwarded_message_attachment_is_skipped() -> None:
    message = make_message(text="Cover note")
    plain = message["payload"]
    message["payload"] = {
        "mimeType": "multipart/mixed",
        "headers": plain["headers"],
        "body": encoded_body(b""),
        "parts": [
            {
                "mimeType": "message/rfc822",
                "filename": "",
                "headers": [],
                "body": encoded_body(b""),
                "parts": [_attachment_part("text/plain", b"inner", filename="")],
            },
            plain,
        ],
    }
    message["payload"]["parts"][0]["parts"][0]["headers"] = []
    assert message_text(message, 1000)[0] == "Cover note"


OUTLOOK_ID = (  # 87 characters, the shape Microsoft 365 uses
    "<DM6PR11MB4434A1B2C3D4E5F60718293A4B5C6D7E8F90@DM6PR11MB4434.namprd11.prod.outlook.com>"
)


def _raw_headers(raw: str) -> str:
    data = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
    return data.split(b"\n\n", 1)[0].decode("ascii")


def test_long_message_ids_are_written_literally() -> None:
    """Before Python 3.13 the email package encodes 78+ character ids; Gmail can't thread those.

    Checked on the raw bytes, not by re-parsing, which would decode the words back.
    """
    message = make_message(rfc_message_id=OUTLOOK_ID, references="<root@example.com> " + OUTLOOK_ID)
    raw, _ = build_reply_raw({"messages": [message]}, "Thanks")
    head = _raw_headers(raw)
    assert "=?" not in head.split("Subject:")[0]
    assert f"In-Reply-To: {OUTLOOK_ID}\n" in head
    assert f"References: <root@example.com>\n {OUTLOOK_ID}\n" in head
    parsed = BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(raw + "=="))
    assert str(parsed["In-Reply-To"]) == OUTLOOK_ID


def test_references_are_trimmed_and_cleaned() -> None:
    ids = [f"<id{i}@example.com>" for i in range(30)]
    message = make_message(
        rfc_message_id="<last@example.com> junk", references=" ".join(ids) + " x"
    )
    target = reply_target({"messages": [message]})
    refs = target["references"].split()
    assert len(refs) == 20
    assert refs[0] == "<id0@example.com>" and refs[-1] == "<last@example.com>"
    assert target["in_reply_to"] == "<last@example.com>"


def test_reply_to_with_several_addresses_replies_to_all() -> None:
    message = make_message(reply_to="Sales <sales@example.com>, ops@example.com")
    to = reply_target({"messages": [message]})["to"]
    assert [a for _, a in getaddresses([to])] == ["sales@example.com", "ops@example.com"]


@pytest.mark.parametrize("bad", ["x@example.com.", "a@example..com"])
def test_malformed_reply_to_falls_back_to_from(bad: str) -> None:
    message = make_message(sender="Alice <alice@example.com>", reply_to=bad)
    to = reply_target({"messages": [message]})["to"]
    assert parseaddr(to)[1] == "alice@example.com"


@pytest.mark.parametrize("charset", ["idna", "punycode", "undefined", "no-such-charset"])
def test_hostile_charsets_do_not_crash(charset: str) -> None:
    message = make_message(text=b"caf\xc3\xa9", charset="utf-8")
    message["payload"]["headers"][0]["value"] = f"text/plain; charset={charset}"
    text, _ = message_text(message, 100)  # must not raise
    if charset != "punycode":  # punycode "decodes" to nonsense; the others fall back to utf-8
        assert text == "café"


def test_folded_content_type_and_corrupt_base64_do_not_crash() -> None:
    message = make_message(text="Hello")
    message["payload"]["headers"][0]["value"] = "text/plain;\r\n charset=utf-8"
    assert message_text(message, 100)[0] == "Hello"
    message["payload"]["body"]["data"] = "!!!not base64!!!"
    assert message_text(message, 100) == ("", False)


def test_text_after_an_inline_image_is_kept() -> None:
    first = make_message(text="Before the photo.")["payload"]
    second = make_message(text="After the photo.")["payload"]
    image = {
        "mimeType": "image/png",
        "filename": "",
        "headers": [{"name": "Content-Disposition", "value": "inline"}],
        "body": encoded_body(b"\x89PNG"),
        "parts": [],
    }
    message = make_message()
    message["payload"] = {
        "mimeType": "multipart/mixed",
        "headers": first["headers"],
        "body": encoded_body(b""),
        "parts": [first, image, second],
    }
    assert message_text(message, 1000)[0] == "Before the photo.\nAfter the photo."


@pytest.mark.parametrize(
    "late",
    [
        {"label_ids": ["TRASH"]},
        {"label_ids": ["SPAM"]},
        {"sender": "Mail Delivery Subsystem <mailer-daemon@googlemail.com>"},
    ],
)
def test_trash_spam_and_bounces_are_not_reply_targets(late: dict) -> None:
    real = make_message("m1", sender="Alice <alice@example.com>", internal_date=1000)
    other = make_message("m2", internal_date=2000, **{"sender": "Bob <bob@example.com>", **late})
    assert parseaddr(reply_target({"messages": [real, other]})["to"])[1] == "alice@example.com"


def test_trashed_message_does_not_keep_a_thread_in_the_label() -> None:
    thread = {"messages": [make_message(label_ids=["Label_1", "TRASH"])]}
    assert not thread_has_label(thread, "Label_1")


@pytest.mark.parametrize("bad", ["<not-an-id>", "<a@@b>", "<@b>", "<a@>", "<a b@c>"])
def test_invalid_message_ids_are_dropped(bad: str) -> None:
    target = reply_target({"messages": [make_message(rfc_message_id=bad, references=bad)]})
    assert target["in_reply_to"] == "" and target["references"] == ""


def test_over_long_message_ids_are_dropped_and_lines_stay_short() -> None:
    huge = "<" + "a" * 980 + "@example.com>"
    message = make_message(
        rfc_message_id="<ok@example.com>", references="<root@example.com> " + huge
    )
    raw, _ = build_reply_raw({"messages": [message]}, "Hi")
    head = _raw_headers(raw)
    assert huge not in head
    assert max(len(line) for line in head.splitlines()) <= 998


def test_blank_or_corrupt_plain_part_falls_back_to_html() -> None:
    message = make_message(text="\r\n  \r\n", html="<p>Actual body</p>")
    assert message_text(message, 100) == ("Actual body", False)
    message["payload"]["parts"][0]["body"]["data"] = "!!!"
    assert message_text(message, 100) == ("Actual body", False)


def test_html_parser_failure_falls_back(monkeypatch) -> None:
    def broken(self, data):
        raise AssertionError("unexpected '[' char in declaration")

    monkeypatch.setattr("gmail_drafts_mcp.mime._TextParser.feed", broken)
    assert html_to_text("<p>Hello <b>there</b></p>") == "Hello  there"


def test_charset_with_a_null_byte_does_not_crash() -> None:
    message = make_message(text="Hello")
    message["payload"]["headers"][0]["value"] = 'text/plain; charset="utf-8\x00x"'
    assert message_text(message, 100)[0] == "Hello"


def test_very_deep_mime_nesting_does_not_crash() -> None:
    message = make_message(text="Top")
    node = message["payload"]
    for _ in range(3000):
        child = {"mimeType": "multipart/mixed", "headers": [], "body": {}, "parts": []}
        node["parts"] = [child]
        node = child
    text, flagged = message_text(message, 100)
    assert text.startswith("Top") and "nested too deeply" in text and flagged is True


def test_a_deeply_nested_body_is_flagged_not_silently_empty() -> None:
    message = make_message(text=None, html=None)
    node = message["payload"]
    for _ in range(40):
        child = {"mimeType": "multipart/mixed", "headers": [], "body": {}, "parts": []}
        node["parts"] = [child]
        node = child
    node["parts"] = [make_message(text="Deep body")["payload"]]
    text, flagged = message_text(message, 100)
    assert "nested too deeply" in text and flagged is True


def test_absurd_display_name_is_dropped_but_address_kept() -> None:
    message = make_message(sender="A" * 1500 + " <alice@example.com>")
    raw, info = build_reply_raw({"messages": [message]}, "Hi")
    assert info["to"] == "alice@example.com"
    assert max(len(line) for line in _raw_headers(raw).splitlines()) <= 998


def test_a_too_deep_branch_does_not_hide_its_readable_siblings() -> None:
    message = make_message(text=None, html=None)
    deep = {"mimeType": "multipart/mixed", "headers": [], "body": {}, "parts": []}
    node = deep
    for _ in range(40):
        child = {"mimeType": "multipart/mixed", "headers": [], "body": {}, "parts": []}
        node["parts"] = [child]
        node = child
    message["payload"]["mimeType"] = "multipart/mixed"
    message["payload"]["parts"] = [deep, make_message(text="Readable sibling")["payload"]]
    text, flagged = message_text(message, 1000)
    assert "Readable sibling" in text and "nested too deeply" in text and flagged is True
