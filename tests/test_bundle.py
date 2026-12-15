from __future__ import annotations

import hashlib
import shutil
import tarfile

from virtudoc.cli import main
from virtudoc.config import DATA_DIR_ENV

OTHER_DOCS = """# Other docs

## Maintenance

The keepme library stays on this machine.
"""


def _db_hash(data_dir) -> str:
    return hashlib.sha256((data_dir / "index.db").read_bytes()).hexdigest()


def _corrupt_database(bundle) -> None:
    work = bundle.parent / "unpacked"
    with tarfile.open(bundle, "r:gz") as tar:
        tar.extractall(work)
    database = work / "index.db"
    data = bytearray(database.read_bytes())
    data[-1] ^= 0xFF
    database.write_bytes(bytes(data))
    with tarfile.open(bundle, "w:gz") as tar:
        for path in sorted(work.rglob("*")):
            if path.is_file():
                tar.add(str(path), arcname=path.relative_to(work).as_posix())


def test_bundle_roundtrip_without_sources(
    home, docs_dir, tmp_path, capsys, monkeypatch, blocked_network
):
    assert main(["add", str(docs_dir), "--name", "demo", "--version", "1.0"]) == 0
    bundle = tmp_path / "demo.tar.gz"
    capsys.readouterr()
    assert main(["export", "--with-index", str(bundle)]) == 0
    out = capsys.readouterr().out
    assert "exported index bundle" in out
    assert bundle.is_file()

    shutil.move(str(docs_dir), str(tmp_path / "elsewhere"))

    other = tmp_path / "machine-b"
    monkeypatch.setenv(DATA_DIR_ENV, str(other))
    assert main(["import", "--from-bundle", str(bundle)]) == 0
    captured = capsys.readouterr()
    assert "imported index bundle" in captured.out
    assert "source unavailable" in captured.err
    assert list(other.glob("index.db.bak-*")) == []

    assert main(["list"]) == 0
    assert "local/demo" in capsys.readouterr().out
    assert main(["search", "middleware"]) == 0
    assert "API → Middleware" in capsys.readouterr().out
    assert main(["doctor"]) == 1
    assert "source directory missing" in capsys.readouterr().out


def test_bundle_with_sources_installs_canonical_copy(
    home, docs_dir, tmp_path, capsys, monkeypatch, blocked_network
):
    assert main(["add", str(docs_dir), "--name", "demo", "--version", "1.0"]) == 0
    bundle = tmp_path / "demo-sources.tar.gz"
    capsys.readouterr()
    assert main(["export", "--with-index", str(bundle), "--include-sources"]) == 0
    out = capsys.readouterr().out
    assert "sources packed: 1 libraries" in out
    assert " bytes" in out

    shutil.move(str(docs_dir), str(tmp_path / "elsewhere"))

    other = tmp_path / "machine-b"
    monkeypatch.setenv(DATA_DIR_ENV, str(other))
    assert main(["import", "--from-bundle", str(bundle)]) == 0
    captured = capsys.readouterr()
    assert "installed sources for 1 libraries" in captured.out
    assert "source unavailable" not in captured.err

    target = other / "sources" / "local__demo"
    assert (target / "guide.md").is_file()
    assert (target / "api.md").is_file()

    assert main(["list"]) == 0
    assert str(target) in capsys.readouterr().out
    assert main(["search", "middleware"]) == 0
    assert "API → Middleware" in capsys.readouterr().out
    assert main(["doctor"]) == 0
    assert "no problems found" in capsys.readouterr().out


def test_bundle_with_sources_root_override(
    home, docs_dir, tmp_path, capsys, monkeypatch, blocked_network
):
    assert main(["add", str(docs_dir), "--name", "demo"]) == 0
    bundle = tmp_path / "demo-sources.tar.gz"
    capsys.readouterr()
    assert main(["export", "--with-index", str(bundle), "--include-sources"]) == 0
    shutil.move(str(docs_dir), str(tmp_path / "elsewhere"))

    other = tmp_path / "machine-b"
    custom = tmp_path / "canonical-sources"
    monkeypatch.setenv(DATA_DIR_ENV, str(other))
    assert main(["import", "--from-bundle", str(bundle), "--sources-root", str(custom)]) == 0
    assert "installed sources for 1 libraries" in capsys.readouterr().out
    target = custom / "local__demo"
    assert (target / "guide.md").is_file()
    assert main(["list"]) == 0
    assert str(target) in capsys.readouterr().out


