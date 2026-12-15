from __future__ import annotations

from pathlib import Path

import pytest

from virtudoc import grounding
from virtudoc.config import Config
from virtudoc.grounding import clear_symbol_map, locate_source_root, verify

WIDGET_SOURCE = """class Widget:
    def build_client(self):
        return None
"""


@pytest.fixture
def project(tmp_path):
    path = tmp_path / "project"
    path.mkdir()
    return path


def _config_with(**values):
    config = Config()
    for key, value in values.items():
        config.values[f"grounding.{key}"] = value
    return config


def _fake_venv(
    project: Path,
    package: str,
    *,
    version: str = "1.0.0",
    module_dir: str | None = None,
    source: str | None = None,
    top_level: str | None = None,
) -> Path:
    site = project / ".venv" / "lib" / "python3.14" / "site-packages"
    site.mkdir(parents=True)
    (project / ".venv" / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
    package_dir = site / (module_dir or package.replace("-", "_"))
    package_dir.mkdir()
    (package_dir / "module.py").write_text(source or WIDGET_SOURCE, encoding="utf-8")
    dist_info = site / f"{package.replace('-', '_')}-{version}.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {package}\nVersion: {version}\n",
        encoding="utf-8",
    )
    if top_level is not None:
        (dist_info / "top_level.txt").write_text(f"{top_level}\n", encoding="utf-8")
    return package_dir


def test_locates_the_installed_virtualenv_package(project):
    package = _fake_venv(project, "widget", top_level="widget")
    assert locate_source_root(project, "widget", "1.0.0") == package


def test_uses_top_level_txt_for_a_different_module_name(project):
    package = _fake_venv(project, "widget", module_dir="widget_core", top_level="widget_core")
    assert locate_source_root(project, "widget", "1.0.0") == package


def test_falls_back_to_a_normalized_module_directory(project):
    package = _fake_venv(project, "my-widget")
    assert locate_source_root(project, "my-widget", "1.0.0") == package


def test_verified_symbols_are_confirmed_with_locations(conn, project):
    _fake_venv(project, "widget")
    result = verify(conn, project, "local/widget", "widget", "`Widget` `build_client`", "1.0.0")
    assert result["status"] == "verified"
    assert result["origin"] == "virtualenv"
    assert result["confirmed"] == ["Widget", "build_client"]
    assert result["absent"] == []
    assert result["source_locations"]["Widget"] == "module.py:1"
    assert result["source_locations"]["build_client"] == "module.py:2"


def test_symbol_only_in_docs_contradicts_the_code(conn, project):
    _fake_venv(project, "widget")
    result = verify(conn, project, "local/widget", "widget", "`Widget` `ghost_symbol`", "1.0.0")
    assert result["status"] == "code_contradicts"
    assert result["absent"] == ["ghost_symbol"]
    assert "ghost_symbol" not in result["source_locations"]


def test_missing_install_is_not_installed(conn, project, tmp_path, monkeypatch):
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    monkeypatch.setenv("GOMODCACHE", str(tmp_path / "none-cache"))
    result = verify(conn, project, "local/widget", "widget", "`Widget`", "1.0.0")
    assert result["status"] == "not_installed"
    assert result["origin"] is None
    assert result["confirmed"] == []
    assert result["absent"] == []
    assert result["source_locations"] == {}


def test_empty_query_is_skipped(conn, project):
    assert verify(conn, project, "local/widget", "widget", "the and of", "1.0.0") == {
        "status": "skipped"
    }


def test_second_call_reads_the_cache_without_rescanning(conn, project, monkeypatch):
    _fake_venv(project, "widget")
    scans: list[list[str]] = []
    real_scan = grounding._scan

    def tracking_scan(root, identifiers, max_files):
        scans.append(list(identifiers))
        return real_scan(root, identifiers, max_files)

    monkeypatch.setattr(grounding, "_scan", tracking_scan)
    first = verify(conn, project, "local/widget", "widget", "`Widget`", "1.0.0")
    second = verify(conn, project, "local/widget", "widget", "`Widget`", "1.0.0")
    assert first == second
    assert scans == [["Widget"]]


def test_clear_symbol_map_forces_a_rescan(conn, project, monkeypatch):
    _fake_venv(project, "widget")
    scans: list[list[str]] = []
    real_scan = grounding._scan

    def tracking_scan(root, identifiers, max_files):
        scans.append(list(identifiers))
        return real_scan(root, identifiers, max_files)

    monkeypatch.setattr(grounding, "_scan", tracking_scan)
    verify(conn, project, "local/widget", "widget", "`Widget`", "1.0.0")
    assert clear_symbol_map(conn, "local/widget") == 1
    verify(conn, project, "local/widget", "widget", "`Widget`", "1.0.0")
    assert len(scans) == 2


def test_go_module_cache_is_used(conn, project, tmp_path, monkeypatch):
    cache = tmp_path / "gomod"
    module = cache / "example.com" / "lib@v1.0.0"
    module.mkdir(parents=True)
    (module / "lib.go").write_text("package lib\n\nfunc Connect() {}\n", encoding="utf-8")
    monkeypatch.setenv("GOMODCACHE", str(cache))
    result = verify(conn, project, "local/lib", "example.com/lib", "`Connect`", "v1.0.0")
    assert result["status"] == "verified"
    assert result["origin"] == "module_cache"
    assert result["source_locations"]["Connect"] == "lib.go:3"


