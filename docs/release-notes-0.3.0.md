# Release 0.3.0

> **Version scope.** The original `v0.3.0` tag predates the offline
> installer, filtered source exports, linked-source relocation, declaration
> checks and Codex integration on `main`. On that tag, `--include-sources`
> can include hidden and ignored files and omit linked sources. Avoid
> sharing source bundles built with that tag. Use a reviewed build containing
> the fixes and follow the [transfer guide](cli.md#preview-an-offline-bundle).

VirtuDoc reports the source of each fragment, index freshness and available
evidence from installed dependencies. The notes below describe the original
tag. See the [current MCP guide](mcp.md) for updated status semantics.

## Grounding: answers checked against the installed source

The headline feature. Before fragments are served, virtudoc resolves the
version of the dependency from the consuming project (manifest, lockfile,
virtualenv, or vendor directory), locates that release's source on the machine
and searches it for the identifiers of the query. The response carries a
`grounding` block:

```json
{
  "grounding": {
    "status": "code_contradicts",
    "origin": "virtualenv",
    "confirmed": ["connect", "Listener"],
    "absent": ["RPCServer.start_blocking"],
    "source_locations": {"connect": "rabbitmq/client.py:112"}
  }
}
```

Statuses and required agent behavior:

| status | meaning | behavior |
| --- | --- | --- |
| `verified` | the original scanner matched text in the source | check the declaration and signature, since comments can also match |
| `code_contradicts` | identifiers in `grounding.absent` exist in the docs but not in the installed release | never use them from memory; tell the user; check `source_locations` for confirmed alternatives |
| `not_installed` | the dependency is not installed on this machine | fall back to `documentation_version` only, say the installed release could not be checked |
| `skipped` | the query has no checkable identifiers | — |

Source resolution per ecosystem:

- **Python** — the virtualenv next to the project (`.venv`, `venv`, then
  `VIRTUAL_ENV`, gated on `pyvenv.cfg`); the package directory is found via
  `*.dist-info`, `top_level.txt` or a normalized module directory.
- **Go** — `GOMODCACHE` (`<module>@<version>`) with a `vendor/<module>` fallback;
  a `go.work` workspace and its `replace` directives are understood, including
  `replace ... => ./local/path`.
- **Node** — `node_modules/<pkg>`, with `@scope` package lookup.
- Conan dependencies are reported as `not_installed` (not supported yet).

Scans are bounded (`grounding.max_identifiers`, default 12;
`grounding.max_files`, default 2000; files over 1 MB are skipped) and cached
per `(library, dep_version, symbol)` in the new `symbol_map` table, so the
filesystem is scanned once per version and symbol.

The contract is stated in the tool description itself, guarded by a test, and
covered by an offline eval (`evals/grounding_contract`) that fails an answer
which calls an absent symbol.

## Workspace and environment resolution

- `go.work` is a first-class manifest: requires of every `use` directory are
  merged from their `go.mod` files, then workspace-level `replace` directives
  are applied (a replace to a version resolves the target module, a replace to
  a local path records the source module as `local`).
- The installed distribution in a virtualenv resolves the version when no
  lockfile exists (`resolve_environment_version`).
- A vendored Go module resolves from `vendor/modules.txt`
  (`resolve_vendor_version`).

## Freshness: git-aware drift

Freshness detection no longer guesses from mtimes when the source is a git
checkout:

- Indexing records the HEAD commit and dirty flag of every source in a new
  `source_state` table.
- A moved commit or a tree that went dirty triggers a reindex; non-git sources
  keep the file-snapshot comparison.
- Every `get-library-docs` response carries
  `source_changed_since_index` and `index_age_seconds` — the agent sees
  whether the index is behind the checkout it is serving.
- `virtudoc doctor` reports per-library drift: `moved`, `dirty` (problems),
  `clean` (ok), `unknown` (no git — informational).
- Git checks are TTL-cached (30 s) and timeout-bounded (2 s); a burst of tool
  calls spawns at most one git pair. No network, ever.

## Provenance: where every fragment comes from

Snippets now carry:

```json
{
  "heading_path": "Guide -> Install",
  "source": "docs/guide.md",
  "lines": [12, 18],
  "commit": "9fa3397...",
  "source_rank": 1
}
```

- `lines` — 1-based inclusive span in the source file (markdown, reST and
  plain text; exact for LF and CRLF, front matter, code fences and oversized
  paragraphs; `null` for HTML, where text normalization loses lines).
- `commit` — the git commit the index was built from, resolved read-only from
  the recorded source state. `null` for non-git sources.
- `source_rank` — which source of the library the fragment came from.

## Multiple sources per library

A library can have a primary source (the repo) plus secondary sources
(a generated docs site), indexed together:

```sh
virtudoc link-source local/mylib /path/to/docs-site --kind site
```

- The primary source is implicitly rank 1; secondaries are indexed in rank
  order and attributed per source.
- Cross-source duplicate fragments are suppressed: the higher-rank copy wins,
  so the same paragraph from the repo and the site appears once.
- `source_rank` on every snippet, `other_sources` on outline responses, a
  `Secondary` column in `virtudoc list`.
- Drift is checked per source; any moved source triggers a reindex.
- This closes the problem of agents reading only one of two sources and
  missing the half of the documentation that lives in the other.

## Offline by guarantee

Everything except `virtudoc fetch` makes no outbound connections — and that is
now a test guarantee, not a README promise. `tests/test_offline.py` blocks
outbound sockets (loopback and UNIX sockets stay allowed) and drives the whole
CLI surface plus both MCP tools over local fixtures; CI runs the guarantee as
its own step. README documents it.

## Air-gapped index transfer

Move a whole index between machines without network:

```sh
virtudoc export --with-index bundle.tar.gz              # on machine A
virtudoc import --from-bundle bundle.tar.gz             # on machine B
```

- The bundle is a tar.gz with a `bundle.json` manifest (schema
  `virtudoc-bundle`, created_at, library summary, database sha256) and the
  index database taken via the SQLite backup API (no live WAL copy).
- `--include-sources` packs each primary directory on the original tag and prints
  the packed total; the unpacked copy becomes the canonical source on the
  target machine (`--sources-root` to choose where).
- Import verifies the checksum and `PRAGMA integrity_check` before anything is
  touched, backs up the destination database, and warns about libraries whose
  source paths do not exist on the target machine.
- A corrupted bundle fails on the checksum with the destination untouched.
- Plain `export`/`import` (TOML setup file) behavior is unchanged.

## Private sources: leak scanning and exclusion

Private repositories are indexed locally, but snippets go into the LLM
context. Two tools keep secrets out:

- `virtudoc doctor --leaks` scans every indexed chunk for secret-shaped
  content with eleven built-in patterns (AWS keys, Authorization/Bearer
  headers, secret assignments with a placeholder filter, JWTs, PEM private key
  blocks, GitHub/Slack/Google tokens, connection strings with embedded
  credentials). Findings are **masked** — an excerpt of at most 12 characters
  plus ellipsis, never the full value. `[leaks] extra_patterns` adds your own
  regexes, `disabled` switches built-ins off.
- A `.virtudocignore` file at the source root excludes paths from indexing;
  `add` prints a hint when one takes effect.

## Non-git sources, pinned by tests

Any directory of documentation files is a valid source; git is optional
(freshness falls back to file snapshots). The full path — add, search, doctor,
update after an edit, `.virtudocignore` — is pinned end to end under the
offline guard.

## Upgrade notes

- The schema stays at version 6: new tables (`symbol_map`, `source_state`,
  `library_sources`) and columns (`chunks.start_line`/`end_line`) are created
  idempotently on the next open. Old chunk rows keep `NULL` lines — snippets
  from a not-yet-reindexed library simply omit the span.
- No reindex is required; reindex (`virtudoc update` or `reindex`) fills in
  line spans and source states.
- MCP clients get the new response keys automatically; nothing to configure.

## Known limitations

- Go grounding resolves by library basename; a module whose import path
  differs from the basename may not be found in the module cache (the vendor
  fallback still works).
- Conan dependencies are not grounded (`not_installed`).
- HTML sources report `lines: null`.
