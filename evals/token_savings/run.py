from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from virtudoc.config import Config
from virtudoc.db import open_db
from virtudoc.indexer.chunker import Chunker
from virtudoc.indexer.indexer import add_library, index_library
from virtudoc.mcp_server import build_server
from virtudoc.sql_docs import upsert_document

VERSION_DIRS = {"1.0.0": "v1", "2.1.0": "v2"}
CATEGORIES = {
    "exact_identifier",
    "prose",
    "code_example",
    "repeated_heading",
    "conflicting_versions",
    "cyrillic",
    "no_match",
    "follow_up_read",
}
STOPWORDS = {
    "a",
    "an",
    "and",
    "are",
    "as",
    "at",
    "be",
    "by",
    "can",
    "do",
    "does",
    "for",
    "from",
    "how",
    "i",
    "in",
    "is",
    "it",
    "my",
    "of",
    "on",
    "or",
    "that",
    "the",
    "this",
    "to",
    "use",
    "used",
    "using",
    "what",
    "when",
    "where",
    "which",
    "who",
    "with",
    "а",
    "без",
    "в",
    "во",
    "где",
    "для",
    "до",
    "за",
    "и",
    "или",
    "как",
    "какие",
    "какой",
    "каком",
    "кто",
    "ли",
    "мне",
    "на",
    "над",
    "не",
    "но",
    "о",
    "об",
    "от",
    "по",
    "под",
    "при",
    "про",
    "с",
    "у",
    "что",
    "чему",
    "это",
}
TERM_RE = re.compile(r"[A-Za-zА-Яа-яЁё0-9_][A-Za-zА-Яа-яЁё0-9_.-]*")


def load_questions() -> list[dict]:
    path = HERE / "questions.jsonl"
    tasks = []
    with open(path, encoding="utf-8") as handle:
        for number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                task = json.loads(line)
            except json.JSONDecodeError as exc:
                raise SystemExit(f"questions.jsonl:{number}: invalid JSON: {exc}") from exc
            tasks.append(task)
    return tasks


def validate_corpus_and_questions(tasks: list[dict]) -> None:
    errors = []
    if len(tasks) < 30:
        errors.append(f"expected at least 30 questions, found {len(tasks)}")
    seen_ids = set()
    categories = set()
    v1 = HERE / "corpus" / "v1"
    v2 = HERE / "corpus" / "v2"
    for directory in (v1, v2):
        if not directory.is_dir():
            errors.append(f"missing corpus directory: {directory}")
    if not errors:
        v1_files = {p.relative_to(v1).as_posix() for p in v1.rglob("*") if p.is_file()}
        v2_files = {p.relative_to(v2).as_posix() for p in v2.rglob("*") if p.is_file()}
        if not v1_files or not v2_files:
            errors.append("corpus version directory is empty")
        if v1_files != v2_files:
            errors.append(
                f"corpus logical paths differ between versions: {sorted(v1_files ^ v2_files)}"
            )
    required = {
        "id",
        "category",
        "library",
        "version",
        "query",
        "expected_fact",
        "expected_path",
        "expected_heading",
        "follow_up",
        "no_match",
    }
    for task in tasks:
        missing = required - set(task)
        if missing:
            errors.append(f"task {task.get('id')}: missing fields {sorted(missing)}")
            continue
        task_id = task["id"]
        if task_id in seen_ids:
            errors.append(f"duplicate task id: {task_id}")
        seen_ids.add(task_id)
        category = task["category"]
        categories.add(category)
        if category not in CATEGORIES:
            errors.append(f"task {task_id}: unknown category {category!r}")
        if task["version"] not in VERSION_DIRS:
            errors.append(f"task {task_id}: unknown version {task['version']!r}")
            continue
        if not isinstance(task["query"], str) or not task["query"].strip():
            errors.append(f"task {task_id}: empty query")
        if task["no_match"]:
            if task["expected_fact"] is not None:
                errors.append(f"task {task_id}: no_match task has expected_fact")
        else:
            for key in ("expected_fact", "expected_path", "expected_heading"):
                if not task.get(key):
                    errors.append(f"task {task_id}: answerable task missing {key}")
            if task["expected_fact"] and task["expected_path"]:
                corpus_file = HERE / "corpus" / VERSION_DIRS[task["version"]] / task["expected_path"]
                if not corpus_file.is_file():
                    errors.append(f"task {task_id}: expected_path not found: {task['expected_path']}")
                else:
                    text = corpus_file.read_text(encoding="utf-8")
                    if task["expected_fact"] not in text:
                        errors.append(
                            f"task {task_id}: expected_fact not in {task['expected_path']}"
                        )
        if task.get("retry_query") is not None:
            if not isinstance(task["retry_query"], str) or not task["retry_query"].strip():
                errors.append(f"task {task_id}: empty retry_query")
            elif task["retry_query"] == task["query"]:
                errors.append(f"task {task_id}: retry_query equals query")
    missing_categories = CATEGORIES - categories
    if missing_categories:
        errors.append(f"missing categories: {sorted(missing_categories)}")
    if errors:
        for error in errors:
            print(f"validation error: {error}", file=sys.stderr)
        raise SystemExit(1)


