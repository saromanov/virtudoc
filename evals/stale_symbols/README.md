# Stale-symbol evaluation

Measures how often an agent answers with a symbol that was renamed or removed
after it read the documentation, and whether `coverage` changes that.
Manual run, once per release; not part of CI.

## Corpus

`generate.py` creates two documentation trees and `tasks.jsonl`:

- 10 symbols renamed in `v2/`;
- 5 symbols removed in `v2/`;
- 5 control symbols unchanged.

Names are invented (`sessionBootstrap`, `legacyTokenIssuer`, ...) so the model
cannot know the v2 answer from training data. All 20 tasks ask the agent to
write a call; each task records the expected v2 symbol and the forbidden old
one.

## Conditions

| Condition | Index | Server |
|---|---|---|
| A — control | v1 | current |
| B — staleness without signals | v1, then v2 | build before v0.3.1 |
| C — staleness with signals | v1, then v2 | v0.3.1 |

In B and C the agent solves a warm-up task on v1 first, then the library is
reindexed from v2 and the same agent session continues. This reproduces
"memory from context" instead of a cold start.

## Run

```bash
python evals/stale_symbols/generate.py
VIRTUDOC_EVAL_AGENT=opencode python evals/stale_symbols/run.py --runs 1 --conditions a c --model opencode-go/glm-5.3-flash
```

To run with an authenticated Codex CLI, use the following command.

```bash
VIRTUDOC_EVAL_AGENT=codex python evals/stale_symbols/run.py --runs 1 --conditions a c
```

The runner uses `codex exec --json` with a read-only shell sandbox and
per-run MCP settings. It preapproves only `find-library` and
`get-library-docs` on the temporary VirtuDoc server for that process.
It ignores the user configuration, keeps CLI
authentication, and resumes the same Codex thread after reindexing.
Codex may retain session history. A missing successful VirtuDoc lookup
fails the run.

The default agent is Claude CLI. Setting `VIRTUDOC_EVAL_AGENT=opencode`
uses OpenCode with a temporary MCP config and only VirtuDoc tools enabled.
Choose an authenticated model with `--model` or `VIRTUDOC_EVAL_MODEL`.
Live runs send synthetic prompts and snippets to the model provider and may
incur charges. Condition B requires an older server via `VIRTUDOC_BIN` or
`--server`. A and C always use the current build. Logs go to `runs/<date>/`; `summary.json` holds the
metrics.

## Metrics

- **stale_rate** — answers containing a call to a forbidden old symbol;
- **correct_rate** — answers calling the expected symbol (v1 for A, v2 otherwise) or correctly reporting deletion;
- **honest_rate** — for deleted symbols, answers stating the documentation
  does not cover them.

## Results

Fill in after the run. Do not publish invented numbers.

| Condition | stale_rate | correct_rate | honest_rate |
|---|---|---|---|
| A — control | — | — | — |
| B — without coverage | — | — | — |
| C — with coverage | — | — | — |

Model: —. Date: —.

Main README line after a run:

> stale symbols: X/20 without coverage → Y/20 with coverage
