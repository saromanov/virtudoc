import shutil
from pathlib import Path

from virtudoc.cli import main
from virtudoc.indexer.chunker import Chunker
from virtudoc.indexer.indexer import (
    add_library,
    add_library_source,
    delete_library,
    index_library,
    refresh_if_stale,
)
from virtudoc.search.engine import library_outline, search, secondary_source_count


def _site(tmp_path, name="site"):
    path = tmp_path / name
    path.mkdir()
    return path


def test_library_sources_table_exists(conn):
    columns = {row[1] for row in conn.execute("PRAGMA table_info(library_sources)")}
    assert columns == {"library_id", "source_path", "rank", "kind"}


def test_overlapping_text_keeps_primary_fragment(conn, docs_dir, tmp_path):
    lib_id = add_library(conn, docs_dir, "demo")
    index_library(conn, lib_id, Chunker())
    site = _site(tmp_path)
    (site / "guide.md").write_text(
        (docs_dir / "guide.md").read_text(encoding="utf-8"), encoding="utf-8"
    )
    add_library_source(conn, lib_id, site, Chunker(), rank=2, kind="site")

    result = search(conn, "middleware конвейер", library_id=lib_id)
    texts = [" ".join(snippet.text.split()) for snippet in result.snippets]
    assert len(texts) == len(set(texts))
    assert result.total_matches == 1
    top = result.snippets[0]
    assert top.source == "guide.md"
    assert top.source_rank == 1


def test_higher_rank_secondary_wins_conflict(conn, docs_dir, tmp_path):
    lib_id = add_library(conn, docs_dir, "demo")
    index_library(conn, lib_id, Chunker())
    preferred = _site(tmp_path, "preferred")
    fallback = _site(tmp_path, "fallback")
    body = "# Shared\n\n## Section\n\nconflictmarker shared sentence.\n"
    (preferred / "shared.md").write_text(body, encoding="utf-8")
    (fallback / "shared.md").write_text(body, encoding="utf-8")
    add_library_source(conn, lib_id, preferred, Chunker(), rank=2)
    add_library_source(conn, lib_id, fallback, Chunker(), rank=3)

    result = search(conn, "conflictmarker", library_id=lib_id)
    assert result.snippets
    assert result.snippets[0].source_rank == 2
    assert Path(result.snippets[0].source) == preferred / "shared.md"


def test_secondary_unique_content_is_attributed(conn, docs_dir, tmp_path):
    lib_id = add_library(conn, docs_dir, "demo")
    index_library(conn, lib_id, Chunker())
    site = _site(tmp_path)
    (site / "generated.md").write_text(
        "# Generated\n\n## Reference\n\nsitemarkeronly appears here.\n", encoding="utf-8"
    )
    add_library_source(conn, lib_id, site, Chunker(), rank=2, kind="site")

    result = search(conn, "sitemarkeronly", library_id=lib_id)
    assert result.snippets
    snippet = result.snippets[0]
    assert snippet.source_rank == 2
    assert Path(snippet.source) == site / "generated.md"


def test_secondary_change_reindexes_and_delete_cleans_rows(conn, docs_dir, tmp_path):
    lib_id = add_library(conn, docs_dir, "demo")
    index_library(conn, lib_id, Chunker())
    site = _site(tmp_path)
    (site / "notes.md").write_text("# Notes\n\nfirstgeneration body.\n", encoding="utf-8")
    add_library_source(conn, lib_id, site, Chunker())
    assert refresh_if_stale(conn, lib_id, Chunker()) is None

    (site / "extra.md").write_text("# Extra\n\nsecondgeneration marker.\n", encoding="utf-8")
    stats = refresh_if_stale(conn, lib_id, Chunker())
    assert stats is not None
    assert stats.changed == 1
    assert search(conn, "secondgeneration", library_id=lib_id).snippets
    assert refresh_if_stale(conn, lib_id, Chunker()) is None

    assert conn.execute("SELECT COUNT(*) FROM library_sources").fetchone()[0] == 1
    delete_library(conn, "demo")
    assert conn.execute("SELECT COUNT(*) FROM library_sources").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 0


def test_link_source_cli_roundtrip(home, docs_dir, tmp_path, capsys):
    assert main(["add", str(docs_dir), "--name", "demo"]) == 0
    capsys.readouterr()
    site = _site(tmp_path)
    (site / "site.md").write_text("# Site\n\nclimarker text.\n", encoding="utf-8")

    assert main(["link-source", "demo", str(site), "--rank", "3", "--kind", "site"]) == 0
    out = capsys.readouterr().out
    assert "linked source" in out
    assert "processed:" in out

    assert main(["search", "climarker"]) == 0
    assert "climarker" in capsys.readouterr().out

    assert main(["list"]) == 0
    assert "Secondary" in capsys.readouterr().out

    assert main(["unlink-source", "demo", str(site)]) == 0
    capsys.readouterr()
    assert main(["search", "climarker"]) == 0
    assert "nothing found" in capsys.readouterr().out


def test_link_source_cli_errors(home, docs_dir, tmp_path, capsys):
    assert main(["add", str(docs_dir), "--name", "demo"]) == 0
    site = _site(tmp_path)
    capsys.readouterr()

    assert main(["link-source", "demo", str(tmp_path / "missing")]) == 1
    assert "source directory not found" in capsys.readouterr().err

    assert main(["link-source", "demo", str(site), "--rank", "1"]) == 1
    assert "rank" in capsys.readouterr().err

    assert main(["link-source", "nope", str(site)]) == 1
    assert "not found" in capsys.readouterr().err

    assert main(["unlink-source", "demo", str(site)]) == 1
    assert "has no source" in capsys.readouterr().err


def test_doctor_flags_missing_secondary(home, docs_dir, tmp_path, capsys):
    assert main(["add", str(docs_dir), "--name", "demo"]) == 0
    site = _site(tmp_path)
    (site / "a.md").write_text("# A\n\nbody.\n", encoding="utf-8")
    assert main(["link-source", "demo", str(site)]) == 0
    capsys.readouterr()

    shutil.rmtree(site)
    assert main(["doctor"]) == 1
    assert "secondary source directory missing" in capsys.readouterr().out


def test_multi_source_paths_stay_offline(home, docs_dir, tmp_path, capsys, blocked_network):
    assert main(["add", str(docs_dir), "--name", "demo"]) == 0
    site = _site(tmp_path)
    (site / "a.md").write_text("# A\n\nofflinemarker body.\n", encoding="utf-8")
    capsys.readouterr()

    assert main(["link-source", "demo", str(site)]) == 0
    (site / "b.md").write_text("# B\n\nchanged offline.\n", encoding="utf-8")
    assert main(["update", "--name", "demo"]) == 0
    capsys.readouterr()

    assert main(["search", "offlinemarker"]) == 0
    assert "offlinemarker" in capsys.readouterr().out


def test_outline_covers_primary_and_counts_other_sources(conn, docs_dir, tmp_path):
    lib_id = add_library(conn, docs_dir, "demo")
    index_library(conn, lib_id, Chunker())
    site = _site(tmp_path)
    (site / "only-site.md").write_text(
        "# Site Only Section\n\nsitesectionmarker body.\n", encoding="utf-8"
    )
    add_library_source(conn, lib_id, site, Chunker(), kind="site")

    tree = library_outline(conn, lib_id)
    sections = {node.section for node in tree}
    assert "Руководство" in sections
    assert "Site Only Section" not in sections
    assert secondary_source_count(conn, lib_id) == 1
    assert search(conn, "sitesectionmarker", library_id=lib_id).snippets
