# MCP Integration and Tools

VirtuDoc speaks the Model Context Protocol, so any MCP-capable agent can
use it: Codex, Claude Code, Cursor, OpenCode, VS Code and others.

## Connecting

Agents spawn the server with their own environment, where `virtudoc` may
not be on `PATH` (typical for pipx/venv installs). If the tools never
appear in the agent, use the absolute path as `command` — find it with
`which virtudoc` — or add the server's `bin` directory to the MCP config's
`env.PATH`.

The fastest way to get a correct snippet is:

```bash
virtudoc mcp-config
```

It prints a ready `mcpServers` block with the absolute server path and,
when `VIRTUDOC_HOME` is set in your shell, an `env` block that pins the
data directory for the agent.

### Codex

Use one of the following setup methods. For a CLI on your PATH and the
default index, register it once with `codex mcp add virtudoc -- virtudoc serve`.

For an absolute executable path or a custom index, run this command in the
same environment you used for indexing.

```bash
virtudoc mcp-config --client codex
```

Merge the output into `~/.codex/config.toml`. Replace an existing
`[mcp_servers.virtudoc]` table and its environment table if present.
The command only prints the configuration. For example, with a custom index
the output looks like this.

```toml
[mcp_servers.virtudoc]
command = "/opt/tools/bin/virtudoc"
args = ["serve"]

[mcp_servers.virtudoc.env]
VIRTUDOC_HOME = "/opt/virtudoc-data"
```

