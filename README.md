# VirtuDoc

**Search local documentation from your terminal or coding agent.** VirtuDoc
indexes your docs in SQLite and serves relevant passages through the
[Model Context Protocol (MCP)](https://modelcontextprotocol.io/). Each result
points back to a file and section, so you can check the answer yourself.

[![CI](https://github.com/saromanov/virtudoc/actions/workflows/ci.yml/badge.svg)](https://github.com/saromanov/virtudoc/actions/workflows/ci.yml)
[![Coverage](https://codecov.io/gh/saromanov/virtudoc/graph/badge.svg)](https://codecov.io/gh/saromanov/virtudoc/)
[![PyPI](https://img.shields.io/pypi/v/virtudoc)](https://pypi.org/project/virtudoc/)
[![Python](https://img.shields.io/pypi/pyversions/virtudoc)](https://pypi.org/project/virtudoc/)
[![License](https://img.shields.io/badge/license-MIT-blue)](https://github.com/saromanov/virtudoc/blob/main/LICENSE)

[Quickstart](#quickstart) · [Connect an agent](#connect-an-agent) · [CLI reference](https://github.com/saromanov/virtudoc/blob/main/docs/cli.md) · [Documentation](https://github.com/saromanov/virtudoc/tree/main/docs) · [Contributing](#contributing)

## Quickstart

Ask your coding agent to retry a timed-out payment. How does it know which
header keeps your payment service from charging the customer twice?

**Try this prompt in Codex, OpenCode, Claude Code, or Cursor** after the setup below.

> Use VirtuDoc to look up payments-demo 2.1.0. My first payment request timed
> out. Write the curl command to retry it with the original key `order-42`.
> Cite the file and section you used.

**Expected answer** from the sample guide below, citing `payments.md → Payments → Retries`:

```bash
curl -X POST https://payments.example.test/v2/charges \
  -H 'X-Payment-Replay: order-42'
```

The header name comes from your local guide. The URL is fictional.

### 1. Install VirtuDoc and index the sample guide

Run these commands in an empty directory using a POSIX shell and
[uv](https://docs.astral.sh/uv/guides/tools/).

```bash
uv tool install virtudoc
mkdir -p demo-docs
cat > demo-docs/payments.md <<'DOC'
# Payments

## Retries

After a timeout, retry with POST https://payments.example.test/v2/charges.
Send the original idempotency key in the X-Payment-Replay header.
The key identifies the payment. A new key creates a second charge.
DOC

virtudoc add ./demo-docs --name payments-demo --version 2.1.0
```

### 2. Connect your agent and paste the prompt

For Codex, register the server once and start a fresh session.

```bash
codex mcp add virtudoc -- virtudoc serve
codex
```

For [OpenCode](#opencode), [Claude Code or Cursor](#claude-code-and-cursor),
follow the linked setup and open a new session. Paste the [prompt above](#quickstart).
Check the agent's tool history for `find-library` followed by `get-library-docs`.

### 3. Check the answer against the guide

```bash
virtudoc search "idempotency key" --name payments-demo
```

Try changing `X-Payment-Replay` to `X-Retry-Key` in `demo-docs/payments.md`.
Ask the agent to look it up again in a fresh session. With automatic refresh
enabled (the default), the next lookup should return the new header.

For your own project, run `virtudoc add ./docs --name mylib` from the project
root. Use the dependency name from your manifest to enable version matching.
VirtuDoc reads Markdown, MDX, reStructuredText, plain text, and HTML.
Git is optional.

VirtuDoc requires Python 3.11+ and SQLite FTS5. Local indexing and search
work offline. Your agent may send retrieved passages to its model provider.
[Privacy](#privacy-and-network-access) · [Installation options and offline kits](https://github.com/saromanov/virtudoc/blob/main/docs/installation.md)

![VirtuDoc terminal demo](https://raw.githubusercontent.com/saromanov/virtudoc/main/demo.gif)

## Connect an agent

The MCP client starts `virtudoc serve` over stdio. Use the same
`VIRTUDOC_HOME` for the CLI and the server so they see the same libraries.
The default is `~/.virtudoc`.

### Codex

Register the local server with the Codex CLI, then start a new session.

```bash
codex mcp add virtudoc -- virtudoc serve
codex mcp get virtudoc
```

If you use a custom index or Codex cannot find the executable, run
`virtudoc mcp-config --client codex` from this checkout. Merge the generated
TOML into `~/.codex/config.toml`, replacing any existing VirtuDoc entry.
See the [Codex setup guide](https://github.com/saromanov/virtudoc/blob/main/docs/mcp.md#codex).

### OpenCode

Merge this entry into your project's `opencode.json`. If OpenCode cannot
find `virtudoc` on its PATH, replace the first command element with the
absolute executable path shown by `virtudoc mcp-config`.

```json
{
  "mcp": {
    "virtudoc": {
      "type": "local",
      "command": ["virtudoc", "serve"],
      "enabled": true
    }
  }
}
```

### Claude Code and Cursor

Run `virtudoc mcp-config` and merge the generated `mcpServers` entry into
`.mcp.json` for Claude Code or `.cursor/mcp.json` for Cursor. The command
prints the absolute executable path and data directory.

For clients that require HTTP, `virtudoc serve --http` listens on
`127.0.0.1:8765` by default. See the [MCP guide](https://github.com/saromanov/virtudoc/blob/main/docs/mcp.md)
for transport options.

### Project instructions

When registering a library, add `--agents-hint` to write a short usage rule
to the project's `AGENTS.md` or `CLAUDE.md`.

To help an agent find project rules before choosing a tool, run
`virtudoc init . --questions`. Add `--include-pinned-notes` only if you
want current pinned notes copied into the project. Review the generated
files for private information before committing them. The
[agent adoption evaluation](https://github.com/saromanov/virtudoc/tree/main/evals/agent_adoption)
compares both options with an unprompted baseline.

## How to read an MCP response

`find-library` resolves a library ID for the consuming project. Pass
`projectPath` to both tools if the server starts outside that project.
`get-library-docs` refreshes changed files by default and returns ranked
snippets under an estimated token budget. Use `mode="outline"` to browse
sections, then narrow the query with `section`.

| Signal | What to check |
| --- | --- |
| `version_not_indexed` or `version_mismatch` | Confirm the release before using an example from another version. |
| `coverage` and `missing_identifiers` | Check whether the docs mention the requested names. A match alone cannot establish that the passage answers the question. |
| `symbol_evidence` | Distinguish a documented definition from an example or a passing mention. |
| `call_validation` | Check whether a simple Python call fits the installed declaration, including calls in team notes. |
| `grounding` | Inspect which query identifiers the installed source confirms or contradicts. |
| `example_grounding` | Check calls extracted from fenced examples separately, even when the question names no function. |
| `notes_warning` | Review team notes whose source has changed. |

Each snippet carries its own `library_id` and `documentation_version`.
Run `virtudoc doctor --notes --strict` to flag unsupported references
before sharing notes.

**Source checks on `main`.** The declaration checks and `example_grounding`
were added after the `v0.3.0` tag. Python checks use the AST. Go and
JavaScript-family checks use declaration patterns. A `verified` result
means a declaration matched. Check the public import path and signature
before calling it. Treat `unknown`, `not_installed`, and `skipped` as
inconclusive. For `code_contradicts`, inspect `absent` before using the example.

## Everyday commands

| Task | Command |
| --- | --- |
| List indexed libraries and versions | `virtudoc list` |
| Match dependencies without changing project links | `virtudoc init .` |
| Link matching libraries to the project | `virtudoc init . --link` |
| Index a working tree alongside releases | `virtudoc add ./docs --name mylib --branch` |
| Refresh changed files | `virtudoc update --name mylib` |
| Rebuild after changing chunk settings | `virtudoc reindex mylib` |
| Store Markdown in the database (SQL-backed library) | `virtudoc doc put --name mylib --version 1.0 --path guide.md < guide.md` |
| Attach a team rule to a file | `virtudoc note add mylib --path api/retry.md --text "Cap retries at three."` |
| Review note status | `virtudoc note list mylib` |
| Check sources, index integrity, and version drift | `virtudoc doctor` |
| Remove the sample library from the index | `virtudoc remove payments-demo` |

<details>
<summary>Move documentation to another machine</summary>

Use `virtudoc export` and `virtudoc import` to transfer library definitions
and notes when the destination can read the original source paths.
Recreate project links with `virtudoc init . --link`.

For an offline machine, transfer the built index instead.

```bash
# Source machine
virtudoc export --with-index virtudoc-index.tar.gz

# Destination machine
virtudoc import --from-bundle virtudoc-index.tar.gz
```

Bundle import verifies the checksum and database integrity, backs up the
existing database, and replaces it. Search works without the source files.
Add `--include-sources` when exporting if the destination must also update
or rebuild the index. Treat bundles as private copies of your documentation.

</details>

SQL-backed documents are stored only in the index — see
[SQL-backed documents](https://github.com/saromanov/virtudoc/blob/main/docs/sql-storage.md).
Agents can also request compact passages with `mode="compact"`; MCP writes
stay off by default. Comparative token measurements are published in
[evals/token_savings/README.md](https://github.com/saromanov/virtudoc/blob/main/evals/token_savings/README.md).

## Privacy and network access

**Local search stays on your machine.** The `fetch` command downloads remote
documentation. When you use MCP, the client receives matching snippets and
notes. A client using a hosted model may send that context to its provider.
For an offline workflow, use local sources, a local client, and a local model.

Before indexing private docs, put exclusions in `.virtudocignore` at the
source root. Hidden files and directories are skipped automatically.

```gitignore
drafts/
*.local.md
secrets/
```

Run `virtudoc update` after changing exclusions. Use `virtudoc doctor --leaks`
to scan indexed text for likely credentials. The scanner reports masked
findings and leaves the indexed content unchanged. Add `--strict` to fail a
check on warnings.

## Documentation

- [Configuration](https://github.com/saromanov/virtudoc/blob/main/docs/configuration.md) — data directory, token budgets, and refresh settings
- [Indexing](https://github.com/saromanov/virtudoc/blob/main/docs/indexing.md), [SQL-backed documents](https://github.com/saromanov/virtudoc/blob/main/docs/sql-storage.md), and [search](https://github.com/saromanov/virtudoc/blob/main/docs/search.md) — parsing, chunking, stored Markdown, ranking and compact retrieval
- [Versions](https://github.com/saromanov/virtudoc/blob/main/docs/versions.md) and [team notes](https://github.com/saromanov/virtudoc/blob/main/docs/notes.md) — dependency matching and stale guidance
- [Troubleshooting](https://github.com/saromanov/virtudoc/blob/main/docs/troubleshooting.md) — missing results and connection problems
- [Architecture](https://github.com/saromanov/virtudoc/blob/main/ARCHITECTURE.md) — components, data flow, and storage

## Contributing

From a checkout, create an isolated environment and run the same checks as CI.

```bash
python -m venv .venv
source .venv/bin/activate  # Windows PowerShell: .venv\Scripts\Activate.ps1
python -m pip install -e '.[dev]' ruff
ruff check virtudoc tests
ruff format --check virtudoc tests
python -m pytest -q --cov=virtudoc
```

For changes to agent behavior, see the [offline grounding checks](https://github.com/saromanov/virtudoc/tree/main/evals/grounding_contract)
and [live Codex, OpenCode, and Claude evaluations](https://github.com/saromanov/virtudoc/tree/main/evals/stale_symbols).
Live evaluations use your configured model provider and may incur charges.

When [reporting a bug](https://github.com/saromanov/virtudoc/issues), include
the command, Python version, and a minimal example with private data removed.

## License

[MIT](https://github.com/saromanov/virtudoc/blob/main/LICENSE)
