# Getting Started

This walkthrough takes about five minutes and needs no network except the
initial clone.

## 1. Register a documentation source

```bash
virtudoc add /path/to/docs --name mylib --version 2.1.0
```

Output shows indexing statistics: how many files were processed, reindexed,
skipped, removed, and how many errors occurred.

## 2. Look at the index

```bash
virtudoc list
```

Shows every registered library: identifier, source path, document and chunk
counts, index size and last update time.

## 3. Search from the terminal

```bash
virtudoc search "how do I authenticate a request"
virtudoc search "middleware pipeline" --name mylib
virtudoc search "anything" --name mylib --outline
```

The terminal runs the same ranking and prints the fragments: Markdown text,
the heading path and the source file path, plus project notes when they match
the query. The MCP response adds the `coverage`, `missing_identifiers` and
`version_mismatch` blocks, and refreshes a stale index before searching.

## 4. Attach a team note

```bash
virtudoc note add mylib --text "We always set timeout=30s on outbound calls."
```

From now on, agents asking about timeouts receive this convention together
with the documentation.

## 5. Warn about version drift

```bash
virtudoc init /path/to/consuming/project
virtudoc init /path/to/consuming/project --link
virtudoc doctor
```

`init` scans the project's manifests, reports which dependencies have
registered documentation and whether the versions agree, and lists
dependencies without docs. It changes nothing unless you pass `--link`.
Linking reads the dependency manifest (pyproject.toml, package.json,
requirements.txt, go.mod, uv.lock, poetry.lock or Pipfile.lock) and records
the expected version. If it diverges from the indexed docs version,
`get-library-docs` output starts with a `version_mismatch` warning, and
`doctor` reports the drift.

## 6. Connect an agent

Add the MCP server to your agent (see [MCP integration](mcp.md) for
copy-paste configs for Codex, Claude Code, Cursor and OpenCode), then ask the
agent about `mylib`. It will resolve the library id and fetch the docs
itself.

## Keeping the index fresh

Editing a source file is enough: the next agent session reindexes changed
files automatically on the first request for that library. For a running
session, run `virtudoc update` — the agent's next tool call sees the new
data.
