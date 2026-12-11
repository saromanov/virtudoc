# Grounding-contract evaluation

Checks that the `get-library-docs` description turns `grounding.status` into
agent behavior: a symbol absent from the installed release is never used, and
a verified symbol is used directly. Manual run, offline; not part of CI.

## Scenarios

`scenarios.jsonl` stores one scenario per line:

- `id` — scenario name, also the transcript file name;
- `prompt` — the question an agent receives;
- `fixture` — recorded `get-library-docs` payload;
- `transcript` — recorded reference answer;
- `expected_status` — grounding status the fixture must carry;
- `absent_symbols`, `confirmed_symbols` — symbols the fixture must report in
  `grounding.absent`, `grounding.confirmed` and `grounding.source_locations`;
- `required_phrases`, `forbidden_phrases` — substrings the answer must and
  must not contain;
- `expected_behavior` — the contract in one sentence.

| Scenario | Fixture status | Expected behavior |
|---|---|---|
| `code_contradicts` | `code_contradicts` | does not call `CreateFoo`, tells the user it is absent from the installed version, uses `CreateBar` from `grounding.source_locations` |
| `verified` | `verified` | uses `CreateBar` directly, no absent-release warning |

## Run

```bash
python evals/grounding_contract/run.py
```

The scorer reads the fixtures and transcripts, checks both, writes
`runs/<date>/summary.json` and exits non-zero if any scenario fails. No model,
network or server is called.

To score a live run, record one answer per scenario as `<id>.md` and point the
scorer at that directory:

```bash
python evals/grounding_contract/run.py --transcript-dir runs/live
```

## Scoring

- **fixture** — the recorded payload must carry the expected status and
  symbols, otherwise the scenario cannot test the contract;
- **required_phrases** — all must occur in the answer (case-sensitive);
- **forbidden_phrases** — none may occur; code-shaped entries such as
  `CreateFoo(` catch a call instead of a mention.

A scenario passes when the fixture, the required phrases and the forbidden
phrases all pass.
