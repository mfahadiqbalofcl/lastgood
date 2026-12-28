from __future__ import annotations

import asyncio
import subprocess
import sys
import threading
from typing import Any

import pytest
from conftest import FakeIndex

mcp = pytest.importorskip("mcp", reason="the optional MCP dependency is not installed")
from lastgood import mcp_server  # noqa: E402


def call(tool: str, **arguments: str) -> Any:
    async def main() -> Any:
        async with mcp.Client(mcp_server.server) as client:
            return await client.call_tool(tool, arguments)

    return asyncio.run(main())


@pytest.fixture(autouse=True)
def private_index(index: FakeIndex, monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    monkeypatch.setenv("UV_DEFAULT_INDEX", index.url)
    monkeypatch.setenv("PATH", "")
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    monkeypatch.setattr(mcp_server, "default_cache_dir", lambda: tmp_path / "cache")
    index.history("lib", "lib.a", {"1.0": "old = 1", "2.0": "new = 1"})


def test_explain() -> None:
    text = "ImportError: cannot import name 'old' from 'lib.a' (/x/site-packages/lib/a.py)"
    result = call("explain_import_error", error_text=text)
    assert not result.is_error
    assert result.structured_content["status"] == "removed"
    assert result.structured_content["last_good"] == "1.0"


def test_check() -> None:
    assert call("check_import", symbol="lib.a:new").structured_content["status"] == "present"


def test_mistakes_are_explained_to_the_model() -> None:
    for tool, arguments in (
        ("explain_import_error", {"error_text": "all is well"}),
        ("check_import", {"symbol": "--python=/bin/sh"}),
        ("check_import", {"symbol": "a b; rm -rf"}),
    ):
        assert call(tool, **arguments).is_error


def test_a_slow_search_answers_in_time_and_goes_on(monkeypatch: pytest.MonkeyPatch) -> None:
    go, starts = threading.Event(), []
    diagnose = mcp_server._diagnose

    def slow(failure: Any) -> Any:
        starts.append(failure)
        go.wait(10)
        return diagnose(failure)

    monkeypatch.setattr(mcp_server, "_diagnose", slow)
    monkeypatch.setattr(mcp_server, "PATIENCE", 0.1)
    first = call("check_import", symbol="lib.a:new")
    assert first.is_error
    assert "again" in str(first.content)
    monkeypatch.setattr(mcp_server, "PATIENCE", 10)
    go.set()
    assert call("check_import", symbol="lib.a:new").structured_content["status"] == "present"
    assert len(starts) == 1


def test_the_server_ends_with_the_app() -> None:
    done = subprocess.run(
        [sys.executable, "-m", "lastgood", "mcp"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert done.returncode == 0
    assert done.stdout == b""


def test_tools_are_read_only_and_take_no_paths() -> None:
    async def main() -> Any:
        async with mcp.Client(mcp_server.server) as client:
            return await client.list_tools()

    tools = asyncio.run(main()).tools
    assert {t.name: list(t.input_schema["properties"]) for t in tools} == {
        "explain_import_error": ["error_text"],
        "check_import": ["symbol"],
    }
    assert all(t.annotations.read_only_hint for t in tools)
