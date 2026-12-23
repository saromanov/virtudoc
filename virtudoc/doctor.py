from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from .config import Config, data_dir
from .coverage import IdentifierChecker
from .fetcher import PIN_FILE, read_pinned_branch
from .gitstate import git_state
from .indexer.indexer import load_index_failures
from .leaks import scan_index
from .notes import check_note_evidence, note_statuses
from .tokens import estimate_tokens
from .versions import dependency_status, extract_dep_spec, extract_dep_version, version_status

GIT_TIMEOUT = 10


@dataclass
class CheckResult:
    problems: int = 0
    note_warnings: int = 0
    lines: list[str] = field(default_factory=list)

    def ok(self, line: str) -> None:
        self.lines.append(f"  ok   {line}")

    def warn(self, line: str) -> None:
        """A real error: changes the exit code even without --strict."""
        self.problems += 1
        self.lines.append(f"  WARN {line}")

    def warning(self, line: str) -> None:
        """A finding that only --strict turns into a non-zero exit code."""
        self.note_warnings += 1
        self.lines.append(f"  WARN {line}")

    def info(self, line: str) -> None:
        self.lines.append(f"       {line}")


def _warn_unstable_source(result: CheckResult, lib_id: str, source: Path) -> None:
    """Flag git checkouts whose content can flap between indexing runs."""
    if shutil.which("git") is None or not (source / ".git").exists():
        return

    def git(*args: str) -> str | None:
        try:
            proc = subprocess.run(
                ["git", "-C", str(source), *args],
                capture_output=True,
                text=True,
                timeout=GIT_TIMEOUT,
                env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
            )
        except (OSError, subprocess.TimeoutExpired):
            # Doctor must never hang on a network filesystem or a prompt.
            return None
        return proc.stdout.strip() if proc.returncode == 0 else None

    branch = git("symbolic-ref", "--short", "-q", "HEAD")
    pinned = read_pinned_branch(source)
    if branch is None:
        if git("rev-parse", "--is-inside-work-tree") == "true":
            result.warn(f"{lib_id}: source is a git checkout in detached HEAD state")
        return
    if pinned and branch != pinned:
        result.warn(
            f"{lib_id}: fetch cache pinned to branch '{pinned}' but the checkout "
            f"is on '{branch}' — serve resets it locally before serving"
        )
    default = git("symbolic-ref", "--short", "-q", "refs/remotes/origin/HEAD")
    if default and not (pinned and branch == pinned):
        default_name = default.removeprefix("origin/")
        if branch != default_name:
            result.warn(
                f"{lib_id}: source on branch '{branch}' (default '{default_name}') — "
                f"the index follows this checkout; "
                f"'virtudoc fetch --branch {default_name}' gives a stable team baseline"
            )
    if git("status", "--porcelain", "--", ".", f":(exclude){PIN_FILE}"):
        result.warn(
            f"{lib_id}: source has uncommitted changes — indexed docs may include work in progress"
        )


def drift_entries(conn: sqlite3.Connection, libraries: list[sqlite3.Row]) -> list[dict[str, str]]:
    """Compare each library's recorded git state with the current checkout.

    One ``git_state`` call per library, bounded by its timeout. ``unknown``
    marks a source without git, where the walk snapshot does the freshness
    check instead.
    """
    stored = {
        row["library_id"]: row
        for row in conn.execute("SELECT library_id, commit_hash, dirty FROM source_state")
    }
    entries: list[dict[str, str]] = []
    for lib in libraries:
        if "source_type" in lib.keys() and lib["source_type"] == "sqlite":
            entries.append({"library": lib["id"], "state": "sqlite"})
            continue
        current = git_state(Path(lib["source_path"]))
        recorded = stored.get(lib["id"])
        if current is None:
            state = "unknown"
        elif recorded is None or current[0] != recorded["commit_hash"]:
            state = "moved"
        elif current[1] and not recorded["dirty"]:
            state = "dirty"
        else:
            state = "clean"
        entries.append({"library": lib["id"], "state": state})
    return entries


