from __future__ import annotations

import ipaddress
import os
import secrets
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import Any

import anyio
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from . import __version__
from .config import Config, data_dir
from .coverage import IdentifierChecker, assess
from .db import open_db
from .evidence import example_calls
from .fetcher import ensure_pinned_checkout
from .grounding import verify
from .indexer.chunker import Chunker
from .indexer.indexer import (
    IndexLockError,
    LibraryNotFoundError,
    freshness_payload,
    refresh_if_stale,
)
from .logging_setup import get_logger
from .notes import build_notes_payload
from .payload import coverage_message, doc_payload
from .search.compact import build_compact_search, read_reference
from .search.engine import (
    library_outline,
    resolve_libraries,
    search,
    secondary_source_count,
    top_level_sections,
)
from .sql_docs import (
    DocumentPathError,
    DocumentRevisionError,
    DocumentTooLargeError,
    LibrarySourceTypeError,
    upsert_document,
    validate_document_path,
)
from .versions import (
    ResolvedVersion,
    library_version_choices,
    mismatch_payload,
    resolve_environment_version,
    resolve_project_version,
    resolve_vendor_version,
)

logger = get_logger("mcp")

MAX_TOKENS_HARD_LIMIT = 20000

RESOLVE_DESCRIPTION = (
    "Find the documentation library (id like 'local/<name>') for a given library "
    "name and the user's question. Always call this first to get a libraryId, "
    "then call get-library-docs with that id. The version is resolved from the "
    "consuming project's lockfile or manifest (projectPath, defaults to the "
    "server working directory) and the matching release is ranked first. When "
    "that version is not indexed, the response lists the available versions: "
    "ask the user before using another release. If no library is found, register "
    "the documentation source with the 'virtudoc add <path> --name <name>' CLI command."
)

GET_DOCS_DESCRIPTION = (
    "Get documentation of a library for the agent's question or task. "
    "Use a focused query with keywords (library terminology works better than "
    "full sentences). If no match, try mode=outline and retry in the headings’ language. "
    "Output is assembled under a token budget; total_matches "
    "and has_more tell you whether page=2 continues the ranking. Fragments "
    "contain Markdown text, the heading path and the source file path. If "
    "nothing is found, the response contains top-level sections of the library "
    "to help rephrase the query. Use mode='outline' to get the section tree "
    "with token estimates instead of fragments, and 'section' to restrict the "
    "output to one branch (e.g. 'API -> Middleware'). Team notes carry "
    "status='current', 'stale' or 'unknown'; notes_warning lists stale ones. "
    "missing_identifiers lists query identifiers the documentation never "
    "mentions; a note that mentions one carries mentions_missing. "
    "When a stale note contradicts the fragments, follow the fragments and "
    "tell the user the note may be outdated. The response warns with "
    "'version_mismatch' when the indexed docs differ from the version resolved "
    "from the project's lockfile (projectPath, defaults to the server working "
    "directory); follow 'suggested_library_id' when it is present. "
    "Check 'coverage' before using the result: 'none' means the documentation "
    "does not cover the query, 'partial' means identifiers listed in "
    "'missing_identifiers' are not in the documentation at all (they may be "
    "renamed or removed). In both cases do not use those identifiers from "
    "memory; tell the user instead. The response carries 'documentation_version' "
    "— the release (or None for an unversioned working branch) the fragments come from. "
    "Grounding checks the query identifiers against the source of the release "
    "resolved from the project manifest or virtualenv. 'grounding.status' is "
    "'verified' (a declaration was found, not proof of callability or public export), "
    "'code_contradicts' (identifiers in 'grounding.absent' exist in the docs "
    "but not in the installed source — never use them from memory; tell the "
    "user; 'grounding.source_locations' lists the confirmed alternatives), "
    "'not_installed' (the dependency is not installed on this machine — fall "
    "back to 'documentation_version' only and say the installed release could "
    "not be checked), 'unknown' (incomplete scan, do not claim availability) "
    "or 'skipped' (no checkable identifiers in the query). "
    "Apply the same rules to example_grounding for calls in returned code blocks. "
    "Never recommend absent calls, even if a documentation example uses them. "
    "Check symbol_evidence even when matched. Only defined can document a signature. "
    "Never infer a signature from mentioned, example_only, absent or unknown. "
    "Note status current describes freshness only. Check mentions_unverified, mentions_missing "
    "and call_validation. Never recommend incompatible calls, even when verified. "
    "Respect coverage and grounding; never fill gaps from memory. "
    "mode='compact' is opt-in: it returns ranked non-overlapping passages with "
    "path, heading, revision and ref; the token budget applies to the full "
    "serialized compact payload (estimated tokens). With mode='compact', pass "
    "ref without query to read the full passage; stale_reference means the "
    "document changed or was deleted, so rerun the compact search. Pass "
    "continuation to fetch remaining passages; budget_too_small is a documented "
    "minimal error that needs a larger budget."
)


