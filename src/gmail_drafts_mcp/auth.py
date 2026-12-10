"""Google sign-in: the one-time browser flow, and loading the saved token."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Iterable
from pathlib import Path

from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from oauthlib.oauth2.rfc6749.errors import OAuth2Error

from .config import Config
from .gmail import RUN_AUTH, AuthError

SCOPES = (
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.compose",
)

_TICK_BOTH = "tick both Gmail boxes (or Select all) on Google's screen; they start unticked"


def _normalise_scopes(scopes: Iterable[str] | str | None) -> list[str]:
    if scopes is None:
        return []
    if isinstance(scopes, str):
        scopes = scopes.split()
    return sorted(set(scopes))


def missing_scopes(granted: Iterable[str] | str | None) -> list[str]:
    """The scopes this server needs that were not granted."""
    have = set(_normalise_scopes(granted))
    return [scope for scope in SCOPES if scope not in have]


def load_credentials(config: Config) -> Credentials:
    """Load the saved token. Google refreshes it on first use; a refusal surfaces as AuthError."""
    path = config.token_path
    if not path.exists():
        raise AuthError(f"No Gmail sign-in found. {RUN_AUTH}")
    try:
        creds = Credentials.from_authorized_user_file(str(path), list(SCOPES))
    except (ValueError, OSError, json.JSONDecodeError):
        raise AuthError(f"The saved Gmail sign-in could not be read. {RUN_AUTH}") from None
    if not creds.refresh_token:
        raise AuthError(f"The saved Gmail sign-in has no refresh token. {RUN_AUTH}")
    return creds


def token_scopes(config: Config) -> list[str]:
    """The scopes recorded in the token file when it was saved."""
    try:
        data = json.loads(config.token_path.read_text())
    except (OSError, ValueError):
        return []
    return _normalise_scopes(data.get("scopes"))


def save_token(path: Path, creds: Credentials, granted: Iterable[str]) -> None:
    """Write the token with mode 0600, atomically, so a failed write keeps the old token.

    A folder this creates gets mode 0700; an existing folder (a home folder) is left alone.
    """
    data = json.loads(creds.to_json())
    data["scopes"] = _normalise_scopes(granted)
    if not path.parent.exists():
        path.parent.mkdir(mode=0o700, parents=True)
        os.chmod(path.parent, 0o700)
    fd, tmp = tempfile.mkstemp(prefix=".token-", suffix=".tmp", dir=path.parent)  # mode 0600
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(data, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _sign_in_failed_message(exc: OAuth2Error, config: Config) -> str:
    kept = "so nothing was saved and the existing sign-in (if any) was kept"
    code = exc.error or type(exc).__name__
    if code == "access_denied":
        # What Cancel on Google's screen returns (seen on the live run, 2026-12-09).
        return (
            f"The sign-in was cancelled or refused on Google's screen, {kept}. "
            f"Run `gmail-drafts-mcp auth` again and {_TICK_BOTH}."
        )
    if code == "invalid_client":
        return (
            f"Google did not accept the OAuth client in {config.credentials_path} "
            f"(invalid_client), {kept}. Download the Desktop app client JSON again from "
            "Google Cloud and save it there."
        )
    detail = f": {exc.description}" if exc.description else ""
    return f"The sign-in did not complete ({code}{detail}), {kept}. {RUN_AUTH}"


def run_auth_flow(config: Config) -> list[str]:
    """Open the browser, ask for both scopes and save the token. Returns the granted scopes."""
    if not config.credentials_path.exists():
        raise AuthError(
            f"OAuth client file not found at {config.credentials_path}. Download the "
            "Desktop app client JSON from Google Cloud and save it there, or set "
            "GMAIL_DRAFTS_CREDENTIALS."
        )
    # Google's consent screen has one box per scope, and they start unticked (seen on the live
    # run, 2026-12-09). A person can leave one unticked. Without this setting oauthlib raises
    # a bare Warning on that; with it, the check below explains what to do.
    os.environ["OAUTHLIB_RELAX_TOKEN_SCOPE"] = "1"  # noqa: S105  (a flag, not a secret)
    flow = InstalledAppFlow.from_client_secrets_file(str(config.credentials_path), list(SCOPES))
    # prompt=consent makes Google issue a refresh token even when access was granted before.
    try:
        creds = flow.run_local_server(port=0, open_browser=True, prompt="consent")
    except OAuth2Error as exc:
        raise AuthError(_sign_in_failed_message(exc, config)) from None
    granted = _normalise_scopes(getattr(creds, "granted_scopes", None) or creds.scopes)
    missing = missing_scopes(granted)
    if missing:
        names = ", ".join(scope.rsplit("/", 1)[-1] for scope in missing)
        raise AuthError(
            f"Google did not grant: {names}. Nothing was saved. Run `gmail-drafts-mcp auth` "
            f"again and {_TICK_BOTH}."
        )
    if not creds.refresh_token:
        raise AuthError(
            "Google did not return a refresh token, so nothing was saved and the existing "
            "sign-in (if any) was kept. Run `gmail-drafts-mcp auth` again."
        )
    save_token(config.token_path, creds, granted)
    return granted
