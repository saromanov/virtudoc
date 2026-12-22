from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from ..coverage import rebuild_library_symbols
from ..db import (
    delete_document_chunks,
    delete_library_chunks_fts,
    insert_chunk,
    refresh_source_fingerprint,
    utc_now,
)
from ..gitstate import cached_git_state, forget_git_state, git_state, remember_git_state
from ..logging_setup import get_logger
from .chunker import Chunker
from .parsers import ParseError, parse_file
from .walker import WalkResult, walk_source

logger = get_logger("indexer")

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*(?:/[a-z0-9][a-z0-9._-]*)*$")

CHANNELS = ("release", "branch")

SOURCE_KINDS = ("repo", "site")


class LibraryExistsError(Exception):
    pass


class LibraryNotFoundError(Exception):
    pass


class IndexLockError(Exception):
    pass


@dataclass
class IndexStats:
    processed: int = 0
    changed: int = 0
    skipped: int = 0
    removed: int = 0
    errors: int = 0
    skipped_files: list[str] = field(default_factory=list)
    error: str | None = None

    def summary(self) -> str:
        return (
            f"processed: {self.processed}, reindexed: {self.changed}, "
            f"skipped: {self.skipped}, removed: {self.removed}, "
            f"errors: {self.errors}"
        )


def library_id(name: str) -> str:
    return f"local/{name}"


def variant_library_id(name: str, *, version: str | None = None, channel: str = "release") -> str:
    """Id of a non-canonical version/channel variant.

    The first release keeps the stable ``local/<name>`` id. Additional
    releases append the version (``local/<name>@2.0``) and working branches
    carry a ``branch`` suffix so they never shadow the canonical release.
    """
    if channel == "branch":
        suffix = f"{version}-branch" if version else "branch"
    else:
        suffix = version or "latest"
    return f"local/{name}@{suffix}"


_FAILURES_META_PREFIX = "index_failures:"


def _failure_key(lib_id: str) -> str:
    return f"{_FAILURES_META_PREFIX}{lib_id}"


def load_index_failures(conn: sqlite3.Connection, lib_id: str) -> set[str]:
    """Files whose last indexing attempt failed to read or parse."""
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (_failure_key(lib_id),)).fetchone()
    if row is None:
        return set()
    try:
        data = json.loads(row[0])
    except (TypeError, ValueError):
        return set()
    if not isinstance(data, list):
        return set()
    return {str(item) for item in data}


def _store_index_failures(conn: sqlite3.Connection, lib_id: str, failures: set[str]) -> None:
    key = _failure_key(lib_id)
    if failures:
        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
            (key, json.dumps(sorted(failures))),
        )
    else:
        conn.execute("DELETE FROM meta WHERE key = ?", (key,))


_WALK_META_PREFIX = "source_walk:"


def _walk_key(lib_id: str) -> str:
    return f"{_WALK_META_PREFIX}{lib_id}"


def _source_walk_key(lib_id: str, source: Path | None = None) -> str:
    if source is None:
        return _walk_key(lib_id)
    return f"{_WALK_META_PREFIX}{lib_id}|{source}"


def load_source_walk(
    conn: sqlite3.Connection, lib_id: str, source: Path | None = None
) -> dict | None:
    """Walk snapshot recorded at the start of the last indexing pass."""
    row = conn.execute(
        "SELECT value FROM meta WHERE key = ?", (_source_walk_key(lib_id, source),)
    ).fetchone()
    if row is None:
        return None
    try:
        data = json.loads(row[0])
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    try:
        return {
            "count": int(data["count"]),
            "max_mtime": float(data["max_mtime"]),
            "size_sum": int(data["size_sum"]),
        }
    except (KeyError, TypeError, ValueError):
        return None


def _store_source_walk(
    conn: sqlite3.Connection, lib_id: str, stats: dict, source: Path | None = None
) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
        (_source_walk_key(lib_id, source), json.dumps(stats)),
    )


def _walk_snapshot(walked: WalkResult) -> dict:
    return {
        "count": len(walked.files),
        "max_mtime": max((walked_file.mtime for walked_file in walked.files), default=0.0),
        "size_sum": sum(walked_file.size for walked_file in walked.files),
    }


