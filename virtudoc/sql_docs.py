from __future__ import annotations

import hashlib
import sqlite3
import uuid
from dataclasses import dataclass

from .coverage import rebuild_library_symbols
from .db import (
    delete_document_chunks,
    insert_chunk,
    refresh_source_fingerprint,
    utc_now,
)
from .indexer.indexer import (
    CHANNELS,
    IndexLockError,
    IndexStats,
    LibraryNotFoundError,
    _family_rows,
    _target_library_id,
    validate_name,
)
from .indexer.indexer import (
    library_id as canonical_library_id,
)
from .indexer.parsers import ParseError, parse_markdown

SQL_SOURCE_TYPE = "sqlite"
SQL_SOURCE_PATH = "sqlite://"
MARKDOWN_EXTENSIONS = {".md", ".markdown"}


class DocumentRevisionError(Exception):
    def __init__(self, current_revision: int | None, expected_revision: int | None = None) -> None:
        self.current_revision = current_revision
        if expected_revision is None:
            message = f"revision conflict: current revision is {current_revision}"
        else:
            message = (
                f"revision conflict: expected {expected_revision}, "
                f"current revision is {current_revision}"
            )
        super().__init__(message)


class DocumentTooLargeError(Exception):
    pass


class LibrarySourceTypeError(Exception):
    pass


class DocumentNotFoundError(Exception):
    pass


class DocumentPathError(Exception):
    pass


@dataclass
class DocumentWriteResult:
    library_id: str
    path: str
    document_id: int
    revision: int
    status: str

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.document_id,
            "library_id": self.library_id,
            "path": self.path,
            "revision": self.revision,
            "status": self.status,
        }


@dataclass
class DocumentDeleteResult:
    library_id: str
    path: str
    status: str

    def to_dict(self) -> dict[str, object]:
        return {
            "library_id": self.library_id,
            "path": self.path,
            "status": self.status,
        }


def _source_type(row: sqlite3.Row) -> str:
    return row["source_type"] if "source_type" in row.keys() else "files"


def _validate_path(path: str) -> str:
    if not isinstance(path, str) or not path:
        raise DocumentPathError("document path must be a non-empty relative POSIX path")
    if "\\" in path:
        raise DocumentPathError(f"invalid document path '{path}': use POSIX separators")
    if path.startswith("/"):
        raise DocumentPathError(f"invalid document path '{path}': must be relative")
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise DocumentPathError(
            f"invalid document path '{path}': empty, '.' and '..' segments are not allowed"
        )
    suffix = "." + parts[-1].rsplit(".", 1)[-1].lower() if "." in parts[-1] else ""
    if suffix not in MARKDOWN_EXTENSIONS:
        raise DocumentPathError(
            f"invalid document path '{path}': expected one of "
            f"{', '.join(sorted(MARKDOWN_EXTENSIONS))}"
        )
    return "/".join(parts)


def validate_document_path(path: str) -> str:
    return _validate_path(path)