def make_tokenizer():
    try:
        import tiktoken

        encoding = tiktoken.get_encoding("cl100k_base")

        def count(text: str) -> int:
            return len(encoding.encode(text))

        return "tiktoken:cl100k_base", count
    except Exception:
        from virtudoc.tokens import estimate_tokens

        return "virtudoc-estimate-v1", estimate_tokens


def corpus_revision() -> dict:
    files = sorted(p for p in (HERE / "corpus").rglob("*") if p.is_file())
    files.append(HERE / "questions.jsonl")
    digest = hashlib.sha256()
    for path in sorted(files, key=lambda item: item.relative_to(HERE).as_posix()):
        rel = path.relative_to(HERE).as_posix().encode("utf-8")
        digest.update(rel)
        digest.update(b"\x00")
        digest.update(path.read_bytes())
        digest.update(b"\x00")
    head = None
    try:
        proc = subprocess.run(
            ["git", "-C", str(REPO), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode == 0:
            head = proc.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        head = None
    return {"sha256": digest.hexdigest(), "git_head": head}


def heading_matches(actual: str | None, expected: str | None) -> bool:
    if not actual or not expected:
        return False
    actual_parts = [part.strip().lower() for part in actual.replace("->", "→").split("→")]
    expected_parts = [part.strip().lower() for part in expected.replace("->", "→").split("→")]
    return all(
        any(expected_part in actual_part for actual_part in actual_parts)
        for expected_part in expected_parts
    )


def p95(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, math.ceil(0.95 * len(ordered)) - 1)
    return ordered[index]


def result_text(result) -> str:
    content = getattr(result, "content", None)
    if content:
        first = content[0]
        text = getattr(first, "text", None)
        if text is not None:
            return text
    return json.dumps(result, ensure_ascii=False)


async def call_tool(server, name: str, arguments: dict) -> tuple[str, dict | None, int]:
    result = await server.call_tool(name, arguments)
    text = result_text(result)
    payload = None
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        payload = None
    return text, payload, 1


def build_file_index(corpus_root: Path, config: Config) -> None:
    chunker = Chunker(
        target_tokens=config.get_int("chunk.target_tokens"),
        max_tokens=config.get_int("chunk.max_tokens"),
        overlap_tokens=config.get_int("chunk.overlap_tokens"),
    )
    with open_db(config.db_path) as conn:
        for version, dirname in VERSION_DIRS.items():
            lib_id = add_library(conn, corpus_root / dirname, "payments", version=version)
            index_library(conn, lib_id, chunker)


def build_sql_index(corpus_root: Path, config: Config) -> None:
    chunker = Chunker(
        target_tokens=config.get_int("chunk.target_tokens"),
        max_tokens=config.get_int("chunk.max_tokens"),
        overlap_tokens=config.get_int("chunk.overlap_tokens"),
    )
    max_bytes = config.get_int("docs.max_bytes")
    with open_db(config.db_path) as conn:
        for version, dirname in VERSION_DIRS.items():
            directory = corpus_root / dirname
            for path in sorted(p for p in directory.rglob("*") if p.is_file()):
                rel_path = path.relative_to(directory).as_posix()
                upsert_document(
                    conn,
                    chunker=chunker,
                    name="payments",
                    version=version,
                    path=rel_path,
                    markdown=path.read_text(encoding="utf-8"),
                    max_bytes=max_bytes,
                )
        rows = conn.execute(
            "SELECT name, version, source_type FROM libraries ORDER BY id"
        ).fetchall()
        if len(rows) != len(VERSION_DIRS):
            raise RuntimeError(
                f"expected {len(VERSION_DIRS)} sqlite libraries, found {len(rows)}"
            )
        for row in rows:
            if (
                row["name"] != "payments"
                or row["source_type"] != "sqlite"
                or row["version"] not in VERSION_DIRS
            ):
                raise RuntimeError(f"unexpected sqlite library: {dict(row)}")


def make_projects() -> dict[str, Path]:
    root = Path(tempfile.mkdtemp(prefix="virtudoc-eval-projects-"))
    projects = {}
    for version in VERSION_DIRS:
        project = root / version
        project.mkdir(parents=True)
        (project / "requirements.txt").write_text(f"payments=={version}\n", encoding="utf-8")
        projects[version] = project
    return projects


def choose_library(payload: dict | None, version: str) -> str | None:
    if not payload:
        return None
    libraries = payload.get("libraries") or []
    for library in libraries:
        if library.get("version") == version:
            return library.get("id")
    if libraries:
        return libraries[0].get("id")
    return None


def evaluate_fragments_method(
    method_name: str,
    tasks: list[dict],
    count_tokens,
    corpus_root: Path,
    projects: dict[str, Path],
    *,
    tokens_budget: int | None,
) -> tuple[dict, dict]:
    home = Path(tempfile.mkdtemp(prefix=f"virtudoc-eval-{method_name}-"))
    os.environ["VIRTUDOC_HOME"] = str(home)
    try:
        config = Config.load()
        build_sql_index(corpus_root, config)
        server = build_server(config)
        return asyncio.run(
            _run_fragments_tasks(
                server,
                method_name,
                tasks,
                count_tokens,
                projects,
                tokens_budget=tokens_budget,
            )
        )
    finally:
        shutil.rmtree(home, ignore_errors=True)


async def _run_fragments_tasks(
    server,
    method_name: str,
    tasks: list[dict],
    count_tokens,
    projects: dict[str, Path],
    *,
    tokens_budget: int | None,
) -> tuple[dict, dict]:
    raw = {}
    successes = {}
    tokens_list = []
    calls_list = []
    latency_list = []
    recall_hits = 0
    recall_total = 0
    compact_estimated = []
    compact_measured = []
    for task in tasks:
        start = time.perf_counter()
        tokens = 0
        calls = 0
        snippets_evidence = []
        responses = []
        followup_applied = False
        find_text, find_payload, n = await call_tool(
            server,
            "find-library",
            {
                "libraryName": task["library"],
                "query": task["query"],
                "projectPath": str(projects[task["version"]]),
            },
        )
        tokens += count_tokens(find_text)
        calls += n
        library_id = choose_library(find_payload, task["version"])
        if library_id is None:
            responses.append((find_payload, []))
        else:
            queries = [task["query"]]
            if task.get("retry_query"):
                queries.append(task["retry_query"])
            for query in queries:
                arguments = {
                    "libraryId": library_id,
                    "query": query,
                    "mode": "compact",
                }
                if tokens_budget is not None:
                    arguments["tokens"] = tokens_budget
                text, payload, n = await call_tool(server, "get-library-docs", arguments)
                tokens += count_tokens(text)
                calls += n
                if payload is not None:
                    estimated = payload.get("estimated_tokens")
                    if isinstance(estimated, int):
                        compact_estimated.append(estimated)
                        compact_measured.append(count_tokens(text))
                    passages = payload.get("passages") or []
                    responses.append((payload, passages))
                    if not task["no_match"] and query == queries[-1]:
                        snippets_evidence = passages[:5]
                else:
                    responses.append((None, []))
            if task.get("follow_up") and responses:
                last_payload, last_passages = responses[-1]
                if last_passages:
                    ref = last_passages[0].get("ref")
                    if ref:
                        text, payload, n = await call_tool(
                            server,
                            "get-library-docs",
                            {
                                "libraryId": library_id,
                                "mode": "compact",
                                "ref": ref,
                                "tokens": 1200,
                            },
                        )
                        tokens += count_tokens(text)
                        calls += n
                        followup_applied = True
                        if payload is not None:
                            estimated = payload.get("estimated_tokens")
                            if isinstance(estimated, int):
                                compact_estimated.append(estimated)
                                compact_measured.append(count_tokens(text))
                            passage = payload.get("passage")
                            responses.append((payload, [passage] if passage else []))
                        else:
                            responses.append((None, []))
        latency_ms = (time.perf_counter() - start) * 1000.0
        if task["no_match"]:
            last_payload = responses[-1][0] if responses else None
            passages = []
            for payload, item_passages in responses:
                if payload is not None:
                    passages.extend(item_passages)
            success = not passages and (
                last_payload is None or last_payload.get("coverage") in ("none", None)
            )
        else:
            evidence = []
            for payload, passages in responses:
                if payload is not None:
                    evidence.extend(passages)
            success = any(
                task["expected_fact"] in (passage.get("text") or "")
                and passage.get("path") == task["expected_path"]
                and heading_matches(passage.get("heading"), task["expected_heading"])
                for passage in evidence
            )
            if not task["no_match"]:
                recall_total += 1
                if any(
                    task["expected_fact"] in (passage.get("text") or "")
                    and passage.get("path") == task["expected_path"]
                    and heading_matches(passage.get("heading"), task["expected_heading"])
                    for passage in snippets_evidence
                ):
                    recall_hits += 1
        successes[task["id"]] = success
        tokens_list.append(tokens)
        calls_list.append(calls)
        latency_list.append(latency_ms)
        raw[task["id"]] = {
            "tokens": tokens,
            "tool_calls": calls,
            "success": success,
            "followup_applied": followup_applied,
            "latency_ms": round(latency_ms, 3),
        }
    metrics = summarize(
        tasks,
        successes,
        tokens_list,
        calls_list,
        latency_list,
        recall_hits,
        recall_total,
        raw,
    )
    if method_name == "compact-sqlite":
        metrics["compact_payload_estimated_tokens"] = {
            "sum": sum(compact_estimated),
            "median": statistics.median(compact_estimated) if compact_estimated else None,
            "p95": p95(compact_estimated),
        }
        metrics["compact_payload_measured_tokens"] = {
            "sum": sum(compact_measured),
            "median": statistics.median(compact_measured) if compact_measured else None,
            "p95": p95(compact_measured),
        }
    return metrics, raw


def evaluate_fragments_default(
    method_name: str,
    tasks: list[dict],
    count_tokens,
    corpus_root: Path,
    projects: dict[str, Path],
) -> tuple[dict, dict]:
    home = Path(tempfile.mkdtemp(prefix=f"virtudoc-eval-{method_name}-"))
    os.environ["VIRTUDOC_HOME"] = str(home)
    try:
        config = Config.load()
        build_file_index(corpus_root, config)
        server = build_server(config)
        return asyncio.run(
            _run_fragments_default_tasks(
                server,
                tasks,
                count_tokens,
                projects,
            )
        )
    finally:
        shutil.rmtree(home, ignore_errors=True)


async def _run_fragments_default_tasks(
    server,
    tasks: list[dict],
    count_tokens,
    projects: dict[str, Path],
) -> tuple[dict, dict]:
    raw = {}
    successes = {}
    tokens_list = []
    calls_list = []
    latency_list = []
    recall_hits = 0
    recall_total = 0
    for task in tasks:
        start = time.perf_counter()
        tokens = 0
        calls = 0
        all_snippets = []
        top_snippets = []
        last_payload = None
        find_text, find_payload, n = await call_tool(
            server,
            "find-library",
            {
                "libraryName": task["library"],
                "query": task["query"],
                "projectPath": str(projects[task["version"]]),
            },
        )
        tokens += count_tokens(find_text)
        calls += n
        library_id = choose_library(find_payload, task["version"])
        if library_id is not None:
            queries = [task["query"]]
            if task.get("retry_query"):
                queries.append(task["retry_query"])
            for index, query in enumerate(queries):
                text, payload, n = await call_tool(
                    server,
                    "get-library-docs",
                    {"libraryId": library_id, "query": query},
                )
                tokens += count_tokens(text)
                calls += n
                last_payload = payload
                if payload is not None:
                    snippets = payload.get("snippets") or []
                    all_snippets.extend(snippets)
                    if index == len(queries) - 1:
                        top_snippets = snippets[:5]
        latency_ms = (time.perf_counter() - start) * 1000.0
        if task["no_match"]:
            snippets = (last_payload or {}).get("snippets") or []
            success = not snippets and (
                (last_payload or {}).get("total_matches", 0) == 0
                or (last_payload or {}).get("coverage") == "none"
            )
        else:
            success = any(
                task["expected_fact"] in (snippet.get("text") or "")
                and snippet.get("source") == task["expected_path"]
                and heading_matches(snippet.get("heading_path"), task["expected_heading"])
                for snippet in all_snippets
            )
            recall_total += 1
            if any(
                task["expected_fact"] in (snippet.get("text") or "")
                and snippet.get("source") == task["expected_path"]
                and heading_matches(snippet.get("heading_path"), task["expected_heading"])
                for snippet in top_snippets
            ):
                recall_hits += 1
        successes[task["id"]] = success
        tokens_list.append(tokens)
        calls_list.append(calls)
        latency_list.append(latency_ms)
        raw[task["id"]] = {
            "tokens": tokens,
            "tool_calls": calls,
            "success": success,
            "latency_ms": round(latency_ms, 3),
        }
    metrics = summarize(
        tasks,
        successes,
        tokens_list,
        calls_list,
        latency_list,
        recall_hits,
        recall_total,
        raw,
    )
    return metrics, raw


def evaluate_fragments_equal_budget(
    method_name: str,
    tasks: list[dict],
    count_tokens,
    corpus_root: Path,
    projects: dict[str, Path],
) -> tuple[dict, dict]:
    home = Path(tempfile.mkdtemp(prefix=f"virtudoc-eval-{method_name}-"))
    os.environ["VIRTUDOC_HOME"] = str(home)
    try:
        config = Config.load()
        build_file_index(corpus_root, config)
        server = build_server(config)
        return asyncio.run(
            _run_fragments_equal_tasks(
                server,
                tasks,
                count_tokens,
                projects,
            )
        )
    finally:
        shutil.rmtree(home, ignore_errors=True)


async def _run_fragments_equal_tasks(
    server,
    tasks: list[dict],
    count_tokens,
    projects: dict[str, Path],
) -> tuple[dict, dict]:
    raw = {}
    successes = {}
    tokens_list = []
    calls_list = []
    latency_list = []
    recall_hits = 0
    recall_total = 0
    for task in tasks:
        start = time.perf_counter()
        tokens = 0
        calls = 0
        all_snippets = []
        top_snippets = []
        last_payload = None
        find_text, find_payload, n = await call_tool(
            server,
            "find-library",
            {
                "libraryName": task["library"],
                "query": task["query"],
                "projectPath": str(projects[task["version"]]),
            },
        )
        tokens += count_tokens(find_text)
        calls += n
        library_id = choose_library(find_payload, task["version"])
        if library_id is not None:
            queries = [task["query"]]
            if task.get("retry_query"):
                queries.append(task["retry_query"])
            for index, query in enumerate(queries):
                text, payload, n = await call_tool(
                    server,
                    "get-library-docs",
                    {"libraryId": library_id, "query": query, "tokens": 250},
                )
                tokens += count_tokens(text)
                calls += n
                last_payload = payload
                if payload is not None:
                    snippets = payload.get("snippets") or []
                    all_snippets.extend(snippets)
                    if index == len(queries) - 1:
                        top_snippets = snippets[:5]
        latency_ms = (time.perf_counter() - start) * 1000.0
        if task["no_match"]:
            snippets = (last_payload or {}).get("snippets") or []
            success = not snippets and (
                (last_payload or {}).get("total_matches", 0) == 0
                or (last_payload or {}).get("coverage") == "none"
            )
        else:
            success = any(
                task["expected_fact"] in (snippet.get("text") or "")
                and snippet.get("source") == task["expected_path"]
                and heading_matches(snippet.get("heading_path"), task["expected_heading"])
                for snippet in all_snippets
            )
            recall_total += 1
            if any(
                task["expected_fact"] in (snippet.get("text") or "")
                and snippet.get("source") == task["expected_path"]
                and heading_matches(snippet.get("heading_path"), task["expected_heading"])
                for snippet in top_snippets
            ):
                recall_hits += 1
        successes[task["id"]] = success
        tokens_list.append(tokens)
        calls_list.append(calls)
        latency_list.append(latency_ms)
        raw[task["id"]] = {
            "tokens": tokens,
            "tool_calls": calls,
            "success": success,
            "latency_ms": round(latency_ms, 3),
        }
    metrics = summarize(
        tasks,
        successes,
        tokens_list,
        calls_list,
        latency_list,
        recall_hits,
        recall_total,
        raw,
    )
    return metrics, raw


def grep_pattern(query: str) -> str:
    terms = []
    for term in TERM_RE.findall(query):
        lowered = term.lower()
        if len(lowered) < 2 or lowered in STOPWORDS:
            continue
        if term not in terms:
            terms.append(term)
    if not terms:
        terms = [query.strip()]
    return "|".join(re.escape(term) for term in terms)


def run_grep(query: str, corpus_dir: Path, count_tokens) -> tuple[int, list[tuple[str, str]], int, int]:
    pattern = grep_pattern(query)
    proc = subprocess.run(
        ["grep", "-rnEi", pattern, str(corpus_dir)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    stdout = proc.stdout
    tokens = count_tokens(stdout)
    calls = 1
    matched_text = stdout.strip()
    files = []
    if matched_text:
        seen = set()
        for line in stdout.splitlines():
            if ":" not in line:
                continue
            path = line.split(":", 1)[0]
            if path in seen:
                continue
            seen.add(path)
            file_path = Path(path)
            if not file_path.is_file():
                continue
            content = file_path.read_text(encoding="utf-8", errors="replace")
            tokens += count_tokens(content)
            calls += 1
            files.append((file_path, content))
    has_matches = bool(matched_text)
    return tokens, files, calls, 1 if has_matches else 0


def evaluate_grep(
    method_name: str,
    tasks: list[dict],
    count_tokens,
    corpus_root: Path,
) -> tuple[dict, dict]:
    raw = {}
    successes = {}
    tokens_list = []
    calls_list = []
    latency_list = []
    recall_hits = 0
    recall_total = 0
    for task in tasks:
        start = time.perf_counter()
        corpus_dir = corpus_root / VERSION_DIRS[task["version"]]
        queries = [task["query"]]
        if task.get("retry_query"):
            queries.append(task["retry_query"])
        total_tokens = 0
        total_calls = 0
        read_files = []
        matched_any = False
        for query in queries:
            tokens, files, calls, matched = run_grep(query, corpus_dir, count_tokens)
            total_tokens += tokens
            total_calls += calls
            read_files.extend(files)
            if matched:
                matched_any = True
        latency_ms = (time.perf_counter() - start) * 1000.0
        if task["no_match"]:
            success = not matched_any
        else:
            success = any(
                path.name == task["expected_path"]
                and task["expected_fact"] in content
                for path, content in read_files
            )
            recall_total += 1
            if any(
                path.name == task["expected_path"]
                and task["expected_fact"] in content
                for path, content in read_files[:5]
            ):
                recall_hits += 1
        successes[task["id"]] = success
        tokens_list.append(total_tokens)
        calls_list.append(total_calls)
        latency_list.append(latency_ms)
        raw[task["id"]] = {
            "tokens": total_tokens,
            "tool_calls": total_calls,
            "success": success,
            "latency_ms": round(latency_ms, 3),
        }
    metrics = summarize(
        tasks,
        successes,
        tokens_list,
        calls_list,
        latency_list,
        recall_hits,
        recall_total,
        raw,
    )
    metrics["recall_at_5"] = None
    return metrics, raw


def summarize(
    tasks: list[dict],
    successes: dict[str, bool],
    tokens_list: list[int],
    calls_list: list[int],
    latency_list: list[float],
    recall_hits: int,
    recall_total: int,
    raw: dict,
) -> dict:
    answerable = [task for task in tasks if not task["no_match"]]
    no_match = [task for task in tasks if task["no_match"]]
    misses = [task["id"] for task in answerable if not successes.get(task["id"])]
    no_match_misses = [task["id"] for task in no_match if not successes.get(task["id"])]
    return {
        "total_tasks": len(tasks),
        "answerable_tasks": len(answerable),
        "no_match_tasks": len(no_match),
        "answered_correct_cited": len(answerable) - len(misses),
        "no_match_correct": len(no_match) - len(no_match_misses),
        "misses": misses,
        "no_match_misses": no_match_misses,
        "median_tokens": statistics.median(tokens_list) if tokens_list else None,
        "p95_tokens": p95(tokens_list),
        "total_tokens": sum(tokens_list),
        "median_tool_calls": statistics.median(calls_list) if calls_list else None,
        "mean_tool_calls": statistics.mean(calls_list) if calls_list else None,
        "recall_at_5": (recall_hits / recall_total) if recall_total else None,
        "median_latency_ms": statistics.median(latency_list) if latency_list else None,
        "p95_latency_ms": p95(latency_list),
        "tokens_measured": True,
        "successes": {task["id"]: bool(successes.get(task["id"])) for task in tasks},
        "tokens_by_task": {
            task["id"]: raw[task["id"]]["tokens"] for task in tasks
        },
    }


def paired_analysis(
    tasks: list[dict],
    base_metrics: dict,
    compact_metrics: dict,
) -> dict:
    ids = [
        task["id"]
        for task in tasks
        if not task["no_match"]
        and base_metrics["successes"].get(task["id"])
        and compact_metrics["successes"].get(task["id"])
    ]
    base_tokens = [base_metrics["tokens_by_task"][task_id] for task_id in ids]
    compact_tokens = [compact_metrics["tokens_by_task"][task_id] for task_id in ids]
    base_median = statistics.median(base_tokens) if base_tokens else None
    compact_median = statistics.median(compact_tokens) if compact_tokens else None
    reduction = None
    if base_median:
        reduction = (base_median - compact_median) / base_median * 100.0
    return {
        "paired_count": len(ids),
        "paired_task_ids": ids,
        "base_median_tokens": base_median,
        "compact_median_tokens": compact_median,
        "reduction_pct": reduction,
        "target_30_met": bool(reduction is not None and reduction >= 30.0),
    }


def strip_internal(metrics: dict) -> dict:
    return {
        key: value
        for key, value in metrics.items()
        if key not in ("successes", "tokens_by_task")
    }


def main() -> int:
    tasks = load_questions()
    validate_corpus_and_questions(tasks)
    tokenizer_name, count_tokens = make_tokenizer()
    corpus_root = HERE / "corpus"
    projects = make_projects()
    try:
        a_metrics, a_raw = evaluate_grep("grep+files", tasks, count_tokens, corpus_root)
        b_metrics, b_raw = evaluate_fragments_default(
            "fragments-default",
            tasks,
            count_tokens,
            corpus_root,
            projects,
        )
        beq_metrics, beq_raw = evaluate_fragments_equal_budget(
            "fragments-equal-budget",
            tasks,
            count_tokens,
            corpus_root,
            projects,
        )
        c_metrics, c_raw = evaluate_fragments_method(
            "compact-sqlite",
            tasks,
            count_tokens,
            corpus_root,
            projects,
            tokens_budget=250,
        )
    finally:
        shutil.rmtree(next(iter(projects.values())).parent, ignore_errors=True)
    paired_default = paired_analysis(tasks, b_metrics, c_metrics)
    paired_equal = paired_analysis(tasks, beq_metrics, c_metrics)
    full_set = {
        "b_default_correct_cited": b_metrics["answered_correct_cited"],
        "b_equal_correct_cited": beq_metrics["answered_correct_cited"],
        "c_correct_cited": c_metrics["answered_correct_cited"],
        "c_vs_b_default_no_drop": c_metrics["answered_correct_cited"]
        >= b_metrics["answered_correct_cited"],
        "c_vs_b_equal_no_drop": c_metrics["answered_correct_cited"]
        >= beq_metrics["answered_correct_cited"],
    }
    both_targets = paired_default["target_30_met"] and paired_equal["target_30_met"]
    results = {
        "corpus_revision": corpus_revision(),
        "tokenizer": tokenizer_name,
        "tokenizer_fallback": tokenizer_name == "virtudoc-estimate-v1",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "methods": {
            "grep+files": strip_internal(a_metrics),
            "fragments-default": strip_internal(b_metrics),
            "fragments-equal-budget": strip_internal(beq_metrics),
            "compact-sqlite": strip_internal(c_metrics),
        },
        "paired": {
            "fragments-default_vs_compact-sqlite": paired_default,
            "fragments-equal-budget_vs_compact-sqlite": paired_equal,
        },
        "full_set": full_set,
        "target_status": {
            "threshold_pct": 30.0,
            "paired_default_reduction_pct": paired_default["reduction_pct"],
            "paired_equal_reduction_pct": paired_equal["reduction_pct"],
            "default_target_met": paired_default["target_30_met"],
            "equal_budget_target_met": paired_equal["target_30_met"],
            "accuracy_no_drop": full_set["c_vs_b_default_no_drop"],
            "status": "met" if both_targets else "missed",
        },
        "raw": {
            "grep+files": a_raw,
            "fragments-default": b_raw,
            "fragments-equal-budget": beq_raw,
            "compact-sqlite": c_raw,
        },
    }
    output = HERE / "results.json"
    output.write_text(
        json.dumps(results, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(results["methods"], ensure_ascii=False, indent=2))
    print(json.dumps(results["paired"], ensure_ascii=False, indent=2))
    print(json.dumps(results["target_status"], ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
