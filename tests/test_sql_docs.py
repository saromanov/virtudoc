from __future__ import annotations

import io
import json
import sqlite3
import tarfile
import uuid

import pytest

from virtudoc import sql_docs
from virtudoc.cli import main
from virtudoc.config import DATA_DIR_ENV, Config
from virtudoc.db import open_db
from virtudoc.indexer.chunker import Chunker
from virtudoc.indexer.indexer import (
    IndexLockError,
    LibraryNotFoundError,
    add_library,
    index_library,
    load_index_failures,
    refresh_if_stale,
    reindex_library,
    source_changed_since_index,
)
from virtudoc.search.engine import search
from virtudoc.sql_docs import (
    DocumentPathError,
    DocumentRevisionError,
    DocumentTooLargeError,
    LibrarySourceTypeError,
    delete_document,
    ensure_sql_library,
    reindex_sql_library,
    upsert_document,
)


def _doc(conn, lib_id, path="guide.md"):
    return conn.execute(
        "SELECT id, revision, content_hash, source_text, source_type, uid FROM documents "
        "WHERE library_id = ? AND rel_path = ?",
        (lib_id, path),
    ).fetchone()


def test_upsert_create_update_unchanged(conn):
    chunker = Chunker()
    markdown = "# Guide\n\nПервая версия про zebrafox.\n"
    created = upsert_document(
        conn, chunker=chunker, name="demo", path="guide.md", markdown=markdown
    )
    assert created.status == "created"
    assert created.revision == 1
    assert created.library_id == "local/demo"
    assert created.path == "guide.md"
    data = created.to_dict()
    assert set(data) == {"id", "library_id", "path", "revision", "status"}
    assert "markdown" not in data
    row = _doc(conn, created.library_id)
    assert row["source_text"] == markdown
    assert row["source_type"] == "sqlite"
    assert row["uid"] == uuid.UUID(row["uid"]).hex
    uid = row["uid"]

    same = upsert_document(conn, chunker=chunker, name="demo", path="guide.md", markdown=markdown)
    assert same.status == "unchanged"
    assert same.revision == 1
    assert same.document_id == created.document_id

    updated_md = "# Guide\n\nВторая версия про quokkaword.\n"
    updated = upsert_document(
        conn, chunker=chunker, name="demo", path="guide.md", markdown=updated_md
    )
    assert updated.status == "updated"
    assert updated.revision == 2
    assert updated.document_id == created.document_id
    row = _doc(conn, created.library_id)
    assert row["uid"] == uid
    assert row["revision"] == 2
    assert row["source_text"] == updated_md
    assert search(conn, "quokkaword").snippets
    assert not search(conn, "zebrafox").snippets

    lib = conn.execute(
        "SELECT source_path, source_type, source_fingerprint FROM libraries"
    ).fetchone()
    assert lib["source_path"] == "sqlite://"
    assert lib["source_type"] == "sqlite"
    assert lib["source_fingerprint"]


def test_delete_removes_fts_matches_and_uid_changes_on_recreate(conn):
    chunker = Chunker()
    markdown = "# Guide\n\nУникальный wombatmarker текст.\n"
    created = upsert_document(
        conn, chunker=chunker, name="demo", path="guide.md", markdown=markdown
    )
    first_uid = _doc(conn, created.library_id)["uid"]
    assert search(conn, "wombatmarker").snippets
    deleted = delete_document(conn, name="demo", path="guide.md")
    assert deleted.status == "deleted"
    assert deleted.to_dict() == {
        "library_id": "local/demo",
        "path": "guide.md",
        "status": "deleted",
    }
    assert _doc(conn, created.library_id) is None
    assert not search(conn, "wombatmarker").snippets
    missing = delete_document(conn, name="demo", path="guide.md")
    assert missing.status == "missing"
    recreated = upsert_document(
        conn, chunker=chunker, name="demo", path="guide.md", markdown=markdown
    )
    assert recreated.status == "created"
    assert recreated.revision == 1
    assert _doc(conn, recreated.library_id)["uid"] != first_uid


