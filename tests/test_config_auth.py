"""Settings and the saved token."""

from __future__ import annotations

import json
import os
import stat

import pytest

from gmail_drafts_mcp.auth import SCOPES, load_credentials, missing_scopes, save_token, token_scopes
from gmail_drafts_mcp.config import DEFAULT_MAX_BODY_CHARS, ConfigError, load_config
from gmail_drafts_mcp.gmail import AuthError


def test_defaults_and_missing_label():
    cfg = load_config({})
    assert cfg.label is None
    assert cfg.max_body_chars == DEFAULT_MAX_BODY_CHARS
    assert cfg.credentials_path.name == "credentials.json"
    assert cfg.token_path.name == "token.json"
    assert cfg.style_path is None
    with pytest.raises(ConfigError, match="GMAIL_DRAFTS_LABEL"):
        cfg.require_label()


def test_values_are_read(tmp_path):
    cfg = load_config(
        {
            "GMAIL_DRAFTS_LABEL": " Support/Bookings ",
            "GMAIL_DRAFTS_TOKEN": str(tmp_path / "t.json"),
            "GMAIL_DRAFTS_STYLE": str(tmp_path / "style.md"),
            "GMAIL_DRAFTS_MAX_BODY_CHARS": "1200",
        }
    )
    assert cfg.require_label() == "Support/Bookings"
    assert cfg.token_path == tmp_path / "t.json"
    assert cfg.style_path == tmp_path / "style.md"
    assert cfg.max_body_chars == 1200


@pytest.mark.parametrize("value", ["abc", "10", "1000000"])
def test_bad_max_body_chars(value):
    with pytest.raises(ConfigError, match="GMAIL_DRAFTS_MAX_BODY_CHARS"):
        load_config({"GMAIL_DRAFTS_MAX_BODY_CHARS": value})


class _Creds:
    def __init__(self, scopes):
        self.scopes = scopes

    def to_json(self):
        return json.dumps(
            {"refresh_token": "r", "client_id": "c", "client_secret": "s", "scopes": self.scopes}
        )


def test_save_token_permissions_and_scopes(tmp_path):
    token = tmp_path / "new-folder" / "token.json"
    save_token(token, _Creds(list(SCOPES)), [SCOPES[1], SCOPES[0]])
    assert stat.S_IMODE(os.stat(token).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(token.parent).st_mode) == 0o700
    cfg = load_config({"GMAIL_DRAFTS_TOKEN": str(token)})
    assert token_scopes(cfg) == sorted(SCOPES)
    assert missing_scopes(token_scopes(cfg)) == []


def test_save_token_tightens_existing_file_but_not_existing_folder(tmp_path):
    os.chmod(tmp_path, 0o755)
    token = tmp_path / "token.json"
    token.write_text("{}")
    os.chmod(token, 0o644)
    save_token(token, _Creds(list(SCOPES)), SCOPES)
    assert stat.S_IMODE(os.stat(token).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(tmp_path).st_mode) == 0o755


def test_missing_scopes_accepts_string_and_partial():
    assert missing_scopes(" ".join(SCOPES)) == []
    assert missing_scopes([SCOPES[0]]) == [SCOPES[1]]
    assert missing_scopes(None) == list(SCOPES)


def test_load_credentials_errors(tmp_path):
    cfg = load_config({"GMAIL_DRAFTS_TOKEN": str(tmp_path / "none.json")})
    with pytest.raises(AuthError, match="gmail-drafts-mcp auth"):
        load_credentials(cfg)
    bad = tmp_path / "bad.json"
    bad.write_text("not json")
    with pytest.raises(AuthError, match="gmail-drafts-mcp auth"):
        load_credentials(load_config({"GMAIL_DRAFTS_TOKEN": str(bad)}))


def test_load_credentials_reads_saved_token(tmp_path):
    token = tmp_path / "token.json"
    save_token(token, _Creds(list(SCOPES)), SCOPES)
    creds = load_credentials(load_config({"GMAIL_DRAFTS_TOKEN": str(token)}))
    assert creds.refresh_token == "r"


