from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import sqlite3
import tarfile
import tempfile
import time
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from . import __version__
from .config import Config, data_dir
from .db import open_db, utc_now
from .indexer.walker import walk_source

BUNDLE_SCHEMA = "virtudoc-bundle"
BUNDLE_FORMAT = 1
MANIFEST_MEMBER = "bundle.json"
DB_MEMBER = "index.db"
SOURCES_MEMBER = "sources"
LARGE_SOURCES_BYTES = 1024**3


class BundleError(RuntimeError):
    pass


@dataclass
class BundleExport:
    """Outcome of packing an index bundle."""

    path: Path
    libraries: int
    db_bytes: int
    bundle_bytes: int
    include_sources: bool = False
    source_libraries: int = 0
    source_files: int = 0
    source_bytes: int = 0
    preview: list[str] = field(default_factory=list)
    missing_sources: list[tuple[str, str]] = field(default_factory=list)


@dataclass
class BundleImport:
    """Outcome of installing an index bundle."""

    path: Path
    version: str
    libraries: int
    backup: Path | None = None
    sources_installed: int = 0
    sources_root: Path | None = None
    missing_sources: list[tuple[str, str]] = field(default_factory=list)
    version_warning: str | None = None


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _safe_name(library_id: str) -> str:
    return library_id.replace("/", "__").replace("\\", "__")


def _snapshot_db(source: Path, target: Path) -> None:
    """Copy a live database through the SQLite backup API into a plain file."""
    src = sqlite3.connect(str(source))
    try:
        dst = sqlite3.connect(str(target))
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


def _library_rows(conn: sqlite3.Connection) -> list[dict[str, object]]:
    rows = conn.execute(
        """
        SELECT l.id, l.name, l.version, l.channel, l.source_path, l.description,
               l.source_type,
               (SELECT COUNT(*) FROM documents d WHERE d.library_id = l.id) AS doc_count,
               (SELECT COUNT(*) FROM chunks c WHERE c.library_id = l.id) AS chunk_count
        FROM libraries l ORDER BY l.id
        """
    ).fetchall()
    return [dict(row) for row in rows]


def _pack_sources(
    tar: tarfile.TarFile | None, source: Path, member: str, result: BundleExport
) -> tuple[int, int]:
    files, total = 0, 0
    for doc in walk_source(source).files:
        arcname = f"{member}/{doc.rel_path}"
        if tar is None:
            result.preview.append(arcname)
        else:
            tar.add(doc.path, arcname=arcname, recursive=False)
        files += 1
        total += doc.size
    return files, total


def _write_manifest(tar: tarfile.TarFile, manifest: dict[str, object]) -> None:
    payload = json.dumps(manifest, indent=2, ensure_ascii=False).encode("utf-8")
    info = tarfile.TarInfo(MANIFEST_MEMBER)
    info.size = len(payload)
    info.mtime = int(time.time())
    tar.addfile(info, io.BytesIO(payload))


def export_bundle(
    cfg: Config, bundle: Path, *, include_sources: bool = False, dry_run: bool = False
) -> BundleExport:
    """Pack the index database and, optionally, library sources into a tarball."""
    db_path = cfg.db_path
    if not db_path.is_file():
        raise BundleError(f"index database not found: {db_path}")
    bundle = Path(bundle).expanduser()
    if not dry_run:
        bundle.parent.mkdir(parents=True, exist_ok=True)
    result = BundleExport(
        path=bundle, libraries=0, db_bytes=0, bundle_bytes=0, include_sources=include_sources
    )
    with tempfile.TemporaryDirectory(prefix="virtudoc-bundle-") as tmp:
        snapshot = Path(tmp) / DB_MEMBER
        _snapshot_db(db_path, snapshot)
        conn = open_db(snapshot)
        try:
            libraries = _library_rows(conn)
            linked = conn.execute(
                "SELECT library_id AS id, source_path, rank, kind FROM library_sources "
                "ORDER BY library_id, rank, source_path"
            ).fetchall()
        finally:
            conn.close()
        db_bytes = snapshot.stat().st_size
        db_sha = _sha256(snapshot)
        sources: list[dict[str, object]] = []
        secondary: list[dict[str, object]] = []
        with nullcontext() if dry_run else tarfile.open(bundle, "w:gz") as tar:
            if tar is not None:
                tar.add(str(snapshot), arcname=DB_MEMBER)
            if include_sources:
                for number, library in enumerate([*libraries, *map(dict, linked)]):
                    if library.get("source_type") == "sqlite":
                        continue
                    lib_id = str(library["id"])
                    source = Path(str(library["source_path"]))
                    if not source.is_dir():
                        result.missing_sources.append((lib_id, str(source)))
                        continue
                    member = f"{SOURCES_MEMBER}/{_safe_name(lib_id)}"
                    if "rank" in library:
                        member = f"linked/{number}"
                    files, total = _pack_sources(tar, source, member, result)
                    entry = {
                        "library": lib_id,
                        "path": member,
                        "source_path": str(source),
                        "files": files,
                        "bytes": total,
                    }
                    if "rank" in library:
                        secondary.append(
                            {**entry, "rank": library["rank"], "kind": library["kind"]}
                        )
                    else:
                        sources.append(entry)
                        result.source_libraries += 1
                    result.source_files += files
                    result.source_bytes += total
            manifest = {
                "schema": BUNDLE_SCHEMA,
                "format_version": BUNDLE_FORMAT,
                "version": __version__,
                "created_at": utc_now(),
                "database": {"name": DB_MEMBER, "sha256": db_sha, "bytes": db_bytes},
                "libraries": libraries,
                "sources": sources,
                # Older readers must never install a secondary over the primary.
                "linked_sources": secondary,
            }
            if tar is not None:
                _write_manifest(tar, manifest)
    result.libraries = len(libraries)
    result.db_bytes = db_bytes
    result.bundle_bytes = 0 if dry_run else bundle.stat().st_size
    return result