def test_expected_revision_conflicts(conn):
    chunker = Chunker()
    markdown = "# Guide\n\nТекст narwhaltoken.\n"
    with pytest.raises(DocumentRevisionError) as excinfo:
        upsert_document(
            conn,
            chunker=chunker,
            name="demo",
            path="guide.md",
            markdown=markdown,
            expected_revision=0,
        )
    assert excinfo.value.current_revision is None
    created = upsert_document(
        conn,
        chunker=chunker,
        name="demo",
        path="guide.md",
        markdown=markdown,
        expected_revision=None,
    )
    assert created.status == "created"
    with pytest.raises(DocumentRevisionError) as excinfo:
        upsert_document(
            conn,
            chunker=chunker,
            name="demo",
            path="guide.md",
            markdown=markdown,
            expected_revision=7,
        )
    assert excinfo.value.current_revision == 1
    unchanged = upsert_document(
        conn,
        chunker=chunker,
        name="demo",
        path="guide.md",
        markdown=markdown,
        expected_revision=1,
    )
    assert unchanged.status == "unchanged"
    assert unchanged.revision == 1
    updated = upsert_document(
        conn,
        chunker=chunker,
        name="demo",
        path="guide.md",
        markdown="# Guide\n\nНовый текст capybaraword.\n",
        expected_revision=1,
    )
    assert updated.status == "updated"
    assert updated.revision == 2
    with pytest.raises(DocumentRevisionError) as excinfo:
        delete_document(conn, name="demo", path="guide.md", expected_revision=1)
    assert excinfo.value.current_revision == 2
    deleted = delete_document(conn, name="demo", path="guide.md", expected_revision=2)
    assert deleted.status == "deleted"


def test_concurrent_connection_conflict_and_lock(conn, tmp_path):
    db_path = conn.execute("PRAGMA database_list").fetchone()[2]
    other = open_db(db_path)
    try:
        chunker = Chunker()
        upsert_document(
            conn,
            chunker=chunker,
            name="demo",
            path="guide.md",
            markdown="# Guide\n\nВерсия один.\n",
        )
        moved = upsert_document(
            other,
            chunker=chunker,
            name="demo",
            path="guide.md",
            markdown="# Guide\n\nВерсия два.\n",
            expected_revision=1,
        )
        assert moved.revision == 2
        with pytest.raises(DocumentRevisionError) as excinfo:
            upsert_document(
                conn,
                chunker=chunker,
                name="demo",
                path="guide.md",
                markdown="# Guide\n\nВерсия три.\n",
                expected_revision=1,
            )
        assert excinfo.value.current_revision == 2
        conn.execute("BEGIN IMMEDIATE")
        other.execute("PRAGMA busy_timeout=0")
        with pytest.raises(IndexLockError):
            upsert_document(
                other,
                chunker=chunker,
                name="demo",
                path="guide.md",
                markdown="# Guide\n\nВерсия четыре.\n",
            )
        conn.rollback()
    finally:
        other.close()


def test_rollback_keeps_previous_revision_searchable(conn, monkeypatch):
    chunker = Chunker(target_tokens=50, max_tokens=200, overlap_tokens=0)
    old_markdown = "# Guide\n\n## Old\n\nСтарый narwhalold текст.\n"
    created = upsert_document(
        conn, chunker=chunker, name="demo", path="guide.md", markdown=old_markdown
    )
    before = _doc(conn, created.library_id)
    new_markdown = (
        "# Guide\n\n## A\n\nПервая часть, достаточно длинная для отдельного чанка.\n\n"
        "## B\n\nВторая часть с quokkanew маркером.\n"
    )
    real_insert = sql_docs.insert_chunk
    calls = {"count": 0}

    def flaky(*args, **kwargs):
        calls["count"] += 1
        if calls["count"] == 2:
            raise RuntimeError("boom")
        return real_insert(*args, **kwargs)

    monkeypatch.setattr(sql_docs, "insert_chunk", flaky)
    with pytest.raises(RuntimeError, match="boom"):
        upsert_document(conn, chunker=chunker, name="demo", path="guide.md", markdown=new_markdown)
    assert calls["count"] == 2
    after = _doc(conn, created.library_id)
    assert after["content_hash"] == before["content_hash"]
    assert after["source_text"] == old_markdown
    assert after["revision"] == 1
    assert search(conn, "narwhalold").snippets
    assert not search(conn, "quokkanew").snippets