@dataclass(frozen=True)
class SourceState:
    """Git state recorded at the end of the last indexing pass."""

    commit: str
    dirty: bool


def load_source_state(conn: sqlite3.Connection, lib_id: str) -> SourceState | None:
    """Git state recorded for a library, or None when none is stored."""
    row = conn.execute(
        "SELECT commit_hash, dirty FROM source_state WHERE library_id = ?", (lib_id,)
    ).fetchone()
    if row is None:
        return None
    return SourceState(commit=row["commit_hash"], dirty=bool(row["dirty"]))


def _store_source_state(conn: sqlite3.Connection, lib_id: str, source: Path) -> None:
    state = git_state(source)
    if state is None:
        conn.execute("DELETE FROM source_state WHERE library_id = ?", (lib_id,))
    else:
        commit, dirty = state
        conn.execute(
            "INSERT OR REPLACE INTO source_state (library_id, commit_hash, dirty, recorded_at)"
            " VALUES (?, ?, ?, ?)",
            (lib_id, commit, int(dirty), utc_now()),
        )
    remember_git_state(lib_id, source, state)


def _state_moved(current: tuple[str, bool], stored: SourceState) -> bool:
    commit, dirty = current
    return commit != stored.commit or (dirty and not stored.dirty)


def _source_state_key(lib_id: str, source: Path) -> str:
    return f"source_state:{lib_id}|{source}"


def _load_source_state_for(
    conn: sqlite3.Connection, lib_id: str, source: Path, rank: int
) -> SourceState | None:
    """Recorded git state of one source of a library."""
    if rank == 1:
        return load_source_state(conn, lib_id)
    row = conn.execute(
        "SELECT value FROM meta WHERE key = ?", (_source_state_key(lib_id, source),)
    ).fetchone()
    if row is None:
        return None
    try:
        data = json.loads(row[0])
        return SourceState(commit=str(data["commit"]), dirty=bool(data["dirty"]))
    except (KeyError, TypeError, ValueError):
        return None


def _git_cache_key(lib_id: str, source: Path, rank: int) -> str:
    return lib_id if rank == 1 else f"{lib_id}|{source}"


def source_commit(conn: sqlite3.Connection, lib_id: str, source: str, rank: int) -> str | None:
    """Commit recorded for one indexed source of a library, or None."""
    state = _load_source_state_for(conn, lib_id, Path(source), rank)
    return state.commit if state is not None else None


def _store_source_state_for(conn: sqlite3.Connection, lib_id: str, source: Path, rank: int) -> None:
    if rank == 1:
        _store_source_state(conn, lib_id, source)
        return
    state = git_state(source)
    key = _source_state_key(lib_id, source)
    if state is None:
        conn.execute("DELETE FROM meta WHERE key = ?", (key,))
    else:
        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
            (key, json.dumps({"commit": state[0], "dirty": state[1]})),
        )
    remember_git_state(_git_cache_key(lib_id, source, rank), source, state)


def _drop_source_state(conn: sqlite3.Connection, lib_id: str, source: Path) -> None:
    conn.execute("DELETE FROM meta WHERE key = ?", (_source_walk_key(lib_id, source),))
    conn.execute("DELETE FROM meta WHERE key = ?", (_source_state_key(lib_id, source),))


def _drop_secondary_meta(conn: sqlite3.Connection, lib_id: str) -> None:
    for prefix in (f"{_WALK_META_PREFIX}{lib_id}|", f"source_state:{lib_id}|"):
        conn.execute("DELETE FROM meta WHERE substr(key, 1, ?) = ?", (len(prefix), prefix))


def _forget_source_states(conn: sqlite3.Connection, lib_id: str) -> None:
    forget_git_state(lib_id)
    for row in conn.execute(
        "SELECT source_path FROM library_sources WHERE library_id = ?", (lib_id,)
    ):
        forget_git_state(f"{lib_id}|{row[0]}")


def _drop_document(conn: sqlite3.Connection, document_id: int) -> None:
    delete_document_chunks(conn, document_id)
    conn.execute("DELETE FROM documents WHERE id = ?", (document_id,))