def _report_drift(
    result: CheckResult, conn: sqlite3.Connection, libraries: list[sqlite3.Row]
) -> None:
    result.info("drift:")
    for entry in drift_entries(conn, libraries):
        state = entry["state"]
        if state == "moved":
            result.warn(f"{entry['library']}: source moved since the last index — reindex it")
        elif state == "dirty":
            result.warn(f"{entry['library']}: working tree changed since the last index")
        elif state == "clean":
            result.ok(f"{entry['library']}: source matches the index")
        elif state == "sqlite":
            result.info(f"{entry['library']}: git state not applicable (sqlite-backed source)")
        else:
            result.info(f"{entry['library']}: git state unknown (no git repository)")


def _report_leaks(result: CheckResult, conn: sqlite3.Connection, cfg: Config) -> None:
    """Report secret-shaped content in the indexed chunks; excerpts stay masked."""
    result.info("leaks:")
    findings = scan_index(conn, cfg)
    if not findings:
        result.ok("no secrets found in the indexed chunks")
        return
    for finding in findings:
        result.warning(
            f"{finding.library_id}: possible secret ({finding.pattern}) "
            f"in {finding.rel_path}: {finding.excerpt}"
        )


def _report_library_notes(
    result: CheckResult, conn: sqlite3.Connection, lib: sqlite3.Row, cfg: Config, notes: bool
) -> None:
    notes_for_library = note_statuses(conn, lib["id"])
    if notes:
        scoped = [n for n in notes_for_library if n.scope_version in (None, lib["version"])]
        check_note_evidence(IdentifierChecker(conn, lib["id"]), scoped)
        for note in scoped:
            for label, names in (
                ("missing", note.mentions_missing),
                ("unverified", note.mentions_unverified),
            ):
                if names:
                    result.warning(f"{lib['id']}: note #{note.id} {label}: {', '.join(names)}")
    stale = [note for note in notes_for_library if note.status == "stale"]
    limit = cfg.get_int("notes.max_note_tokens")
    for note in notes_for_library:
        tokens = estimate_tokens(note.text)
        if tokens > limit:
            result.info(
                f"ℹ {lib['name']}: note #{note.id} is {tokens} tokens "
                f"(limit {limit}): split this note"
            )
    for note in stale:
        detail = ", ".join(note.missing_symbols or note.stale_details[:5])
        suffix = f": {detail}" if detail else ""
        result.warning(
            f"{lib['name']}: note #{note.id} is stale ({note.stale_reason or 'unknown'}{suffix})"
        )
        if note.stale_reason == "symbol_removed":
            result.info(f'  edit:     virtudoc note edit {lib["name"]} {note.id} --text "..."')
        else:
            result.info(f"  review:   virtudoc note review {lib['name']} {note.id}")
        result.info(f"  reanchor: virtudoc note review {lib['name']} {note.id} --reanchor")


