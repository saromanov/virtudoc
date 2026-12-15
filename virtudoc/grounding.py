"""Grounding: verify documented symbols against the dependency's source.

The documentation may mention an identifier the installed release no longer
has. The check locates the dependency source on the machine (virtualenv,
Go module cache or vendor directory, ``node_modules``) and searches it for
each identifier of the query. Answers are cached in ``symbol_map`` so the
results are scoped to a particular installation and source snapshot.
"""

from __future__ import annotations

import ast
import hashlib
import os
import re
import sqlite3
from pathlib import Path

from .calls import validate_calls
from .config import Config
from .coverage import extract_identifiers
from .versions import _venv_site_packages, normalize_name

SOURCE_SUFFIXES = frozenset({".py", ".pyi", ".go", ".js", ".ts", ".tsx"})
SKIP_DIRS = frozenset({"__pycache__", "testdata", "node_modules", "dist-info", ".git"})
MAX_FILE_BYTES = 1024 * 1024
MAX_SOURCE_LOCATIONS = 20

CacheValue = tuple[str, str | None]


def locate_source_root(
    project_path: Path, dependency_name: str, dep_version: str | None
) -> Path | None:
    """Directory (or single module file) that holds the installed dependency.

    Python is looked up in a virtualenv next to the project, Go in the module
    cache with a vendor fallback, Node in ``node_modules``. Conan is not
    supported and yields ``None``.
    """
    located = _locate(Path(project_path).expanduser(), dependency_name, dep_version)
    return located[0] if located is not None else None


def verify(
    conn: sqlite3.Connection,
    project_path: Path,
    library_id: str,
    dependency_name: str,
    query: str,
    dep_version: str | None,
    *,
    config: Config | None = None,
) -> dict:
    """Check the query identifiers against the dependency's installed source.

    Returns ``status`` (``verified``, ``code_contradicts``, ``not_installed``
    or ``skipped``), the ``origin`` of the located source, the ``confirmed``
    and ``absent`` identifiers and up to 20 ``source_locations`` relative to
    the source root. Results are read from and written to ``symbol_map``.
    """
    config = config or Config()
    identifiers = extract_identifiers(query, limit=config.get_int("grounding.max_identifiers"))
    if not identifiers:
        return {"status": "skipped"}
    located = _locate(Path(project_path).expanduser(), dependency_name, dep_version)
    if located is None:
        return {
            "status": "not_installed",
            "origin": None,
            "confirmed": [],
            "absent": [],
            "source_locations": {},
        }
    root, origin = located
    max_files = config.get_int("grounding.max_files")
    # Namespace old text-match entries separately from declaration evidence.
    digest = hashlib.sha256(f"decl-v1:{root.resolve()}:{max_files}".encode())
    try:
        for path in _iter_files(root, max_files + 1):
            stat = path.stat()
            digest.update(os.fsencode(path))
            digest.update(f":{stat.st_size}:{stat.st_mtime_ns}:{stat.st_ctime_ns}".encode())
    except OSError:
        return {"status": "unknown", "unknown": identifiers}
    snapshot = f"{dep_version or ''}:{digest.hexdigest()}"
    cache = _read_cache(conn, library_id, snapshot, identifiers)
    pending = [name for name in identifiers if name not in cache]
    if pending:
        found = _scan(root, pending, max_files)
        _write_cache(
            conn, library_id, snapshot, {k: v for k, v in found.items() if v[0] != "unknown"}
        )
        cache.update(found)
    confirmed = [name for name in identifiers if cache[name][0] == "confirmed"]
    absent = [name for name in identifiers if cache[name][0] == "absent"]
    unknown = [name for name in identifiers if cache[name][0] == "unknown"]
    locations = {
        name: cache[name][1] for name in confirmed[:MAX_SOURCE_LOCATIONS] if cache[name][1]
    }
    checks = validate_calls(root, locations, query) if origin == "virtualenv" and locations else []
    return {
        "status": "code_contradicts" if absent else "unknown" if unknown else "verified",
        **({"unknown": unknown} if unknown else {}),
        "origin": origin,
        "confirmed": confirmed,
        "absent": absent,
        "source_locations": locations,
        **({"call_validation": checks} if checks else {}),
    }


