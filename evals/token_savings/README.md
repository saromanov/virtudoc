# Token savings evaluation

Deterministic in-process benchmark of three documentation lookup methods on the
same payments corpus. Run from the repository root:

```bash
.venv/bin/python evals/token_savings/run.py
```

Corpus revision: `sha256:903961337a96a32132a2fa8e466d186b37b988b73b8e912e89236b20a8058741`
(git HEAD `f2de16f02c8bc4d50d15ce6056a0ff04bfe88815` when measured).

Tokenizer: `virtudoc-estimate-v1` (fallback). `tiktoken` (`cl100k_base`) is used
automatically when installed via `pip install -e .[eval]`. Same tokenizer is
used for all methods and tasks. All token counts below are measured from the
serialized text of every tool response counted for the task.

## Corpus and tasks

`corpus/v1` (version `1.0.0`) and `corpus/v2` (version `2.1.0`) contain the same
logical documents: `payments.md`, `refunds.md`, `api.md`, `руководство.md` and
`migration.md`, about 11.7 KB per version. `questions.jsonl` has 37 tasks:
33 answerable and 4 no-match. Categories present: exact_identifier (6),
prose (5), code_example (5), repeated_heading (3), conflicting_versions (6),
cyrillic (5), no_match (4), follow_up_read (3). Three tasks use `retry_query`:
the first query deliberately misses, the second is counted too.

## Methods

- **A `grep+files`** — `grep -rnEi` over the target version directory for query
  terms (stopwords removed, literals alternated). Token count includes every
  grep stdout and the full content of every matched file read. Retries add both
  grep calls. Tool calls count each grep and each file read. No ranked top-5, so
  Recall@5 is not applicable.
- **B `fragments-default`** — in-process `find-library` then
  `get-library-docs` with default fragments budget (5000). Token count includes
  the discovery result and every `get-library-docs` response text, including
  retry queries. Success requires the expected fact, source path and heading
  path in one snippet. Recall@5 checks the top 5 snippets of the query result
  that produced the answer (refined query for retries).
- **B_eq `fragments-equal-budget`** — same as B with `tokens=250`, counted, for
  equal-budget comparison against C.
- **C `compact-sqlite`** — SQL-backed copy of the same documents/versions
  created with `sql_docs.upsert_document` in a fresh temp home using logical
  relative paths; the runner asserts both libraries are `source_type='sqlite'`
  with the same names/versions. Same `find-library`, then
  `get-library-docs mode="compact"` with `tokens=250` (retries counted). For
  `follow_up` tasks, the first result passage `ref` is read with
  `mode="compact", tokens=1200`; both responses are counted. Success requires
  the expected fact, path and heading in any returned passage or ref-read
  passage. Recall@5 uses the top 5 passages of the first result, before the ref
  read.

Each method uses a fresh temporary `VIRTUDOC_HOME` and database. Latency uses
`time.perf_counter()` per task. p95 is nearest-rank. `results.json` keeps full
metrics plus per-task raw tokens, calls, success and latency.

`mode="compact"` reports `estimated_tokens` computed with
`virtudoc.tokens.estimate_tokens`; the benchmark also measures the serialized
payload with the eval tokenizer. With the fallback tokenizer both are the same
by definition; with `tiktoken` they are recorded separately in `results.json`
(`compact_payload_estimated_tokens` vs `compact_payload_measured_tokens`).
Compact 250-token search payloads measured median 242, p95 1102 (ref reads
included in p95).

## Results

Tokenizer: `virtudoc-estimate-v1`; 37 tasks (33 answerable, 4 no-match).

| Method | Median tokens | p95 tokens | Median / mean calls | Correct cited answers | No-match correct | Misses | Recall@5 | Median / p95 latency ms |
|---|---:|---:|---:|---:|---:|---|---:|---:|
| A grep+files | 2937 | 4323 | 4 / 3.54 | 33/33 | 4/4 | 0 | n/a | 1.4 / 2.6 |
| B fragments-default | 2623 | 4308 | 2 / 2.08 | 33/33 | 4/4 | 0 | 1.00 | 47.3 / 76.9 |
| B_eq fragments-equal-budget | 814 | 1199 | 2 / 2.08 | 30/33 | 4/4 | 3 | 0.91 | 31.8 / 61.4 |
| C compact-sqlite | 519 | 1629 | 2 / 2.16 | 33/33 | 4/4 | 0 | 0.91 | 8.9 / 14.1 |

B_eq misses the three `follow_up_read` tasks because the 250-token fragments
budget truncates the large code block before the fact near its end; C reads the
full passage via `ref` at 1200 tokens and answers them.

## Paired token reduction

| Pair | Paired successes | Base median tokens | Compact median tokens | Reduction | 30% target |
|---|---:|---:|---:|---:|---|
| B fragments-default vs C compact-sqlite | 33 | 3005 | 522 | 82.6% | met |
| B_eq fragments-equal-budget vs C compact-sqlite | 30 | 815 | 520 | 36.2% | met |

Full-set correctness: C 33/33 correct cited and 4/4 no-match; B default 33/33
and 4/4; no accuracy drop C vs B default (or vs B_eq). Target status: **met**
(both paired reductions ≥30% and accuracy not lower).

## Limitations

- Synthetic corpus and fixed questions: results show behavior on this payments
  library only, not every documentation shape. The 30% target is checked in
  this benchmark, not claimed globally.
- The fallback tokenizer counts characters with language-specific divisors, so
  absolute token counts and compact estimated/measured parity are approximate;
  install `tiktoken` with `pip install -e .[eval]` to measure with `cl100k_base`.
- C can return fewer passages than B_eq at 250 tokens unless a ref follow-up is
  performed; the follow-up call is counted and included in C tokens/latency.
- A has no ranking, so Recall@5 and first-result comparison are reported only
  for B/B_eq/C.