def ensure_sql_library(
    conn: sqlite3.Connection,
    name: str,
    version: str | None = None,
    channel: str = "release",
) -> str:
    validate_name(name)
    if channel not in CHANNELS:
        raise ValueError(f"invalid channel '{channel}': use 'release' or 'branch'")
    version = version.strip() if version and version.strip() else None
    duplicate = next(
        (
            row
            for row in _family_rows(conn, name)
            if (row["version"] or None) == version and row["channel"] == channel
        ),
        None,
    )
    if duplicate is not None:
        if _source_type(duplicate) != SQL_SOURCE_TYPE:
            raise LibrarySourceTypeError(
                f"library '{name}' is file-backed; cannot store SQL documents in it"
            )
        return duplicate["id"]
    lib_id = _target_library_id(conn, name, version=version, channel=channel, replace=False)
    existing = conn.execute("SELECT id FROM libraries WHERE id = ?", (lib_id,)).fetchone()
    if existing is not None:
        raise ValueError(f"library '{lib_id}' already exists")
    now = utc_now()
    conn.execute(
        """
        INSERT INTO libraries
            (id, name, source_path, description, version, channel, added_at, updated_at,
             source_type)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (lib_id, name, SQL_SOURCE_PATH, None, version, channel, now, now, SQL_SOURCE_TYPE),
    )
    return lib_id


def _resolve_existing_library(
    conn: sqlite3.Connection,
    *,
    name: str | None = None,
    version: str | None = None,
    library_id: str | None = None,
    channel: str = "release",
) -> sqlite3.Row:
    if library_id is not None:
        row = conn.execute("SELECT * FROM libraries WHERE id = ?", (library_id,)).fetchone()
        if row is None:
            raise LibraryNotFoundError(f"library not found: {library_id}")
        if _source_type(row) != SQL_SOURCE_TYPE:
            raise LibrarySourceTypeError(
                f"library '{library_id}' is file-backed, not sqlite-backed"
            )
        return row
    if name is None:
        raise ValueError("name or library_id is required")
    version = version.strip() if version and version.strip() else None
    rows = _family_rows(conn, name)
    candidates = [
        row for row in rows if (row["version"] or None) == version and row["channel"] == channel
    ]
    chosen: sqlite3.Row | None = None
    if candidates:
        canonical = [row for row in candidates if row["id"] == canonical_library_id(name)]
        if canonical:
            chosen = canonical[0]
        elif len(candidates) == 1:
            chosen = candidates[0]
        else:
            ids = ", ".join(row["id"] for row in candidates)
            raise LibraryNotFoundError(
                f"library name '{name}' is ambiguous ({ids}); use the full library id"
            )
    elif version is None and rows:
        if len(rows) == 1:
            chosen = rows[0]
        else:
            canonical = [row for row in rows if row["id"] == canonical_library_id(name)]
            if canonical:
                chosen = canonical[0]
    if chosen is None:
        shown = version if version is not None else "unspecified"
        raise LibraryNotFoundError(f"library not found: {name} ({shown})")
    if _source_type(chosen) != SQL_SOURCE_TYPE:
        raise LibrarySourceTypeError(f"library '{chosen['id']}' is file-backed, not sqlite-backed")
    return chosen


def _begin_write(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as exc:
        raise IndexLockError(
            "failed to acquire the index lock: another indexing run may be in progress"
        ) from exc


def _insert_document_chunks(
    conn: sqlite3.Connection,
    lib_id: str,
    document_id: int,
    chunks: list,
) -> None:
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


def _touch_library(conn: sqlite3.Connection, lib_id: str) -> None:
    rebuild_library_symbols(conn, lib_id)
    refresh_source_fingerprint(conn, lib_id)
    conn.execute("UPDATE libraries SET updated_at = ? WHERE id = ?", (utc_now(), lib_id))


def upsert_document(
    conn: sqlite3.Connection,
    *,
    chunker,
    path: str,
    markdown: str,
    name: str | None = None,
    version: str | None = None,
    library_id: str | None = None,
    expected_revision: int | None = None,
    max_bytes: int | None = None,
    channel: str = "release",
    expect_new: bool = False,
) -> DocumentWriteResult:
    if (name is None) == (library_id is None):
        raise ValueError("exactly one of name or library_id is required")
    rel_path = _validate_path(path)
    if not isinstance(markdown, str):
        raise ValueError("markdown must be a string")
    if max_bytes is not None and len(markdown.encode("utf-8")) > max_bytes:
        raise DocumentTooLargeError(f"document '{rel_path}' exceeds the limit of {max_bytes} bytes")
    _begin_write(conn)
    try:
        if library_id is not None:
            lib = _resolve_existing_library(conn, library_id=library_id)
            lib_id = lib["id"]
        else:
            lib_id = ensure_sql_library(conn, name, version=version, channel=channel)
        doc_row = conn.execute(
            """
            SELECT id, content_hash, revision
            FROM documents WHERE library_id = ? AND rel_path = ?
            """,
            (lib_id, rel_path),
        ).fetchone()
        current_revision = int(doc_row["revision"]) if doc_row is not None else None
        if expect_new and doc_row is not None:
            raise DocumentRevisionError(current_revision)
        if expected_revision is not None and current_revision != expected_revision:
            raise DocumentRevisionError(current_revision, expected_revision)
        digest = hashlib.sha256(markdown.encode("utf-8")).hexdigest()
        if doc_row is not None and doc_row["content_hash"] == digest:
            conn.rollback()
            return DocumentWriteResult(
                library_id=lib_id,
                path=rel_path,
                document_id=int(doc_row["id"]),
                revision=int(doc_row["revision"]),
                status="unchanged",
            )
        parsed = parse_markdown(markdown)
        chunks = chunker.chunk(parsed)
        now = utc_now()
        if doc_row is not None:
            document_id = int(doc_row["id"])
            delete_document_chunks(conn, document_id)
            conn.execute(
                """
                UPDATE documents
                SET title = ?, content_hash = ?, indexed_at = ?, revision = revision + 1,
                    source_text = ?, source_type = ?
                WHERE id = ?
                """,
                (parsed.title, digest, now, markdown, SQL_SOURCE_TYPE, document_id),
            )
            revision = int(doc_row["revision"]) + 1
            status = "updated"
        else:
            cur = conn.execute(
                """
                INSERT INTO documents
                    (library_id, rel_path, title, content_hash, indexed_at, revision,
                     source_text, source_type, uid)
                VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?)
                RETURNING id
                """,
                (
                    lib_id,
                    rel_path,
                    parsed.title,
                    digest,
                    now,
                    markdown,
                    SQL_SOURCE_TYPE,
                    uuid.uuid4().hex,
                ),
            )
            document_id = int(cur.fetchone()[0])
            revision = 1
            status = "created"
        _insert_document_chunks(conn, lib_id, document_id, chunks)
        _touch_library(conn, lib_id)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return DocumentWriteResult(
        library_id=lib_id,
        path=rel_path,
        document_id=document_id,
        revision=revision,
        status=status,
    )


put_document = upsert_document


def delete_document(
    conn: sqlite3.Connection,
    *,
    name: str | None = None,
    version: str | None = None,
    library_id: str | None = None,
    path: str,
    expected_revision: int | None = None,
    channel: str = "release",
) -> DocumentDeleteResult:
    if (name is None) == (library_id is None):
        raise ValueError("exactly one of name or library_id is required")
    lib = _resolve_existing_library(
        conn, name=name, version=version, library_id=library_id, channel=channel
    )
    lib_id = lib["id"]
    rel_path = _validate_path(path)
    _begin_write(conn)
    try:
        doc_row = conn.execute(
            "SELECT id, revision FROM documents WHERE library_id = ? AND rel_path = ?",
            (lib_id, rel_path),
        ).fetchone()
        if doc_row is None:
            conn.rollback()
            return DocumentDeleteResult(library_id=lib_id, path=rel_path, status="missing")
        if expected_revision is not None and int(doc_row["revision"]) != expected_revision:
            raise DocumentRevisionError(int(doc_row["revision"]), expected_revision)
        document_id = int(doc_row["id"])
        delete_document_chunks(conn, document_id)
        conn.execute("DELETE FROM documents WHERE id = ?", (document_id,))
        _touch_library(conn, lib_id)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return DocumentDeleteResult(library_id=lib_id, path=rel_path, status="deleted")


def reindex_sql_library(conn: sqlite3.Connection, library_id: str, chunker) -> IndexStats:
    stats = IndexStats()
    rows = conn.execute(
        """
        SELECT id, rel_path, title, source_text
        FROM documents WHERE library_id = ? AND source_type = ?
        ORDER BY id
        """,
        (library_id, SQL_SOURCE_TYPE),
    ).fetchall()
    for row in rows:
        document_id = int(row["id"])
        source_text = row["source_text"]
        if source_text is None:
            delete_document_chunks(conn, document_id)
            stats.errors += 1
            stats.skipped_files.append(row["rel_path"])
            continue
        try:
            parsed = parse_markdown(source_text)
            chunks = chunker.chunk(parsed)
        except (ParseError, ValueError, UnicodeError):
            delete_document_chunks(conn, document_id)
            stats.errors += 1
            stats.skipped_files.append(row["rel_path"])
            continue
        delete_document_chunks(conn, document_id)
        conn.execute(
            "UPDATE documents SET title = ?, indexed_at = ? WHERE id = ?",
            (parsed.title, utc_now(), document_id),
        )
        _insert_document_chunks(conn, library_id, document_id, chunks)
        stats.processed += 1
        stats.changed += 1
    _touch_library(conn, library_id)
    return stats


def set_document_revision(conn: sqlite3.Connection, document_id: int, revision: int) -> bool:
    cur = conn.execute("UPDATE documents SET revision = ? WHERE id = ?", (revision, document_id))
    return cur.rowcount > 0
