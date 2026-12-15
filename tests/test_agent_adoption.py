import runpy
from pathlib import Path

import pytest

score = runpy.run_path(str(Path(__file__).parents[1] / "evals/agent_adoption/run.py"))["score"]


def test_reports_when_agent_skips_tools():
    result = score([{"type": "text", "part": {"text": "client = OldLedger(req)"}}])
    assert not result["tool_call"] and not result["mcp_first"]
    assert not result["correct_answer"] and result["stale_api"]


def test_codex_search_first_then_lookup():
    items = [
        {"type": "command_execution", "status": "completed"},
        {
            "type": "mcp_tool_call",
            "server": "virtudoc",
            "tool": "get-library-docs",
            "status": "completed",
        },
        {"type": "agent_message", "text": "IndigoLedger(req)"},
    ]
    result = score({"type": "item.completed", "item": item} for item in items)
    assert result["tool_call"] and result["correct_answer"]
    assert not result["mcp_first"]


def test_opencode_mcp_first_and_errors():
    result = score(
        [
            {
                "type": "tool_use",
                "part": {"tool": "virtudoc_get-library-docs", "state": {"status": "completed"}},
            },
            {"type": "text", "part": {"text": "IndigoLedger(req)"}},
        ]
    )
    assert result["tool_call"] and result["mcp_first"]
    with pytest.raises(RuntimeError):
        score([{"type": "error"}])
