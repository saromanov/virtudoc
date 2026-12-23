# Indexing and Chunking

## Supported formats

| Format | Extensions | Notes |
|---|---|---|
| Markdown | `.md`, `.mdx` | Primary format; structure via markdown-it-py, original text preserved |
| reStructuredText | `.rst` | Simplified parser: headings, paragraphs, directives |
| Plain text | `.txt` | Paragraphs split on blank lines |
| HTML | `.html`, `.htm` | Best-effort extraction of headings, paragraphs, lists, tables, code blocks, and title metadata |

A parse error in one file never stops indexing: the file is logged, counted
in the error summary and the rest is processed.

## Filesystem and SQL-backed sources

Libraries have an explicit source type: `files` is the default for
directories and fetched repositories, and `sqlite` marks libraries whose
Markdown is stored in the database through `virtudoc doc put` or the
`sqlite` write path. SQL-backed libraries are not walked and never trigger
filesystem auto-refresh; `virtudoc reindex` rebuilds their chunks from the
stored Markdown. See [SQL-backed documents](sql-storage.md).

## What is skipped

- Hidden files and directories (names starting with `.`), including `.git`
- Files larger than 5 MB (listed in the indexing summary)
- Unsupported extensions
- Paths matched by `.virtudocignore` at the source root

`.virtudocignore` uses a `.gitignore`-compatible subset: globs (`*`, `?`),
`**`, anchoring with a leading `/`, trailing-slash directory patterns and
`!` negation. The last matching pattern wins. Built-in rules (hidden files,
unsupported extensions) always apply and cannot be overridden.

## How documents are chunked

- Documents are split at H2/H3 headings. Each chunk carries its
  **heading path** (for example `API -> Middleware -> Errors`) and the
  ordinal within its document.
- Target size is 600 tokens; chunks approaching 1200 tokens are split at
  paragraph boundaries. Adjacent chunks overlap by roughly 60 tokens so
  context is not lost at boundaries.
- Fenced code blocks are never split and are stored as fenced Markdown
  with their language, so served chunks remain self-describing. An
  oversized paragraph is cut at line boundaries with a `(continued)`
  marker. The overlap between adjacent chunks is taken from whole trailing
  blocks or sentences.
- Each chunk stores an empirical token estimate
  (chars/4 for latin, chars/3 for cyrillic text) and the code-to-text
  ratio of its content.

## Incremental updates

Every file's content hash is stored in the index. On `update` or on a
request that finds a stale library:

- unchanged files are skipped completely;
- changed files are re-parsed and their chunks replaced in one transaction;
- deleted files have their chunks removed.

Indexing throughput on a mid-range laptop is in the thousands of files per
minute, so even large documentation sets reindex quickly.

Parser and chunker improvements only affect newly indexed content —
unchanged files are skipped by hash. To rebuild existing libraries with the
current parser and `chunk.*` settings, run `virtudoc reindex <name>` (a
full rebuild) or re-run `virtudoc import` (it replaces same-named
libraries).

## Auto-refresh while the server runs

Each `get-library-docs` call first checks the source against the walk
snapshot recorded at the start of the last indexing pass (config
`index.auto_refresh`, on by default). The snapshot holds the file count,
the newest mtime and the total size; a difference in any of them triggers
an incremental reindex before the search, so a long-running `serve`
session always answers with current docs. Because the snapshot predates the
pass, an edit made while indexing was running is caught by the next check
even though the end-of-pass `updated_at` is newer than the edit. A content
change that keeps the mtime is caught when the size changes; a same-size
edit that also preserves the mtime is not detected by this cheap
heuristic — run `virtudoc update` to force a refresh. Startup itself
indexes nothing: it only resets pinned fetch checkouts, and the first
request pays this freshness check. The check is local-only: file stats, no
network. Libraries indexed by older versions have no snapshot and fall
back to the document-count and mtime-versus-`updated_at` check.

## The SQLite index

All data is one file, `~/.virtudoc/index.db`, in WAL mode:

- `libraries` — registered sources, with an explicit `source_type`
  (`files` or `sqlite`);
- `documents` — indexed files or stored Markdown documents, with content
  hashes, `source_type`, monotonic `revision`, original `source_text` and a
  stable `uid`;
- `chunks` — the unit of retrieval (heading path, ordinal, text, token
  estimate, code ratio);
- `chunks_fts` — FTS5 full-text index over chunk texts, linked by rowid;
- `notes` — project notes attached to libraries;
- `project_links` — connections to consuming projects' manifests;
- `meta` — schema version.

Schema version 7 adds the `source_type`, `revision`, `source_text` and `uid`
columns; older databases migrate automatically on open, with existing rows
defaulting to `files`. Deleting `~/.virtudoc` removes everything; nothing is
written elsewhere. Because SQL-backed documents live only in this database,
back up `~/.virtudoc/index.db` (or export a bundle) to keep their original
text.
