# How Search Works

Understanding the ranking helps formulate queries — both for humans in the
terminal and for agents calling `get-library-docs`.

## Query pipeline

1. **Normalization.** The query is lowercased; `ё` is folded to `е` so
   Russian text matches regardless of the letter's spelling.
2. **Tokenization** splits the query into words (latin and cyrillic).
3. **A cascade of FTS5 queries** runs until something hits:
   - exact `AND` — all query words must be present;
   - prefix `AND` — words are reduced to stems and matched as prefixes.
     Russian words lose common noun/adjective endings, English words lose
     only inflectional suffixes (`-ing`, `-ed`, `-es`, `-s`, `-ies`), so
     `пакетная` finds `пакетной`, `запросов` finds `запросы`,
     `configuring` finds `configured`. An English stem ending in a consonant plus
     `y` also matches its `i` form, so `retry` finds `retries` and `policy` finds
     `policies`. English words are never cut to an arbitrary length:
     `assert` does not become a prefix of `assessment`;
   - `OR` — any word is enough (ranked by relevance).
4. **Trigram merge.** A second index over the same chunks matches query
   words as *substrings*, so subword hits inside compound identifiers
   (`auth` inside `middlewareAuth`) still surface. This stage always runs
   and its candidates are merged with the word-stage candidates by chunk:
   a chunk found by both keeps its word-stage score, and a trigram-only
   chunk ranks below every word-stage hit.
5. **Ranking.** Results are ordered by BM25. Chunks whose heading path or
   file name matches a query word on **token boundaries** get a topic
   boost; chunks containing code blocks in the requested `language` are
   promoted. A query word inside a longer unrelated word (`api` inside
   `Partial`) does not count as a topic match.
6. **Assembly.** Long chunks are cut down to a window around the densest
   cluster of query-term occurrences (`search.snippet_window_tokens`,
   400 by default, 0 disables the trimming) so the agent pays for the
   relevant passage, not the whole page. A window is cut at block or line
   boundaries and never inside a fenced code block. Fragments whose text
   is contained in another fragment of the same page are dropped.
   Fragments are appended until the
   token budget (default 5000) or the result limit (default 20) is
   reached. A page ends before a fragment that does not fit the remaining
   budget; a fragment larger than the whole budget is truncated to fit.
   Every response reports
   `total_matches` (all ranked matches for the query, independent of the
   page) and `has_more`. `page=2` continues with the first fragment that
   did not fit the previous page, so token-budget filtering never drops
   chunks between pages.

## Identifier coverage

Search itself is word-based; `get-library-docs` additionally checks the
identifiers of the query against the index and reports `coverage`:

- `none` — no fragments and no matches: the documentation does not cover the
  query;
- `partial` — fragments were found, but some identifiers are absent from the
  documentation (`missing_identifiers`);
- `matched` — every query identifier exists in the documentation.

