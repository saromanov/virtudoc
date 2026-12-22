from __future__ import annotations

import base64
import hashlib
import json

import pytest

from virtudoc.config import Config
from virtudoc.db import open_db
from virtudoc.indexer.chunker import Chunker
from virtudoc.indexer.indexer import add_library, index_library
from virtudoc.notes import add_note
from virtudoc.search.compact import (
    build_compact_search,
    collect_passages,
    decode_continuation,
    decode_ref,
    encode_continuation,
    encode_ref,
    payload_tokens,
    read_reference,
    truncate_passage_text,
)
from virtudoc.sql_docs import delete_document, ensure_sql_library, upsert_document
from virtudoc.tokens import estimate_tokens


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _file_library(name: str, files: dict[str, str], tmp_path, conn, chunker=None):
    source = tmp_path / f"src-{name}"
    source.mkdir()
    for rel_path, text in files.items():
        target = source / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    lib_id = add_library(conn, source, name, version="1.0")
    index_library(conn, lib_id, chunker or Chunker())
    return lib_id


def _payload(result) -> dict:
    assert result.content
    return json.loads(result.content[0].text)


PAYMENTS_MD = """# Payments

## Retry

Send the original idempotency key in the X-Payment-Replay header.

## Unrelated

This section talks about invoices only.
"""


def test_ref_continuation_and_truncate_helpers():
    digest = hashlib.sha256(b"chunk text").hexdigest()[:16]
    ref = encode_ref("local/demo", "uid-1", 2, 7, "chunk text")
    assert ref.startswith("v1.")
    assert decode_ref(ref) == ("local/demo", "uid-1", 2, 7, digest)
    raw = base64.urlsafe_b64decode(ref[3:] + "=" * (-len(ref[3:]) % 4))
    assert json.loads(raw) == ["local/demo", "uid-1", 2, 7, digest]
    assert decode_ref("v1.!!!") is None
    assert decode_ref("v2." + ref[3:]) is None
    assert decode_ref("") is None

    continuation = encode_continuation(4)
    assert continuation.startswith("c1.")
    assert decode_continuation(continuation) == 4
    assert decode_continuation("c1.!!!") is None
    assert decode_continuation("c2." + continuation[3:]) is None

    text = "Short sentence one. Short sentence two."
    assert payload_tokens({"a": "b"}) == estimate_tokens(
        json.dumps({"a": "b"}, ensure_ascii=False, indent=2)
    )
    assert truncate_passage_text(text, 100) == text
    trimmed = truncate_passage_text(text, 5)
    assert trimmed.endswith("…")
    assert estimate_tokens(trimmed) <= 5

    code = "```python\n" + "value = compute(step)\n" * 40 + "```"
    code_trimmed = truncate_passage_text(code, 20)
    assert estimate_tokens(code_trimmed) <= 20
    assert code_trimmed.count("```") % 2 == 0
    assert code_trimmed.endswith("…")
    assert truncate_passage_text(code, 0) == ""


def test_compact_finds_exact_identifier_file_and_sql(tmp_path, conn):
    lib_id = _file_library("payfile", {"payments.md": PAYMENTS_MD}, tmp_path, conn)
    payload = build_compact_search(
        conn, config=Config(), library_id=lib_id, query="X-Payment-Replay", budget=1000
    )
    assert payload["library_id"] == lib_id
    assert payload["mode"] == "compact"
    assert payload["documentation_version"] == "1.0"
    assert payload["passages"]
    assert any("X-Payment-Replay" in item["text"] for item in payload["passages"])
    for item in payload["passages"]:
        assert item["path"] == "payments.md"
        assert item["revision"] == 1
        assert "Unrelated" not in item["heading"]
        assert decode_ref(item["ref"]) is not None
    assert payload["estimated_tokens"] == payload_tokens(payload)
    assert payload_tokens(payload) <= 1000

    upsert_document(
        conn,
        chunker=Chunker(),
        name="paysql",
        version="1.0",
        path="payments.md",
        markdown=PAYMENTS_MD,
    )
    sql_payload = build_compact_search(
        conn, config=Config(), library_id="local/paysql", query="X-Payment-Replay", budget=1000
    )
    assert any("X-Payment-Replay" in item["text"] for item in sql_payload["passages"])
    assert sql_payload["passages"][0]["path"] == "payments.md"


