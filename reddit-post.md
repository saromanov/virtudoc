# VirtuDoc 0.2.1 — local documentation server for AI agents (MCP, SQLite FTS5, fully offline)

Coding agents re-download the same docs every session, and private or internal docs are never reachable at all — so agents invent your internal interfaces. VirtuDoc fixes the context side: your documentation is indexed once, locally, and served to any MCP client as verified fragments, not model guesses.

Fully offline: no API keys, no rate limits, nothing leaves your machine. The only runtime dependencies are markdown-it-py and the MCP SDK. Python 3.11+. A Dockerfile is included if you want a setup with no Python on the host.

## How it works

- Indexes Markdown, reStructuredText, plain text and HTML from local directories into SQLite with FTS5 (BM25 ranking)
- Chunks are cut along H2/H3 headings, so every result carries its section path and source file
- Fragments are assembled under a token budget (default 5000) — bounded, predictable context
- Incremental indexing by content hash: unchanged files are skipped
- Search cascade: exact match → stemming → OR, so inflections and fuzzy phrasing still resolve (Russian endings and English suffixes)
- Same query, same fragments, every time — deterministic retrieval, debuggable failures
- `.virtudocignore` for generated or vendor trees
- `fetch` to pull public docs from a git URL — the only networked command

**Versions are explicit.** Each release gets its own library id (`local/mylib`, `local/mylib@2.2.0`), search is scoped to one library per call, and ranking resolves the project dependency before choosing snippets. `virtudoc add` pins the version from the project's lockfile when it can; working branches are opt-in (`--branch`) and never shadow a release. If the release a project uses is not indexed, the agent is told which versions exist and asked — not silently handed a newer API.

**Team notes, with expiry.** Attach conventions to a library ("always use the retry helper for outbound calls"), optionally scoped to one doc file. Each note carries a status (`current` / `stale` / `unknown`), a review date, and a stale reason when the docs it relied on changed. `doctor` flags stale notes the same way it catches version drift. If a note mentions a symbol the docs never define, the response says so.

**Honest tool responses.** `coverage` says whether the query's identifiers exist in the docs at all (`matched` / `partial` / `none`); invented method names show up in `missing_identifiers`. When the index doesn't cover a query, the response says "the index does not cover this, don't answer from memory" and returns the library's top-level sections so the agent can rephrase.

**Agent adoption is a feature.** `virtudoc add --agents-hint` writes the MCP rule into the project's AGENTS.md/CLAUDE.md: call find-library, then get-library-docs, before writing code. Being connected is not enough — agents skip MCP tools or grep the repo instead, and one line in AGENTS.md fixes most of it.

## Why not Context7 or a RAG index?

Hosted doc servers only serve public docs. Embedding-based RAG needs a model, a vector store and re-embedding on every change — and an embedding reshuffle makes failures non-reproducible. VirtuDoc is one `pip install`, and for API docs BM25 is a feature: agents look up exact names and error strings, and the same query always returns the same fragments.

## Install

```
pipx install virtudoc   # or: pip install virtudoc
```

Connect it in Claude Code, Cursor or OpenCode with a one-line MCP config (`virtudoc serve`, optional `--http` on 127.0.0.1). Then:

```
virtudoc add /path/to/docs --name mylib --agents-hint
virtudoc search "how to handle authentication errors"
virtudoc doctor   # config, index integrity, version drift, stale notes
```

- Repo: https://github.com/saromanov/virtudoc
- PyPI: https://pypi.org/project/virtudoc/
- Release: https://github.com/saromanov/virtudoc/releases/tag/v0.2.1

Known gaps, so you don't have to ask: no embeddings (if they land, they'll be additive to BM25, not a replacement), no cross-version search (comparing 2.1 vs 3.0 is two calls), and the token budget is a 4-chars-per-token estimate, not an exact count.

Feedback welcome — especially on chunking defaults, version handling, and what you'd want from multi-repo setups.
