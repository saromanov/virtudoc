import json

import pytest

from virtudoc.calls import validate_calls
from virtudoc.cli import main
from virtudoc.coverage import Identifier, IdentifierChecker
from virtudoc.evidence import _classify, symbol_evidence

DOC = """# Payments

## Migration

Only the name retryWithJitter is given here. See also retryPayment.

## API

```python
class Client:
    def retryPayment(self, request): pass

def retryPayment(request, attempts=3):
    pass
```

## Sample

```python
handle = examplePayment(request)
```
"""


@pytest.mark.parametrize(
    ("code", "status"),
    [
        ("Use `retryPayment(request)`.", "example_only"),
        ("Use `retryPayment`.", "mentioned"),
        ("~~~python\n# def retryPayment(x): pass\n~~~", "mentioned"),
        ("~~~py\nretryPayment(\n~~~", "mentioned"),
        ("```js\nexport function retryPayment() {}\n```", "defined"),
        ("```go\nretryPayment(req)\n```", "example_only"),
        ("```\nclass retryPayment: pass\n```", "defined"),
    ],
)
def test_evidence_kinds(code, status):
    assert _classify(code, Identifier("retryPayment"))["status"] == status


def test_evidence_stops_on_large_ambiguous_result(indexed, conn, monkeypatch):
    monkeypatch.setattr("virtudoc.evidence._MAX_CHUNKS", 0)
    checker = IdentifierChecker(conn, "local/demo")
    assert symbol_evidence(checker, Identifier("middleware", False))["status"] == "unknown"


@pytest.fixture
def payments(tmp_path, home):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "guide.md").write_text(DOC)
    (tmp_path / "requirements.txt").write_text("rainpay==2.1.0")
    package = tmp_path / ".venv/lib/python3.13/site-packages/rainpay"
    package.mkdir(parents=True)
    (tmp_path / ".venv/pyvenv.cfg").touch()
    (package / "__init__.py").write_text(
        "def retryWithJitter(request): pass\ndef examplePayment(request): pass"
    )
    assert main(["add", str(docs), "--name", "rainpay", "--version", "2.1.0"]) == 0
    assert (
        main(
            [
                "note",
                "add",
                "rainpay",
                "--text",
                "Use retryWithJitter(request, 5) or ghostRetry(request).",
                "--pin",
            ]
        )
        == 0
    )
    return tmp_path


def test_doctor_checks_note_independently(payments, capsys):
    capsys.readouterr()
    assert main(["doctor", "--notes"]) == 0
    report = capsys.readouterr().out
    assert "missing: ghostRetry" in report
    assert "unverified: retryWithJitter" in report
    assert main(["doctor", "--notes", "--strict"]) == 1


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_mcp_keeps_evidence_distinct_from_coverage(payments):
    from virtudoc.config import Config
    from virtudoc.mcp_server import build_server

    server = build_server(Config())

    async def lookup(query, mode="fragments"):
        response = await server.call_tool(
            "get-library-docs",
            {
                "libraryId": "local/rainpay",
                "query": query,
                "mode": mode,
                "projectPath": str(payments),
            },
        )
        return json.loads(response.content[0].text)

    for mode in ("fragments", "outline"):
        payload = await lookup("retryPayment", mode)
        assert payload["coverage"] == "matched"
        facts = payload["symbol_evidence"]
        assert facts["retryPayment"]["status"] == "defined"
        assert facts["retryPayment"]["signature"] == "retryPayment(request, attempts=3)"
        assert facts["retryPayment"]["source"] == "guide.md"
        assert facts["retryWithJitter"]["status"] == "mentioned"
        assert facts["ghostRetry"]["status"] == "absent"
        note = payload["notes"][0]
        assert note["status"] == "current"
        assert note["mentions_missing"] == ["ghostRetry"]
        assert note["mentions_unverified"] == ["retryWithJitter"]
        assert note["call_validation"][0]["status"] == "incompatible"
    answer = await lookup("retryWithJitter(request, 5)")
    assert answer["grounding"]["status"] == "verified"
    assert answer["grounding"]["call_validation"][0]["status"] == "incompatible"
    sample = await lookup("examplePayment")
    assert sample["symbol_evidence"]["examplePayment"]["status"] == "example_only"
    assert sample["example_grounding"]["call_validation"][0]["status"] == "compatible"
    assert sample["snippets"][0]["library_id"] == "local/rainpay"
    assert sample["snippets"][0]["documentation_version"] == "2.1.0"


def test_binding_never_executes_code(tmp_path):
    module = tmp_path / "module.py"
    module.write_text(
        "def runTask(x, /, y=unsafe(), *args, flag, **options): pass\n"
        "@decorator\ndef dynamic(x): pass\nraise Exception()"
    )
    checks = validate_calls(
        module,
        {"runTask": "module.py:1", "dynamic": "module.py:3"},
        "runTask(f(1), flag=True) runTask(1) runTask(*args) dynamic(x) runTask(**kwargs)",
    )
    assert [c["status"] for c in checks] == [
        "compatible",
        "incompatible",
        "unknown",
        "unknown",
        "unknown",
    ]
    assert "unsafe" not in str(checks)


def test_qualified_method_and_comments():
    from virtudoc.evidence import example_calls

    code = "~~~python\nclass Client:\n    def retryPayment(self, request): pass\n~~~"
    fact = _classify(code, Identifier("Client.retryPayment"))
    assert fact["signature"] == "Client.retryPayment(self, request)"
    commented = "~~~js\n/*\nfunction retryPayment() {}\n*/\n~~~"
    assert _classify(commented, Identifier("retryPayment"))["status"] == "mentioned"
    assert not example_calls([code, commented, "~~~py\n# retryPayment(x)\n~~~"])
    assert "retryPayment" in example_calls(["~~~go\nretryPayment(request)\n~~~"])


def test_class_method_in_index(payments):
    from contextlib import closing

    from virtudoc.config import Config
    from virtudoc.db import open_db

    with closing(open_db(Config().db_path)) as conn:
        checker = IdentifierChecker(conn, "local/rainpay")
        method = Identifier("Client.retryPayment")
        checker.prefetch([method])
        assert symbol_evidence(checker, method)["status"] == "defined"
        assert not checker.has("Other.retryPayment")


def test_pinned_snapshot_rechecks_calls_and_removes_invalid_notes(payments, capsys):
    guide = payments / "AGENTS.md"
    guide.write_text("Manual rules\n")
    args = ["init", str(payments), "--include-pinned-notes"]
    package = payments / ".venv/lib/python3.13/site-packages/rainpay/__init__.py"
    package.write_text("def retryPayment(request, attempts=3): pass")
    for text in (
        "Use retryPayment(request, 5).",
        "Use retryWithJitter(request).",
        "Use retryPayment(request, 5, 6).",
        "Use retryPayment(*args).",
    ):
        assert main(["note", "add", "rainpay", "--pin", "--text", text]) == 0
    assert main(args) == 0
    output = guide.read_text()
    assert "retryPayment(request, 5)" in output
    assert "ghostRetry" not in output and "retryWithJitter" not in output
    assert "5, 6" not in output and "*args" not in output
    errors = capsys.readouterr().err
    for reason in (
        "missing documentation",
        "no documented definition",
        "incompatible arguments",
        "unverified call",
    ):
        assert reason in errors
    package.write_text("def retryPayment(request): pass")
    assert main(args) == 0
    assert "retryPayment" not in guide.read_text()
    assert guide.read_text().startswith("Manual rules")
    assert main(["note", "list", "rainpay"]) == 0
    assert "ghostRetry" in capsys.readouterr().out
