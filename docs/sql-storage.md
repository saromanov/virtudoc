# SQL-Backed Documents

VirtuDoc can store Markdown documents directly in its SQLite index instead of
indexing a filesystem directory. A library has an explicit source type:
`files` is the default for `virtudoc add` and `virtudoc fetch`; `sqlite` is
used for documents written through the CLI, Python API or the optional MCP
write tool.

There is no external database server and no arbitrary SQL interface through
MCP. SQL-backed libraries hold Markdown documents only; SQLite is the same
local `~/.virtudoc/index.db` file used by every other library.

## CLI workflow

`virtudoc doc put` reads the Markdown document from stdin and upserts it under
a logical path:

```sh
printf '%s\n' '# Payments' '## Retries' 'Reuse the original X-Payment-Replay header after a timeout.' |
  virtudoc doc put --name payments-demo --version 2.1.0 --path payments.md
```

It prints one JSON object and never echoes the Markdown body:

```json
{"id": 1, "library_id": "local/payments-demo", "path": "payments.md", "revision": 1, "status": "created"}
```

- `status` is `created`, `updated` or `unchanged`. Identical content is a
  no-op that keeps the current revision.
- `--expected-revision N` makes the write conditional: if the stored
  document's revision differs, the command fails with a revision conflict and
  leaves the previous revision searchable.
- `--channel release|branch` selects the release channel (default:
  `release`). Library versions are isolated: the first release keeps the
  canonical id `local/<name>`, additional releases use
  `local/<name>@<version>`, and working branches use a branch suffix.
- `doc put` has the alias `doc upsert`.
- `virtudoc doc delete --name <name> [--version <version>] --path <path>`
  (alias `doc remove`) removes the document and its chunks. It prints
  `{"library_id": ..., "path": ..., "status": "deleted"}` or `"missing"` when
  the path does not exist. It accepts `--channel` and `--expected-revision`
  too; a stale expected revision fails the delete.
- Paths are relative POSIX paths ending in `.md` or `.markdown`
  (case-insensitive). Empty, `.` and `..` segments and backslashes are
  rejected. A document is identified by library name/version (or id) plus
  this logical Markdown path.

The CLI size limit is `docs.max_bytes` (default 5 MiB).

## Python API

`virtudoc.sql_docs` provides the same operations for scripts and tests:

- `upsert_document(...)` and its alias `put_document(...)` create or update a
  document by `name`/`version` or `library_id`, path and Markdown text. They
  return a result with `library_id`, `path`, `id`, `revision` and `status`;
  `to_dict()` produces the CLI JSON shape. Pass `expected_revision` for
  conditional updates; omit it for unconditional writes.
- `delete_document(...)` removes one document and returns the deleted/missing
  result.
- `reindex_sql_library(conn, library_id, chunker)` rebuilds chunks from the
  stored `source_text` for one SQL library.

Relevant exceptions:

- `DocumentRevisionError` — a required or expected revision did not match;
  the exception carries `current_revision`.
- `DocumentTooLargeError` — the Markdown exceeds the size limit.
- `LibrarySourceTypeError` — the name resolves to a file-backed library; SQL
  documents never overwrite a files-backed library with the same name and
  version.
- `DocumentPathError` — invalid logical Markdown path.

## Storage and update semantics

A SQL document stores the original Markdown in `documents.source_text`, its
SHA-256 in `documents.content_hash`, a monotonically increasing
`documents.revision`, and a stable `documents.uid` for its lifetime. The
document's `source_type` is `sqlite`. Chunk rows and the FTS indexes
(`chunks`, `chunks_fts`, `chunks_tri`) are the same as for filesystem
libraries, so search, notes and `get-library-docs` treat both source types
uniformly.

- A write runs in one transaction. If parsing, chunking or insertion fails,
  the transaction rolls back and the previous revision stays searchable.
- Identical content (`content_hash` match) is a no-op with status `unchanged`.
- A stale `expected_revision` is rejected without changing the document.
- A files-backed library with the same name and version is rejected; it is
  never silently overwritten.
- Versions and channels stay isolated by canonical/variant library ids.

SQL sources have no filesystem path (`source_path` is `sqlite://`). Automatic
refresh and filesystem freshness checks skip them. `virtudoc reindex <name>`
rebuilds derived chunks from the stored `source_text` without touching the
document revision or uid. Restarting the CLI or server preserves the database
contents, and `virtudoc doctor` reports a SQL library as a
`sqlite-backed source` with its document count instead of looking for a
source directory or git state.

## Migration and backups

The schema version is 7. Opening an older database migrates automatically to
add the SQL-source columns (`libraries.source_type`,
`documents.revision`, `documents.source_text`, `documents.source_type`,
`documents.uid`); existing libraries and documents default to `files`.

SQL-backed documents live only in the index database, so keep a backup of
`~/.virtudoc/index.db` (copy it while the database is idle, or use the bundle
export below).

- `virtudoc export --with-index <bundle.tar.gz>` snapshots `index.db` with the
  SQLite backup API. The snapshot includes `source_text`, `source_type`,
  revision numbers and uids, so SQL documents are included. Importing the
  bundle restores the original Markdown and search works without any source
  files.
- `virtudoc export <setup.toml>` (the default TOML export) writes each SQL
  library with `source_type = "sqlite"` and its `documents` entries
  (`path`, `markdown`, `revision`). `virtudoc import <setup.toml>` recreates
  the library, reindexes the Markdown and preserves exported revisions.
- `virtudoc export --with-index ... --include-sources` skips SQL libraries
  when packing filesystem sources: a SQL library has no directory to include,
  and its original text is already in the bundled database.

## MCP write tool

Writes over MCP are off by default. With `writes.enabled = true` the server
registers `upsert-library-doc` in addition to the default `find-library` and
`get-library-docs` tools. The tool accepts an existing sqlite-backed
`libraryId` only; file-backed libraries are rejected. An optional
`writes.libraries` allowlist restricts writes to listed library ids or names,
`writes.max_bytes` (default 256 KiB) limits the document size, and
`expectedRevision` is required to update an existing path (absent only when
creating). The response returns `id`, `library_id`, `path`, `revision` and
`status` without the Markdown body. See
[MCP tools](mcp.md#upsert-library-doc-write-tool).