Check the registration with `codex mcp get virtudoc`. Start a new Codex
session in the consuming project and ask it to use VirtuDoc to find a
library from `virtudoc list` and cite a section. Confirm that it calls
`find-library` and `get-library-docs`. See the
[Codex MCP reference](https://developers.openai.com/codex/mcp/).

### Claude Code and Cursor

**Claude Code** — `.mcp.json` in the project root, or:

```bash
claude mcp add virtudoc --scope user -- virtudoc serve
```

```json
{
  "mcpServers": {
    "virtudoc": { "command": "virtudoc", "args": ["serve"] }
  }
}
```

**Cursor** — `~/.cursor/mcp.json` or `.cursor/mcp.json` in the project:

```json
{
  "mcpServers": {
    "virtudoc": { "command": "virtudoc", "args": ["serve"] }
  }
}
```

### OpenCode

**OpenCode** — `opencode.json` (project root or `~/.config/opencode/`):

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

Agents spawn the server with a default environment, so the data directory
is `~/.virtudoc`. Add an `env` block with `VIRTUDOC_HOME` to override.

## Streamable HTTP and authentication

`virtudoc serve --http` listens on `127.0.0.1:8765` by default. Binding to a
non-loopback host requires an explicit bearer token:

```toml
# ~/.virtudoc/config.toml
[server]
http_host = "0.0.0.0"
http_token = "use-a-long-random-secret"
```

`VIRTUDOC_HTTP_TOKEN` overrides the config value. The server refuses to start
on a non-loopback host without either setting. HTTP clients must send
`Authorization: Bearer <token>` on every request; missing or invalid tokens
receive `401 Unauthorized`. If a token is configured on loopback, it is also
enforced there.

A bearer token over plain HTTP is sent in cleartext. It restricts access on a
trusted network only. Before exposing a non-loopback interface to an
untrusted network, put the server behind a TLS-terminating reverse proxy.

## CLI + skill mode (no MCP setup)

If the agent can run shell commands, skip the MCP configuration entirely.
Install the bundled skill and let the agent drive the CLI:

```bash
cp -r skills/virtudoc-docs ~/.kimi-code/skills/     # Kimi Code, user-wide
# or project-wide: .kimi-code/skills/ (Kimi Code), .agents/skills/ (generic)
```

The skill teaches the `virtudoc list` → `virtudoc search --name ...`
workflow. For agents without a skill mechanism, add the CLI variant of the
rule below to the project's `AGENTS.md` / `CLAUDE.md` instead.

## Tools

The tool names are unique to virtudoc, so an agent connected to other
documentation servers can always tell which one to call.

### find-library

```
find-library(libraryName: string, query: string, projectPath: string | null)
```

Finds the library for a question. Returns up to five candidates:

```json
{
  "libraries": [
    {
      "id": "local/mylib@2.2.0",
      "name": "mylib",
      "description": "...",
      "chunk_count": 120,
      "updated_at": "2026-11-13T10:00:00+00:00",
      "version": "2.2.0",
      "channel": "release",
      "version_status": "match"
    }
  ],
  "available_versions": [
    { "id": "local/mylib", "name": "mylib", "version": "2.1.0", "channel": "release" },
    { "id": "local/mylib@2.2.0", "name": "mylib", "version": "2.2.0", "channel": "release" }
  ],
  "project": {
    "path": "/path/to/project",
    "manifest": "/path/to/project/uv.lock",
    "dependency_name": "mylib",
    "dependency_version": "2.2.0"
  }
}
```

The version is resolved from the project's lockfile or dependency manifest
before ranking: lockfiles first, then direct manifests. `projectPath` is
optional and defaults to the server working directory. The release whose
version matches the project ranks first; working branches never outrank a
release. When the resolved version is not indexed, the response adds
`version_not_indexed: true` and a `message` telling the agent to ask the
user before using another version.

When nothing matches, `libraries` is empty and `message` explains how to
register a source with `virtudoc add`.

### get-library-docs

```
get-library-docs(
  libraryId: string,      // from find-library, e.g. "local/mylib"
  query?: string,         // keyword query; optional in compact mode with ref
  tokens: int = 5000,     // output budget, max 20000 (compact minimum 1, others 100)
  language: string,       // preferred code-example language (optional)
  page: int = 1,          // continuation in fragments and outline modes
  mode: string = "fragments",   // "fragments", "outline" or "compact"
  section: string,        // restrict to a branch, e.g. "API -> Middleware"
  projectPath: string,    // optional; manifest resolution (default: cwd)
  ref: string,            // compact mode only: read the full passage behind a ref
  continuation: string    // compact mode only: fetch the next passage page
)
```

Fragments mode returns:

```json
{
  "grounding": {
    "status": "code_contradicts",
    "origin": "virtualenv",
    "confirmed": ["issueModernToken"],
    "absent": ["issueLegacyToken"],
    "source_locations": { "issueModernToken": "auth/tokens.py:12" }
  },
  "library_id": "local/mylib",
  "documentation_version": "1.2.0",
  "query": "authenticate request",
  "page": 1,
  "coverage": "partial",
  "missing_identifiers": ["issueLegacyToken"],
  "unreturned_identifiers": [],
  "message": "the indexed documentation does not mention issueLegacyToken. ...",
  "notes_warning": "1 team note(s) may be outdated: ...",
  "notes": [
    {
      "id": 1,
      "text": "...",
      "status": "stale",
      "stale_reason": "symbol_removed",
      "stale_details": ["issueLegacyToken"],
      "missing_symbols": ["issueLegacyToken"]
    }
  ],
  "snippets": [
    {
      "heading_path": "API -> Authentication",
      "source": "api/auth.md",
      "source_rank": 1,
      "lines": [12, 48],
      "commit": "4f1c2ab9e3d5",
      "text": "Markdown fragment...",
      "score": 2.41
    }
  ],
  "total_tokens": 420,
  "total_matches": 57,
  "has_more": true
}
```

- `coverage`, `missing_identifiers` and `unreturned_identifiers` are always
  present, in both modes. `coverage` has three levels:

  | Condition (first match) | `coverage` |
  |---|---|
  | no fragments on the query and `total_matches == 0` | `none` |
  | some query identifiers are absent from the docs | `partial` |
  | otherwise, including queries without identifiers | `matched` |

  `missing_identifiers` lists query identifiers the documentation never
  mentions; they may have been renamed or removed — do not use them from
  memory. `unreturned_identifiers` lists identifiers that **are** in the
  documentation but not on this page; query them directly or continue with
  `page=2`. In outline mode `unreturned_identifiers` is always empty.
  At most `coverage.max_identifiers` query identifiers per response are
  checked (default 8); identifiers beyond that limit are silently left
  unchecked and appear in neither list.
  `matched` means every identifier exists in the documentation, not that the
  documentation fully answers the question.
- `symbol_evidence` covers query identifiers and identifiers extracted
  from returned notes. It searches the selected release across pages.
  `defined` means a declaration was recognized in a fenced block.
  A Python function may include its documented `signature`. `example_only`
  identifies usage without a definition. `mentioned` indicates a textual
  reference only. Neither implies a signature. `absent` means no mention
  was found. `unknown` includes exhausted scans (64 candidate chunks per
  identifier). Source paths and line ranges refer to the supporting chunk.
- A note may carry `mentions_missing` and `mentions_unverified` even if
  the question never names those symbols. Removed anchors are reported in
  `missing_symbols`. A current note can still contain an invalid call.
- Each snippet repeats `library_id` and `documentation_version` so clients
  can retain provenance when combining results from separate lookups.
- `call_validation` on grounding records and notes reports static Python
  argument binding for simple calls to top-level functions. `compatible`
  describes argument shape only. `incompatible` provides a reason and
  overrides any recommendation based on `verified`. An unsupported call
  may be `unknown` or omitted. Methods, decorators, dynamic arguments and
  runtime types require independent checks. No dependency code is executed.
  Optional parameters display placeholder defaults in installed signatures.
- Team notes carry `status` (`current`/`stale`/`unknown`), `stale_reason`,
  `stale_details` (up to five paths, symbols or library ids, depending on the
  reason) and anchors. `notes_warning` appears when any note is stale. See
  [Project notes](notes.md).

- `total_matches` is the number of ranked matches for the query and does
  not depend on the page. `has_more` tells whether `page + 1` has
  fragments; a page continues with the first fragment that did not fit
  the previous page's token budget, so budget filtering does not skip
  chunks. Requesting a page past the end returns empty `snippets` with
  the same `total_matches`.
- `score` is a BM25-based relevance value: larger means more relevant.
  The topic boost and the code-language boost multiply it. Scores are
  comparable only within one response — see
  [How search works](search.md#score-semantics).
- `lines` is the inclusive 1-based line range of the fragment inside `source`;
  `null` when the index predates line tracking or the format has no stable
  lines (HTML). `commit` is the commit of the source the index was built
  from, recorded at indexing time and read from the index — the query path
  runs no git commands. `commit` is `null` for a non-git source and for an
  index built before commit tracking.
- `documentation_version` is the release whose fragments are returned; `null`
  means the fragments come from an unversioned working branch.
- `grounding` checks query identifiers against available dependency source.
  `example_grounding` separately checks candidate calls extracted from fenced
  examples. Both use the following statuses.

  | Status | What the agent can conclude |
  | --- | --- |
  | `verified` | Matching declarations were found. Check the export path and call signature before use. |
  | `code_contradicts` | The scanner did not find declarations for names in `absent`. Tell the user and avoid recommending those calls. |
  | `unknown` | Evidence is incomplete. Check `unknown` for names that could not be resolved. |
  | `not_installed` | VirtuDoc could not locate supported source files. State that you used documentation alone. |
  | `skipped` | There were no checkable identifiers. |

  `origin` identifies the source (`virtualenv`, `module_cache`, `vendor` or
  `node_modules`). `source_locations` maps confirmed names to file and line.
  Python uses AST inspection. Go and JavaScript-family files use declaration
  patterns. Dynamic exports, aliases and generated APIs can escape these checks.
- When docs and project versions diverge (see
  [Version drift](versions.md)), the output starts with a
  `version_mismatch` block naming both versions and the manifest. Without
  an explicit `virtudoc link`, the version is resolved from `projectPath`
  or the server working directory. The block contains `available_versions`
  and, when another indexed release matches, `suggested_library_id` — call
  `get-library-docs` with that id to read the right release. If no release
  matches, `version_not_indexed` is true and the message tells the agent to
  ask the user.
- When nothing matches, `snippets` is empty, `coverage` is `none`, `message`
  tells the agent not to answer from memory, and `sections` lists the
  library's top-level sections to help rephrase the query.
- Exceeding the budget is not an error: the page ends before the next
  fragment, and a fragment larger than the whole budget is truncated.
- Response keys keep a stable order: `version_mismatch` → `grounding` →
  `library_id` →
  `documentation_version` → `query` → `mode`/`page`/`section` → `coverage` →
  `missing_identifiers` → `unreturned_identifiers` → `message` →
  `symbol_evidence` → `notes_warning` → `notes` → `notes_omitted` → `snippets`/`sections` →
  `total_tokens` → `total_matches` → `has_more`.

Outline mode (`mode: "outline"`) returns the section tree with chunk counts
and token estimates instead of fragments — the agent can plan what to load
before spending tokens. `section` works in both modes.

### Compact mode

`mode="compact"` returns ranked non-overlapping passages for a simple question
in one call instead of paged fragments. Each passage has
`{path, heading, revision, ref, text}`; the full response shape, ordering and
trimming rules are in [Compact search](search.md#compact-search). The
response omits `grounding`, `example_grounding` and `sections`, and the
`tokens` floor is 1 (fragments and outline modes keep a floor of 100), capped
at 20000. `query` is required unless `ref` is passed.

The budget covers the complete serialized compact payload — passages, notes,
warnings, continuation and JSON overhead — using the empirical estimator.
`estimated_tokens` is an estimate, not a measured tokenizer count. When the
payload is cut, `truncated: true` marks it and `continuation` carries the
offset for the next call. When nothing can fit, the tool returns the minimal
error `{"error":"budget_too_small","min_tokens":N,"message":"token budget is too small for a compact response"}`.

Pass `ref` without `query` to read the full chunk behind a passage from a
previous compact response. A reference from a document that changed or was
deleted, or from another library, returns `{"error":"stale_reference","stale_reference":true,...}` —
run a new compact search. A malformed reference returns `invalid_reference`;
a malformed continuation returns `invalid_continuation`. For simple questions
the first compact search is usually enough; use `ref` only when the excerpt
is not sufficient.

### upsert-library-doc (write tool)

Disabled by default: unless `writes.enabled = true` in the config, the server
registers only `find-library` and `get-library-docs`. When enabled it adds one
tool:

```
upsert-library-doc(
  libraryId: string,        // existing sqlite-backed library id
  path: string,             // logical Markdown path, e.g. "guide.md"
  markdown: string,         // full Markdown document
  expectedRevision?: int    // current revision from a previous call
)
```

The tool writes only to sqlite-backed libraries created by the SQL document
workflow; file-backed libraries are rejected. When `writes.libraries` is
non-empty, the library id or name must be in the allowlist. The Markdown body
is limited by `writes.max_bytes` (default 256 KiB). `expectedRevision` is
required to update an existing path: pass the current revision; a stale value
returns a revision conflict. Omit `expectedRevision` only when creating a new
path. The response returns `id`, `library_id`, `path`, `revision` and `status`
(`created`, `updated` or `unchanged`) and never the Markdown body. See
[SQL-backed documents](sql-storage.md).

## Suggested agent rules

Add a line to your project's `AGENTS.md` / `CLAUDE.md` to make usage
systematic. `virtudoc add --agents-hint` writes it for you (idempotently):

> When working with `<library>`, resolve its id with `find-library`
> and fetch current docs with `get-library-docs` before writing code. Use
> keyword queries; check `version_mismatch` and project notes in the
> response.

CLI-only variant (no MCP server configured):

> When a question concerns `<library>`, check `virtudoc list` and answer
> from `virtudoc search --name <library> "<keywords>"` before relying on
> training data.