def test_go_module_cache_accepts_a_full_module_path_as_a_library_name(
    conn, project, tmp_path, monkeypatch
):
    cache = tmp_path / "gomod"
    module = cache / "github.com" / "spf13" / "cobra@v1.8.0"
    module.mkdir(parents=True)
    (module / "command.go").write_text("package cobra\n\nfunc Execute() {}\n", encoding="utf-8")
    monkeypatch.setenv("GOMODCACHE", str(cache))
    result = verify(
        conn,
        project,
        "local/github.com/spf13/cobra",
        "github.com/spf13/cobra",
        "`Execute`",
        "v1.8.0",
    )
    assert result["status"] == "verified"
    assert result["origin"] == "module_cache"
    assert result["source_locations"]["Execute"] == "command.go:3"


def test_go_vendor_fallback_when_the_cache_misses(conn, project, tmp_path, monkeypatch):
    monkeypatch.setenv("GOMODCACHE", str(tmp_path / "empty-cache"))
    module = project / "vendor" / "example.com" / "lib"
    module.mkdir(parents=True)
    (module / "lib.go").write_text("package lib\n\nfunc Connect() {}\n", encoding="utf-8")
    result = verify(conn, project, "local/lib", "example.com/lib", "`Connect`", "v1.0.0")
    assert result["status"] == "verified"
    assert result["origin"] == "vendor"


def test_go_vendor_works_without_a_version(conn, project, tmp_path, monkeypatch):
    monkeypatch.setenv("GOMODCACHE", str(tmp_path / "empty-cache"))
    module = project / "vendor" / "example.com" / "lib"
    module.mkdir(parents=True)
    (module / "lib.go").write_text("package lib\n\nfunc Connect() {}\n", encoding="utf-8")
    result = verify(conn, project, "local/lib", "example.com/lib", "`Connect`", None)
    assert result["status"] == "verified"
    assert result["origin"] == "vendor"


def test_scoped_node_package_is_located(conn, project):
    package = project / "node_modules" / "@acme" / "tool"
    package.mkdir(parents=True)
    (package / "index.js").write_text("export function createServer() {}\n", encoding="utf-8")
    assert locate_source_root(project, "@acme/tool", "1.0.0") == package
    result = verify(conn, project, "local/tool", "@acme/tool", "`createServer`", "1.0.0")
    assert result["status"] == "verified"
    assert result["origin"] == "node_modules"
    assert result["source_locations"]["createServer"] == "index.js:1"


def test_node_package_is_found_by_its_basename(conn, project):
    package = project / "node_modules" / "@acme" / "tool"
    package.mkdir(parents=True)
    (package / "index.js").write_text("export function createServer() {}\n", encoding="utf-8")
    result = verify(conn, project, "local/tool", "tool", "`createServer`", "1.0.0")
    assert result["status"] == "verified"
    assert result["origin"] == "node_modules"


def test_skipped_directories_are_not_scanned(conn, project):
    package = _fake_venv(project, "widget")
    (package / "testdata").mkdir()
    (package / "testdata" / "fixture.py").write_text("ghost_symbol = 1\n", encoding="utf-8")
    result = verify(conn, project, "local/widget", "widget", "`ghost_symbol`", "1.0.0")
    assert result["status"] == "code_contradicts"


def test_source_locations_are_capped(conn, project):
    _fake_venv(project, "widget")
    symbols = [f"symbol_{index}" for index in range(25)]
    source = "\n".join(f"{symbol} = {index}" for index, symbol in enumerate(symbols))
    (
        project / ".venv" / "lib" / "python3.14" / "site-packages" / "widget" / "module.py"
    ).write_text(source, encoding="utf-8")
    query = " ".join(f"`{symbol}`" for symbol in symbols)
    result = verify(
        conn,
        project,
        "local/widget",
        "widget",
        query,
        "1.0.0",
        config=_config_with(max_identifiers=25),
    )
    assert result["status"] == "verified"
    assert len(result["source_locations"]) == 20


def test_declarations_are_isolated_by_installation_and_source(conn, project, tmp_path):
    other = tmp_path / "other"
    _fake_venv(project, "widget", source="def sessionPrime(): pass")
    package = _fake_venv(other, "widget", source='# sessionPrime removed\ntext="sessionPrime()"')

    def check(root):
        return verify(conn, root, "local/widget", "widget", "sessionPrime", "1.0")

    assert check(project)["status"] == "verified"
    assert check(other)["absent"] == ["sessionPrime"]
    (package / "module.py").write_text("async def sessionPrime(): pass")
    assert check(other)["status"] == "verified"
    (package / "module.py").write_text("def broken(")
    assert check(other)["unknown"] == ["sessionPrime"]


def test_incomplete_scan_cannot_prove_absence(conn, project):
    package = _fake_venv(project, "widget")
    (package / "z.py").write_text("def sessionPrime(): pass")
    args = (conn, project, "local/widget", "widget", "sessionPrime", "1.0")
    result = verify(*args, config=_config_with(max_files=1))
    assert result["status"] == "unknown"
    assert result["absent"] == []
    assert verify(*args)["status"] == "verified"
