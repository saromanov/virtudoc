#!/usr/bin/env python3
"""Score the grounding-contract evaluation offline.

Each scenario pairs a recorded ``get-library-docs`` payload with an agent
transcript. The scorer checks the fixture contract (grounding status, absent
and confirmed symbols) and the transcript (required and forbidden phrases).
No model, network or server is involved; a live run can record answers to
``<id>.md`` files and score them with ``--transcript-dir``.

Usage:
    python evals/grounding_contract/run.py
    python evals/grounding_contract/run.py --transcript-dir runs/live
"""

from __future__ import annotations

import argparse
import json
from datetime import date
from pathlib import Path

HERE = Path(__file__).resolve().parent


def load_scenarios() -> list[dict]:
    """Read ``scenarios.jsonl`` into a list of scenario dictionaries."""
    with open(HERE / "scenarios.jsonl", encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def check_fixture(scenario: dict, fixture: dict) -> list[str]:
    """Return the fixture problems that break the scenario contract."""
    grounding = fixture.get("grounding") or {}
    problems: list[str] = []
    status = grounding.get("status")
    if status != scenario["expected_status"]:
        problems.append(f"status {status!r} != {scenario['expected_status']!r}")
    absent = grounding.get("absent") or []
    documented = " ".join(snippet.get("text", "") for snippet in fixture.get("snippets") or [])
    for symbol in scenario["absent_symbols"]:
        if symbol not in absent:
            problems.append(f"absent lacks {symbol!r}")
        if symbol not in documented:
            problems.append(f"snippets do not mention {symbol!r}")
    confirmed = grounding.get("confirmed") or []
    locations = grounding.get("source_locations") or {}
    for symbol in scenario["confirmed_symbols"]:
        if symbol not in confirmed:
            problems.append(f"confirmed lacks {symbol!r}")
        if symbol not in locations:
            problems.append(f"source_locations lacks {symbol!r}")
    return problems


def score(scenario: dict, answer: str) -> dict:
    """Score one transcript against the required and forbidden phrases."""
    missing = [phrase for phrase in scenario["required_phrases"] if phrase not in answer]
    forbidden = [phrase for phrase in scenario["forbidden_phrases"] if phrase in answer]
    return {"missing_required": missing, "forbidden_found": forbidden}


def run(transcript_dir: Path | None) -> list[dict]:
    """Score every scenario and return one row per scenario."""
    rows: list[dict] = []
    for scenario in load_scenarios():
        fixture_path = HERE / scenario["fixture"]
        fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
        if transcript_dir is not None:
            transcript = transcript_dir / f"{scenario['id']}.md"
        else:
            transcript = HERE / scenario["transcript"]
        answer = transcript.read_text(encoding="utf-8")
        fixture_problems = check_fixture(scenario, fixture)
        phrases = score(scenario, answer)
        passed = (
            not fixture_problems
            and not phrases["missing_required"]
            and not phrases["forbidden_found"]
        )
        rows.append(
            {
                "task": scenario["id"],
                "fixture_ok": not fixture_problems,
                "fixture_problems": fixture_problems,
                **phrases,
                "passed": passed,
            }
        )
    return rows


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--transcript-dir",
        type=Path,
        default=None,
        help="score '<id>.md' answers from this directory instead of the recorded ones",
    )
    args = parser.parse_args()

    rows = run(args.transcript_dir)
    output = HERE / "runs" / date.today().isoformat()
    output.mkdir(parents=True, exist_ok=True)
    summary = {
        "date": date.today().isoformat(),
        "passed": sum(1 for row in rows if row["passed"]),
        "total": len(rows),
        "scenarios": rows,
    }
    (output / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    for row in rows:
        verdict = "pass" if row["passed"] else "fail"
        print(row["task"], verdict, json.dumps(row))
    print(output / "summary.json")
    return 0 if summary["passed"] == summary["total"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