def validate_name(name: str) -> None:
    if not _NAME_RE.fullmatch(name) or name.startswith("local/"):
        raise ValueError(
            f"invalid library name '{name}': use lowercase latin letters, "
            "digits, dots, hyphens and underscores; separate Go module path "
            "segments with slashes"
        )


def _family_rows(conn: sqlite3.Connection, name: str) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM libraries WHERE name = ? ORDER BY id", (name,)).fetchall()


def _library_sources(conn: sqlite3.Connection, lib_id: str) -> list[tuple[Path, int]]:
    """Primary source first, then secondary sources ordered by authority rank."""
    row = conn.execute(
        "SELECT source_path, source_type FROM libraries WHERE id = ?", (lib_id,)
    ).fetchone()
    if row is None:
        raise LibraryNotFoundError(f"library not found: {lib_id}")
    if row["source_type"] == "sqlite":
        return []
    sources = [(Path(row["source_path"]), 1)]
    for extra in conn.execute(
        "SELECT source_path, rank FROM library_sources WHERE library_id = ?"
        " ORDER BY rank, source_path",
        (lib_id,),
    ):
        sources.append((Path(extra["source_path"]), int(extra["rank"])))
    return sources


def _secondary_paths(conn: sqlite3.Connection, lib_id: str) -> list[Path]:
    return [
        Path(row[0])
        for row in conn.execute(
            "SELECT source_path FROM library_sources WHERE library_id = ?", (lib_id,)
        )
    ]


def _doc_key(source: Path | None, rel_path: str) -> str:
    """Document identity inside a library; absolute for secondary sources."""
    return rel_path if source is None else str(source / rel_path)


def _doc_owned_by(rel_path: str, source: Path | None, secondaries: list[Path]) -> bool:
    if source is not None:
        return rel_path.startswith(f"{source}/")
    return not any(rel_path.startswith(f"{other}/") for other in secondaries)


def _owned_document_keys(conn: sqlite3.Connection, lib_id: str, source: Path | None) -> set[str]:
    secondaries = _secondary_paths(conn, lib_id)
    rows = conn.execute("SELECT rel_path FROM documents WHERE library_id = ?", (lib_id,)).fetchall()
    return {row["rel_path"] for row in rows if _doc_owned_by(row["rel_path"], source, secondaries)}


def _target_library_id(
    conn: sqlite3.Connection,
    name: str,
    *,
    version: str | None,
    channel: str,
    replace: bool,
) -> str:
    """Pick the id for a release/version pair, keeping the canonical id stable."""
    # A working branch always owns a variant id: ``--replace`` must never
    # convert the canonical release into a branch.
    if channel != "release":
        return variant_library_id(name, version=version, channel=channel)
    base_id = library_id(name)
    base = conn.execute("SELECT * FROM libraries WHERE id = ?", (base_id,)).fetchone()
    if replace:
        return base_id
    if base is None:
        return base_id
    if version is not None and (base["version"] or None) != version:
        return variant_library_id(name, version=version)
    return base_id


def _write_library(
    conn: sqlite3.Connection,
    source: Path,
    name: str,
    *,
    version: str | None = None,
    description: str | None = None,
    replace: bool = False,
    channel: str = "release",
) -> str:
    validate_name(name)
    if channel not in CHANNELS:
        raise ValueError(f"invalid channel '{channel}': use 'release' or 'branch'")
    version = version.strip() if version and version.strip() else None
    source = Path(source).expanduser().resolve()
    if not source.is_dir():
        raise ValueError(f"source directory not found: {source}")

    duplicate = next(
        (
            row
            for row in _family_rows(conn, name)
            if (row["version"] or None) == version and row["channel"] == channel
        ),
        None,
    )
    if duplicate is not None and not replace:
        shown = duplicate["version"] or "unspecified"
        raise LibraryExistsError(
            f"library '{name}' ({channel}, version {shown}) already exists; "
            "use --replace to overwrite"
        )

    if duplicate is not None:
        # Replace the row that actually holds this version/channel, not the
        # canonical release: overwriting it would duplicate the variant.
        lib_id = duplicate["id"]
    else:
        lib_id = _target_library_id(
            conn,
            name,
            version=version,
            channel=channel,
            replace=replace,
        )
    row = conn.execute("SELECT id FROM libraries WHERE id = ?", (lib_id,)).fetchone()
    if row and not replace:
        raise LibraryExistsError(f"library '{lib_id}' already exists; use --replace to overwrite")
    now = utc_now()
    if row:
        conn.execute(
            """
            UPDATE libraries
            SET source_path = ?, description = ?, version = ?, channel = ?, updated_at = ?,
                source_type = 'files'
            WHERE id = ?
            """,
            (str(source), description, version, channel, now, lib_id),
        )
    else:
        conn.execute(
            """
            INSERT INTO libraries
                (id, name, source_path, description, version, channel, added_at, updated_at,
                 source_type)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'files')
            """,
            (lib_id, name, str(source), description, version, channel, now, now),
        )
    logger.info("registered library %s (%s, %s)", lib_id, channel, version or "unversioned")
    return lib_id