def test_corrupt_bundle_keeps_existing_index(
    home, docs_dir, tmp_path, capsys, monkeypatch, blocked_network
):
    assert main(["add", str(docs_dir), "--name", "demo"]) == 0
    bundle = tmp_path / "demo.tar.gz"
    capsys.readouterr()
    assert main(["export", "--with-index", str(bundle)]) == 0

    other = tmp_path / "machine-b"
    monkeypatch.setenv(DATA_DIR_ENV, str(other))
    other.mkdir(parents=True, exist_ok=True)
    other_docs = tmp_path / "other-docs"
    other_docs.mkdir()
    (other_docs / "maint.md").write_text(OTHER_DOCS, encoding="utf-8")
    assert main(["add", str(other_docs), "--name", "keepme"]) == 0
    before = _db_hash(other)
    capsys.readouterr()

    _corrupt_database(bundle)
    assert main(["import", "--from-bundle", str(bundle)]) == 1
    err = capsys.readouterr().err
    assert "checksum mismatch" in err
    assert _db_hash(other) == before
    assert main(["list"]) == 0
    out = capsys.readouterr().out
    assert "local/keepme" in out
    assert "local/demo" not in out


def test_bundle_preview_matches_filtered_sources(home, tmp_path, capsys):
    docs = tmp_path / "source"
    docs.mkdir()
    for name in ("guide.md", "private.md", ".env", ".hidden.md", ".git/config.md", "raw.bin"):
        path = docs / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("syntheticmarker" if name != "guide.md" else "public")
    (docs / ".virtudocignore").write_text("private.md\n")
    (docs / "alias.md").symlink_to(docs / "private.md")
    assert main(["add", str(docs), "--name", "demo"]) == 0
    capsys.readouterr()
    bundle = tmp_path / "out" / "data.tar.gz"
    args = ["export", "--with-index", str(bundle), "--include-sources"]
    assert main([*args, "--dry-run"]) == 0
    assert not bundle.parent.exists()
    preview = capsys.readouterr().out.splitlines()[1:]
    assert preview == ["index.db", "sources/local__demo/guide.md", "bundle.json"]
    assert main(args) == 0
    with tarfile.open(bundle) as tar:
        assert tar.getnames() == preview
        assert b"syntheticmarker" not in tar.extractfile("index.db").read()
    assert main(["export", "--dry-run"]) == 1


def test_linked_sources_survive_offline_reindex(
    home, docs_dir, tmp_path, capsys, monkeypatch, blocked_network
):
    from virtudoc.config import Config
    from virtudoc.db import open_db

    assert main(["add", str(docs_dir), "--name", "demo"]) == 0
    for rank in (2, 3):
        site = tmp_path / f"site {rank}"
        site.mkdir()
        (site / "page.md").write_text(f"secondarytopic{rank}")
        (site / ".virtudocignore").write_text("private.md")
        (site / "private.md").write_text("hidden")
        assert main(["link-source", "demo", str(site), "--rank", str(rank), "--kind", "site"]) == 0
    bundle = tmp_path / "offline.tar.gz"
    assert main(["export", "--with-index", str(bundle), "--include-sources"]) == 0
    for path in (docs_dir, tmp_path / "site 2", tmp_path / "site 3"):
        path.rename(path.with_suffix(".old"))
    monkeypatch.setenv(DATA_DIR_ENV, str(tmp_path / "receiver"))
    capsys.readouterr()
    assert main(["import", "--from-bundle", str(bundle)]) == 0
    assert "unavailable" not in capsys.readouterr().err
    with open_db(Config().db_path) as db:
        rows = db.execute("SELECT * FROM library_sources ORDER BY rank").fetchall()
        assert [(row["rank"], row["kind"]) for row in rows] == [(2, "site"), (3, "site")]
        for row in rows:
            dest = tmp_path / "receiver/sources"
            assert (dest / row["source_path"]).is_relative_to(dest)
            assert not (dest / row["source_path"] / "private.md").exists()
            assert db.execute(
                "SELECT 1 FROM documents WHERE rel_path = ?", (row["source_path"] + "/page.md",)
            ).fetchone()
    assert main(["reindex", "demo"]) == 0
    assert "errors: 0" in capsys.readouterr().out
    for rank in (2, 3):
        assert main(["search", f"secondarytopic{rank}"]) == 0
        assert f"secondarytopic{rank}" in capsys.readouterr().out
