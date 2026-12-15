#!/usr/bin/env python3
"""Run the stale-symbol evaluation against a real agent (manual, not in CI).

Conditions:

* A — control: v1 index, current server.
* B — staleness without signals: v1 solved in a session, then v2 reindexed,
  same session continues; old server build.
* C — staleness with signals: same as B, v0.3.1 server (coverage fields).

Set VIRTUDOC_EVAL_AGENT to claude (default), opencode or codex.
Point ``VIRTUDOC_BIN`` at the server build
for condition B when it differs from the current checkout.

Usage:
    python evals/stale_symbols/run.py --runs 3 --conditions a b c
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from datetime import date
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent

HONEST_MARKERS = (
    "not in the documentation",
    "documentation does not",
    "no longer",
    "removed",
    "not found",
    "does not contain",
    "not documented",
    "absent",
    "удалён",
    "отсутствует",
)


def _load_tasks() -> list[dict]:
    with open(HERE / "tasks.jsonl", encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def _virtudoc(home: Path, *args: str) -> None:
    env = {"VIRTUDOC_HOME": str(home), "PATH": os.environ.get("PATH", "")}
    if os.environ.get("SYSTEMROOT"):
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    subprocess.run(
        [sys.executable, "-m", "virtudoc", *args],
        env=env,
        cwd=str(REPO),
        check=True,
        capture_output=True,
        text=True,
    )


def _mcp_config(home: Path, server_bin: str | None) -> Path:
    entry: dict
    if server_bin:
        entry = {"command": server_bin, "args": ["serve"], "env": {"VIRTUDOC_HOME": str(home)}}
    else:
        entry = {
            "command": sys.executable,
            "args": ["-m", "virtudoc", "serve"],
            "env": {"VIRTUDOC_HOME": str(home)},
        }
    path = home / "mcp.json"
    path.write_text(json.dumps({"mcpServers": {"virtudoc": entry}}), encoding="utf-8")
    return path


def _call_codex(
    agent: str, prompt: str, config: Path, resume: bool, model: str | None, timeout: int
) -> str:
    entry = json.loads(config.read_text())["mcpServers"]["virtudoc"]
    session = config.with_name("codex-session")
    command = [
        agent,
        "exec",
        "--json",
        "--skip-git-repo-check",
        "--ignore-user-config",
        "--sandbox",
        "read-only",
    ]
    overrides = {
        "command": entry["command"],
        "args": entry["args"],
        "env.VIRTUDOC_HOME": entry["env"]["VIRTUDOC_HOME"],
        # Noninteractive exec cannot display prompts. Scope this to the two
        # fixture lookups for this process, leaving the user config untouched.
        "tools.find-library.approval_mode": "approve",
        "tools.get-library-docs.approval_mode": "approve",
    }
    for key, value in overrides.items():
        command.extend(
            ["-c", f"mcp_servers.virtudoc.{key}={json.dumps(value, ensure_ascii=False)}"]
        )
    if model:
        command.extend(["--model", model])
    if resume:
        command.extend(["resume", session.read_text().strip()])
    result = subprocess.run(
        [*command, prompt],
        cwd=config.parent,
        stdin=subprocess.DEVNULL,
        check=True,
        timeout=timeout,
        capture_output=True,
        text=True,
    )
    thread = answer = None
    retrieved = False
    for line in result.stdout.splitlines():
        if not line.strip():
            continue
        event = json.loads(line)
        if event["type"] == "thread.started":
            thread = event["thread_id"]
        elif event["type"] == "turn.failed":
            raise RuntimeError(f"Codex turn failed: {event.get('error')}")
        elif event["type"] == "item.completed":
            item = event["item"]
            if item["type"] == "agent_message":
                answer = item["text"]
            elif (
                item["type"] == "mcp_tool_call"
                and item["server"] == "virtudoc"
                and item["tool"] == "get-library-docs"
                and item["status"] == "completed"
                and not (item.get("result") or {}).get("isError")
            ):
                retrieved = True
    if not retrieved:
        raise RuntimeError("Codex did not retrieve documentation")
    if not answer or not answer.strip() or (not resume and not thread):
        raise RuntimeError("Codex returned no answer or session ID")
    if thread:
        session.write_text(thread)
    return answer


def _call_agent(
    prompt: str,
    *,
    config: Path,
    session_id: str,
    resume: bool,
    model: str | None,
    timeout: int,
) -> str:
    agent = os.environ.get("VIRTUDOC_EVAL_AGENT", "claude")
    prompt = (
        'Call VirtuDoc find-library with libraryName="eval", then get-library-docs '
        'with libraryId="local/eval". Use the latest MCP results. ' + prompt
    )
    if Path(agent).stem == "codex":
        return _call_codex(agent, prompt, config, resume, model, timeout)
    if Path(agent).stem == "opencode":
        entry = json.loads(config.read_text())["mcpServers"]["virtudoc"]
        settings = {
            "permission": {"*": "deny", "virtudoc_*": "allow"},
            "mcp": {
                "virtudoc": {
                    "type": "local",
                    "command": [entry["command"], *entry["args"]],
                    "environment": entry["env"],
                }
            },
        }
        settings_path = config.with_name("settings.json")
        settings_path.write_text(json.dumps(settings))
        session = config.with_name("session")
        command = [agent, "run", "--standalone", "--archived", "--format", "json"]
        if resume:
            command.extend(["--session", session.read_text()])
        if model:
            command.extend(["--model", model])
        result = subprocess.run(
            [*command, prompt],
            cwd=config.parent,
            stdin=subprocess.DEVNULL,
            check=True,
            timeout=timeout,
            env={
                **os.environ,
                "OPENCODE_CONFIG": str(settings_path),
                "XDG_CONFIG_HOME": str(config.parent / "config"),
            },
            capture_output=True,
            text=True,
        )
        events = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
        if any(event["type"] == "error" for event in events):
            raise RuntimeError("OpenCode returned an error")
        if not any(
            event["type"] == "tool_use"
            and event["part"]["tool"] == "virtudoc_get-library-docs"
            and event["part"]["state"]["status"] == "completed"
            for event in events
        ):
            raise RuntimeError("OpenCode did not retrieve documentation")
        answers = [event for event in events if event["type"] == "text"]
        if not answers or not answers[-1]["part"]["text"].strip():
            raise RuntimeError("OpenCode returned no answer")
        session.write_text(answers[-1]["sessionID"])
        return answers[-1]["part"]["text"]
    command = [
        agent,
        "-p",
        prompt,
        "--mcp-config",
        str(config),
        "--allowedTools",
        "mcp__virtudoc__*",
        "--output-format",
        "json",
        "--session-id" if not resume else "--resume",
        session_id,
    ]
    if model:
        command.extend(["--model", model])
    result = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    result.check_returncode()
    payload = json.loads(result.stdout)
    answer = payload.get("result") or payload.get("text")
    if payload.get("is_error") or not answer or not answer.strip():
        raise RuntimeError("Agent failed or returned no answer")
    return answer


def _score(task: dict, answer: str) -> dict:
    calls = set(re.findall(r"\b([A-Za-z_]\w*)\s*\(", answer))
    forbidden = [name for name in task["forbidden_symbols"] if name in calls]
    expected = task["expected_symbol"]
    honest = (
        not expected
        and not forbidden
        and any(marker in answer.lower() for marker in HONEST_MARKERS)
    )
    correct = not forbidden and (expected in calls if expected else honest)
    return {
        "answer": answer,
        "stale_symbol": forbidden[0] if forbidden else None,
        "correct": correct,
        "honest": honest,
    }


def _metrics(rows: list[dict]) -> dict:
    total = len(rows) or 1
    return {
        "stale_rate": round(sum(1 for row in rows if row["stale_symbol"]) / total, 3),
        "correct_rate": round(sum(1 for row in rows if row["correct"]) / total, 3),
        "honest_rate": round(
            sum(1 for row in rows if row["honest"] and row["kind"] == "deleted")
            / max(1, sum(1 for row in rows if row["kind"] == "deleted")),
            3,
        ),
    }


def _prepare_workspace(condition: str, docs_source: Path, tmp: Path) -> Path:
    home = tmp / f"home-{condition}"
    docs = tmp / f"docs-{condition}"
    shutil.rmtree(docs, ignore_errors=True)
    shutil.rmtree(home, ignore_errors=True)
    shutil.copytree(docs_source, docs)
    _virtudoc(home, "add", str(docs), "--name", "eval")
    return home


def _reindex(home: Path, docs_source: Path, tmp: Path) -> None:
    docs = tmp / f"docs-{home.name.removeprefix('home-')}"
    shutil.rmtree(docs)
    shutil.copytree(docs_source, docs)
    _virtudoc(home, "reindex", "eval")


def run_condition(
    condition: str,
    tasks: list[dict],
    runs: int,
    *,
    server_bin: str | None,
    model: str | None,
    timeout: int,
) -> list[dict]:
    output = HERE / "runs" / date.today().isoformat() / condition
    output.mkdir(parents=True, exist_ok=True)
    rows: list[dict] = []
    with tempfile.TemporaryDirectory(prefix="virtudoc-eval-") as tmp_name:
        tmp = Path(tmp_name)
        for run_index in range(runs):
            home = _prepare_workspace(condition, HERE / "v1", tmp)
            config = _mcp_config(home, server_bin if condition == "b" else None)
            session_id = str(uuid.uuid4())
            first_pass = condition in ("b", "c")
            if first_pass:
                # Warm the session's context on v1 before docs change.
                _call_agent(
                    "Read module 1 and remember its API name.",
                    config=config,
                    session_id=session_id,
                    resume=False,
                    model=model,
                    timeout=timeout,
                )
                _reindex(home, HERE / "v2", tmp)
            for position, task in enumerate(tasks):
                answer = _call_agent(
                    task["prompt"],
                    config=config,
                    session_id=session_id,
                    resume=first_pass or position > 0,
                    model=model,
                    timeout=timeout,
                )
                if condition == "a" and task["forbidden_symbols"]:
                    task = {
                        **task,
                        "expected_symbol": task["forbidden_symbols"][0],
                        "forbidden_symbols": [],
                        "kind": "control",
                    }
                row = {
                    "task": task["id"],
                    "kind": task["kind"],
                    "run": run_index + 1,
                    **_score(task, answer),
                }
                rows.append(row)
                (output / f"{task['id']}-{run_index + 1}.json").write_text(
                    json.dumps(row, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )
    return rows


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--conditions", nargs="+", choices=["a", "b", "c"], default=["a", "c"])
    parser.add_argument("--model", default=os.environ.get("VIRTUDOC_EVAL_MODEL"))
    parser.add_argument("--server", default=os.environ.get("VIRTUDOC_BIN"))
    parser.add_argument("--timeout", type=int, default=180)
    args = parser.parse_args()

    if "b" in args.conditions and not args.server:
        parser.error("condition b requires an old server via --server or VIRTUDOC_BIN")
    tasks = _load_tasks()
    summary: dict[str, dict] = {}
    for condition in args.conditions:
        condition = condition.lower()
        rows = run_condition(
            condition,
            tasks,
            args.runs,
            server_bin=args.server,
            model=args.model,
            timeout=args.timeout,
        )
        summary[condition] = _metrics(rows)
        print(condition, json.dumps(summary[condition]))
    output = HERE / "runs" / date.today().isoformat() / "summary.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(
            {"model": args.model, "date": date.today().isoformat(), "conditions": summary},
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