class _FlowCreds(_Creds):
    def __init__(self, scopes, refresh_token="r"):
        super().__init__(scopes)
        self.granted_scopes = scopes
        self.refresh_token = refresh_token

    def to_json(self):
        return json.dumps({"refresh_token": self.refresh_token, "client_id": "c", "scopes": []})


def _fake_flow(monkeypatch, creds, seen):
    monkeypatch.setenv("OAUTHLIB_RELAX_TOKEN_SCOPE", "")  # restored after the test

    class Flow:
        def run_local_server(self, **kwargs):
            seen.update(kwargs)
            return creds

    monkeypatch.setattr(
        "gmail_drafts_mcp.auth.InstalledAppFlow.from_client_secrets_file",
        lambda path, scopes: Flow(),
    )


def _auth_config(tmp_path):
    client = tmp_path / "credentials.json"
    client.write_text("{}")
    token = tmp_path / "token.json"
    token.write_text('{"refresh_token": "old"}')
    return load_config(
        {"GMAIL_DRAFTS_CREDENTIALS": str(client), "GMAIL_DRAFTS_TOKEN": str(token)}
    ), token


@pytest.mark.parametrize(
    "creds, message",
    [
        (_FlowCreds([SCOPES[0]]), "gmail.compose"),
        (_FlowCreds(list(SCOPES), refresh_token=None), "refresh token"),
    ],
)
def test_auth_keeps_the_old_sign_in_when_the_new_one_is_unusable(
    tmp_path, monkeypatch, creds, message
):
    from gmail_drafts_mcp.auth import run_auth_flow

    config, token = _auth_config(tmp_path)
    seen: dict = {}
    _fake_flow(monkeypatch, creds, seen)
    with pytest.raises(AuthError, match=message):
        run_auth_flow(config)
    assert token.read_text() == '{"refresh_token": "old"}'
    assert seen["prompt"] == "consent"
    assert os.environ.get("OAUTHLIB_RELAX_TOKEN_SCOPE") == "1"


def test_auth_saves_a_good_sign_in(tmp_path, monkeypatch):
    from gmail_drafts_mcp.auth import run_auth_flow

    config, token = _auth_config(tmp_path)
    _fake_flow(monkeypatch, _FlowCreds(list(SCOPES)), {})
    assert run_auth_flow(config) == sorted(SCOPES)
    assert json.loads(token.read_text())["scopes"] == sorted(SCOPES)
    assert stat.S_IMODE(os.stat(token).st_mode) == 0o600