def test_compact_cyrillic_and_no_match_payload(tmp_path, conn):
    lib_id = _file_library(
        "cyr",
        {"queue.md": ("# Очередь\n\nКонвейер обработки событий доставляет данные подписчикам.\n")},
        tmp_path,
        conn,
    )
    matched = build_compact_search(
        conn, config=Config(), library_id=lib_id, query="конвейер подписчикам", budget=800
    )
    assert matched["passages"]
    assert "Конвейер обработки событий" in matched["passages"][0]["text"]

    missing = build_compact_search(
        conn, config=Config(), library_id=lib_id, query="абракадабраздесьнет", budget=400
    )
    assert missing["passages"] == []
    assert "sections" not in missing
    assert "snippets" not in missing
    assert "no matching passages" in missing["message"]
    assert payload_tokens(missing) <= 400


def test_compact_dedupes_overlapping_chunk_passages(tmp_path, conn):
    paragraphs = [
        f"Paragraph {index} carries filler words alpha beta gamma delta epsilon."
        for index in range(8)
    ]
    body = "\n\n".join(paragraphs[:4])
    boundary = "The overlapneedle marker sentence stays unique."
    tail = "\n\n".join(paragraphs[4:])
    markdown = f"# Boundary\n\n{body}\n\n{boundary}\n\n{tail}\n"
    chunker = Chunker(target_tokens=40, max_tokens=90, overlap_tokens=30)
    lib_id = _file_library("overlap", {"boundary.md": markdown}, tmp_path, conn, chunker=chunker)
    passages, total = collect_passages(conn, lib_id, "overlapneedle")
    assert total >= 1
    assert len(passages) == 1
    assert "overlapneedle" in passages[0].text
    payload = build_compact_search(
        conn, config=Config(), library_id=lib_id, query="overlapneedle", budget=800
    )
    assert len(payload["passages"]) == 1


def test_compact_code_example_intact_and_oversized_closed(tmp_path, conn):
    code_md = "# Code\n\nRun the worker:\n\n```python\nworker.start(queue)\nworker.wait()\n```\n"
    lib_id = _file_library("codeok", {"code.md": code_md}, tmp_path, conn)
    payload = build_compact_search(
        conn, config=Config(), library_id=lib_id, query="worker.start", budget=1000
    )
    code_passage = next(
        item for item in payload["passages"] if "worker.start(queue)" in item["text"]
    )
    assert "```python\nworker.start(queue)\nworker.wait()\n```" in code_passage["text"]
    assert code_passage["text"].count("```") % 2 == 0

    big_code = "```python\n" + "worker.start(step_value)\n" * 80 + "```"
    big_id = _file_library("codebig", {"big.md": f"# Big Code\n\n{big_code}\n"}, tmp_path, conn)
    budget = 180
    trimmed = build_compact_search(
        conn, config=Config(), library_id=big_id, query="worker.start", budget=budget
    )
    assert "error" not in trimmed
    assert payload_tokens(trimmed) <= budget
    assert trimmed.get("truncated") is True
    assert trimmed["passages"]
    text = trimmed["passages"][0]["text"]
    assert trimmed["passages"][0].get("truncated") is True
    assert text.count("```") % 2 == 0
    assert text.endswith("…")


def _multi_passage_library(tmp_path, conn):
    files = {}
    for index in range(4):
        files[f"part{index}.md"] = (
            f"# Part {index}\n\n"
            f"The continuationmarker sentence number{index} uses unique word{index}.\n"
        )
    return _file_library("cont", files, tmp_path, conn)


