"""Opt-in project routing and team-note snapshots for coding agents."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from .agents_hint import hint_path
from .notes import note_statuses
from .onboarding import ProjectScan
from .search.engine import top_level_sections


def _write_block(path: Path, key: str, lines: list[str]) -> None:
    start = f"<!-- virtudoc:{key} -->"
    end = f"<!-- /virtudoc:{key} -->"
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError(f"expected a regular file: {path}")
    original = path.read_text(encoding="utf-8") if path.exists() else ""
    if start in original or end in original:
        if (
            original.count(start) != 1
            or original.count(end) != 1
            or original.find(start) > original.find(end)
        ):
            raise ValueError(f"ambiguous VirtuDoc markers in {path}")
        before, after = original.split(start)[0], original.split(end)[1]
    else:
        before = original + ("\n\n" if original else "")
        after = "\n"
    block = "\n".join([start, *lines, end])
    updated = before + block + after
    if original != updated:
        path.write_text(updated, encoding="utf-8")


def write_project_guides(
    conn: sqlite3.Connection, scan: ProjectScan, *, pinned: bool, questions: bool
) -> None:
    target = hint_path(scan.project_path)
    matches = sorted(scan.matches, key=lambda match: match.library_id)
    if questions:
        routes = [
            "## Where should I look for project documentation?",
            "Use VirtuDoc find-library, then get-library-docs for the project version.",
        ]
        for match in matches:
            if match.status == "mismatch":
                routes.append(
                    f"- Which release of {match.library_name} should I use? "
                    "Version mismatch. Resolve with find-library before using examples."
                )
                continue
            sections = top_level_sections(conn, match.library_id, limit=6)
            topics = ", ".join(" ".join(item.section.split()) for item in sections).replace(
                "<!--", "&lt;!--"
            )
            routes.append(
                f"- Which client or API should I use for {match.library_name}? "
                f"Search {match.library_id} ({match.status}). Topics: {topics or 'outline'}"
            )
        _write_block(scan.project_path / "QUESTIONS.md", "questions", routes)
        _write_block(
            target,
            "routing",
            ["Before planning or searching code, open QUESTIONS.md for documentation routes."],
        )
    if pinned:
        lines = ["## Pinned team notes", "Snapshot only. Check VirtuDoc for changes before use."]
        for match in matches:
            if match.status != "match":
                continue
            for note in note_statuses(conn, match.library_id):
                if (
                    note.pinned
                    and note.status == "current"
                    and note.scope_version in (None, match.doc_version)
                ):
                    text = " ".join(note.text.split()).replace("<!--", "&lt;!--")
                    lines.append(f"- {match.library_id} ({match.doc_version}): {text}")
        _write_block(target, "pinned-notes", lines)
