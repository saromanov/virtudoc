"""Working-tree state of git-backed documentation sources."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

GIT_TIMEOUT = 2

CACHE_TTL = 30.0

_cache: dict[str, tuple[tuple[str, bool] | None, float, str]] = {}


def _git(source: Path, *args: str) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(source), *args],
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout


def git_state(source: Path) -> tuple[str, bool] | None:
    """HEAD commit and dirty flag of ``source``, or None outside a git checkout.

    Two subprocesses bounded by ``GIT_TIMEOUT``. ``rev-parse HEAD`` is cheap;
    ``status --porcelain`` stats the whole work tree, so its cost grows with
    the repository size and the timeout is the upper bound. The
    ``--no-optional-locks`` flag keeps the status call from rewriting the git
    index, so the check stays read-only. Any failure — missing git, not a
    repository, timeout — returns None and the caller falls back to the walk
    snapshot.
    """
    head = _git(source, "rev-parse", "HEAD")
    if head is None:
        return None
    commit = head.strip()
    if not commit:
        return None
    status = _git(source, "status", "--porcelain")
    if status is None:
        return None
    return commit, bool(status.strip())


def cached_git_state(library_id: str, source: Path) -> tuple[str, bool] | None:
    """``git_state`` behind a per-library cache with a ``CACHE_TTL`` lifetime.

    Many ``get-library-docs`` calls in a row must not spawn git each time. The
    cache entry remembers the source path, so a library id re-registered at a
    different location is treated as a miss.
    """
    key = str(source)
    now = time.monotonic()
    entry = _cache.get(library_id)
    if entry is not None and entry[2] == key and now - entry[1] < CACHE_TTL:
        return entry[0]
    state = git_state(source)
    _cache[library_id] = (state, now, key)
    return state


def remember_git_state(library_id: str, source: Path, state: tuple[str, bool] | None) -> None:
    """Seed the cache with a state another caller just observed."""
    _cache[library_id] = (state, time.monotonic(), str(source))


def forget_git_state(library_id: str) -> None:
    """Drop the cached state of a library."""
    _cache.pop(library_id, None)


def clear_cache() -> None:
    """Drop every cached state; tests use it to isolate library ids."""
    _cache.clear()