def test_version_isolation_and_file_library_rejected(conn, docs_dir):
    chunker = Chunker()
    lib_a = ensure_sql_library(conn, "proto", version="2.1.0")
    conn.commit()
    lib_b = ensure_sql_library(conn, "proto", version="2.0.0")
    conn.commit()
    assert lib_a == "local/proto"
    assert lib_b == "local/proto@2.0.0"
    r1 = upsert_document(
        conn,
        chunker=chunker,
        name="proto",
        version="2.1.0",
        path="a.md",
        markdown="# A\n\nalphaflight один.\n",
    )
    r2 = upsert_document(
        conn,
        chunker=chunker,
        name="proto",
        version="2.0.0",
        path="a.md",
        markdown="# A\n\nbetaflight два.\n",
    )
    assert r1.library_id == lib_a
    assert r2.library_id == lib_b
    upsert_document(
        conn,
        chunker=chunker,
        name="proto",
        version="2.1.0",
        path="a.md",
        markdown="# A\n\ngammaflight три.\n",
    )
    assert search(conn, "gammaflight", library_id=lib_a).snippets
    assert not search(conn, "gammaflight", library_id=lib_b).snippets
    assert search(conn, "betaflight", library_id=lib_b).snippets
    assert not search(conn, "betaflight", library_id=lib_a).snippets

    file_lib = add_library(conn, docs_dir, "filedemo", version="1.0")
    with pytest.raises(LibrarySourceTypeError):
        upsert_document(
            conn,
            chunker=chunker,
            name="filedemo",
            version="1.0",
            path="x.md",
            markdown="# X\n\nText.\n",
        )
    with pytest.raises(LibrarySourceTypeError):
        delete_document(conn, name="filedemo", version="1.0", path="guide.md")
    with pytest.raises(LibraryNotFoundError):
        upsert_document(
            conn,
            chunker=chunker,
            library_id="local/missing",
            path="x.md",
            markdown="# X\n\nText.\n",
        )
    assert file_lib == "local/filedemo"


def test_path_validation_and_size_limit(conn):
    chunker = Chunker()
    bad_paths = [
        "/abs.md",
        "a\\b.md",
        "../a.md",
        "a/../b.md",
        "a/./b.md",
        "a//b.md",
        "a/b.txt",
        "a/b",
        "",
    ]
    for path in bad_paths:
        with pytest.raises(DocumentPathError):
            upsert_document(
                conn, chunker=chunker, name="demo", path=path, markdown="# X\n\nText.\n"
            )
    upper = upsert_document(
        conn, chunker=chunker, name="demo", path="Dir/Guide.MD", markdown="# X\n\nText.\n"
    )
    assert upper.path == "Dir/Guide.MD"
    markdown = "# X\n\n" + ("я" * 30) + "\n"
    with pytest.raises(DocumentTooLargeError):
        upsert_document(
            conn,
            chunker=chunker,
            name="demo",
            path="big.md",
            markdown=markdown,
            max_bytes=len(markdown.encode("utf-8")) - 1,
        )
    assert _doc(conn, "local/demo", "big.md") is None


def test_restart_and_reindex_preserve_source(conn, tmp_path):
    db_path = conn.execute("PRAGMA database_list").fetchone()[2]
    chunker = Chunker()
    markdown = "# Guide\n\n## Section\n\nПереживает перезапуск и reindex xyzzyword.\n"
    created = upsert_document(
        conn, chunker=chunker, name="demo", path="guide.md", markdown=markdown
    )
    before = _doc(conn, created.library_id)
    conn.execute("DELETE FROM chunks WHERE library_id = ?", (created.library_id,))
    conn.commit()
    assert not search(conn, "xyzzyword").snippets
    stats = reindex_library(conn, created.library_id, chunker)
    assert stats.changed >= 1
    assert stats.errors == 0
    after = _doc(conn, created.library_id)
    assert after["uid"] == before["uid"]
    assert after["revision"] == before["revision"]
    assert after["source_text"] == markdown
    assert search(conn, "xyzzyword").snippets

    conn.close()
    reopened = open_db(db_path)
    try:
        assert search(reopened, "xyzzyword").snippets
        assert refresh_if_stale(reopened, created.library_id, chunker) is None
        assert source_changed_since_index(reopened, created.library_id) is False
    finally:
        reopened.close()


def test_reindex_sql_library_handles_missing_source_text(conn):
    chunker = Chunker()
    created = upsert_document(
        conn, chunker=chunker, name="demo", path="guide.md", markdown="# A\n\nalpha.\n"
    )
    assert search(conn, "alpha").snippets
    conn.execute("UPDATE documents SET source_text = NULL WHERE id = ?", (created.document_id,))
    conn.commit()
    stats = index_library(conn, created.library_id, chunker)
    assert stats.errors == 1
    assert stats.processed == 0
    assert stats.skipped_files == ["guide.md"]
    assert not search(conn, "alpha").snippets
    assert load_index_failures(conn, created.library_id) == {"guide.md"}
    assert reindex_sql_library(conn, created.library_id, chunker).errors == 1


