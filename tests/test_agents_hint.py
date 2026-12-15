from __future__ import annotations

from virtudoc.agents_hint import AGENTS_HINT, MARKER
from virtudoc.cli import main


def _project(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "requirements.txt").write_text("demo==1.0\n", encoding="utf-8")
    return project


def test_agents_md_directory_fails_without_traceback(home, tmp_path, capsys):
    project = _project(tmp_path)
    (project / "AGENTS.md").mkdir()

    assert main(["init", str(project), "--agents-hint"]) == 1
    captured = capsys.readouterr()
    assert "error: cannot write agents hint" in captured.err
    assert "not a regular file" in captured.err
    assert "Traceback" not in captured.err


def test_file_mentioning_virtudoc_still_receives_the_block(home, tmp_path, capsys):
    project = _project(tmp_path)
    agents = project / "AGENTS.md"
    agents.write_text("# Rules\n\nDo not use virtudoc here.\n", encoding="utf-8")

    assert main(["init", str(project), "--agents-hint"]) == 0
    captured = capsys.readouterr()
    assert f"agents hint written to {agents}" in captured.out
    text = agents.read_text(encoding="utf-8")
    assert text.startswith("# Rules\n\nDo not use virtudoc here.\n")
    assert text.count(MARKER) == 1
    assert AGENTS_HINT in text

    assert main(["init", str(project), "--agents-hint"]) == 0
    captured = capsys.readouterr()
    assert f"agents hint already present in {agents}" in captured.out
    assert agents.read_text(encoding="utf-8") == text


def test_non_utf8_agents_md_fails_with_a_hint_error(home, tmp_path, capsys):
    project = _project(tmp_path)
    (project / "AGENTS.md").write_bytes(b"# Rules\n\n\xff\xfe broken\n")

    assert main(["init", str(project), "--agents-hint"]) == 1
    captured = capsys.readouterr()
    assert "error: cannot write agents hint" in captured.err
    assert "Traceback" not in captured.err


def test_opt_in_questions_and_notes_follow_project_version(home, docs_dir, tmp_path, capsys):
    project = _project(tmp_path)
    guide = project / "CLAUDE.md"
    guide.write_text("Existing instructions\n")
    questions = project / "QUESTIONS.md"
    questions.write_text("Custom question\n")
    assert main(["add", str(docs_dir), "--name", "demo", "--version", "1.0"]) == 0
    assert (
        main(["note", "add", "demo", "--text", "Use middleware.", "--pin", "--path", "guide.md"])
        == 0
    )
    assert main(["note", "add", "demo", "--text", "Unpinned."]) == 0
    assert main(["note", "add", "demo", "--text", "Private.", "--pin", "--no-anchor"]) == 0
    assert main(["init", str(project), "--agents-hint"]) == 0
    assert "Use middleware." not in guide.read_text()
    args = ["init", str(project), "--questions", "--include-pinned-notes"]
    assert main(args) == 0
    assert main(args) == 0
    assert guide.read_text().startswith("Existing instructions")
    assert guide.read_text().count("Use middleware.") == 1
    assert "Unpinned." not in guide.read_text()
    assert "Private." not in guide.read_text()
    assert "QUESTIONS.md" in guide.read_text()
    assert questions.read_text().startswith("Custom question")
    assert questions.read_text().count("local/demo") == 1
    (docs_dir / "guide.md").write_text("# Changed")
    assert main(["update"]) == 0
    assert main(args) == 0
    assert "Use middleware." not in guide.read_text()
    (project / "requirements.txt").write_text("demo==3.0\n")
    assert main(args) == 0
    assert "mismatch" in questions.read_text()
    questions.write_text("<!-- virtudoc:questions -->\nmanual text")
    assert main(args) == 1
    assert "ambiguous" in capsys.readouterr().err
    assert "manual text" in questions.read_text()


def test_questions_rejects_symlink(home, tmp_path):
    project = _project(tmp_path)
    target = tmp_path / "outside"
    target.write_text("unchanged")
    (project / "QUESTIONS.md").symlink_to(target)
    assert main(["init", str(project), "--questions"]) == 1
    assert target.read_text() == "unchanged"