def test_compact_budgets_notes_and_continuation(tmp_path, conn):
    files = {
        f"budget{index}.md": (
            f"# Budget {index}\n\n"
            f"Section budgetmarker sentence number{index} describes flow{index}.\n"
        )
        for index in range(3)
    }
    lib_id = _file_library("budgets", files, tmp_path, conn)
    add_note(
        conn,
        lib_id,
        "Team convention: budgetmarker needs the retry flow.",
        no_anchor=True,
    )
    cfg = Config()
    for budget in (600, 250, 120, 60):
        payload = build_compact_search(
            conn, config=cfg, library_id=lib_id, query="budgetmarker", budget=budget
        )
        if "error" in payload:
            assert payload["error"] == "budget_too_small"
            assert isinstance(payload["min_tokens"], int)
            assert payload["message"] == "token budget is too small for a compact response"
        else:
            assert payload_tokens(payload) <= budget
            assert payload["estimated_tokens"] == payload_tokens(payload)
            if "notes" in payload:
                assert any("budgetmarker" in note["text"] for note in payload["notes"])
    generous = build_compact_search(
        conn, config=cfg, library_id=lib_id, query="budgetmarker", budget=600
    )
    assert generous["notes"]
    assert payload_tokens(generous) <= 600

    von = _multi_passage_library(tmp_path, conn)
    all_passages, _ = collect_passages(conn, von, "continuationmarker")
    assert len(all_passages) >= 2
    seen: list[str] = []
    continuation = None
    page_budget = 140
    first = build_compact_search(
        conn, config=cfg, library_id=von, query="continuationmarker", budget=page_budget
    )
    assert "error" not in first
    assert first.get("truncated") is True
    assert first.get("continuation")
    assert payload_tokens(first) <= page_budget
    current = first
    pages = 0
    while True:
        pages += 1
        for item in current["passages"]:
            assert item["text"] not in seen
            seen.append(item["text"])
        continuation = current.get("continuation")
        if not continuation:
            break
        assert pages < 10
        current = build_compact_search(
            conn,
            config=cfg,
            library_id=von,
            query="continuationmarker",
            budget=page_budget,
            continuation=continuation,
        )
        assert "error" not in current
        assert payload_tokens(current) <= page_budget
    assert len(seen) >= 2
    assert len(seen) <= len(all_passages)
    assert decode_continuation(encode_continuation(0)) == 0

    malformed = build_compact_search(
        conn,
        config=cfg,
        library_id=von,
        query="continuationmarker",
        budget=300,
        continuation="broken",
    )
    assert malformed == {
        "error": "invalid_continuation",
        "message": "malformed continuation token",
    }


def test_compact_tiny_budget_minimal_error(tmp_path, conn):
    lib_id = _file_library("tiny", {"payments.md": PAYMENTS_MD}, tmp_path, conn)
    payload = build_compact_search(
        conn, config=Config(), library_id=lib_id, query="X-Payment-Replay", budget=5
    )
    assert payload["error"] == "budget_too_small"
    assert isinstance(payload["min_tokens"], int)
    assert payload["min_tokens"] > 5
    assert payload["message"] == "token budget is too small for a compact response"

    below = build_compact_search(
        conn,
        config=Config(),
        library_id=lib_id,
        query="X-Payment-Replay",
        budget=payload["min_tokens"] - 1,
    )
    assert below["error"] == "budget_too_small"
    assert below["min_tokens"] == payload["min_tokens"]


def test_reference_read_trim_update_delete_recreate(tmp_path, conn):
    long_text = (
        "# Long\n\n"
        "Reference marker sentence refmarker explains the protocol. "
        + "Additional detail sentence repeats value repeatedly. "
        * 80
    )
    created = upsert_document(
        conn,
        chunker=Chunker(),
        name="refdoc",
        path="long.md",
        markdown=long_text,
    )
    found = build_compact_search(
        conn,
        config=Config(),
        library_id=created.library_id,
        query="refmarker",
        budget=1000,
    )
    ref = found["passages"][0]["ref"]
    full = read_reference(conn, ref, budget=5000)
    assert full["mode"] == "compact"
    assert full["ref"] == ref
    assert full["library_id"] == created.library_id
    assert full["passage"]["path"] == "long.md"
    assert full["passage"]["revision"] == 1
    assert full["passage"]["ref"] == ref
    assert "refmarker" in full["passage"]["text"]
    assert full["estimated_tokens"] == payload_tokens(full)
    assert payload_tokens(full) <= 5000
    assert "truncated" not in full

    trimmed = read_reference(conn, ref, budget=200)
    assert "error" not in trimmed
    assert trimmed["truncated"] is True
    assert trimmed["passage"].get("truncated") is True
    assert payload_tokens(trimmed) <= 200
    assert trimmed["estimated_tokens"] == payload_tokens(trimmed)

    stale = read_reference(conn, ref, budget=500, library_id="local/other")
    assert stale["error"] == "stale_reference"
    assert stale["stale_reference"] is True
    assert "passage" not in stale
    assert "text" not in stale

    malformed = read_reference(conn, "not-a-ref", budget=500)
    assert malformed == {
        "error": "invalid_reference",
        "message": "malformed passage reference",
    }

    updated = upsert_document(
        conn,
        chunker=Chunker(),
        name="refdoc",
        path="long.md",
        markdown="# Long\n\nChanged body no marker left.\n",
    )
    assert updated.revision == 2
    after_update = read_reference(conn, ref, budget=500)
    assert after_update["error"] == "stale_reference"
    assert "passage" not in after_update
    assert "refmarker" not in json.dumps(after_update)

    found_new = build_compact_search(
        conn,
        config=Config(),
        library_id=created.library_id,
        query="marker",
        budget=1000,
    )
    new_ref = found_new["passages"][0]["ref"]
    delete_document(conn, name="refdoc", path="long.md")
    assert read_reference(conn, new_ref, budget=500)["error"] == "stale_reference"

    recreated = upsert_document(
        conn,
        chunker=Chunker(),
        name="refdoc",
        path="long.md",
        markdown="# Long\n\nChanged body no marker left.\n",
    )
    assert recreated.status == "created"
    recycled = read_reference(conn, new_ref, budget=500)
    assert recycled["error"] == "stale_reference"
    assert "passage" not in recycled