def test_cli_doc_put_delete_json(home, monkeypatch, capsys):
    markdown = "# CLI Guide\n\n## Section\n\nCLI тело документа platypuscli.\n"
    monkeypatch.setattr("sys.stdin", io.StringIO(markdown))
    assert main(["doc", "put", "--name", "cli", "--path", "guide.md", "--version", "1.0"]) == 0
    out = capsys.readouterr().out.strip()
    payload = json.loads(out)
    assert payload == {
        "id": payload["id"],
        "library_id": "local/cli",
        "path": "guide.md",
        "revision": 1,
        "status": "created",
    }
    assert "platypuscli" not in out
    assert "markdown" not in payload

    monkeypatch.setattr("sys.stdin", io.StringIO("# CLI Guide\n\n## Section\n\nCLI v2 body.\n"))
    assert (
        main(
            [
                "doc",
                "upsert",
                "--name",
                "cli",
                "--path",
                "guide.md",
                "--version",
                "1.0",
                "--expected-revision",
                "1",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out.strip())
    assert payload["status"] == "updated"
    assert payload["revision"] == 2

    monkeypatch.setattr("sys.stdin", io.StringIO("body"))
    assert (
        main(
            [
                "doc",
                "put",
                "--name",
                "cli",
                "--path",
                "guide.md",
                "--version",
                "1.0",
                "--expected-revision",
                "1",
            ]
        )
        == 1
    )
    assert "error:" in capsys.readouterr().err

    assert (
        main(
            [
                "doc",
                "delete",
                "--name",
                "cli",
                "--path",
                "guide.md",
                "--version",
                "1.0",
                "--expected-revision",
                "2",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out.strip())
    assert payload == {"library_id": "local/cli", "path": "guide.md", "status": "deleted"}
    assert main(["doc", "remove", "--name", "cli", "--path", "guide.md", "--version", "1.0"]) == 0
    payload = json.loads(capsys.readouterr().out.strip())
    assert payload["status"] == "missing"


def test_cli_export_import_sqlite_roundtrip(home, tmp_path, monkeypatch, capsys):
    markdown_v1 = "# Guide\n\nИсходный текст firstvariant.\n"
    monkeypatch.setattr("sys.stdin", io.StringIO(markdown_v1))
    assert main(["doc", "put", "--name", "sqldemo", "--path", "guide.md", "--version", "1.0"]) == 0
    capsys.readouterr()
    markdown_v2 = "# Guide\n\n## New\n\nОбновлённый текст secondvariant.\n"
    monkeypatch.setattr("sys.stdin", io.StringIO(markdown_v2))
    assert main(["doc", "put", "--name", "sqldemo", "--path", "guide.md", "--version", "1.0"]) == 0
    capsys.readouterr()
    setup = tmp_path / "libraries.toml"
    assert main(["export", str(setup)]) == 0
    capsys.readouterr()
    text = setup.read_text(encoding="utf-8")
    assert 'source_type = "sqlite"' in text
    assert "secondvariant" in text
    assert "revision = 2" in text

    assert main(["remove", "sqldemo", "--yes"]) == 0
    capsys.readouterr()
    assert main(["import", str(setup)]) == 0
    out = capsys.readouterr().out
    assert "imported: 1, failed: 0" in out
    with open_db(Config().db_path) as conn:
        lib = conn.execute("SELECT source_type, source_path FROM libraries").fetchone()
        assert lib["source_type"] == "sqlite"
        assert lib["source_path"] == "sqlite://"
        row = conn.execute(
            "SELECT source_text, revision FROM documents WHERE rel_path = 'guide.md'"
        ).fetchone()
        assert row["source_text"] == markdown_v2
        assert row["revision"] == 2
        assert search(conn, "secondvariant").snippets
        assert not search(conn, "firstvariant").snippets
    assert main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "sqlite-backed source" in out
    assert "source directory missing" not in out


def test_cli_bundle_roundtrip_sqlite(home, tmp_path, monkeypatch, capsys, blocked_network):
    markdown = "# Bundle Guide\n\nТекст bundleword из базы.\n"
    monkeypatch.setattr("sys.stdin", io.StringIO(markdown))
    assert (
        main(["doc", "put", "--name", "sqlbundle", "--path", "docs/guide.md", "--version", "1.0"])
        == 0
    )
    capsys.readouterr()
    bundle = tmp_path / "bundle.tar.gz"
    assert main(["export", "--with-index", str(bundle), "--include-sources"]) == 0
    out = capsys.readouterr().out
    assert "exported index bundle" in out
    assert "libraries: 1" in out
    assert "source unavailable" not in out

    other = tmp_path / "machine-b"
    monkeypatch.setenv(DATA_DIR_ENV, str(other))
    assert main(["import", "--from-bundle", str(bundle)]) == 0
    captured = capsys.readouterr()
    assert "imported index bundle" in captured.out
    assert "source unavailable" not in captured.err
    assert "missing" not in captured.out.lower()
    with open_db(Config().db_path) as conn:
        lib = conn.execute("SELECT source_type FROM libraries").fetchone()
        assert lib["source_type"] == "sqlite"
        row = conn.execute("SELECT source_text, revision FROM documents").fetchone()
        assert row["source_text"] == markdown
        assert row["revision"] == 1
        assert search(conn, "bundleword").snippets
    assert main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "sqlite-backed source" in out
    assert "source directory missing" not in out


def test_doctor_on_sqlite_library(home, monkeypatch, capsys):
    markdown = "# Doctor Guide\n\nТекст для доктора.\n"
    monkeypatch.setattr("sys.stdin", io.StringIO(markdown))
    assert main(["doc", "put", "--name", "doclib", "--path", "guide.md", "--version", "1.0"]) == 0
    capsys.readouterr()
    assert main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "sqlite-backed source, 1 documents" in out
    assert "source directory missing" not in out
    assert "git state not applicable" in out


def test_import_sqlite_invalid_document_leaves_no_library(home, tmp_path, capsys):
    setup = tmp_path / "setup.toml"
    setup.write_text(
        "[[libraries]]\n"
        'name = "partial"\n'
        'version = "1.0"\n'
        'source_type = "sqlite"\n'
        "documents = [\n"
        '    { path = "good.md", markdown = "# Good\\n\\nText.\\n", revision = 1 },\n'
        '    { path = "../bad.txt", markdown = "# Bad\\n", revision = 1 },\n'
        "]\n",
        encoding="utf-8",
    )
    assert main(["import", str(setup)]) == 1
    captured = capsys.readouterr()
    assert "imported: 0, failed: 1" in captured.out
    assert "error:" in captured.err
    with open_db(Config().db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM libraries").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 0


def test_doctor_warns_sqlite_documents_failed_to_index(home, monkeypatch, capsys):
    markdown = "# Doctor Guide\n\nТекст для доктора.\n"
    monkeypatch.setattr("sys.stdin", io.StringIO(markdown))
    assert main(["doc", "put", "--name", "doclib", "--path", "guide.md", "--version", "1.0"]) == 0
    capsys.readouterr()
    with open_db(Config().db_path) as conn:
        conn.execute("UPDATE documents SET source_text = NULL")
        conn.commit()
    assert main(["update", "--name", "doclib"]) == 1
    capsys.readouterr()
    assert main(["doctor"]) == 1
    out = capsys.readouterr().out
    assert "documents failed to index: guide.md" in out


def test_export_bundle_migrates_old_snapshot(home, tmp_path, capsys):
    home.mkdir(parents=True, exist_ok=True)
    old_path = home / "index.db"
    old = sqlite3.connect(old_path)
    old.executescript(
        """
        CREATE TABLE libraries (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            source_path TEXT NOT NULL,
            description TEXT,
            version TEXT,
            added_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE documents (
            id INTEGER PRIMARY KEY,
            library_id TEXT NOT NULL REFERENCES libraries(id) ON DELETE CASCADE,
            rel_path TEXT NOT NULL,
            title TEXT,
            content_hash TEXT NOT NULL,
            indexed_at TEXT NOT NULL,
            UNIQUE (library_id, rel_path)
        );
        CREATE TABLE chunks (
            id INTEGER PRIMARY KEY,
            document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
            library_id TEXT NOT NULL,
            heading_path TEXT NOT NULL DEFAULT '',
            ord INTEGER NOT NULL,
            text TEXT NOT NULL,
            token_est INTEGER NOT NULL,
            code_ratio REAL NOT NULL DEFAULT 0
        );
        """
    )
    old.execute("PRAGMA user_version=1")
    old.execute(
        "INSERT INTO libraries (id, name, source_path, added_at, updated_at) "
        "VALUES ('local/old', 'old', '/tmp', 't', 't')"
    )
    old.commit()
    old.close()
    bundle = tmp_path / "old.tar.gz"
    assert main(["export", "--with-index", str(bundle)]) == 0
    with tarfile.open(bundle) as tar:
        manifest_member = tar.extractfile("bundle.json")
        assert manifest_member is not None
        manifest = json.loads(manifest_member.read().decode("utf-8"))
    assert manifest["libraries"][0]["source_type"] == "files"
    live = sqlite3.connect(old_path)
    try:
        columns = {row[1] for row in live.execute("PRAGMA table_info(libraries)")}
    finally:
        live.close()
    assert "source_type" not in columns