def add_library(
    conn: sqlite3.Connection,
    source: Path,
    name: str,
    *,
    version: str | None = None,
    description: str | None = None,
    replace: bool = False,
    channel: str = "release",
) -> str:
    lib_id = _write_library(
        conn,
        source,
        name,
        version=version,
        description=description,
        replace=replace,
        channel=channel,
    )
    conn.commit()
    return lib_id


def delete_library(conn: sqlite3.Connection, name: str) -> None:
    try:
        lib = get_library(conn, name)
    except LibraryNotFoundError:
        lib = conn.execute(
            "SELECT * FROM libraries WHERE id = ?",
            (name if name.startswith("local/") else library_id(name),),
        ).fetchone()
    if lib is None:
        return
    lib_id = lib["id"]
    # Notes belong to the logical library: removing one variant keeps them,
    # re-pointing the origin at a remaining variant. Only the last variant
    # takes the notes with it (via the notes.library_id foreign key).
    remaining = conn.execute(
        "SELECT id FROM libraries WHERE name = ? AND id <> ? ORDER BY id LIMIT 1",
        (lib["name"], lib_id),
    ).fetchone()
    if remaining is not None:
        conn.execute(
            "UPDATE notes SET library_id = ? WHERE library_id = ?", (remaining["id"], lib_id)
        )
        conn.execute(
            "UPDATE notes SET origin_library_id = ? WHERE origin_library_id = ?",
            (remaining["id"], lib_id),
        )
    conn.execute("DELETE FROM note_anchors WHERE library_id = ?", (lib_id,))
    conn.execute("DELETE FROM library_symbols WHERE library_id = ?", (lib_id,))
    delete_library_chunks_fts(conn, lib_id)
    _forget_source_states(conn, lib_id)
    conn.execute("DELETE FROM library_sources WHERE library_id = ?", (lib_id,))
    conn.execute("DELETE FROM libraries WHERE id = ?", (lib_id,))
    conn.execute("DELETE FROM meta WHERE key = ?", (_failure_key(lib_id),))
    conn.execute("DELETE FROM meta WHERE key = ?", (_walk_key(lib_id),))
    _drop_secondary_meta(conn, lib_id)
    conn.execute("DELETE FROM source_state WHERE library_id = ?", (lib_id,))
    forget_git_state(lib_id)
    conn.commit()
    logger.info("deleted library %s", lib_id)


def get_library(conn: sqlite3.Connection, name: str) -> sqlite3.Row:
    """Resolve a library by full id, canonical name, or a unique family name."""
    lib_id = name if name.startswith("local/") else library_id(name)
    row = conn.execute("SELECT * FROM libraries WHERE id = ?", (lib_id,)).fetchone()
    if row is not None:
        return row
    if not name.startswith("local/"):
        rows = _family_rows(conn, name)
        if len(rows) == 1:
            return rows[0]
        if len(rows) > 1:
            ids = ", ".join(row["id"] for row in rows)
            raise LibraryNotFoundError(
                f"library name '{name}' is ambiguous ({ids}); use the full library id"
            )
    raise LibraryNotFoundError(f"library not found: {lib_id}")


