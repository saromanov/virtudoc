from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from virtudoc import gitstate
from virtudoc.config import Config
from virtudoc.db import open_db
from virtudoc.indexer.chunker import Chunker
from virtudoc.indexer.indexer import (
    add_library,
    add_library_source,
    index_library,
    source_commit,
)
from virtudoc.search.engine import search

GIT_MISSING = pytest.mark.skipif(shutil.which("git") is None, reason="git not available")


def _git(repo, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
        cwd=repo,
        check=True,
        capture_output=True,
    )


def _commit(repo) -> None:
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "update")


def _head(repo) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _payload(result) -> dict:
    assert result.content, "tool returned no content"
    return json.loads(result.content[0].text)


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def _isolate_cache():
    gitstate.clear_cache()
    yield
    gitstate.clear_cache()


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "repo"
    path.mkdir()
    (path / "index.md").write_text(
        "# Guide\n\nPreamble text.\n\n## Section\n\nneedlemarker lives here.\n",
        encoding="utf-8",
    )
    _git(path, "init", "-q")
    _commit(path)
    return path


@GIT_MISSING
@pytest.mark.anyio
async def test_snippet_carries_lines_and_commit(home, repo):
    from virtudoc.mcp_server import build_server

    with open_db(Config().db_path) as conn:
        lib_id = add_library(conn, repo, "demo")
        index_library(conn, lib_id, Chunker())
    config = Config()
    config.values["index.auto_refresh"] = False
    server = build_server(config)

    payload = _payload(
        await server.call_tool(
            "get-library-docs", {"libraryId": "local/demo", "query": "needlemarker"}
        )
    )
    top = payload["snippets"][0]
    assert top["lines"] == [7, 7]
    assert top["commit"] == _head(repo)

    (repo / "index.md").write_text(
        "# Guide\n\nAppended intro.\n\nSecond intro.\n\nPreamble text.\n\n"
        "## Section\n\nneedlemarker lives here.\n",
        encoding="utf-8",
    )
    _commit(repo)
    with open_db(Config().db_path) as conn:
        index_library(conn, lib_id, Chunker())

    payload = _payload(
        await server.call_tool(
            "get-library-docs", {"libraryId": "local/demo", "query": "needlemarker"}
        )
    )
    top = payload["snippets"][0]
    assert top["lines"] == [11, 11]
    assert top["commit"] == _head(repo)


@pytest.mark.anyio
async def test_snippet_lines_without_commit_for_non_git_source(home, docs_dir):
    from virtudoc.mcp_server import build_server

    with open_db(Config().db_path) as conn:
        lib_id = add_library(conn, docs_dir, "demo")
        index_library(conn, lib_id, Chunker())
    server = build_server(Config())

    payload = _payload(
        await server.call_tool(
            "get-library-docs", {"libraryId": "local/demo", "query": "middleware конвейер"}
        )
    )
    top = payload["snippets"][0]
    assert top["commit"] is None
    start, end = top["lines"]
    lines = (docs_dir / "guide.md").read_text(encoding="utf-8").splitlines()
    assert "Функция use" in lines[start - 1]
    assert "следующий обработчик" in lines[end - 1]


@GIT_MISSING
def test_secondary_source_snippet_uses_its_commit(conn, docs_dir, tmp_path):
    lib_id = add_library(conn, docs_dir, "demo")
    index_library(conn, lib_id, Chunker())
    site = tmp_path / "site"
    site.mkdir()
    (site / "generated.md").write_text(
        "# Generated\n\n## Reference\n\nsecondarymarker here.\n", encoding="utf-8"
    )
    _git(site, "init", "-q")
    _commit(site)
    add_library_source(conn, lib_id, site, Chunker(), rank=2, kind="site")

    result = search(conn, "secondarymarker", library_id=lib_id)
    snippet = result.snippets[0]
    assert snippet.source_rank == 2
    assert snippet.lines == (5, 5)
    assert snippet.commit == _head(site)

    primary = search(conn, "конвейер", library_id=lib_id).snippets[0]
    assert primary.commit is None


@GIT_MISSING
def test_source_commit_reads_index_only(conn, repo):
    lib_id = add_library(conn, repo, "demo")
    index_library(conn, lib_id, Chunker())
    assert source_commit(conn, lib_id, "", 1) == _head(repo)
    assert source_commit(conn, lib_id, str(repo), 2) is None
    assert source_commit(conn, "local/nope", "", 1) is None