def clear_symbol_map(conn: sqlite3.Connection, library_id: str) -> int:
    """Drop cached symbol checks of one library and return the row count."""
    cur = conn.execute("DELETE FROM symbol_map WHERE library_id = ?", (library_id,))
    conn.commit()
    return cur.rowcount


def _locate(
    project_path: Path, dependency_name: str, dep_version: str | None
) -> tuple[Path, str] | None:
    python_root = _python_source_root(project_path, dependency_name)
    if python_root is not None:
        return python_root, "virtualenv"
    go_root = _go_source_root(project_path, dependency_name, dep_version)
    if go_root is not None:
        return go_root
    node_root = _node_source_root(project_path, dependency_name)
    if node_root is not None:
        return node_root, "node_modules"
    return None


def _python_source_root(project_path: Path, dependency_name: str) -> Path | None:
    site_packages = _venv_site_packages(project_path)
    if site_packages is None:
        return None
    wanted = normalize_name(dependency_name)
    for dist_info in sorted(site_packages.glob("*.dist-info")):
        dist_name = dist_info.name[: -len(".dist-info")].rsplit("-", 1)[0]
        if normalize_name(dist_name) != wanted:
            continue
        for top_level in _top_level_names(dist_info):
            candidate = site_packages / top_level
            if candidate.is_dir():
                return candidate
            module = site_packages / f"{top_level}.py"
            if module.is_file():
                return module
    for module_name in _python_module_names(dependency_name):
        candidate = site_packages / module_name
        if candidate.is_dir():
            return candidate
    return None


def _top_level_names(dist_info: Path) -> list[str]:
    top_level = dist_info / "top_level.txt"
    if not top_level.is_file():
        return []
    text = top_level.read_text(encoding="utf-8", errors="replace")
    return [line.strip() for line in text.splitlines() if line.strip()]


def _python_module_names(dependency_name: str) -> list[str]:
    normalized = normalize_name(dependency_name)
    names = [normalized.replace("-", "_"), dependency_name]
    return list(dict.fromkeys(name for name in names if name))


def _go_source_root(
    project_path: Path, dependency_name: str, dep_version: str | None
) -> tuple[Path, str] | None:
    module_path = dependency_name.strip().strip("/")
    if not module_path:
        return None
    if dep_version:
        candidate = _go_mod_cache_root() / f"{module_path}@{dep_version}"
        if candidate.is_dir():
            return candidate, "module_cache"
    vendor = project_path / "vendor" / module_path
    if vendor.is_dir():
        return vendor, "vendor"
    return None


def _go_mod_cache_root() -> Path:
    configured = os.environ.get("GOMODCACHE")
    if configured:
        return Path(configured).expanduser()
    primary = Path.home() / ".go" / "pkg" / "mod"
    if primary.is_dir():
        return primary
    return Path.home() / "go" / "pkg" / "mod"


def _node_source_root(project_path: Path, dependency_name: str) -> Path | None:
    modules = project_path / "node_modules"
    if not modules.is_dir():
        return None
    direct = modules / dependency_name
    if direct.is_dir():
        return direct
    if "/" in dependency_name:
        return None
    basename = dependency_name
    for scope in sorted(modules.iterdir()):
        if not scope.is_dir() or not scope.name.startswith("@"):
            continue
        scoped = scope / basename
        if scoped.is_dir():
            return scoped
    return None


def _python_declarations(body, prefix=""):
    for node in body:
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            yield node.name, node.lineno
            if prefix:
                yield prefix + node.name, node.lineno
            if isinstance(node, ast.ClassDef):
                yield from _python_declarations(node.body, prefix + node.name + ".")
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name):
                    yield target.id, node.lineno