def _project_payload(project: Path, resolved: ResolvedVersion) -> dict[str, str]:
    return {
        "path": str(project),
        "manifest": str(resolved.manifest_path),
        "dependency_name": resolved.dependency_name,
        "dependency_version": resolved.version,
    }


def _grounding_payload(
    conn: sqlite3.Connection,
    config: Config,
    library: sqlite3.Row,
    query: str,
    project_path: str | None,
) -> dict:
    project = Path(project_path).expanduser() if project_path else Path.cwd()
    resolved = resolve_project_version(project, library["name"])
    if resolved is None:
        resolved = resolve_environment_version(project, library["name"])
    if resolved is None:
        resolved = resolve_vendor_version(project, library["name"])
    dep_version = resolved.version if resolved is not None else None
    return verify(
        conn,
        project,
        library["id"],
        library["name"],
        query,
        dep_version,
        config=config,
    )


def build_server(config: Config) -> MCPServer:
    server = MCPServer(
        name="virtudoc",
        version=__version__,
        instructions=(
            "Local documentation provider. Workflow: 1) find-library to "
            "find the library id, 2) get-library-docs with a keyword query. "
            "3) respect 'coverage', 'grounding' and the 'status' of notes; "
            "never fill gaps from memory. Everything runs offline on the user's machine."
        ),
    )
    chunker = Chunker(
        target_tokens=config.get_int("chunk.target_tokens"),
        max_tokens=config.get_int("chunk.max_tokens"),
        overlap_tokens=config.get_int("chunk.overlap_tokens"),
    )
    default_tokens = config.get_int("search.default_tokens")

    def connect() -> closing[sqlite3.Connection]:
        # sqlite3.Connection's own context manager only manages the
        # transaction; without closing() the connection object would leak
        # on every tool call for the lifetime of the server process.
        return closing(open_db(config.db_path))

    @server.tool(name="find-library", description=RESOLVE_DESCRIPTION)
    def find_library(
        libraryName: str,
        query: str,
        projectPath: str | None = None,
    ) -> dict[str, Any]:
        project = Path(projectPath).expanduser() if projectPath else Path.cwd()
        resolved = resolve_project_version(project, libraryName)
        with connect() as conn:
            matches = resolve_libraries(
                conn,
                libraryName,
                query,
                resolved_version=resolved.version if resolved else None,
                resolved_spec=resolved.spec if resolved else None,
            )
            choices = library_version_choices(conn, libraryName)
            if not choices:
                seen: set[str] = set()
                for match in matches:
                    for choice in library_version_choices(conn, match.name):
                        if choice["id"] not in seen:
                            seen.add(choice["id"])
                            choices.append(choice)
        if not matches:
            payload: dict[str, Any] = {
                "libraries": [],
                "message": (
                    "no libraries found; register a documentation source with "
                    "the 'virtudoc add <path> --name <name>' CLI command"
                ),
            }
            if resolved is not None:
                payload["project"] = _project_payload(project, resolved)
            return payload
        payload = {
            "libraries": [
                {
                    "id": match.id,
                    "name": match.name,
                    "description": match.description,
                    "chunk_count": match.chunk_count,
                    "updated_at": match.updated_at,
                    "version": match.version,
                    "channel": match.channel,
                    "version_status": match.version_status,
                }
                for match in matches
            ]
        }
        if choices:
            payload["available_versions"] = choices
        if resolved is not None:
            payload["project"] = _project_payload(project, resolved)
            payload["resolved_version"] = resolved.version
            if not any(match.version_status == "match" for match in matches):
                available = ", ".join(
                    f"{choice['version'] or 'unversioned'} ({choice['id']})" for choice in choices
                )
                payload["version_not_indexed"] = True
                payload["message"] = (
                    f"the project depends on {resolved.dependency_name} "
                    f"{resolved.version} ({resolved.manifest_path.name}), but that "
                    f"version is not indexed (available: {available or 'none'}). "
                    "Ask the user before using another version."
                )
        return payload

    @server.tool(
        name="get-library-docs",
        description=(
            f"{GET_DOCS_DESCRIPTION} The default token budget is {default_tokens}, "
            "taken from search.default_tokens; pass tokens to override it."
        ),
    )
    def get_library_docs(
        libraryId: str,
        query: str | None = None,
        tokens: int = default_tokens,
        language: str | None = None,
        page: int = 1,
        mode: str = "fragments",
        section: str | None = None,
        projectPath: str | None = None,
        ref: str | None = None,
        continuation: str | None = None,
    ) -> dict[str, Any]:
        if mode not in ("fragments", "outline", "compact"):
            raise ToolError(
                f"unsupported mode: {mode!r}; supported: 'fragments', 'outline', 'compact'"
            )
        if mode == "compact":
            budget = min(max(tokens, 1), MAX_TOKENS_HARD_LIMIT)
            if ref is None and not query:
                raise ToolError("query or ref is required")
        else:
            budget = min(max(tokens, 100), MAX_TOKENS_HARD_LIMIT)
            if query is None:
                raise ToolError("query is required")
        page = max(page, 1)
        with connect() as conn:
            lib = conn.execute(
                "SELECT id, name, version FROM libraries WHERE id = ?", (libraryId,)
            ).fetchone()
            if lib is None:
                raise ToolError(
                    f"library not found: {libraryId!r}; "
                    "call find-library to list available libraries"
                )
            # Statuses are computed after the refresh, so they always see the
            # index an agent is about to read (FR-1.6).
            if config.get_bool("index.auto_refresh"):
                refresh_if_stale(conn, libraryId, chunker)
            if mode == "compact":
                if ref is not None:
                    return read_reference(
                        conn, ref, library_id=libraryId, budget=budget, config=config
                    )
                warning = mismatch_payload(conn, libraryId, project_path=projectPath)
                extra = {"version_mismatch": warning} if warning else None
                return build_compact_search(
                    conn,
                    config=config,
                    library_id=libraryId,
                    query=query,
                    budget=budget,
                    language=language,
                    section=section,
                    continuation=continuation,
                    extra=extra,
                )
            freshness = freshness_payload(conn, libraryId)
            checker = IdentifierChecker(conn, libraryId)
            warning = mismatch_payload(conn, libraryId, project_path=projectPath)
            grounding = _grounding_payload(conn, config, lib, query, projectPath)
            limit = config.get_int("coverage.max_identifiers")

            def response_notes(coverage):
                notes = build_notes_payload(
                    conn,
                    libraryId,
                    query,
                    coverage=coverage,
                    limit=limit,
                    budget=config.get_int("notes.max_tokens"),
                    pinned_budget=config.get_int("notes.pinned_max_tokens"),
                    checker=checker,
                )
                for note in notes.notes:
                    if "(" in note.text:
                        checked = _grounding_payload(conn, config, lib, note.text, projectPath)
                        note.call_validation = checked.get("call_validation", [])
                return notes

            if mode == "outline":
                tree = library_outline(conn, libraryId, section=section)
                coverage = assess(
                    conn,
                    libraryId,
                    query,
                    [node.section for node in tree],
                    total_matches=len(tree),
                    outline=True,
                    limit=limit,
                    checker=checker,
                )
                notes = response_notes(coverage)
                return doc_payload(
                    warning,
                    grounding=grounding,
                    library_id=libraryId,
                    documentation_version=lib["version"],
                    source_changed_since_index=freshness["source_changed_since_index"],
                    index_age_seconds=freshness["index_age_seconds"],
                    query=query,
                    context={"mode": "outline", "section": section},
                    coverage=coverage,
                    notes=notes,
                    message=coverage_message(coverage, page=page, has_fragments=True),
                    body_key="sections",
                    body=[node.to_dict() for node in tree],
                    trailing={
                        "total_tokens": sum(node.token_est for node in tree),
                        "other_sources": secondary_source_count(conn, libraryId),
                    },
                )
            result = search(
                conn,
                query,
                library_id=libraryId,
                token_budget=budget,
                max_results=config.get_int("search.max_results"),
                page=page,
                language=language,
                section=section,
                window_tokens=config.get_int("search.snippet_window_tokens"),
            )
            texts = [snippet.text for snippet in result.snippets]
            coverage = assess(
                conn,
                libraryId,
                query,
                texts,
                total_matches=result.total_matches,
                limit=limit,
                checker=checker,
            )
            notes = response_notes(coverage)
            message = coverage_message(
                coverage, page=result.page, has_fragments=bool(result.snippets)
            )
            trailing: dict[str, Any] = {
                "total_tokens": result.total_tokens,
                "total_matches": result.total_matches,
                "has_more": result.has_more,
            }
            example_query = example_calls(texts)
            if example_query:
                trailing["example_grounding"] = _grounding_payload(
                    conn, config, lib, example_query, projectPath
                )
            if not result.snippets and not result.total_matches:
                trailing["sections"] = [
                    {
                        "section": hint.section,
                        "chunk_count": hint.chunk_count,
                        "token_est": hint.token_est,
                    }
                    for hint in top_level_sections(conn, libraryId)
                ]
            return doc_payload(
                warning,
                grounding=grounding,
                library_id=libraryId,
                documentation_version=lib["version"],
                source_changed_since_index=freshness["source_changed_since_index"],
                index_age_seconds=freshness["index_age_seconds"],
                query=query,
                context={"page": result.page},
                coverage=coverage,
                notes=notes,
                message=message,
                body_key="snippets",
                body=[
                    {
                        "library_id": libraryId,
                        "documentation_version": lib["version"],
                        "heading_path": snippet.heading_path,
                        "source": snippet.source,
                        "source_rank": snippet.source_rank,
                        "lines": list(snippet.lines) if snippet.lines else None,
                        "commit": snippet.commit,
                        "text": snippet.text,
                        "score": snippet.score,
                    }
                    for snippet in result.snippets
                ],
                trailing=trailing,
            )

    if config.get_bool("writes.enabled"):

        @server.tool(
            name="upsert-library-doc",
            description=(
                "Write-enabled documentation upsert for a sqlite-backed library only. "
                "Creates a Markdown document or updates it with expectedRevision. "
                "Pass the current revision from a previous call to update; omit "
                "expectedRevision only when creating a new document. Writes are "
                "rejected for file-backed libraries and above writes.max_bytes "
                "(default 256 KiB). The response returns id, library_id, path, "
                "revision and status without the markdown body."
            ),
        )
        def upsert_library_doc(
            libraryId: str,
            path: str,
            markdown: str,
            expectedRevision: int | None = None,
        ) -> dict[str, Any]:
            raw_allowed = config.get("writes.libraries")
            if isinstance(raw_allowed, (list, tuple)):
                allowed = {str(item).strip() for item in raw_allowed if str(item).strip()}
            else:
                allowed = {
                    part.strip() for part in str(raw_allowed or "").split(",") if part.strip()
                }
            max_bytes = config.get_int("writes.max_bytes")
            with connect() as conn:
                row = conn.execute(
                    "SELECT id, name, version, source_type FROM libraries WHERE id = ?",
                    (libraryId,),
                ).fetchone()
                if row is None:
                    raise ToolError(f"library not found: {libraryId!r}")
                if row["source_type"] != "sqlite":
                    raise ToolError(
                        f"library {libraryId!r} is file-backed; "
                        "MCP writes are only allowed for sqlite-backed libraries"
                    )
                if allowed and libraryId not in allowed and row["name"] not in allowed:
                    raise ToolError(f"writes are not allowed for library {libraryId!r}")
                try:
                    rel_path = validate_document_path(path)
                    doc_row = conn.execute(
                        "SELECT id, revision FROM documents WHERE library_id = ? AND rel_path = ?",
                        (libraryId, rel_path),
                    ).fetchone()
                    if doc_row is None:
                        if expectedRevision is not None:
                            raise ToolError(
                                f"revision conflict: expected {expectedRevision}, "
                                "current revision is None"
                            )
                        result = upsert_document(
                            conn,
                            chunker=chunker,
                            library_id=libraryId,
                            path=path,
                            markdown=markdown,
                            max_bytes=max_bytes,
                            expect_new=True,
                        )
                    else:
                        current_revision = int(doc_row["revision"])
                        if expectedRevision is None:
                            raise ToolError(
                                f"revision conflict: current revision is {current_revision}; "
                                "pass expectedRevision to update"
                            )
                        result = upsert_document(
                            conn,
                            chunker=chunker,
                            library_id=libraryId,
                            path=path,
                            markdown=markdown,
                            expected_revision=expectedRevision,
                            max_bytes=max_bytes,
                        )
                except (
                    DocumentPathError,
                    DocumentRevisionError,
                    DocumentTooLargeError,
                    LibrarySourceTypeError,
                    LibraryNotFoundError,
                    ValueError,
                    IndexLockError,
                ) as exc:
                    raise ToolError(str(exc)) from exc
            return result.to_dict()

    return server


