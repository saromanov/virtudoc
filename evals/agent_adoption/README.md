# Does the agent consult VirtuDoc?

This manual evaluation gives the agent a project with an old payment client
and a pinned dependency. The indexed guide defines the replacement. Each
trial starts a fresh project and session. The first four prompts are identical.

| Condition | Information available before any tool call |
| --- | --- |
| `plain` | MCP connection only |
| `hint` | Generated AGENTS.md instruction |
| `pinned` | Instruction plus a snapshot of a pinned team note |
| `questions` | Instruction plus a route to QUESTIONS.md |
| `explicit` | Prompt explicitly asks to check VirtuDoc first |

Run from a checkout with VirtuDoc's dependencies and an authenticated CLI.
These commands contact the selected model provider and may incur charges.
Codex uses a read-only shell and preapproves the two fixture lookups for the
process. OpenCode can read the fixture project and call VirtuDoc.

```bash
python evals/agent_adoption/run.py --agent codex --runs 3
python evals/agent_adoption/run.py --agent opencode --model opencode-go/glm-5.3-flash --runs 3
```

Use `--conditions plain hint` for a smaller comparison. Output is one JSON
line per condition, including the answer, tool order and four rates.

- `tool_call_rate` counts successful VirtuDoc documentation lookups.
- `mcp_first_rate` counts trials where the first observed tool was VirtuDoc.
  Reading QUESTIONS.md first lowers this metric even if routing succeeds.
- `correct_answer_rate` looks for the replacement call without the old call.
- `stale_api_rate` counts answers containing a call to the old client.

A skipped lookup is a valid result. Execution failures and empty responses
stop the run. The scoring rules measure call syntax, so review the raw answers
for caveats or quoted counterexamples. Compare repeated trials with the same
model and CLI. One synthetic project cannot establish general adoption rates.
