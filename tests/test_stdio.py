"""Launch the real command over stdio, the way an MCP client does."""

from __future__ import annotations

import json
import os
import subprocess
import sys

import anyio
import pytest
from mcp import Client, StdioServerParameters

EXPECTED_TOOLS = {"list_threads", "get_thread", "save_reply_draft"}


def _env(tmp_path, **extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GMAIL_DRAFTS_")}
    env["HOME"] = str(tmp_path)
    env["GMAIL_DRAFTS_TOKEN"] = str(tmp_path / "no-token.json")
    env["GMAIL_DRAFTS_CREDENTIALS"] = str(tmp_path / "no-credentials.json")
    env.update(extra)
    return env


def _params(tmp_path, **extra):
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "gmail_drafts_mcp.cli", "serve"],
        env=_env(tmp_path, **extra),
    )


def test_stdio_server_without_sign_in(tmp_path):
    async def run():
        async with Client(_params(tmp_path, GMAIL_DRAFTS_LABEL="Support")) as client:
            tools = await client.list_tools()
            assert {t.name for t in tools.tools} == EXPECTED_TOOLS
            result = await client.call_tool("list_threads", {})
            assert result.is_error
            assert "gmail-drafts-mcp auth" in result.content[0].text
            resources = await client.list_resources()
            assert [str(r.uri) for r in resources.resources] == ["style://guide"]
            prompts = await client.list_prompts()
            assert [p.name for p in prompts.prompts] == ["draft_replies"]

    anyio.run(run)


def test_stdio_server_without_label(tmp_path):
    async def run():
        async with Client(_params(tmp_path)) as client:
            result = await client.call_tool("list_threads", {})
            assert result.is_error
            assert "GMAIL_DRAFTS_LABEL" in result.content[0].text

    anyio.run(run)


def test_serve_writes_nothing_but_protocol_to_stdout(tmp_path):
    """Send one initialize request by hand; every stdout line must be JSON-RPC."""
    init = (
        '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18",'
        '"capabilities":{},"clientInfo":{"name":"t","version":"0"}}}\n'
    )
    proc = subprocess.run(
        [sys.executable, "-m", "gmail_drafts_mcp.cli", "serve"],
        input=init,
        capture_output=True,
        text=True,
        timeout=60,
        env=_env(tmp_path, GMAIL_DRAFTS_LABEL="Support"),
    )
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert lines, proc.stderr
    messages = [json.loads(line) for line in lines]  # a stray print would fail here
    assert all(m.get("jsonrpc") == "2.0" for m in messages)
    assert messages[0]["result"]["serverInfo"]["name"] == "gmail-drafts"


@pytest.mark.parametrize("command", ["check", "auth"])
def test_cli_commands_explain_missing_setup(tmp_path, command):
    proc = subprocess.run(
        [sys.executable, "-m", "gmail_drafts_mcp.cli", command],
        capture_output=True,
        text=True,
        timeout=60,
        env=_env(tmp_path, GMAIL_DRAFTS_LABEL="Support"),
    )
    assert proc.returncode == 2
    assert proc.stdout == ""
    assert "gmail-drafts-mcp" in proc.stderr
