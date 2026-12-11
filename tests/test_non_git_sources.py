from __future__ import annotations

from pathlib import Path

from virtudoc.cli import main

OPS_MD = """# Operations guide

## Restarts

The scheduler restarts the worker pool after a failed deployment.
Restart the worker pool only when the queue is drained.

## Rollouts

Deployments roll out one node at a time.
"""

API_MD = """# API reference

## Tickets

Ticket tokens expire after one hour and must be rotated per session.

## Errors

Failed requests return a JSON body with a status and a reason.
"""

DRAFT_MD = """# Billing bridge draft

Unfinished notes about the retired billing bridge.
"""

RATE_LIMITS_MD = """

## Rate limits

Burst traffic is throttled at four requests per second.
"""


def _plain_source(tmp_path: Path) -> Path:
    source = tmp_path / "plain-docs"
    guides = source / "guides"
    guides.mkdir(parents=True)
    (guides / "ops.md").write_text(OPS_MD, encoding="utf-8")
    (guides / "api.md").write_text(API_MD, encoding="utf-8")
    return source


def test_non_git_source_end_to_end(home, tmp_path, capsys, blocked_network):
    source = _plain_source(tmp_path)
    assert not (source / ".git").exists()

    assert main(["add", str(source), "--name", "plain"]) == 0
    out = capsys.readouterr().out
    assert "added library local/plain" in out
    assert "processed: 2, reindexed: 2, skipped: 0" in out

    assert main(["search", "worker pool restarts"]) == 0
    assert "Restart the worker pool" in capsys.readouterr().out
    assert main(["search", "ticket tokens expire"]) == 0
    assert "expire after one hour" in capsys.readouterr().out

    assert main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "drift:" in out
    assert "local/plain: git state unknown (no git repository)" in out
    assert "no problems found" in out

    assert main(["update"]) == 0
    out = capsys.readouterr().out
    assert "processed: 2, reindexed: 0, skipped: 2" in out

    (source / "guides" / "api.md").write_text(API_MD + RATE_LIMITS_MD, encoding="utf-8")
    assert main(["update"]) == 0
    out = capsys.readouterr().out
    assert "processed: 2, reindexed: 1, skipped: 1" in out
    assert main(["search", "burst traffic throttled"]) == 0
    assert "four requests per second" in capsys.readouterr().out


def test_non_git_source_respects_virtudocignore(home, tmp_path, capsys, blocked_network):
    source = _plain_source(tmp_path)
    (source / "draft-billing.md").write_text(DRAFT_MD, encoding="utf-8")
    (source / ".virtudocignore").write_text("draft-*.md\n", encoding="utf-8")

    assert main(["add", str(source), "--name", "plain"]) == 0
    out = capsys.readouterr().out
    assert "using ignore rules from" in out
    assert "processed: 2, reindexed: 2" in out

    assert main(["search", "retired billing bridge"]) == 0
    assert "nothing found" in capsys.readouterr().out
    assert main(["search", "worker pool restarts"]) == 0
    assert "Restart the worker pool" in capsys.readouterr().out