def prepare_serve(config: Config) -> None:
    """Reset pinned fetch caches before the transport starts.

    Startup must stay cheap on large corpora: no source is walked or
    hashed here. `get-library-docs` refreshes the requested library
    through `refresh_if_stale` instead.
    """
    with closing(open_db(config.db_path)) as conn:
        rows = conn.execute("SELECT id, source_path FROM libraries ORDER BY id").fetchall()
    for row in rows:
        source = Path(row["source_path"])
        if not (source / ".git").is_dir():
            continue
        pinned = ensure_pinned_checkout(source)
        if pinned:
            logger.info(
                "fetch cache for %s pinned to branch '%s' (reset locally, offline)",
                row["id"],
                pinned,
            )


class BearerAuthMiddleware:
    def __init__(self, app, token: str) -> None:
        self.app = app
        self.expected = b"Bearer " + token.encode("utf-8")

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = dict(scope.get("headers", []))
        authorization = headers.get(b"authorization", b"")
        if not secrets.compare_digest(authorization, self.expected):
            body = b'{"error":"unauthorized"}'
            await send(
                {
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode("ascii")),
                        (b"www-authenticate", b"Bearer"),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return
        await self.app(scope, receive, send)


def _is_loopback_host(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _configured_http_token(config: Config) -> str | None:
    token = os.environ.get("VIRTUDOC_HTTP_TOKEN") or config.values.get("server.http_token")
    return str(token).strip() if token and str(token).strip() else None


def _run_http(server: MCPServer, *, host: str, port: int, token: str | None) -> None:
    import uvicorn

    async def serve() -> None:
        app = server.streamable_http_app(host=host)
        if token is not None:
            app = BearerAuthMiddleware(app, token)
        uvicorn_config = uvicorn.Config(
            app,
            host=host,
            port=port,
            log_level=server.settings.log_level.lower(),
        )
        await uvicorn.Server(uvicorn_config).serve()

    anyio.run(serve)


def run_serve(config: Config, *, http: bool | int = False) -> int:
    print(
        f"virtudoc serve: data directory {data_dir()} (set VIRTUDOC_HOME to override)",
        file=sys.stderr,
    )
    host = config.get_str("server.http_host")
    token = _configured_http_token(config)
    if http and not _is_loopback_host(host) and token is None:
        print(
            "error: non-loopback HTTP requires server.http_token or VIRTUDOC_HTTP_TOKEN",
            file=sys.stderr,
        )
        return 1
    prepare_serve(config)
    server = build_server(config)
    if http:
        port = config.get_int("server.http_port") if http is True else int(http)
        logger.info("starting streamable HTTP transport on %s:%s", host, port)
        _run_http(server, host=host, port=port, token=token)
    else:
        logger.info("starting stdio transport")
        anyio.run(server.run_stdio_async)
    return 0
