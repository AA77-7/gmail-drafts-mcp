"""Settings read from environment variables."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

CONFIG_DIR = Path("~/.config/gmail-drafts-mcp")
DEFAULT_MAX_BODY_CHARS = 8000


class ConfigError(Exception):
    """A setting is missing or invalid. The message says how to fix it."""


@dataclass(frozen=True)
class Config:
    """Everything the server and the CLI need to know."""

    label: str | None
    credentials_path: Path
    token_path: Path
    style_path: Path | None
    max_body_chars: int

    def require_label(self) -> str:
        """Return the label name, or explain how to set it."""
        if not self.label:
            raise ConfigError(
                "GMAIL_DRAFTS_LABEL is not set. Set it to the name of the Gmail label "
                "to work in, for example GMAIL_DRAFTS_LABEL=Support."
            )
        return self.label


def _path(value: str) -> Path:
    return Path(value).expanduser()


def load_config(env: Mapping[str, str] | None = None) -> Config:
    """Read the settings. Only an invalid number raises; a missing label is reported later."""
    env = os.environ if env is None else env

    label = (env.get("GMAIL_DRAFTS_LABEL") or "").strip() or None
    credentials = env.get("GMAIL_DRAFTS_CREDENTIALS") or str(CONFIG_DIR / "credentials.json")
    token = env.get("GMAIL_DRAFTS_TOKEN") or str(CONFIG_DIR / "token.json")
    style = (env.get("GMAIL_DRAFTS_STYLE") or "").strip()

    raw_max = (env.get("GMAIL_DRAFTS_MAX_BODY_CHARS") or "").strip()
    if raw_max:
        try:
            max_body_chars = int(raw_max)
        except ValueError:
            raise ConfigError(
                f"GMAIL_DRAFTS_MAX_BODY_CHARS must be a whole number, not {raw_max!r}."
            ) from None
        if not 500 <= max_body_chars <= 100_000:
            raise ConfigError("GMAIL_DRAFTS_MAX_BODY_CHARS must be between 500 and 100000.")
    else:
        max_body_chars = DEFAULT_MAX_BODY_CHARS

    return Config(
        label=label,
        credentials_path=_path(credentials),
        token_path=_path(token),
        style_path=_path(style) if style else None,
        max_body_chars=max_body_chars,
    )