def test_failed_token_write_keeps_the_old_token(tmp_path, monkeypatch):
    token = tmp_path / "token.json"
    token.write_text('{"refresh_token": "old"}')

    def broken_dump(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr("gmail_drafts_mcp.auth.json.dump", broken_dump)
    with pytest.raises(OSError):
        save_token(token, _Creds(list(SCOPES)), SCOPES)
    assert token.read_text() == '{"refresh_token": "old"}'
    assert [p.name for p in tmp_path.iterdir()] == ["token.json"]  # no temp file left behind


def _raising_flow(monkeypatch, exc):
    monkeypatch.setenv("OAUTHLIB_RELAX_TOKEN_SCOPE", "")

    class Flow:
        def run_local_server(self, **kwargs):
            raise exc

    monkeypatch.setattr(
        "gmail_drafts_mcp.auth.InstalledAppFlow.from_client_secrets_file",
        lambda path, scopes: Flow(),
    )


def test_cancel_on_google_screen_is_a_plain_error_and_keeps_the_old_sign_in(tmp_path, monkeypatch):
    """Live run 2026-12-09: Cancel on Google's screen raised a bare AccessDeniedError traceback."""
    from oauthlib.oauth2.rfc6749.errors import AccessDeniedError

    from gmail_drafts_mcp.auth import run_auth_flow

    config, token = _auth_config(tmp_path)
    _raising_flow(monkeypatch, AccessDeniedError())
    with pytest.raises(AuthError, match="cancelled or refused on Google's screen") as caught:
        run_auth_flow(config)
    assert "tick both Gmail boxes" in str(caught.value)
    assert token.read_text() == '{"refresh_token": "old"}'


@pytest.mark.parametrize(
    "error_name, says",
    [
        ("InvalidClientError", "credentials.json (invalid_client)"),
        ("MismatchingStateError", "did not complete (mismatching_state"),
    ],
)
def test_other_sign_in_failures_get_their_own_advice(tmp_path, monkeypatch, error_name, says):
    """Only a cancel gets the tick-the-boxes advice; a bad client file or a local redirect
    problem says what actually went wrong."""
    from oauthlib.oauth2.rfc6749 import errors

    from gmail_drafts_mcp.auth import run_auth_flow

    config, token = _auth_config(tmp_path)
    _raising_flow(monkeypatch, getattr(errors, error_name)())
    with pytest.raises(AuthError) as caught:
        run_auth_flow(config)
    assert says in str(caught.value)
    assert "tick both" not in str(caught.value)
    assert token.read_text() == '{"refresh_token": "old"}'


def test_cli_auth_cancel_exits_2_with_the_message(tmp_path, monkeypatch, capsys):
    from oauthlib.oauth2.rfc6749.errors import AccessDeniedError

    from gmail_drafts_mcp.cli import main

    _, token = _auth_config(tmp_path)
    monkeypatch.setenv("GMAIL_DRAFTS_CREDENTIALS", str(tmp_path / "credentials.json"))
    monkeypatch.setenv("GMAIL_DRAFTS_TOKEN", str(token))
    _raising_flow(monkeypatch, AccessDeniedError())
    assert main(["auth"]) == 2  # an uncaught error would propagate and fail the test
    err = capsys.readouterr().err
    assert err.startswith("gmail-drafts-mcp: The sign-in was cancelled")
    assert token.read_text() == '{"refresh_token": "old"}'


def test_unticked_box_advice_says_tick_not_leave_ticked(tmp_path, monkeypatch):
    """Live run 2026-12-09: Google's boxes start unticked, so "leave both ticked" was wrong."""
    from gmail_drafts_mcp.auth import run_auth_flow

    config, _ = _auth_config(tmp_path)
    _fake_flow(monkeypatch, _FlowCreds([SCOPES[0]]), {})
    with pytest.raises(AuthError) as caught:
        run_auth_flow(config)
    assert "tick both Gmail boxes" in str(caught.value)
    assert "leave both" not in str(caught.value)


def _check_with_profile_error(tmp_path, monkeypatch, capsys, injected):
    from fakes import FakeGmailService

    from gmail_drafts_mcp import cli
    from gmail_drafts_mcp.gmail import GmailGateway

    monkeypatch.setenv("GMAIL_DRAFTS_LABEL", "MCP Test")
    monkeypatch.setenv("GMAIL_DRAFTS_TOKEN", str(tmp_path / "token.json"))
    service = FakeGmailService()
    service.inject("users.getProfile", injected)
    monkeypatch.setattr(cli, "load_credentials", lambda config: object())
    monkeypatch.setattr(
        cli.GmailGateway,
        "from_credentials",
        staticmethod(lambda c: GmailGateway(service, sleep=lambda _: None)),
    )
    assert cli.main(["check"]) == 2
    return capsys.readouterr().err


def test_check_with_a_revoked_sign_in_says_to_sign_in_again(tmp_path, monkeypatch, capsys):
    """Live run 2026-12-09: after revoking, `check` printed only "Gmail authentication failed"."""
    from google.auth.exceptions import RefreshError

    from gmail_drafts_mcp.auth import RUN_AUTH

    err = _check_with_profile_error(tmp_path, monkeypatch, capsys, RefreshError("invalid_grant"))
    assert "revoked" in err
    assert RUN_AUTH in err


def test_check_with_the_gmail_api_disabled_does_not_say_sign_in(tmp_path, monkeypatch, capsys):
    from test_gmail import _http_403

    err = _check_with_profile_error(tmp_path, monkeypatch, capsys, _http_403("accessNotConfigured"))
    assert "Gmail API is not enabled" in err
    assert "gmail-drafts-mcp auth" not in err
