"""Offline guarantee: every command and MCP tool but `fetch` is network-free."""

from __future__ import annotations

import json
import socket

import pytest

from virtudoc.cli import main
from virtudoc.config import Config
from virtudoc.db import open_db
from virtudoc.indexer.chunker import Chunker
from virtudoc.indexer.indexer import add_library, index_library
from virtudoc.mcp_server import build_server

BLOCKED_MESSAGE = "outbound network disabled in tests"

WIDGET_SOURCE = """def build_widget():
    return None


def middleware(handler):
    return handler
"""

GO_SOURCE = """package demo

func BuildWidget() {}
"""


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def demo_index(home, docs_dir):
    with open_db(Config().db_path) as conn:
        lib_id = add_library(conn, docs_dir, "demo", version="1.0")
        index_library(conn, lib_id, Chunker())
    return docs_dir


def _python_project(tmp_path):
    project = tmp_path / "python-project"
    site = project / ".venv" / "lib" / "python3.14" / "site-packages"
    package = site / "demo"
    package.mkdir(parents=True)
    (project / ".venv" / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
    (package / "module.py").write_text(WIDGET_SOURCE, encoding="utf-8")
    dist_info = site / "demo-1.0.0.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: demo\nVersion: 1.0.0\n",
        encoding="utf-8",
    )
    (project / "requirements.txt").write_text("demo==1.0.0\n", encoding="utf-8")
    (project / "go.mod").write_text(
        "module example.com/app\n\ngo 1.22\n\nrequire example.com/demo v1.0.0\n",
        encoding="utf-8",
    )
    return project


def _go_project(tmp_path):
    project = tmp_path / "go-project"
    vendor = project / "vendor" / "demo"
    vendor.mkdir(parents=True)
    (vendor / "widget.go").write_text(GO_SOURCE, encoding="utf-8")
    (project / "vendor" / "modules.txt").write_text(
        "# example.com/demo v1.0.0\n## explicit; go 1.22\nexample.com/demo\n",
        encoding="utf-8",
    )
    (project / "go.mod").write_text(
        "module example.com/app\n\ngo 1.22\n\nrequire example.com/demo v1.0.0\n",
        encoding="utf-8",
    )
    return project


def _payload(result) -> dict:
    return json.loads(result.content[0].text)


def test_cli_commands_work_without_network(blocked_network, home, docs_dir, tmp_path, capsys):
    project = _python_project(tmp_path)
    setup = tmp_path / "setup.toml"

    assert main(["add", str(docs_dir), "--name", "demo", "--version", "1.0"]) == 0
    assert "local/demo" in capsys.readouterr().out

    assert main(["list"]) == 0
    assert "local/demo" in capsys.readouterr().out

    assert main(["search", "middleware"]) == 0
    assert "fragments:" in capsys.readouterr().out

    assert (
        main(["note", "add", "demo", "--text", "Use the retry helper.", "--path", "guide.md"]) == 0
    )
    capsys.readouterr()

    assert main(["note", "list", "demo"]) == 0
    assert "current" in capsys.readouterr().out

    assert main(["update"]) == 0
    assert "local/demo" in capsys.readouterr().out

    assert main(["reindex", "demo"]) == 0
    assert "local/demo" in capsys.readouterr().out

    assert main(["init", str(project), "--link"]) == 0
    assert "local/demo" in capsys.readouterr().out

    assert main(["unlink", "demo"]) == 0
    assert "unlinked local/demo" in capsys.readouterr().out

    assert main(["link", "demo", "--project", str(project)]) == 0
    assert "project version: 1.0.0" in capsys.readouterr().out

    assert main(["doctor"]) == 0
    assert "no problems found" in capsys.readouterr().out

    assert main(["mcp-config"]) == 0
    entry = json.loads(capsys.readouterr().out)["mcpServers"]["virtudoc"]
    assert entry["args"][-1] == "serve"

    assert main(["export", str(setup)]) == 0
    assert 'name = "demo"' in setup.read_text(encoding="utf-8")
    capsys.readouterr()

    assert main(["import", str(setup)]) == 0
    assert "imported: 1, failed: 0" in capsys.readouterr().out

    assert main(["remove", "demo", "--yes"]) == 0
    assert "removed library local/demo" in capsys.readouterr().out

    assert main(["list"]) == 0
    assert "no libraries registered" in capsys.readouterr().out


@pytest.mark.anyio
async def test_mcp_tools_work_without_network(blocked_network, demo_index, tmp_path):
    project = _python_project(tmp_path)
    server = build_server(Config())

    found = await server.call_tool(
        "find-library",
        {"libraryName": "demo", "query": "middleware", "projectPath": str(project)},
    )
    found_payload = _payload(found)
    assert found_payload["libraries"][0]["id"] == "local/demo"
    assert found_payload["project"]["dependency_version"] == "1.0.0"

    for mode in ("fragments", "outline"):
        result = await server.call_tool(
            "get-library-docs",
            {
                "libraryId": "local/demo",
                "query": "`build_widget` middleware",
                "mode": mode,
                "projectPath": str(project),
            },
        )
        payload = _payload(result)
        assert payload["grounding"]["status"] == "verified"
        assert payload["grounding"]["origin"] == "virtualenv"
        assert payload["grounding"]["source_locations"]["build_widget"] == "module.py:1"


@pytest.mark.anyio
async def test_mcp_grounding_uses_vendor_without_network(blocked_network, demo_index, tmp_path):
    project = _go_project(tmp_path)
    server = build_server(Config())

    result = await server.call_tool(
        "get-library-docs",
        {
            "libraryId": "local/demo",
            "query": "BuildWidget",
            "projectPath": str(project),
        },
    )
    payload = _payload(result)
    assert payload["grounding"]["status"] == "verified"
    assert payload["grounding"]["origin"] == "vendor"
    assert payload["grounding"]["source_locations"]["BuildWidget"] == "widget.go:3"


def test_fetch_is_blocked_by_the_network_guard(blocked_network, home, capsys):
    with pytest.raises(RuntimeError, match=BLOCKED_MESSAGE):
        main(["fetch", "--repo", "https://docs.invalid/demo.tar.gz", "--name", "demo"])


def test_fetch_is_the_network_transport(home, monkeypatch, capsys):
    import virtudoc.fetcher as fetcher_module

    requested: list[str] = []

    def fake_urlopen(url, *args, **kwargs):
        requested.append(url)
        raise OSError("unreachable in tests")

    monkeypatch.setattr(fetcher_module.urllib.request, "urlopen", fake_urlopen)

    assert main(["fetch", "--repo", "https://docs.invalid/demo.tar.gz", "--name", "demo"]) == 1
    assert requested == ["https://docs.invalid/demo.tar.gz"]
    assert "failed to download" in capsys.readouterr().err


def test_network_guard_keeps_loopback_and_unix_sockets(blocked_network, tmp_path):
    tcp_server = socket.socket()
    tcp_client = socket.socket()
    unix_server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    unix_client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        tcp_server.bind(("127.0.0.1", 0))
        tcp_server.listen(1)
        tcp_client.connect(tcp_server.getsockname())
        tcp_peer, _ = tcp_server.accept()
        tcp_peer.close()

        unix_path = tmp_path / "guard.sock"
        unix_server.bind(str(unix_path))
        unix_server.listen(1)
        unix_client.connect(str(unix_path))
        unix_peer, _ = unix_server.accept()
        unix_peer.close()
    finally:
        for sock in (tcp_client, tcp_server, unix_client, unix_server):
            sock.close()