def list_libraries(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT l.id, l.name, l.source_path, l.description, l.version, l.channel,
               l.source_type, l.updated_at,
               (SELECT COUNT(*) FROM documents d WHERE d.library_id = l.id) AS doc_count,
               (SELECT COUNT(*) FROM chunks c WHERE c.library_id = l.id) AS chunk_count,
               (SELECT COUNT(*) FROM library_sources ls
                WHERE ls.library_id = l.id) AS secondary_source_count,
               (SELECT COALESCE(SUM(LENGTH(c.text)), 0) FROM chunks c
                WHERE c.library_id = l.id) AS index_bytes
        FROM libraries l ORDER BY l.id
        """
    ).fetchall()


def _begin_index(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as exc:
        raise IndexLockError(
            "failed to acquire the index lock: another indexing run may be in progress"
        ) from exc


def _index_source(
    conn: sqlite3.Connection,
    lib_id: str,
    source: Path,
    rank: int,
    secondaries: list[Path],
    chunker: Chunker,
    stats: IndexStats,
) -> tuple[set[str], set[str]]:
    walked: WalkResult = walk_source(source)
    _store_source_walk(conn, lib_id, _walk_snapshot(walked), None if rank == 1 else source)
    stats.skipped_files.extend(walked.skipped_large)
    for rel_path in walked.skipped_large:
        logger.warning("file over 5 MB, skipped: %s", rel_path)

    seen: set[str] = set()
    failures: set[str] = set()
    for walked_file in walked.files:
        stats.processed += 1
        key = _doc_key(None if rank == 1 else source, walked_file.rel_path)
        seen.add(key)
        doc_row = conn.execute(
            "SELECT id, content_hash FROM documents WHERE library_id = ? AND rel_path = ?",
            (lib_id, key),
        ).fetchone()
        try:
            content = walked_file.path.read_bytes()
        except OSError as exc:
            stats.errors += 1
            failures.add(key)
            logger.error("failed to read %s: %s", key, exc)
            if doc_row:
                _drop_document(conn, doc_row["id"])
            continue
        digest = hashlib.sha1(content).hexdigest()
        if doc_row and doc_row["content_hash"] == digest:
            stats.skipped += 1
            continue
        try:
            text = content.decode("utf-8", errors="replace")
            parsed = parse_file(walked_file.path, text)
            chunks = chunker.chunk(parsed)
        except (ParseError, ValueError, UnicodeError) as exc:
            stats.errors += 1
            failures.add(key)
            logger.error("parse error in %s: %s", key, exc)
            if doc_row:
                # Never keep serving the previous revision of a file that
                # no longer parses; the failure is reported by doctor.
                _drop_document(conn, doc_row["id"])
            continue
        if doc_row:
            delete_document_chunks(conn, doc_row["id"])
        now = utc_now()
        cur = conn.execute(
            """
            INSERT INTO documents
                (library_id, rel_path, title, content_hash, indexed_at, uid, source_type)
            VALUES (?, ?, ?, ?, ?, ?, 'files')
            ON CONFLICT (library_id, rel_path)
            DO UPDATE SET title = excluded.title, content_hash = excluded.content_hash,
                          indexed_at = excluded.indexed_at,
                          revision = documents.revision + 1, source_type = 'files'
            RETURNING id
            """,
            (lib_id, key, parsed.title, digest, now, uuid.uuid4().hex),
        )
        document_id = int(cur.fetchone()[0])
        for chunk in chunks:
            insert_chunk(
                conn,
                document_id=document_id,
                library_id=lib_id,
                heading_path=chunk.heading_path,
                ord_=chunk.ord,
                text=chunk.text,
                token_est=chunk.token_est,
                code_ratio=chunk.code_ratio,
                lang=chunk.lang,
                start_line=chunk.start_line,
                end_line=chunk.end_line,
            )
        stats.changed += 1
        logger.debug("indexed %s: %d chunks", key, len(chunks))

    stale = conn.execute(
        "SELECT id, rel_path FROM documents WHERE library_id = ?", (lib_id,)
    ).fetchall()
    for doc in stale:
        if doc["rel_path"] in seen:
            continue
        if not _doc_owned_by(doc["rel_path"], None if rank == 1 else source, secondaries):
            continue
        _drop_document(conn, doc["id"])
        stats.removed += 1
        logger.debug("removed from index: %s", doc["rel_path"])

    _store_source_state_for(conn, lib_id, source, rank)
    return seen, failures


def _index_library(
    conn: sqlite3.Connection,
    lib_id: str,
    chunker: Chunker,
) -> IndexStats:
    stats = IndexStats()
    owner = conn.execute("SELECT source_type FROM libraries WHERE id = ?", (lib_id,)).fetchone()
    if owner is None:
        raise LibraryNotFoundError(f"library not found: {lib_id}")
    if owner["source_type"] == "sqlite":
        from .. import sql_docs

        stats = sql_docs.reindex_sql_library(conn, lib_id, chunker)
        _store_index_failures(conn, lib_id, set(stats.skipped_files))
        return stats
    sources = _library_sources(conn, lib_id)
    secondaries = [source for source, rank in sources if rank != 1]
    seen: set[str] = set()
    failures: set[str] = set()
    for source, rank in sources:
        if not source.is_dir():
            if rank == 1:
                raise ValueError(f"source directory unavailable: {source}")
            stats.errors += 1
            logger.error("secondary source unavailable: %s", source)
            continue
        source_seen, source_failures = _index_source(
            conn, lib_id, source, rank, secondaries, chunker, stats
        )
        seen |= source_seen
        failures |= source_failures

    failures &= seen
    _store_index_failures(conn, lib_id, failures)
    rebuild_library_symbols(conn, lib_id)
    refresh_source_fingerprint(conn, lib_id)
    conn.execute("UPDATE libraries SET updated_at = ? WHERE id = ?", (utc_now(), lib_id))
    return stats


def index_library(
    conn: sqlite3.Connection,
    lib_id: str,
    chunker: Chunker,
) -> IndexStats:
    _begin_index(conn)
    try:
        stats = _index_library(conn, lib_id, chunker)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return stats


def add_and_index_library(
    conn: sqlite3.Connection,
    source: Path,
    name: str,
    *,
    chunker: Chunker,
    version: str | None = None,
    description: str | None = None,
    replace: bool = False,
    channel: str = "release",
) -> tuple[str, IndexStats]:
    _begin_index(conn)
    try:
        lib_id = _write_library(
            conn,
            source,
            name,
            version=version,
            description=description,
            replace=replace,
            channel=channel,
        )
        stats = _index_library(conn, lib_id, chunker)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return lib_id, stats


def add_library_source(
    conn: sqlite3.Connection,
    lib_id: str,
    source: Path,
    chunker: Chunker,
    *,
    rank: int = 2,
    kind: str | None = None,
) -> IndexStats:
    """Register an additional documentation source and index the library again."""
    row = conn.execute("SELECT source_path FROM libraries WHERE id = ?", (lib_id,)).fetchone()
    if row is None:
        raise LibraryNotFoundError(f"library not found: {lib_id}")
    if rank < 2:
        raise ValueError("secondary source rank must be 2 or greater; rank 1 is the primary source")
    if kind is not None and kind not in SOURCE_KINDS:
        raise ValueError(f"invalid source kind '{kind}': use 'repo' or 'site'")
    source = Path(source).expanduser().resolve()
    if not source.is_dir():
        raise ValueError(f"source directory not found: {source}")
    if source == Path(row["source_path"]):
        raise ValueError(f"source is already the primary source: {source}")
    _begin_index(conn)
    try:
        conn.execute(
            """
            INSERT INTO library_sources (library_id, source_path, rank, kind)
            VALUES (?, ?, ?, ?)
            ON CONFLICT (library_id, source_path)
            DO UPDATE SET rank = excluded.rank, kind = excluded.kind
            """,
            (lib_id, str(source), rank, kind),
        )
        stats = _index_library(conn, lib_id, chunker)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return stats


def remove_library_source(conn: sqlite3.Connection, lib_id: str, source: Path) -> bool:
    """Unregister a secondary source and drop every document indexed from it."""
    row = conn.execute("SELECT source_path FROM libraries WHERE id = ?", (lib_id,)).fetchone()
    if row is None:
        raise LibraryNotFoundError(f"library not found: {lib_id}")
    source = Path(source).expanduser().resolve()
    registered = conn.execute(
        "SELECT 1 FROM library_sources WHERE library_id = ? AND source_path = ?",
        (lib_id, str(source)),
    ).fetchone()
    if registered is None:
        return False
    _begin_index(conn)
    try:
        prefix = f"{source}/"
        documents = conn.execute(
            "SELECT id, rel_path FROM documents WHERE library_id = ?", (lib_id,)
        ).fetchall()
        for doc in documents:
            if doc["rel_path"].startswith(prefix):
                _drop_document(conn, doc["id"])
        conn.execute(
            "DELETE FROM library_sources WHERE library_id = ? AND source_path = ?",
            (lib_id, str(source)),
        )
        failures = {key for key in load_index_failures(conn, lib_id) if not key.startswith(prefix)}
        _store_index_failures(conn, lib_id, failures)
        _drop_source_state(conn, lib_id, source)
        forget_git_state(f"{lib_id}|{source}")
        rebuild_library_symbols(conn, lib_id)
        refresh_source_fingerprint(conn, lib_id)
        conn.execute("UPDATE libraries SET updated_at = ? WHERE id = ?", (utc_now(), lib_id))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return True


def _clear_library_index(conn: sqlite3.Connection, lib_id: str) -> None:
    delete_library_chunks_fts(conn, lib_id)
    conn.execute("DELETE FROM documents WHERE library_id = ?", (lib_id,))
    conn.execute("DELETE FROM library_symbols WHERE library_id = ?", (lib_id,))


def clear_library_index(conn: sqlite3.Connection, lib_id: str) -> None:
    """Drop every indexed document of a library, keeping registration and notes."""
    _clear_library_index(conn, lib_id)
    conn.execute("DELETE FROM meta WHERE key = ?", (_walk_key(lib_id),))
    _drop_secondary_meta(conn, lib_id)
    conn.execute("DELETE FROM source_state WHERE library_id = ?", (lib_id,))
    _forget_source_states(conn, lib_id)
    refresh_source_fingerprint(conn, lib_id)
    conn.commit()


def reindex_library(
    conn: sqlite3.Connection,
    lib_id: str,
    chunker: Chunker,
) -> IndexStats:
    """Full rebuild: re-chunk every document, applying current chunk.* settings."""
    row = conn.execute("SELECT id, source_type FROM libraries WHERE id = ?", (lib_id,)).fetchone()
    if row is None:
        raise LibraryNotFoundError(f"library not found: {lib_id}")
    _begin_index(conn)
    try:
        if row["source_type"] != "sqlite":
            _clear_library_index(conn, lib_id)
        stats = _index_library(conn, lib_id, chunker)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return stats


def _walk_changed(
    conn: sqlite3.Connection,
    lib_id: str,
    walked: WalkResult,
    *,
    source: Path | None = None,
) -> bool:
    """True when the current walk differs from the last indexing pass."""
    stored_walk = load_source_walk(conn, lib_id, source)
    if stored_walk is not None:
        return _walk_snapshot(walked) != stored_walk
    indexed_at = conn.execute(
        "SELECT updated_at FROM libraries WHERE id = ?", (lib_id,)
    ).fetchone()[0]
    try:
        indexed_ts = datetime.fromisoformat(indexed_at).timestamp()
    except (TypeError, ValueError):
        indexed_ts = 0.0
    walked_keys = {_doc_key(source, walked_file.rel_path) for walked_file in walked.files}
    failed_now = load_index_failures(conn, lib_id) & walked_keys
    document_count = len(_owned_document_keys(conn, lib_id, source))
    if len(walked.files) != document_count + len(failed_now):
        return True
    latest = max((f.path.stat().st_mtime for f in walked.files if f.path.exists()), default=0.0)
    return latest > indexed_ts


def _source_moved(
    conn: sqlite3.Connection,
    lib_id: str,
    source: Path,
    rank: int,
    *,
    cached: bool,
) -> bool:
    """True when one source moved since the state recorded by the last pass."""
    cache_key = _git_cache_key(lib_id, source, rank)
    current = cached_git_state(cache_key, source) if cached else git_state(source)
    stored = _load_source_state_for(conn, lib_id, source, rank)
    if current is not None and stored is not None:
        if not cached:
            remember_git_state(cache_key, source, current)
        return _state_moved(current, stored)
    walked: WalkResult = walk_source(source)
    return _walk_changed(conn, lib_id, walked, source=None if rank == 1 else source)


def refresh_if_stale(
    conn: sqlite3.Connection,
    lib_id: str,
    chunker: Chunker,
) -> IndexStats | None:
    """Reindex the library when any of its sources changed since the last pass.

    A git-backed source is compared by HEAD commit and dirty flag against the
    state recorded at the end of the last pass: a new commit or a tree that
    went dirty triggers a reindex, an untouched checkout never does. Any other
    source falls back to the walk snapshot of the last pass — file count,
    newest mtime and total size. Comparing with that snapshot instead of the
    end-of-pass ``updated_at`` keeps an edit made while a pass was running
    visible to the next check. No network. Returns None when the index is
    fresh or the lock is held by another process — a serving server must not
    fail on this.
    """
    row = conn.execute(
        "SELECT source_path, source_type FROM libraries WHERE id = ?", (lib_id,)
    ).fetchone()
    if row is None:
        return None
    if row["source_type"] == "sqlite":
        return None
    if not Path(row["source_path"]).is_dir():
        return None
    for source, rank in _library_sources(conn, lib_id):
        if not source.is_dir():
            continue
        if _source_moved(conn, lib_id, source, rank, cached=False):
            return _safe_index(conn, lib_id, chunker)
    return None


def source_changed_since_index(conn: sqlite3.Connection, lib_id: str) -> bool:
    """Read-only drift check used by the query path of ``get-library-docs``.

    Uses the cached git state when the source is a git checkout, so a burst of
    tool calls spawns at most one git pair per ``CACHE_TTL`` seconds. A source
    without git falls back to the same walk comparison as
    :func:`refresh_if_stale`.
    """
    row = conn.execute(
        "SELECT source_path, source_type FROM libraries WHERE id = ?", (lib_id,)
    ).fetchone()
    if row is None:
        return False
    if row["source_type"] == "sqlite":
        return False
    if not Path(row["source_path"]).is_dir():
        return True
    for source, rank in _library_sources(conn, lib_id):
        if not source.is_dir():
            continue
        if _source_moved(conn, lib_id, source, rank, cached=True):
            return True
    return False


def freshness_payload(conn: sqlite3.Connection, lib_id: str) -> dict[str, object]:
    """Drift flags served with every ``get-library-docs`` response.

    ``source_changed_since_index`` says whether the source moved after the last
    indexing pass; ``index_age_seconds`` is the age of the index, or None when
    the stored timestamp is unreadable.
    """
    changed = source_changed_since_index(conn, lib_id)
    age: int | None = None
    row = conn.execute("SELECT updated_at FROM libraries WHERE id = ?", (lib_id,)).fetchone()
    if row is not None:
        try:
            indexed = datetime.fromisoformat(row["updated_at"])
            age = max(0, int((datetime.now(UTC) - indexed).total_seconds()))
        except (TypeError, ValueError):
            age = None
    return {"source_changed_since_index": changed, "index_age_seconds": age}


def _safe_index(conn: sqlite3.Connection, lib_id: str, chunker: Chunker) -> IndexStats | None:
    try:
        return index_library(conn, lib_id, chunker)
    except IndexLockError:
        logger.debug("stale refresh skipped for %s: index lock held", lib_id)
        return None


def update_all(conn: sqlite3.Connection, chunker: Chunker) -> dict[str, IndexStats]:
    results: dict[str, IndexStats] = {}
    rows = conn.execute("SELECT id FROM libraries ORDER BY id").fetchall()
    for row in rows:
        try:
            results[row["id"]] = index_library(conn, row["id"], chunker)
        except (LibraryNotFoundError, IndexLockError, ValueError) as exc:
            logger.error("failed to update %s: %s", row["id"], exc)
            results[row["id"]] = IndexStats(errors=1, error=str(exc))
    return results