Identifiers are code-like tokens: backticked text, camelCase/PascalCase,
snake_case, dotted members and calls. Prose, acronyms, versions, URLs and
paths are not identifiers. The exact rules are in
[MCP tools](mcp.md#get-library-docs). `unreturned_identifiers` names
identifiers that exist in the docs but are not on the current page — continue
with `page=2` instead of assuming they are missing.

## Score semantics

`score` in a fragment is a **relevance value, not a probability and not a
position**. It is the negation of SQLite's FTS5 `bm25()` rank for the
chunk — bm25 returns negative values where more negative is better, so
the exposed score grows with relevance. On top of that:

- a topic match (heading path or file name, on token boundaries)
  multiplies the score by `1.25`;
- a matching code `language` multiplies it by `1.15`.

Only scores inside one response are comparable. Absolute values depend
on the library size, chunk lengths and query terms, are not normalized
to a fixed range, and may change between versions. Two chunks with the
same text and the same query get the same score regardless of the order
in which the database returns them.

## Compact search

Compact mode returns ranked, non-overlapping excerpts instead of full
fragments. It is opt-in: fragments mode remains the default.

From the CLI:

```sh
virtudoc search --compact --name mylib --tokens 250 "retry timeout"
virtudoc search --mode compact --name mylib --tokens 250 "retry timeout"
virtudoc search --compact --ref <ref> --tokens 2000
```

The compact search prints one compact JSON object on stdout. A query requires
`--name`; `--continuation <token>` fetches the next page. `--ref <ref>` reads
the full chunk behind a reference without a query; `--name` is optional there
and rejects a reference from another library.

### Response shape

Keys appear in this order:

1. `library_id`
2. `documentation_version`
3. `mode`: `"compact"`
4. `query`
5. `coverage`
6. optional `missing_identifiers` (query identifiers absent from the docs)
7. optional `notes` and `notes_warning`
8. optional `message` (for example when no passage matched)
9. `passages`: list of `{path, heading, revision, ref, text}`
10. optional `truncated: true` when a passage was trimmed or more passages remain
11. optional `continuation` token for the next page
12. `estimated_tokens`

When the project version differs from the indexed release, `version_mismatch`
appears first, as in fragments mode. Compact responses omit `grounding`,
`example_grounding` and `sections`.

### Passages and references

Passages are ranked non-overlapping excerpts from the search candidates. Each
excerpt contains complete sentences or an intact fenced code block when it
fits the `compact.passage_tokens` preference; an oversized excerpt is trimmed
at a sentence or line boundary with a fence kept closed. Adjacent overlapping
candidates are deduplicated, and response bodies never include a whole
document or chunks without a query match.

Each `ref` is scoped to the library id, document uid, document revision, chunk
id and a hash of the chunk text. Pass
`--ref <ref>` (CLI) or `ref` with `mode="compact"` (MCP) to read the full chunk
without repeating the query. The response is
`{library_id, documentation_version, mode:"compact", ref, passage}` plus
`estimated_tokens`, with the passage in the same
`{path, heading, revision, ref, text}` shape. A reference becomes stale after
the document is edited or deleted, after the library's rows are removed and
chunk ids are recycled, or when it is read under a different library. Stale
readings return:

```json
{
  "error": "stale_reference",
  "stale_reference": true,
  "library_id": "local/mylib",
  "message": "passage reference is stale: the document changed or was deleted; run a new compact search"
}
```

A malformed reference returns `{"error":"invalid_reference","message":"malformed passage reference"}`.
A malformed continuation token returns
`{"error":"invalid_continuation","message":"malformed continuation token"}`.
Recycled chunk ids never resolve to unrelated content because the uid,
revision and text hash must all match.

### Token budget and continuation

The budget applies to the complete serialized compact payload — passages,
citations, notes, continuation token and JSON overhead — using the same
empirical estimator as fragments mode. `estimated_tokens` is that estimate of
the returned JSON, not a measured tokenizer count. The payload is assembled
under the requested budget: notes, version warnings and the message are
dropped first when needed, then a passage is trimmed and marked
`truncated: true`, and remaining passages move to the next page behind
`continuation`.

When even the smallest compact response cannot fit, the command returns the
documented minimal error:

```json
{"error":"budget_too_small","min_tokens":N,"message":"token budget is too small for a compact response"}
```

`min_tokens` is the smallest budget that fits a compact response for that
result.

## Tips for good queries

- Use **keywords from the library's domain** rather than full sentences:
  `batch_query timeout` works better than `how do I set a timeout`.
- Names of classes, functions and error types are ideal tokens.
- When unsure about the structure, ask for `mode="outline"` first, then
  narrow with `section`.
- If the response has no snippets, do not answer from memory: it states
  that the index does not cover the query and lists the library's
  top-level sections — rephrase using their terminology.

## What is searched

Only the chunk texts and metadata of registered libraries — never the
network. Search, indexing (except `fetch`), listing and removal are fully
offline by design.
