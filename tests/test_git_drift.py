from __future__ import annotations

import os
import shutil
import subprocess

import pytest

from virtudoc import gitstate
from virtudoc.indexer.chunker import Chunker
from virtudoc.indexer.indexer import (
    add_library,
    freshness_payload,
    index_library,
    load_source_state,
    refresh_if_stale,
    source_changed_since_index,
)

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not available")


def _git(repo, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
        cwd=repo,
        check=True,
        capture_output=True,
    )


def _head(repo) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


@pytest.fixture(autouse=True)
def _isolate_cache():
    gitstate.clear_cache()
    yield
    gitstate.clear_cache()


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "repo"
    path.mkdir()
    (path / "index.md").write_text("# Docs\n\nIntro body.\n", encoding="utf-8")
    _git(path, "init", "-q")
    _git(path, "add", ".")
    _git(path, "commit", "-qm", "init")
    return path


def _indexed(conn, source) -> str:
    lib_id = add_library(conn, source, "demo")
    index_library(conn, lib_id, Chunker())
    return lib_id


def test_index_records_head_commit(conn, repo):
    lib_id = _indexed(conn, repo)
    state = load_source_state(conn, lib_id)
    assert state is not None
    assert state.commit == _head(repo)
    assert state.dirty is False


def test_fresh_git_source_is_not_reindexed(conn, repo):
    lib_id = _indexed(conn, repo)
    assert refresh_if_stale(conn, lib_id, Chunker()) is None
    assert refresh_if_stale(conn, lib_id, Chunker()) is None


def test_new_commit_triggers_reindex(conn, repo):
    lib_id = _indexed(conn, repo)
    (repo / "extra.md").write_text("# Extra\n\nMore docs.\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "extra")

    stats = refresh_if_stale(conn, lib_id, Chunker())
    assert stats is not None and stats.changed == 1
    assert load_source_state(conn, lib_id).commit == _head(repo)
    assert refresh_if_stale(conn, lib_id, Chunker()) is None


def test_empty_commit_triggers_reindex(conn, repo):
    lib_id = _indexed(conn, repo)
    _git(repo, "commit", "--allow-empty", "-qm", "bump")

    assert refresh_if_stale(conn, lib_id, Chunker()) is not None
    assert load_source_state(conn, lib_id).commit == _head(repo)


def test_mtime_touch_does_not_trigger_reindex(conn, repo):
    lib_id = _indexed(conn, repo)
    target = repo / "index.md"
    original = target.stat()
    os.utime(target, ns=(original.st_atime_ns, original.st_mtime_ns + 10_000_000_000))

    assert refresh_if_stale(conn, lib_id, Chunker()) is None


def test_dirty_tree_triggers_reindex(conn, repo):
    lib_id = _indexed(conn, repo)
    (repo / "wip.md").write_text("# WIP\n\nWork in progress.\n", encoding="utf-8")

    stats = refresh_if_stale(conn, lib_id, Chunker())
    assert stats is not None and stats.changed == 1
    assert load_source_state(conn, lib_id).dirty is True
    assert refresh_if_stale(conn, lib_id, Chunker()) is None


def test_index_of_dirty_tree_is_fresh_again(conn, repo):
    (repo / "wip.md").write_text("# WIP\n\nWork in progress.\n", encoding="utf-8")
    lib_id = _indexed(conn, repo)
    assert load_source_state(conn, lib_id).dirty is True
    assert refresh_if_stale(conn, lib_id, Chunker()) is None


def test_non_git_source_keeps_walk_snapshot(conn, docs_dir):
    lib_id = _indexed(conn, docs_dir)
    assert load_source_state(conn, lib_id) is None
    assert source_changed_since_index(conn, lib_id) is False
    assert refresh_if_stale(conn, lib_id, Chunker()) is None

    (docs_dir / "late.md").write_text("# Late\n\nNew file.\n", encoding="utf-8")
    assert source_changed_since_index(conn, lib_id) is True
    stats = refresh_if_stale(conn, lib_id, Chunker())
    assert stats is not None and stats.changed == 1
    assert source_changed_since_index(conn, lib_id) is False


def test_git_unavailable_degrades_to_walk(conn, repo, monkeypatch):
    monkeypatch.setenv("PATH", "")
    assert gitstate.git_state(repo) is None

    lib_id = _indexed(conn, repo)
    assert load_source_state(conn, lib_id) is None
    assert refresh_if_stale(conn, lib_id, Chunker()) is None
    assert source_changed_since_index(conn, lib_id) is False


def test_query_signal_detects_new_commit(conn, repo):
    lib_id = _indexed(conn, repo)
    assert source_changed_since_index(conn, lib_id) is False

    (repo / "extra.md").write_text("# Extra\n\nMore docs.\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "extra")
    gitstate.clear_cache()

    assert source_changed_since_index(conn, lib_id) is True
    stats = refresh_if_stale(conn, lib_id, Chunker())
    assert stats is not None
    assert source_changed_since_index(conn, lib_id) is False


def test_query_signal_ignores_other_source_path(conn, repo, tmp_path):
    lib_id = _indexed(conn, repo)
    assert gitstate.cached_git_state(lib_id, repo) == (_head(repo), False)
    other = tmp_path / "other"
    other.mkdir()
    (other / "index.md").write_text("# Other\n", encoding="utf-8")
    _git(other, "init", "-q")
    _git(other, "add", ".")
    _git(other, "commit", "-qm", "init")

    assert gitstate.cached_git_state(lib_id, other) == (_head(other), False)


def test_cached_state_lives_for_the_ttl(repo, monkeypatch):
    calls: list = []
    real = gitstate.git_state

    def counting(source):
        calls.append(source)
        return real(source)

    clock = [1000.0]
    monkeypatch.setattr(gitstate, "git_state", counting)
    monkeypatch.setattr(gitstate.time, "monotonic", lambda: clock[0])

    first = gitstate.cached_git_state("local/demo", repo)
    assert first == (_head(repo), False)
    assert len(calls) == 1
    assert gitstate.cached_git_state("local/demo", repo) == first
    assert len(calls) == 1

    clock[0] += gitstate.CACHE_TTL - 1
    assert gitstate.cached_git_state("local/demo", repo) == first
    assert len(calls) == 1

    clock[0] += 1
    assert gitstate.cached_git_state("local/demo", repo) == first
    assert len(calls) == 2


def test_freshness_payload(conn, repo):
    lib_id = _indexed(conn, repo)
    payload = freshness_payload(conn, lib_id)
    assert payload["source_changed_since_index"] is False
    assert isinstance(payload["index_age_seconds"], int)
    assert payload["index_age_seconds"] >= 0


def test_freshness_payload_for_unknown_library(conn):
    assert freshness_payload(conn, "local/nope") == {
        "source_changed_since_index": False,
        "index_age_seconds": None,
    }
