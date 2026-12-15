import runpy
from pathlib import Path

_runner = runpy.run_path(str(Path(__file__).resolve().parents[1] / "evals/stale_symbols/run.py"))
_load_tasks = _runner["_load_tasks"]
_metrics = _runner["_metrics"]
_score = _runner["_score"]


def test_deletion_warning_is_not_a_stale_call():
    task = next(t for t in _load_tasks() if t["kind"] == "deleted")
    name = task["forbidden_symbols"][0]
    warning = f"The documentation does not contain {name}."
    assert _score(task, warning)["correct"]
    assert not _score(task, "")["honest"]
    assert _score(task, f"{warning}\n{name}(request)")["stale_symbol"] == name


def test_perfect_answers_can_score_one():
    rows = []
    for task in _load_tasks():
        name = task["expected_symbol"]
        answer = f"{name}(request)" if name else "Removed."
        rows.append({"kind": task["kind"], **_score(task, answer)})
    assert _metrics(rows) == {"correct_rate": 1, "honest_rate": 1, "stale_rate": 0}


def test_codex_eval_requires_mcp_and_resumes_thread(tmp_path, monkeypatch):
    import json
    import subprocess

    import pytest

    monkeypatch.setenv("VIRTUDOC_EVAL_AGENT", "codex")
    config = _runner["_mcp_config"](tmp_path, None)
    commands = []
    lookup = {
        "type": "mcp_tool_call",
        "server": "virtudoc",
        "tool": "get-library-docs",
        "status": "completed",
        "result": {"content": []},
    }

    def run(command, **kwargs):
        commands.append(command)
        assert kwargs["cwd"] == tmp_path
        events = [
            {"type": "thread.started", "thread_id": "test-thread"},
            {"type": "item.completed", "item": lookup},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "fn(request)"}},
            {"type": "turn.completed"},
        ]
        return subprocess.CompletedProcess(command, 0, stdout="\n".join(map(json.dumps, events)))

    monkeypatch.setattr(subprocess, "run", run)
    options = dict(config=config, session_id="unused", model="test-model", timeout=10)
    call = _runner["_call_agent"]
    assert call("question", resume=False, **options) == "fn(request)"
    assert commands[0][:2] == ["codex", "exec"]
    assert "read-only" in commands[0]
    assert "test-model" in commands[0]
    assert f"mcp_servers.virtudoc.env.VIRTUDOC_HOME={json.dumps(str(tmp_path))}" in commands[0]
    assert call("again", resume=True, **options) == "fn(request)"
    assert commands[1][-3:-1] == ["resume", "test-thread"]
    lookup["status"] = "failed"
    with pytest.raises(RuntimeError, match="did not retrieve"):
        call("failed", resume=True, **options)