def _validate_member(member: tarfile.TarInfo) -> None:
    name = PurePosixPath(member.name)
    if name.is_absolute() or ".." in name.parts:
        raise BundleError(f"unsafe path in bundle: {member.name}")
    if member.isdir():
        return
    if not member.isfile():
        raise BundleError(f"unsupported entry in bundle: {member.name}")


def _extract(bundle: Path, root: Path) -> None:
    try:
        with tarfile.open(bundle, "r:gz") as tar:
            members = tar.getmembers()
            for member in members:
                _validate_member(member)
            for member in members:
                if not member.isfile():
                    continue
                target = _safe_member(root, member.name)
                target.parent.mkdir(parents=True, exist_ok=True)
                source = tar.extractfile(member)
                if source is None:
                    continue
                with open(target, "wb") as fh:
                    shutil.copyfileobj(source, fh)
    except tarfile.TarError as exc:
        raise BundleError(f"cannot read bundle {bundle}: {exc}") from exc


def _safe_member(root: Path, name: str) -> Path:
    base = root.resolve()
    target = (base / name).resolve()
    if target != base and base not in target.parents:
        raise BundleError(f"unsafe path in bundle: {name}")
    return target


def _load_manifest(root: Path) -> dict[str, object]:
    path = root / MANIFEST_MEMBER
    if not path.is_file():
        raise BundleError(f"bundle manifest not found: {MANIFEST_MEMBER}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BundleError(f"cannot parse {MANIFEST_MEMBER}: {exc}") from exc
    if not isinstance(data, dict):
        raise BundleError(f"{MANIFEST_MEMBER} must contain an object")
    if data.get("schema") != BUNDLE_SCHEMA:
        raise BundleError(f"not a virtudoc index bundle: schema {data.get('schema')!r}")
    return data


def _check_integrity(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("PRAGMA query_only=ON")
        row = conn.execute("PRAGMA integrity_check").fetchone()
    finally:
        conn.close()
    if row is None or row[0] != "ok":
        detail = row[0] if row else "no result"
        raise BundleError(f"bundled index failed integrity check: {detail}")


def _major(version: str) -> int | None:
    head = version.split(".", 1)[0]
    return int(head) if head.isdigit() else None


def _version_warning(bundle_version: str) -> str | None:
    bundle_major = _major(bundle_version)
    current_major = _major(__version__)
    if bundle_major is None or current_major is None:
        return None
    if bundle_major > current_major:
        return (
            f"bundle was written by virtudoc {bundle_version}, newer than {__version__}; continuing"
        )
    return None


def _install_db(dest: Path, bundled: Path, timestamp: str) -> Path | None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    backup = None
    if dest.is_file():
        backup = dest.with_name(f"{dest.name}.bak-{timestamp}")
        try:
            _snapshot_db(dest, backup)
        except sqlite3.Error:
            shutil.copy2(dest, backup)
    staging = dest.with_name(f"{dest.name}.importing")
    shutil.copy2(bundled, staging)
    for suffix in ("-wal", "-shm"):
        stale = dest.with_name(dest.name + suffix)
        if stale.exists():
            stale.unlink()
    os.replace(staging, dest)
    return backup


def _relocate_secondary(conn: sqlite3.Connection, lib: str, old: str, dest: Path) -> None:
    updated = conn.execute(
        "UPDATE library_sources SET source_path = ? WHERE library_id = ? AND source_path = ?",
        (str(dest), lib, old),
    )
    if not updated.rowcount:
        raise BundleError(f"unregistered source for {lib}: {old}")
    # Secondary documents and their anchors use absolute keys. Keep the
    # stored hashes, line ranges and note review dates intact during relocation.
    prefix = old.rstrip("/\\") + ("\\" if "\\" in old else "/")
    for table in ("documents", "note_anchors"):
        conn.execute(
            f"UPDATE {table} SET rel_path = ? || substr(rel_path, ?) "
            "WHERE library_id = ? AND substr(rel_path, 1, ?) = ?",
            (str(dest) + os.sep, len(prefix) + 1, lib, len(prefix), prefix),
        )


def _install_sources(
    conn: sqlite3.Connection,
    root: Path,
    entries: list,
    sources_root: Path,
    linked: list,
) -> int:
    installed = set()
    for number, entry in enumerate([*entries, *linked]):
        if not isinstance(entry, dict):
            raise BundleError("invalid source entry")
        library_id = str(entry.get("library") or "")
        member = str(entry.get("path") or "")
        if not library_id or not member:
            raise BundleError("missing source library or path")
        source = _safe_member(root, member)
        if not source.is_dir() and entry.get("files"):
            raise BundleError(f"source files missing: {member}")
        secondary = number >= len(entries)
        if secondary and not entry.get("source_path"):
            raise BundleError(f"missing linked source path: {member}")
        name = f"linked-{number}" if secondary else _safe_name(library_id)
        dest = _safe_member(sources_root, name)
        if dest == sources_root.resolve():
            raise BundleError(f"invalid source destination: {name}")
        # A previous import may contain files removed from the new snapshot.
        if dest.exists():
            dest = Path(tempfile.mkdtemp(prefix=f"{name}-", dir=sources_root))
        if source.is_dir():
            shutil.copytree(source, dest, dirs_exist_ok=True)
        else:
            dest.mkdir(parents=True, exist_ok=True)
        if secondary:
            _relocate_secondary(conn, library_id, str(entry["source_path"]), dest)
        else:
            conn.execute(
                "UPDATE libraries SET source_path = ? WHERE id = ?", (str(dest), library_id)
            )
        installed.add(library_id)
    if linked:
        conn.execute(
            "UPDATE chunk_topics SET rel_path = (SELECT d.rel_path FROM chunks c "
            "JOIN documents d ON c.document_id = d.id WHERE c.id = chunk_topics.rowid)"
        )
    conn.commit()
    return len(installed)


def _missing_sources(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    missing = []
    for row in conn.execute(
        "SELECT id, source_path FROM libraries WHERE source_type <> 'sqlite' UNION ALL "
        "SELECT library_id, source_path FROM library_sources ORDER BY id"
    ):
        source = Path(row["source_path"])
        if not source.is_dir():
            missing.append((row["id"], str(source)))
    return missing


def import_bundle(cfg: Config, bundle: Path, *, sources_root: Path | None = None) -> BundleImport:
    """Verify a bundle, replace the local index and restore what it carries."""
    bundle = Path(bundle).expanduser()
    if not bundle.is_file():
        raise BundleError(f"bundle not found: {bundle}")
    with tempfile.TemporaryDirectory(prefix="virtudoc-import-") as tmp:
        root = Path(tmp)
        _extract(bundle, root)
        manifest = _load_manifest(root)
        version = str(manifest.get("version") or "unknown")
        database = manifest.get("database")
        if not isinstance(database, dict):
            raise BundleError(f"{MANIFEST_MEMBER} has no database entry")
        db_name = str(database.get("name") or DB_MEMBER)
        bundled_db = _safe_member(root, db_name)
        if not bundled_db.is_file():
            raise BundleError(f"bundled index not found: {db_name}")
        expected = database.get("sha256")
        if not expected:
            raise BundleError(f"{MANIFEST_MEMBER} has no database checksum")
        actual = _sha256(bundled_db)
        if actual != expected:
            raise BundleError(
                f"checksum mismatch for the bundled index: "
                f"expected {str(expected)[:12]}, got {actual[:12]}"
            )
        _check_integrity(bundled_db)
        timestamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
        target_root = (
            Path(sources_root).expanduser().resolve()
            if sources_root is not None
            else data_dir() / "sources"
        )
        entries = manifest.get("sources") or []
        if not isinstance(entries, list):
            raise BundleError("invalid sources in manifest")
        linked = manifest.get("linked_sources", [])
        if not isinstance(linked, list):
            raise BundleError("invalid linked_sources in manifest")
        conn = open_db(bundled_db)
        try:
            installed = _install_sources(conn, root, entries, target_root, linked)
            libraries = conn.execute("SELECT COUNT(*) FROM libraries").fetchone()[0]
            missing = _missing_sources(conn)
        finally:
            conn.close()
        backup = _install_db(cfg.db_path, bundled_db, timestamp)
    return BundleImport(
        path=bundle,
        version=version,
        libraries=int(libraries),
        backup=backup,
        sources_installed=installed,
        sources_root=target_root,
        missing_sources=missing,
        version_warning=_version_warning(version),
    )
