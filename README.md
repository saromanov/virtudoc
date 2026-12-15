# VirtuDoc

[![CI](https://github.com/saromanov/virtudoc/actions/workflows/ci.yml/badge.svg)](https://github.com/saromanov/virtudoc/actions/workflows/ci.yml)
[![codecov](https://codecov.io/gh/saromanov/virtudoc/graph/badge.svg)](https://codecov.io/gh/saromanov/virtudoc/)
[![PyPI](https://img.shields.io/pypi/v/virtudoc)](https://pypi.org/project/virtudoc/)
[![Python versions](https://img.shields.io/pypi/pyversions/virtudoc)](https://pypi.org/project/virtudoc/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://github.com/saromanov/virtudoc/blob/main/LICENSE)

<p align="center"><img src="demo.gif" alt="virtudoc demo" width="720"></p>

**The problem it solves.** Coding agents re-download the same documentation
every session, work only with public APIs, and invent your internal
interfaces because your private docs were never reachable. VirtuDoc fixes the
context side: your documentation is indexed once, locally, and served to any
MCP client — verified fragments, not model guesses.

VirtuDoc is a local documentation server for AI agents. It indexes
documentation from local directories into SQLite with FTS5 full-text search
and serves relevant fragments to an agent through MCP tools. Fully offline:
no network access happens in any mode.

Private and internal docs never leave your computer: there are no API keys,
request limits, or cloud dependencies.

## Installation

```bash
pipx install virtudoc   # isolated CLI install, recommended
# or
pip install virtudoc
```

Requires Python 3.11+. The only runtime dependencies are `markdown-it-py`
(Markdown parsing) and the `mcp` SDK.

A `Dockerfile` is included for an isolated setup that needs no Python on the
host:

```bash
docker build -t virtudoc .
docker run --rm -v virtudoc-data:/data virtudoc list
```

See [Docker](docs/installation.md#docker) for indexing, MCP and HTTP variants.

Releases are built and published to PyPI by GitHub Actions on `v*` tags
through OIDC trusted publishing — no tokens are stored in the repository.

## Quick start

Any directory of documentation files can be a source; git is optional and
freshness then falls back to file snapshots.

```bash
# Register a documentation directory and index it
# (--version is optional: without it a release add is pinned from the project's
# lockfiles when one of them pins the dependency, direct or transitive; loose
# manifests only match declared entries. --agents-hint writes the MCP rule to
# AGENTS.md or CLAUDE.md)
virtudoc add /path/to/docs --name mylib --version 2.1.0 --agents-hint

# Index another release of the same library (different id: local/mylib@2.2.0)
virtudoc add /path/to/docs-2.2 --name mylib --version 2.2.0

# Opt into a working tree, not a release
virtudoc add /path/to/worktree --name mylib --branch

# Index statistics
virtudoc list

# Installed version
virtudoc --version

# Search from the terminal (same ranking as the MCP tools; the MCP response
# also adds coverage, missing_identifiers and version_mismatch after an
# auto-refresh)
virtudoc search "how to handle authentication errors"

# Incremental reindexing after the docs changed
virtudoc update              # all libraries
virtudoc update --name mylib

# Full rebuild of one library (applies changed chunk.* settings)
virtudoc reindex mylib

# Remove a library
virtudoc remove mylib

# Attach a team convention note to a library (agents receive it with docs)
virtudoc note add mylib --text "Use the retry helper for all outbound calls."
virtudoc note add mylib --text "Retries are capped at 3." --path api/retry.md
virtudoc note list mylib      # status, anchors, review date
virtudoc note review mylib 3  # confirm after reviewing an anchor change

# Warn when the indexed docs version diverges from the project dependency
virtudoc link mylib --project /path/to/consuming/project
virtudoc doctor   # config, sources, index integrity, version drift, stale notes

# Zero-config onboarding: scan the project's manifests and match libraries
virtudoc init .              # report only; add --link to create the links

# Pull public documentation from a git URL or archive (the only networked command)
virtudoc fetch --repo https://github.com/org/docs --name theirlib

# Move libraries, descriptions and notes to another machine (see docs/installation.md)
# Project links stay per-machine: recreate them with `virtudoc init --link`
virtudoc export            # dump libraries, descriptions and notes to ~/.virtudoc/libraries.toml
virtudoc import            # register and index everything from the file, notes included
```

## Usage with coding agent

```bash
Use virtudoc, whats doing method Foo on my Project
```



## Air-gapped index transfer

Moving only `libraries.toml` reindexes the documentation on the target machine.
When the target has no network and no access to the source directories, ship the
built index instead:

```bash
# On the source machine: pack the database, notes included
virtudoc export --with-index virtudoc-index.tar.gz

# Also pack every library's source directory (needed for `update` and `reindex`)
virtudoc export --with-index virtudoc-index.tar.gz --include-sources

# Copy the bundle by any offline medium, then on the target machine
virtudoc import --from-bundle virtudoc-index.tar.gz

# Bundled sources land in <data dir>/sources by default; override the location
virtudoc import --from-bundle virtudoc-index.tar.gz --sources-root /opt/docs
```

The bundle is a `.tar.gz` with a `bundle.json` manifest (schema, virtudoc
version, library summary and the database sha256), the index database and,
with `--include-sources`, one `sources/<library id>/` directory per library.
Import verifies the manifest and the checksum, runs `PRAGMA integrity_check`,
backs up the previous database to `index.db.bak-<timestamp>`, then swaps it in.
Files in the data directory that the bundle does not carry stay untouched.

Search works from the imported index without the sources. Libraries whose
source path is missing on the target are reported by `import` as
`source unavailable` and by `virtudoc doctor`; run `virtudoc update` only after
the sources exist, or re-import a bundle built with `--include-sources`.

## Private sources and secrets

Indexing a private repository copies its text into the local index, and the
snippets served to an MCP client become LLM context. Two tools keep that
surface small.

`virtudoc doctor --leaks` scans the chunks exactly as stored in the index and
reports secret-shaped content: AWS access keys and secret assignments,
`Authorization`/`Bearer` headers, `token`/`password`/`secret`/`api_key`
assignments with plausible values, JWTs, PEM private key blocks, GitHub and
Slack tokens, Google API keys and connection strings with embedded
`user:password`. Findings are warnings: `doctor` exits 1 only with `--strict`.
Placeholders such as `<your-token>`, `${VAULT_TOKEN}` or `changeme` are not
reported.

Output never contains the full secret. Every match is masked to its first
12 characters plus `...`, together with the library id, the source file and
the pattern name.

Adjust the scan in `~/.virtudoc/config.toml`:

```toml
[leaks]
extra_patterns = "INTERNAL-[0-9]{4},acme_[a-z0-9]{32}"
disabled = "jwt,pem_private_key"
```

`extra_patterns` is a comma-separated list of regular expressions added to the
built-ins; `disabled` switches built-ins off by name.

Keep files out of the index entirely with `.virtudocignore` at the source
root: one glob per line, `#` starts a comment. Matching follows the
`.gitignore` style (`*`, `?`, `**`, leading `/` for the source root, trailing
`/` for directories, `!` to re-include). Hidden files and directories are
never indexed. `virtudoc add` prints a hint when the source root has a
`.virtudocignore`, and the next `update` or `reindex` drops the excluded
files from the index.

```gitignore
drafts/
*.local.md
secrets/
```

## Offline by guarantee

Every command and MCP tool except `virtudoc fetch` makes no outbound
connections. `tests/test_offline.py` enforces that promise: it runs the whole
CLI and both MCP tools in-process with outbound sockets blocked (loopback and
UNIX sockets stay allowed for local servers), and checks that `fetch` is the
only code path that reaches the network.

## Connect your agent

Run the MCP server and register it in your agent's config. The server speaks
stdio by default and refreshes a library incrementally when an agent first
requests it, so the agent always sees current documentation. Agents spawn the server with a
default environment, so the data directory is `~/.virtudoc` — set
`VIRTUDOC_HOME` in the server `env` block if you need a custom location.

**Claude Code** — add to `.mcp.json` in your project (or run
`claude mcp add virtudoc --scope user -- virtudoc serve`):

```json
{
  "mcpServers": {
    "virtudoc": {
      "command": "virtudoc",
      "args": ["serve"]
    }
  }
}
```

**Cursor** — add to `.cursor/mcp.json`:

```json
{
  "mcpServers": {
    "virtudoc": {
      "command": "virtudoc",
      "args": ["serve"]
    }
  }
}
```

**OpenCode** — add to `opencode.json` (project root or
`~/.config/opencode/opencode.json`):

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "virtudoc": {
      "type": "local",
      "command": ["virtudoc", "serve"],
      "enabled": true
    }
  }
}
```

`virtudoc add <path> --name <name> --agents-hint` writes a short rule to the
project's `AGENTS.md` (or `CLAUDE.md`) that tells the agent to call
`find-library` and `get-library-docs` before writing code.

## MCP tools

- `find-library(libraryName, query, projectPath=None)` — find the
  `local/<name>` id of a library by its name and your question. Call it
  first. The version is resolved from the project's lockfile or dependency
  manifest, so the release the project actually uses is ranked first. If
  that release is not indexed, the response lists the available versions
  and tells the agent to ask the user.
- `get-library-docs(libraryId, query, tokens=5000, language, page, mode,
  section, projectPath=None)` — Markdown fragments with heading paths and source file paths,
  assembled under the token budget. `total_matches` and `has_more` describe
  pagination; `page=N+1` continues the ranking. `section` restricts the
  answer to a heading branch and takes a path, e.g.
  `"Guide → Authentication"` or a top-level branch name (`"Guide"`) — a
  bare leaf name alone does not match. Project notes are included before
  the fragments: each note carries `status` (`current`/`stale`/`unknown`),
  `stale_reason`, `stale_details` and `reviewed_at`, and a
  `notes_warning` appears when any note relies on changed documentation.
  Identifiers from the query that the docs never mention are listed in
  `missing_identifiers`; notes mentioning them carry `mentions_missing`,
  and a note whose symbol anchor disappeared is stale with `symbol_removed`.
  `coverage` reports `matched`, `partial` or `none`: whether query
  identifiers exist in the documentation, not whether it answers the
  question. `unreturned_identifiers` names identifiers that exist but are
  not on this page.
  `grounding` checks query identifiers against installed source. When fenced
  examples contain calls, `example_grounding` checks candidate names separately.
  `verified` indicates a matching declaration. Check exports and signatures
  before relying on it. Python uses AST inspection and Go and JavaScript-family
  files use declaration patterns. `unknown` indicates incomplete evidence,
  for example when scanning reaches the file limit.
  Pinned notes are always included; notes that do not fit are counted in
  `notes_omitted` and never truncated. Empty results state that the index does
  not cover the query, tell the agent not to answer from memory, and
  return the library's top-level sections to help rephrase the query.

Optionally expose the server over streamable HTTP on 127.0.0.1 for clients
without stdio support: `virtudoc serve --http [port]` (default port 8765).

## Why not Context7 or a RAG index?

- **Hosted doc servers (Context7 and similar)** serve public documentation
  from the network. VirtuDoc indexes the docs you actually work with: private
  repos, internal specs, vendored doc trees. Nothing leaves your machine —
  no API keys and no rate limits.
- **Embedding-based RAG** needs an embedding model, a vector store and
  re-embedding on every doc change. VirtuDoc is SQLite FTS5 with BM25: one
  `pip install`, incremental indexing by content hash, and deterministic
  results — the same query returns the same fragments.
- **Documentation structure fits BM25 better than similarity search:**
  chunks are cut along headings, results carry their section path, and the
  token budget is enforced on a built-in estimate (about 4 characters per
  token for Latin text, 3 for Cyrillic) — so treat the limit as an
  estimated budget, not an exact token count, and an agent gets predictable,
  bounded context.

If you only consume public docs and prefer hosted infrastructure, Context7
is a good fit. If your documentation is private, internal or must stay
offline, that is the gap VirtuDoc closes.

Supported formats: Markdown (`.md`, `.mdx`), reStructuredText (`.rst`),
plain text (`.txt`), HTML (`.html`, `.htm`, best-effort text extraction).
Hidden files and directories are always skipped; a `.virtudocignore` file at
the source root (`.gitignore`-compatible syntax: globs, `**`, `!` negation,
directory patterns) excludes generated or vendor trees from indexing.

## How it works

- The **chunker** splits documents along H2/H3 headings (target chunk size
  600 tokens, hard limit 1200, 60-token overlap); code blocks are never split.
- **Search** is SQLite FTS5 with BM25 ranking; fragment scores are BM25
  values, not positions. Queries cascade: exact `AND` → prefix `AND` with
  Russian ending / English suffix stemming → `OR`, so Russian inflections
  (`пакетная` finds `пакетной`) and fuzzy phrasing both resolve.
- Results are assembled under a token budget (default 5000) with a
  topic boost for chunks whose heading path matches the query on token
  boundaries.
- **Indexing is incremental**: unchanged files are skipped by content hash.
- **Versions are explicit**: each release gets its own library id
  (`local/mylib`, `local/mylib@2.2.0`), and ranking resolves the project
  dependency before choosing snippets. Working branches are opt-in and
  never shadow a release.
- All data lives in `~/.virtudoc/` (WAL-mode `index.db`, config, log).
  Deleting the directory removes the system completely.

## Configuration

`~/.virtudoc/config.toml` (all keys optional):

```toml
[chunk]
target_tokens = 600
max_tokens = 1200
overlap_tokens = 60

[search]
default_tokens = 5000
max_results = 20

[log]
level = "INFO"
```

Changing `chunk.*` only affects new indexing; the existing index is not
rebuilt automatically.

## Documentation

- [docs/](docs/index.md) — full documentation: installation, getting
  started, CLI reference, MCP integration, configuration, indexing and
  search internals, project notes, version drift warnings
- [ARCHITECTURE.md](ARCHITECTURE.md) — components, data flows, storage schema

## Development

```bash
pip install -e '.[dev]'
pytest
ruff check virtudoc tests
ruff format virtudoc tests

# Notes overhead benchmark (writes bench-results.json)
pytest -m bench tests/bench -q -s
```

## Status

Milestones M1 (core: indexing, chunking, FTS5 search, CLI) and M2 (MCP
server over stdio/HTTP, project notes, outline mode, `.virtudocignore`) are
done, plus `link`/`doctor` version drift warnings and the `fetch` command.
Published on PyPI.

## License

MIT, see [LICENSE](LICENSE).