# Conservative declaration patterns for the non-Python source formats.
_DECL = re.compile(
    r"(?m)^[ \t]*(?:export\s+)?(?:default\s+)?(?:async\s+)?"
    r"(?:func(?:\s+\([^)]*\))?|function|class|type|interface|const|let|var)\s+(\w+)"
)
_LITERAL = re.compile(r"""//[^\n]*|/\*.*?\*/|`[^`]*`|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'""", re.S)


def strip_literals(text: str) -> str:
    """Remove comments and strings from Go and JS-family declaration candidates."""
    return _LITERAL.sub(lambda m: "\n" * m[0].count("\n") or " ", text)


def _declarations(path, text):
    if path.suffix.lower() in {".py", ".pyi"}:
        yield from _python_declarations(ast.parse(text).body)
    else:
        code = strip_literals(text)
        for match in _DECL.finditer(code):
            yield match[1], code.count("\n", 0, match.start(1)) + 1


def _scan(root: Path, identifiers: list[str], max_files: int) -> dict[str, CacheValue]:
    found: dict[str, CacheValue] = {}
    remaining = set(identifiers)
    complete = True
    count = 0
    try:
        for count, path in enumerate(_iter_files(root, max_files + 1), 1):
            if count > max_files:
                complete = False
                break
            if path.stat().st_size > MAX_FILE_BYTES:
                complete = False
                continue
            try:
                text = path.read_text(encoding="utf-8-sig")
                for name, line in _declarations(path, text):
                    if name in remaining:
                        found[name] = ("confirmed", f"{_relative(root, path)}:{line}")
                        remaining.remove(name)
            except (OSError, UnicodeError, SyntaxError, RecursionError):
                complete = False
            if not remaining:
                break
    except OSError:
        complete = False
    for name in remaining:
        found[name] = ("absent" if complete and count else "unknown", None)
    return found


def _raise_walk_error(error):
    raise error


def _iter_files(root: Path, max_files: int):
    if root.is_file():
        yield root
        return
    count = 0
    for dirpath, dirnames, filenames in os.walk(root, onerror=_raise_walk_error):
        directory = Path(dirpath)
        dirnames[:] = sorted(name for name in dirnames if not _skip_dir(name, root))
        for filename in sorted(filenames):
            path = directory / filename
            if path.suffix.lower() not in SOURCE_SUFFIXES:
                continue
            yield path
            count += 1
            if count >= max_files:
                return


def _skip_dir(name: str, root: Path) -> bool:
    if name in SKIP_DIRS or name.endswith(".dist-info"):
        return True
    return name == "vendor" and root.name != "vendor"


def _relative(root: Path, path: Path) -> str:
    if root.is_file():
        return root.name
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.name


def _read_cache(
    conn: sqlite3.Connection, library_id: str, dep_version: str | None, identifiers: list[str]
) -> dict[str, CacheValue]:
    placeholders = ",".join("?" for _ in identifiers)
    rows = conn.execute(
        f"SELECT symbol, status, location FROM symbol_map "
        f"WHERE library_id = ? AND dep_version = ? AND symbol IN ({placeholders})",
        (library_id, dep_version or "", *identifiers),
    ).fetchall()
    return {row["symbol"]: (row["status"], row["location"]) for row in rows}


def _write_cache(
    conn: sqlite3.Connection,
    library_id: str,
    dep_version: str | None,
    found: dict[str, CacheValue],
) -> None:
    conn.executemany(
        "INSERT OR REPLACE INTO symbol_map (library_id, dep_version, symbol, status, location) "
        "VALUES (?, ?, ?, ?, ?)",
        [
            (library_id, dep_version or "", symbol, status, location)
            for symbol, (status, location) in found.items()
        ],
    )
    conn.commit()