def test_file_edit_invalidates_reference(tmp_path, conn):
    source = tmp_path / "edit-src"
    source.mkdir()
    (source / "guide.md").write_text(PAYMENTS_MD, encoding="utf-8")
    lib_id = add_library(conn, source, "editdoc", version="1.0")
    index_library(conn, lib_id, Chunker())
    payload = build_compact_search(
        conn, config=Config(), library_id=lib_id, query="X-Payment-Replay", budget=1000
    )
    ref = payload["passages"][0]["ref"]
    assert "error" not in read_reference(conn, ref, budget=500)

    (source / "guide.md").write_text(
        "# Payments\n\n## Retry\n\nReplacement text without the old header.\n",
        encoding="utf-8",
    )
    index_library(conn, lib_id, Chunker())
    stale = read_reference(conn, ref, budget=500)
    assert stale["error"] == "stale_reference"
    assert stale["stale_reference"] is True
    assert "passage" not in stale


def test_cli_compact_ref_and_default_output_unchanged(home, docs_dir, capsys):
    from virtudoc.cli import main

    (docs_dir / "payments.md").write_text(PAYMENTS_MD, encoding="utf-8")
    assert main(["add", str(docs_dir), "--name", "demo", "--version", "1.0"]) == 0
    capsys.readouterr()

    assert main(["search", "middleware", "--name", "demo"]) == 0
    default_out = capsys.readouterr().out
    assert "fragments:" in default_out
    assert "## [" in default_out

    assert (
        main(
            [
                "search",
                "X-Payment-Replay",
                "--name",
                "demo",
                "--compact",
                "--tokens",
                "400",
            ]
        )
        == 0
    )
    compact_out = capsys.readouterr().out.strip()
    assert compact_out.startswith("{") and compact_out.endswith("}")
    payload = json.loads(compact_out)
    assert payload["mode"] == "compact"
    assert payload["passages"]
    assert payload_tokens(payload) <= 400
    assert "fragments:" not in compact_out
    ref = payload["passages"][0]["ref"]

    assert main(["search", "--compact", "--ref", ref, "--tokens", "2000"]) == 0
    read_out = capsys.readouterr().out.strip()
    read_payload = json.loads(read_out)
    assert read_payload["passage"]["ref"] == ref
    assert read_payload["passage"]["text"]

    assert (
        main(
            [
                "search",
                "X-Payment-Replay",
                "--name",
                "demo",
                "--mode",
                "compact",
                "--tokens",
                "400",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["mode"] == "compact"

    assert (
        main(
            [
                "search",
                "X-Payment-Replay",
                "--name",
                "demo",
                "--compact",
                "--tokens",
                "5",
            ]
        )
        == 0
    )
    tiny = json.loads(capsys.readouterr().out)
    assert tiny["error"] == "budget_too_small"
    assert "min_tokens" in tiny

    assert main(["search", "X-Payment-Replay", "--compact"]) == 1
    assert "compact search requires --name" in capsys.readouterr().err
    assert (
        main(
            [
                "search",
                "X-Payment-Replay",
                "--name",
                "demo",
                "--outline",
                "--compact",
            ]
        )
        == 1
    )
    assert "cannot be combined" in capsys.readouterr().err


@pytest.mark.anyio
async def test_mcp_compact_search_ref_stale_and_wrong_library(tmp_path, home, docs_dir):
    from virtudoc.mcp_server import build_server

    with open_db(Config().db_path) as conn:
        created = upsert_document(
            conn,
            chunker=Chunker(),
            name="pay",
            version="1.0",
            path="payments.md",
            markdown=PAYMENTS_MD,
        )
        other = ensure_sql_library(conn, "other", version="1.0")
        conn.commit()
        add_library(conn, docs_dir, "filedemo", version="1.0")

    server = build_server(Config())
    tools = await server.list_tools()
    assert {tool.name for tool in tools} == {"find-library", "get-library-docs"}

    result = await server.call_tool(
        "get-library-docs",
        {
            "libraryId": created.library_id,
            "query": "X-Payment-Replay",
            "mode": "compact",
            "tokens": 600,
        },
    )
    payload = _payload(result)
    assert payload["mode"] == "compact"
    assert payload["passages"]
    assert "grounding" not in payload
    assert "example_grounding" not in payload
    assert "snippets" not in payload
    assert payload_tokens(payload) <= 600
    ref = payload["passages"][0]["ref"]

    read_result = await server.call_tool(
        "get-library-docs",
        {"libraryId": created.library_id, "ref": ref, "mode": "compact", "tokens": 3000},
    )
    read_payload = _payload(read_result)
    assert read_payload["passage"]["ref"] == ref
    assert read_payload["passage"]["text"]

    wrong = await server.call_tool(
        "get-library-docs",
        {"libraryId": other, "ref": ref, "mode": "compact", "tokens": 3000},
    )
    wrong_payload = _payload(wrong)
    assert wrong_payload["error"] == "stale_reference"
    assert wrong_payload["stale_reference"] is True
    assert "passage" not in wrong_payload
    assert "X-Payment-Replay" not in json.dumps(wrong_payload)

    malformed = await server.call_tool(
        "get-library-docs",
        {"libraryId": created.library_id, "ref": "broken", "mode": "compact", "tokens": 100},
    )
    assert _payload(malformed)["error"] == "invalid_reference"

    tiny = await server.call_tool(
        "get-library-docs",
        {
            "libraryId": created.library_id,
            "query": "X-Payment-Replay",
            "mode": "compact",
            "tokens": 5,
        },
    )
    tiny_payload = _payload(tiny)
    assert tiny_payload["error"] == "budget_too_small"
    assert tiny_payload["min_tokens"] > 5

    with open_db(Config().db_path) as conn:
        upsert_document(
            conn,
            chunker=Chunker(),
            name="pay",
            version="1.0",
            path="payments.md",
            markdown="# Payments\n\nReplaced content entirely.\n",
        )
    stale = await server.call_tool(
        "get-library-docs",
        {"libraryId": created.library_id, "ref": ref, "mode": "compact", "tokens": 3000},
    )
    stale_payload = _payload(stale)
    assert stale_payload["error"] == "stale_reference"
    assert stale_payload["stale_reference"] is True
    assert "passage" not in stale_payload

    from mcp.server.mcpserver.exceptions import ToolError

    with pytest.raises(ToolError):
        await server.call_tool(
            "get-library-docs", {"libraryId": created.library_id, "mode": "compact"}
        )
    with pytest.raises(ToolError):
        await server.call_tool(
            "get-library-docs", {"libraryId": created.library_id, "mode": "fragments"}
        )
    with pytest.raises(ToolError):
        await server.call_tool(
            "get-library-docs",
            {"libraryId": created.library_id, "query": "x", "mode": "unknown"},
        )


@pytest.mark.anyio
async def test_mcp_upsert_tool_config_allowlist_and_errors(tmp_path, home, docs_dir):
    from mcp.server.mcpserver.exceptions import ToolError

    from virtudoc.mcp_server import build_server

    with open_db(Config().db_path) as conn:
        sql_lib = ensure_sql_library(conn, "docsql", version="1.0")
        conn.commit()
        add_library(conn, docs_dir, "filedemo", version="1.0")

    default_server = build_server(Config())
    assert {tool.name for tool in await default_server.list_tools()} == {
        "find-library",
        "get-library-docs",
    }

    config = Config()
    config.values["writes.enabled"] = True
    server = build_server(config)
    names = {tool.name for tool in await server.list_tools()}
    assert names == {"find-library", "get-library-docs", "upsert-library-doc"}

    markdown = "# Guide\n\n## Usage\n\nUpsert tool marker upsertmarker value.\n"
    created = _payload(
        await server.call_tool(
            "upsert-library-doc",
            {
                "libraryId": sql_lib,
                "path": "guide.md",
                "markdown": markdown,
            },
        )
    )
    assert set(created) == {"id", "library_id", "path", "revision", "status"}
    assert created["status"] == "created"
    assert created["revision"] == 1
    assert "upsertmarker" not in json.dumps(created)
    assert "markdown" not in created
    assert "text" not in created

    compact = _payload(
        await server.call_tool(
            "get-library-docs",
            {
                "libraryId": sql_lib,
                "query": "upsertmarker",
                "mode": "compact",
                "tokens": 500,
            },
        )
    )
    assert compact["passages"]
    ref = compact["passages"][0]["ref"]

    with pytest.raises(ToolError, match="current revision is 1"):
        await server.call_tool(
            "upsert-library-doc",
            {
                "libraryId": sql_lib,
                "path": "guide.md",
                "markdown": markdown,
            },
        )
    with pytest.raises(ToolError, match="revision conflict"):
        await server.call_tool(
            "upsert-library-doc",
            {
                "libraryId": sql_lib,
                "path": "guide.md",
                "markdown": markdown,
                "expectedRevision": 99,
            },
        )

    updated_markdown = "# Guide\n\n## Usage\n\nUpdated upsertmarker text.\n"
    updated = _payload(
        await server.call_tool(
            "upsert-library-doc",
            {
                "libraryId": sql_lib,
                "path": "guide.md",
                "markdown": updated_markdown,
                "expectedRevision": 1,
            },
        )
    )
    assert updated["status"] == "updated"
    assert updated["revision"] == 2
    assert updated["id"] == created["id"]

    stale = _payload(
        await server.call_tool(
            "get-library-docs",
            {"libraryId": sql_lib, "ref": ref, "mode": "compact", "tokens": 2000},
        )
    )
    assert stale["error"] == "stale_reference"
    assert stale["stale_reference"] is True
    assert "passage" not in stale

    with pytest.raises(ToolError, match="revision conflict"):
        await server.call_tool(
            "upsert-library-doc",
            {
                "libraryId": sql_lib,
                "path": "new.md",
                "markdown": "# New\n\nText.\n",
                "expectedRevision": 1,
            },
        )

    with pytest.raises(ToolError, match="revision conflict"):
        await server.call_tool(
            "upsert-library-doc",
            {
                "libraryId": sql_lib,
                "path": "guide.md",
                "markdown": updated_markdown,
                "expectedRevision": 1,
            },
        )

    with pytest.raises(ToolError, match="file-backed"):
        await server.call_tool(
            "upsert-library-doc",
            {
                "libraryId": "local/filedemo",
                "path": "x.md",
                "markdown": "# X\n\nText.\n",
            },
        )

    allow = Config()
    allow.values["writes.enabled"] = True
    allow.values["writes.libraries"] = " local/other , docs-by-name "
    allow_server = build_server(allow)
    with pytest.raises(ToolError, match="not allowed"):
        await allow_server.call_tool(
            "upsert-library-doc",
            {
                "libraryId": sql_lib,
                "path": "guide.md",
                "markdown": updated_markdown,
                "expectedRevision": 2,
            },
        )
    allow.values["writes.libraries"] = [" docs-by-name ", sql_lib]
    allowed = _payload(
        await allow_server.call_tool(
            "upsert-library-doc",
            {
                "libraryId": sql_lib,
                "path": "guide.md",
                "markdown": updated_markdown,
                "expectedRevision": 2,
            },
        )
    )
    assert allowed["status"] == "unchanged"

    allow.values["writes.libraries"] = ("docsql",)
    allowed_by_name = _payload(
        await allow_server.call_tool(
            "upsert-library-doc",
            {
                "libraryId": sql_lib,
                "path": "named.md",
                "markdown": "# Named\n\nOk.\n",
            },
        )
    )
    assert allowed_by_name["status"] == "created"

    small = Config()
    small.values["writes.enabled"] = True
    small.values["writes.max_bytes"] = 16
    small_server = build_server(small)
    with pytest.raises(ToolError, match="exceeds the limit"):
        await small_server.call_tool(
            "upsert-library-doc",
            {
                "libraryId": sql_lib,
                "path": "big.md",
                "markdown": "# Too large markdown body",
            },
        )


@pytest.mark.anyio
async def test_compact_pretty_budget_and_mcp_content_text(tmp_path, home):
    from virtudoc.mcp_server import build_server

    docs = tmp_path / "prettydocs"
    docs.mkdir()
    for index in range(3):
        (docs / f"{index}.md").write_text(
            f"# D\n\nqmarker s{index}.\n",
            encoding="utf-8",
        )
    with open_db(Config().db_path) as conn:
        lib_id = add_library(conn, docs, "p", version="1.0")
        index_library(conn, lib_id, Chunker())
        add_note(conn, lib_id, "qmarker note.", no_anchor=True)

    budget = 120
    payload = build_compact_search(
        conn, config=Config(), library_id=lib_id, query="qmarker", budget=budget
    )
    assert "error" not in payload
    assert payload["estimated_tokens"] == payload_tokens(payload)
    pretty_tokens = estimate_tokens(json.dumps(payload, ensure_ascii=False, indent=2))
    assert pretty_tokens <= budget
    assert payload_tokens(payload) <= budget

    server = build_server(Config())
    result = await server.call_tool(
        "get-library-docs",
        {
            "libraryId": lib_id,
            "query": "qmarker",
            "mode": "compact",
            "tokens": budget,
        },
    )
    mcp_payload = _payload(result)
    assert "error" not in mcp_payload
    mcp_text = result.content[0].text
    assert estimate_tokens(mcp_text) <= budget
    assert mcp_payload["estimated_tokens"] == estimate_tokens(mcp_text)


def test_compact_error_payloads_respect_tiny_budget(tmp_path, conn):
    created = upsert_document(
        conn,
        chunker=Chunker(),
        name="errbudget",
        path="guide.md",
        markdown="# Guide\n\nerrmarker original sentence.\n",
    )
    found = build_compact_search(
        conn,
        config=Config(),
        library_id=created.library_id,
        query="errmarker",
        budget=1000,
    )
    ref = found["passages"][0]["ref"]

    upsert_document(
        conn,
        chunker=Chunker(),
        name="errbudget",
        path="guide.md",
        markdown="# Guide\n\nChanged content.\n",
    )
    stale_large = read_reference(conn, ref, budget=10000)
    assert stale_large["error"] == "stale_reference"
    assert stale_large["stale_reference"] is True
    stale_tokens = payload_tokens(stale_large)
    stale_small = read_reference(conn, ref, budget=5)
    assert stale_small["error"] == "budget_too_small"
    assert stale_small["min_tokens"] == stale_tokens
    assert stale_small["message"] == "token budget is too small for a compact response"

    invalid_large = read_reference(conn, "malformed", budget=10000)
    assert invalid_large["error"] == "invalid_reference"
    invalid_tokens = payload_tokens(invalid_large)
    invalid_small = read_reference(conn, "malformed", budget=5)
    assert invalid_small["error"] == "budget_too_small"
    assert invalid_small["min_tokens"] == invalid_tokens

    continuation_large = build_compact_search(
        conn,
        config=Config(),
        library_id=created.library_id,
        query="errmarker",
        budget=10000,
        continuation="malformed",
    )
    assert continuation_large["error"] == "invalid_continuation"
    continuation_tokens = payload_tokens(continuation_large)
    continuation_small = build_compact_search(
        conn,
        config=Config(),
        library_id=created.library_id,
        query="errmarker",
        budget=5,
        continuation="malformed",
    )
    assert continuation_small["error"] == "budget_too_small"
    assert continuation_small["min_tokens"] == continuation_tokens


def test_compact_continuation_skips_unfit_candidate(tmp_path, conn):
    docs = tmp_path / "skipdocs"
    docs.mkdir()
    (docs / "a.md").write_text("# A\n\nfmarker alpha one.\n", encoding="utf-8")
    long_name = "b" + "x" * 150 + ".md"
    (docs / long_name).write_text("# " + "H" * 150 + "\n\nfmarker beta two.\n", encoding="utf-8")
    (docs / "c.md").write_text("# C\n\nfmarker gamma three.\n", encoding="utf-8")
    lib_id = add_library(conn, docs, "skip", version="1.0")
    index_library(conn, lib_id, Chunker())
    passages, _ = collect_passages(conn, lib_id, "fmarker")
    assert len(passages) == 3

    budget = 120
    first = build_compact_search(
        conn, config=Config(), library_id=lib_id, query="fmarker", budget=budget
    )
    assert "error" not in first
    assert payload_tokens(first) <= budget
    assert [item["path"] for item in first["passages"]] == ["a.md"]
    assert first["truncated"] is True
    assert decode_continuation(first["continuation"]) == 2

    second = build_compact_search(
        conn,
        config=Config(),
        library_id=lib_id,
        query="fmarker",
        budget=budget,
        continuation=first["continuation"],
    )
    assert "error" not in second
    assert payload_tokens(second) <= budget
    assert [item["path"] for item in second["passages"]] == ["c.md"]
    assert not second.get("continuation")

    only_two = tmp_path / "skipdocs2"
    only_two.mkdir()
    (only_two / "a.md").write_text("# A\n\nfmarker alpha one.\n", encoding="utf-8")
    (only_two / long_name).write_text(
        "# " + "H" * 150 + "\n\nfmarker beta two.\n", encoding="utf-8"
    )
    lib_two = add_library(conn, only_two, "skip2", version="1.0")
    index_library(conn, lib_two, Chunker())
    last_fail = build_compact_search(
        conn, config=Config(), library_id=lib_two, query="fmarker", budget=budget
    )
    assert "error" not in last_fail
    assert payload_tokens(last_fail) <= budget
    assert [item["path"] for item in last_fail["passages"]] == ["a.md"]
    assert not last_fail.get("continuation")


def test_compact_drops_optional_before_trimming_full_passage(tmp_path, conn):
    sentence = (
        "The optionmarker passage carries a complete detailed explanation of protocol "
        "behavior and describes every required interaction between the local client "
        "and remote service without any truncation at all."
    )
    lib_id = _file_library(
        "opt",
        {"opt.md": f"# Option\n\n## Section\n\n{sentence}\n"},
        tmp_path,
        conn,
    )
    add_note(conn, lib_id, "optionmarker note.", no_anchor=True)
    extra = {"version_mismatch": {"project_version": "2.0.0"}}
    cfg = Config()
    full = build_compact_search(
        conn,
        config=cfg,
        library_id=lib_id,
        query="optionmarker",
        budget=1000,
        extra=extra,
    )
    assert full.get("notes")
    assert full.get("version_mismatch")
    assert len(full["passages"]) == 1
    full_text = full["passages"][0]["text"]
    assert "optionmarker" in full_text
    assert not full.get("truncated")
    assert not full["passages"][0].get("truncated")

    strict = Config()
    strict.values["notes.max_tokens"] = 0
    strict.values["notes.pinned_max_tokens"] = 0
    bare = build_compact_search(
        conn,
        config=strict,
        library_id=lib_id,
        query="optionmarker",
        budget=1000,
    )
    assert bare["passages"][0]["text"] == full_text
    bare_tokens = payload_tokens(bare)

    tight = build_compact_search(
        conn,
        config=cfg,
        library_id=lib_id,
        query="optionmarker",
        budget=bare_tokens,
        extra=extra,
    )
    assert "error" not in tight
    assert payload_tokens(tight) <= bare_tokens
    assert "notes" not in tight
    assert "version_mismatch" not in tight
    assert tight["passages"][0]["text"] == full_text
    assert not tight["passages"][0].get("truncated")
    assert not tight.get("truncated")
    assert tight["estimated_tokens"] == payload_tokens(tight)


def test_compact_topic_only_match_returns_passage(tmp_path, conn):
    lib_id = _file_library(
        "topic",
        {
            "guide.md": "# Руководство\n\nПросто текст без ключевых совпадений.\n",
            "api-reference.md": "# Other\n\nAnother plain sentence here.\n",
            "codetopic.md": (
                "# CodeTopic\n\n```python\nvalue = compute()\n```\n\n"
                "First prose sentence afterwards.\n"
            ),
        },
        tmp_path,
        conn,
    )
    heading_hit = build_compact_search(
        conn, config=Config(), library_id=lib_id, query="руководство", budget=500
    )
    assert heading_hit["passages"]
    heading_passage = heading_hit["passages"][0]
    assert heading_passage["path"] == "guide.md"
    assert "Руководство" in heading_passage["heading"]
    assert heading_passage["text"] == "Просто текст без ключевых совпадений."

    path_hit = build_compact_search(
        conn, config=Config(), library_id=lib_id, query="reference", budget=500
    )
    assert path_hit["passages"]
    path_passage = path_hit["passages"][0]
    assert path_passage["path"] == "api-reference.md"
    assert path_passage["text"] == "Another plain sentence here."

    code_topic = build_compact_search(
        conn, config=Config(), library_id=lib_id, query="CodeTopic", budget=500
    )
    assert code_topic["passages"]
    code_passage = next(item for item in code_topic["passages"] if item["path"] == "codetopic.md")
    assert "CodeTopic" in code_passage["heading"]
    assert code_passage["text"] == "First prose sentence afterwards."
