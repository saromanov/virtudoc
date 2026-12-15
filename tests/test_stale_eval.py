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