def run_doctor(
    conn: sqlite3.Connection, cfg: Config, leaks: bool = False, notes: bool = False
) -> CheckResult:
    result = CheckResult()
    base = data_dir()
    result.info(f"data directory: {base}")

    if not cfg.db_path.is_file():
        result.warn(f"database file not found: {cfg.db_path}")
        return result
    result.ok(f"database: {cfg.db_path}")

    try:
        version = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        result.ok(f"schema version: {version['value'] if version else 'unknown'}")
    except sqlite3.Error as exc:
        result.warn(f"cannot read meta table: {exc}")
        return result

    libraries = conn.execute(
        """
        SELECT l.*,
               (SELECT COUNT(*) FROM documents d WHERE d.library_id = l.id) AS doc_count,
               (SELECT COUNT(*) FROM chunks c WHERE c.library_id = l.id) AS chunk_count,
               (SELECT COUNT(*) FROM notes n WHERE n.library_name = l.name) AS note_count
        FROM libraries l ORDER BY l.id
        """
    ).fetchall()
    if not libraries:
        result.info("no libraries registered")
    for lib in libraries:
        source = Path(lib["source_path"])
        is_sqlite = "source_type" in lib.keys() and lib["source_type"] == "sqlite"
        if not is_sqlite:
            for extra in conn.execute(
                "SELECT source_path FROM library_sources WHERE library_id = ?"
                " ORDER BY rank, source_path",
                (lib["id"],),
            ):
                extra_source = Path(extra["source_path"])
                if not extra_source.is_dir():
                    result.warn(f"{lib['id']}: secondary source directory missing: {extra_source}")
        if is_sqlite:
            result.ok(
                f"{lib['id']}: sqlite-backed source, {lib['doc_count']} documents, "
                f"{lib['chunk_count']} chunks, {lib['note_count']} notes, "
                f"docs version: {lib['version'] or 'unknown'}"
            )
            failures = load_index_failures(conn, lib["id"])
            if failures:
                shown = ", ".join(sorted(failures)[:3])
                if len(failures) > 3:
                    shown += f", ... ({len(failures) - 3} more)"
                result.warn(f"{lib['id']}: documents failed to index: {shown}")
            _report_library_notes(result, conn, lib, cfg, notes)
        elif source.is_dir():
            result.ok(
                f"{lib['id']}: source present, {lib['doc_count']} documents, "
                f"{lib['chunk_count']} chunks, {lib['note_count']} notes, "
                f"docs version: {lib['version'] or 'unknown'}"
            )
            failures = load_index_failures(conn, lib["id"])
            if failures:
                shown = ", ".join(sorted(failures)[:3])
                if len(failures) > 3:
                    shown += f", ... ({len(failures) - 3} more)"
                result.warn(f"{lib['id']}: files failed to index: {shown}")
            _report_library_notes(result, conn, lib, cfg, notes)
            _warn_unstable_source(result, lib["id"], source)
        else:
            result.warn(f"{lib['id']}: source directory missing: {source}")

    _report_drift(result, conn, libraries)
    if leaks:
        _report_leaks(result, conn, cfg)

    links = conn.execute(
        """
        SELECT pl.*, l.version AS doc_version, l.name AS lib_name
        FROM project_links pl JOIN libraries l ON l.id = pl.library_id
        ORDER BY pl.library_id
        """
    ).fetchall()
    if not links:
        result.info("no project links")
    for link in links:
        manifest = Path(link["manifest_path"])
        if not manifest.is_file():
            result.warn(f"{link['library_id']}: manifest missing: {manifest}")
            continue
        current = extract_dep_version(manifest, link["lib_name"])
        spec = extract_dep_spec(manifest, link["lib_name"])
        status = dependency_status(link["doc_version"], spec, current)
        if current is None:
            result.warn(f"{link['library_id']}: dependency not found in {manifest.name} anymore")
        elif status == "mismatch":
            result.warn(
                f"{link['library_id']}: version drift — docs {link['doc_version']}, "
                f"project {current} ({manifest.name}); stored: {link['dep_version']}"
            )
        elif status == "unknown":
            result.info(
                f"{link['library_id']}: versions unknown — cannot evaluate {spec} "
                f"against docs {link['doc_version']}, project {current} ({manifest.name})"
            )
        else:
            matched = (
                f"{link['doc_version']} == {current}"
                if version_status(link["doc_version"], current) == "match"
                else f"{link['doc_version']} satisfies {spec}"
            )
            result.ok(f"{link['library_id']}: versions match ({matched})")

    try:
        orphan_chunks = conn.execute(
            """
            SELECT COUNT(*) FROM chunks c
            LEFT JOIN documents d ON d.id = c.document_id
            WHERE d.id IS NULL
            """
        ).fetchone()[0]
        # External-content FTS tables hide orphan index rows from plain SELECTs,
        # so verify the index structure instead of counting rows.
        conn.execute("INSERT INTO chunks_fts(chunks_fts) VALUES('integrity-check')")
        conn.execute("INSERT INTO chunks_tri(chunks_tri) VALUES('integrity-check')")
        if orphan_chunks:
            result.warn(f"integrity: {orphan_chunks} orphan chunks")
        else:
            result.ok("index integrity: no orphans, FTS index consistent")
    except sqlite3.Error as exc:
        result.warn(f"integrity check failed: {exc}")

    if result.problems:
        result.info(f"{result.problems} problem(s) found")
    elif result.note_warnings:
        result.info(f"{result.note_warnings} warning(s) found (use --strict to fail)")
    else:
        result.info("no problems found")
    return result
