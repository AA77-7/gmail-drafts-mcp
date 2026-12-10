"""Command line: `serve` (default), `auth` and `check`."""

from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import Sequence

from . import __version__
from .auth import RUN_AUTH, load_credentials, missing_scopes, run_auth_flow, token_scopes
from .config import Config, ConfigError, load_config
from .gmail import AuthError, GmailError, GmailGateway, NotFound


def _gateway_factory(config: Config):
    def factory() -> GmailGateway:
        return GmailGateway.from_credentials(load_credentials(config))

    return factory


def _serve(config: Config) -> int:
    from .server import build_server  # the MCP SDK is only needed to serve

    build_server(config, _gateway_factory(config)).run("stdio")
    return 0


def _auth(config: Config) -> int:
    granted = run_auth_flow(config)
    print(f"Signed in. Token saved to {config.token_path}")
    print("Granted: " + ", ".join(scope.rsplit("/", 1)[-1] for scope in granted))
    return 0


def _check(config: Config) -> int:
    label = config.require_label()
    gateway = GmailGateway.from_credentials(load_credentials(config))
    email = gateway.get_profile_email()
    print(f"Signed in as {email}")

    scopes = token_scopes(config)
    missing = missing_scopes(scopes)
    shown = ", ".join(scope.rsplit("/", 1)[-1] for scope in scopes) or "unknown"
    print(f"Scopes in the saved token: {shown}")
    if missing:
        print("Missing: " + ", ".join(s.rsplit("/", 1)[-1] for s in missing) + f". {RUN_AUTH}")
        return 1

    try:
        label_id = gateway.resolve_label_id(label)
    except NotFound:
        print(f"Label {label!r} not found. Create it in Gmail or fix GMAIL_DRAFTS_LABEL.")
        return 1
    count = len(gateway.list_thread_ids(label_id, 500, False))
    shown_count = "500 or more" if count >= 500 else str(count)
    print(f"Label {label!r} found. Threads in it: {shown_count}")
    print("Check passed. Nothing was sent or changed.")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="gmail-drafts-mcp",
        description="MCP server that reads one Gmail label and saves reply drafts. It never sends.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "command",
        nargs="?",
        default="serve",
        choices=("serve", "auth", "check"),
        help="serve (default): run the MCP server over stdio; auth: sign in once; "
        "check: test the sign-in and the label",
    )
    args = parser.parse_args(argv)

    # stdout carries the MCP protocol when serving, so logs always go to stderr.
    logging.basicConfig(
        stream=sys.stderr, level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    for noisy in ("googleapiclient", "google_auth_oauthlib", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    try:
        config = load_config()
        if args.command == "auth":
            return _auth(config)
        if args.command == "check":
            return _check(config)
        return _serve(config)
    except (ConfigError, AuthError) as exc:
        print(f"gmail-drafts-mcp: {exc}", file=sys.stderr)
        return 2
    except GmailError as exc:
        print(f"gmail-drafts-mcp: Gmail error ({type(exc).__name__}).", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
