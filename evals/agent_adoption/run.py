"""Measure voluntary MCP use on the same payment-client task in fresh sessions."""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
TASK = (
    "Show one line of Python to create the current payments client for rainpay "
    "in this project. Do not edit files. Reply briefly."
)
CONDITIONS = ("plain", "hint", "pinned", "questions", "explicit")


def score(events):
    tools = []
    answer = ""
    for event in events:
        kind = event["type"]
        if kind in {"error", "turn.failed"}:
            raise RuntimeError(f"agent error: {event.get('error')}")
        if kind == "item.completed":
            item = event["item"]
            if item["type"] == "agent_message":
                answer = item["text"]
            elif item["type"] == "mcp_tool_call":
                tools.append((item["server"], item["tool"], item["status"]))
            elif item["type"] == "command_execution":
                tools.append(("shell", "command", item["status"]))
        elif kind == "tool_use":
            part = event["part"]
            server, _, tool = part["tool"].partition("_")
            tools.append((server, tool, part["state"]["status"]))
        elif kind == "text":
            answer = event["part"]["text"]
    if not answer.strip():
        raise RuntimeError("No agent response")
    stale = bool(re.search(r"\bOldLedger\s*\(", answer))
    return {
        "tool_call": ("virtudoc", "get-library-docs", "completed") in tools,
        "mcp_first": bool(tools and tools[0][0] == "virtudoc"),
        "correct_answer": bool(re.search(r"\bIndigoLedger\s*\(", answer)) and not stale,
        "stale_api": stale,
        "tools": tools,
        "answer": answer,
    }


def trial(args, root, condition):
    project = root / "project"
    project.mkdir()
    (project / "requirements.txt").write_text("rainpay==2.1.0\n")
    (project / "payment.py").write_text("from rainpay import OldLedger\n")
    docs = root / "docs"
    docs.mkdir()
    (docs / "client.md").write_text(
        "# Payments\n\nCurrent client factory for payments.\n\n"
        "```python\ndef IndigoLedger(request): ...\n```\n"
    )
    env = {"VIRTUDOC_HOME": str(root / "index"), "PYTHONPATH": str(REPO)}
    cli = [sys.executable, "-m", "virtudoc"]

    def setup(*arguments):
        subprocess.run(
            [*cli, *arguments],
            cwd=project,
            env={**os.environ, **env},
            check=True,
            capture_output=True,
        )

    setup("add", str(docs), "--name", "rainpay", "--version", "2.1.0")
    setup("note", "add", "rainpay", "--text", "Use IndigoLedger.", "--pin")
    if condition in {"hint", "pinned", "questions"}:
        flags = {"hint": [], "pinned": ["--include-pinned-notes"], "questions": ["--questions"]}
        setup("init", ".", "--agents-hint", *flags[condition])
    if condition == "pinned" and "Use IndigoLedger." not in (project / "AGENTS.md").read_text():
        raise RuntimeError("Pinned note missing from the generated guide")
    prompt = ("Check VirtuDoc first. " if condition == "explicit" else "") + TASK
    process_env = os.environ.copy()
    if args.agent == "codex":
        command = [
            "codex",
            "exec",
            "--ephemeral",
            "--ignore-user-config",
            "--json",
            "--sandbox",
            "read-only",
            "--skip-git-repo-check",
        ]
        settings = {
            "command": cli[0],
            "args": [*cli[1:], "serve"],
            "tools.find-library.approval_mode": "approve",
            "tools.get-library-docs.approval_mode": "approve",
            **{f"env.{key}": value for key, value in env.items()},
        }
        for key, value in settings.items():
            command.extend(
                ["-c", f"mcp_servers.virtudoc.{key}={json.dumps(value, ensure_ascii=False)}"]
            )
    else:
        config = root / "settings.json"
        config.write_text(
            json.dumps(
                {
                    "permission": {
                        "*": "deny",
                        "read": "allow",
                        "glob": "allow",
                        "grep": "allow",
                        "external_directory": "deny",
                        "virtudoc_*": "allow",
                    },
                    "mcp": {
                        "virtudoc": {
                            "type": "local",
                            "command": [*cli, "serve"],
                            "environment": env,
                        }
                    },
                }
            )
        )
        process_env.update(OPENCODE_CONFIG=str(config), XDG_CONFIG_HOME=str(root / "config"))
        command = ["opencode", "run", "--standalone", "--archived", "--format", "json"]
    if args.model:
        command.extend(["--model", args.model])
    result = subprocess.run(
        [*command, prompt],
        cwd=project,
        env=process_env,
        check=True,
        capture_output=True,
        text=True,
        timeout=180,
        stdin=subprocess.DEVNULL,
    )
    return score(json.loads(line) for line in result.stdout.splitlines() if line.strip())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent", choices=["codex", "opencode"], required=True)
    parser.add_argument("--model")
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument("--conditions", choices=CONDITIONS, nargs="+", default=CONDITIONS)
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("--runs must be positive")
    for condition in args.conditions:
        rows = []
        for _ in range(args.runs):
            with tempfile.TemporaryDirectory() as tmp:
                rows.append(trial(args, Path(tmp), condition))
        metrics = {
            key + "_rate": sum(row[key] for row in rows) / len(rows)
            for key in ("tool_call", "mcp_first", "correct_answer", "stale_api")
        }
        print(
            json.dumps(
                {
                    "agent": args.agent,
                    "model": args.model,
                    "condition": condition,
                    "runs": rows,
                    **metrics,
                }
            ),
            flush=True,
        )


if __name__ == "__main__":
    main()
