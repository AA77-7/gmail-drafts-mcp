"""AST guard against sending, mutation APIs, and bypassing the Gmail gateway."""

import ast
from pathlib import Path

import pytest

FORBIDDEN_METHODS = {
    "send",
    "delete",
    "trash",
    "untrash",
    "modify",
    "batchModify",
    "batchDelete",
    "insert",
    "import_",
    "messages",
    "watch",
    "stop",
    "update",
    "patch",
}


def scan_source(source: str, filename: str) -> list[str]:
    """Report forbidden calls and Google client imports outside the gateway."""
    problems = []
    for node in ast.walk(ast.parse(source, filename=filename)):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in FORBIDDEN_METHODS
        ):
            problems.append(f"{filename}:{node.lineno}: forbidden call {node.func.attr}")
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
            and len(node.args) >= 2
            and isinstance(node.args[1], ast.Constant)
            and node.args[1].value in FORBIDDEN_METHODS
        ):
            problems.append(f"{filename}:{node.lineno}: forbidden getattr {node.args[1].value}")
        if Path(filename).name == "gmail.py":
            continue
        imports = []
        if isinstance(node, ast.Import):
            imports = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            imports = [node.module or ""]
        if any(
            name == "googleapiclient" or name.startswith("googleapiclient.") for name in imports
        ):
            problems.append(f"{filename}:{node.lineno}: Google client import outside gmail.py")
    return problems


def test_source_has_no_forbidden_calls_or_imports() -> None:
    src = Path(__file__).resolve().parents[1] / "src"
    files = list(src.rglob("*.py"))
    assert files
    problems = [
        problem
        for path in files
        for problem in scan_source(path.read_text(encoding="utf-8"), str(path))
    ]
    assert not problems, "\n".join(problems)


@pytest.mark.parametrize("method", sorted(FORBIDDEN_METHODS))
def test_scanner_catches_forbidden_calls(method: str) -> None:
    assert scan_source(f"service.users().{method}()", "example.py")


def test_scanner_catches_getattr_lookups() -> None:
    assert scan_source('getattr(service.users().drafts(), "send")(id="1")', "example.py")


def test_scanner_ignores_docstrings_and_comments() -> None:
    assert (
        scan_source(
            '"""Do not call service.send() or service.messages()."""\n'
            "# service.delete(); import googleapiclient\n"
            "service.get()\n",
            "example.py",
        )
        == []
    )


@pytest.mark.parametrize(
    "source",
    [
        "import googleapiclient",
        "import googleapiclient.discovery as discovery",
        "from googleapiclient import discovery",
        "from googleapiclient.errors import HttpError",
    ],
)
def test_scanner_catches_imports(source: str) -> None:
    assert scan_source(source, "other.py")
    assert scan_source(source, "gmail.py") == []
