"""Classify documentation evidence independently of installed-code grounding."""

from __future__ import annotations

import ast
import re
from textwrap import dedent

from .calls import iter_calls
from .coverage import Identifier, IdentifierChecker, identifier_in_texts
from .grounding import strip_literals

_FENCE = re.compile(r"(?ms)^ *(\x60{3,}|~{3,})[ \t]*([^\s\n]*)[^\n]*\n(.*?)^ *\1 *$")
_INLINE = re.compile(r"\x60([^\n\x60]+)\x60")
_MAX_CHUNKS = 64


def _classify(text: str, spec: Identifier) -> dict:
    name = re.escape(spec.name)
    call = re.compile(rf"(?<![\w.]){name}\s*\(", 0 if spec.case_sensitive else re.I)
    example = any(call.search(code) for code in _INLINE.findall(_FENCE.sub("", text)))
    for match in _FENCE.finditer(text):
        language, code = match[2].lower(), dedent(match[3])
        if "." not in spec.name and not identifier_in_texts(spec, [code]):
            continue
        if language in {"", "py", "python", "python3"}:
            try:
                tree = ast.parse(code)
            except (SyntaxError, ValueError, RecursionError):
                continue
            body = tree.body
            *parents, leaf = spec.name.split(".")
            for parent in parents:
                body = next(
                    (
                        cls.body
                        for cls in body
                        if isinstance(cls, ast.ClassDef) and cls.name == parent
                    ),
                    [],
                )
            for node in body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    if node.name == leaf:
                        result = {"status": "defined"}
                        if not isinstance(node, ast.ClassDef):
                            try:
                                signature = f"{spec.name}({ast.unparse(node.args)})"
                            except RecursionError:
                                return {"status": "unknown"}
                            if len(signature) <= 512:
                                result["signature"] = signature
                        return result
            example |= any(
                isinstance(node, ast.Call)
                and isinstance(node.func, (ast.Name, ast.Attribute))
                and ast.get_source_segment(code, node.func) == spec.name
                for node in ast.walk(tree)
            )
        elif language in {"go", "js", "ts", "javascript", "typescript"}:
            code = strip_literals(code)
            if re.search(
                rf"(?m)^\s*(?:export\s+)?(?:async\s+)?(?:function|func|class|type)\s+{name}\b",
                code,
            ):
                return {"status": "defined"}
            example |= bool(call.search(code))
    return {"status": "example_only" if example else "mentioned"}


def symbol_evidence(checker: IdentifierChecker, spec: Identifier) -> dict:
    """Find the strongest evidence across this release, independent of pagination."""
    if not checker.has(spec):
        return {"status": "absent"}
    return scan_evidence(checker, spec)


def scan_evidence(checker: IdentifierChecker, spec: Identifier) -> dict:
    # FTS narrows the candidates. Recheck case and identifier boundaries below.
    phrase = re.findall(r"[A-Za-z0-9]+", spec.name)
    if not phrase:
        return {"status": "unknown"}
    rows = checker.conn.execute(
        """SELECT c.text, c.start_line, c.end_line, d.rel_path
           FROM chunks_fts JOIN chunks c ON c.id=chunks_fts.rowid
           JOIN documents d ON c.document_id=d.id
           WHERE chunks_fts MATCH ? AND c.library_id=?
           ORDER BY d.rel_path, c.ord LIMIT ?""",
        (
            '"' + ('" AND "' if "." in spec.name else " ").join(phrase) + '"',
            checker.library_id,
            _MAX_CHUNKS + 1,
        ),
    )
    best = {"status": "unknown"}
    for index, row in enumerate(rows):
        if index == _MAX_CHUNKS:
            return {"status": "unknown", "reason": "scan_limit"}
        literal = identifier_in_texts(spec, [row["text"]])
        if not literal and "." not in spec.name:
            continue
        evidence = _classify(row["text"], spec)
        if not literal and evidence["status"] != "defined":
            continue
        if best["status"] == "unknown" or evidence["status"] in {"defined", "example_only"}:
            best = {**evidence, "source": row["rel_path"]}
            if row["start_line"] is not None:
                best["lines"] = [row["start_line"], row["end_line"]]
        if best["status"] == "defined":
            break
    return best


def example_calls(texts: list[str]) -> str:
    """Keep actual example arguments, without turning definitions into calls."""
    calls = {}
    for text in texts:
        for block in _FENCE.finditer(text):
            language, code = block[2].lower(), dedent(block[3])
            if language in {"", "py", "python", "python3"}:
                try:
                    tree = ast.parse(code)
                except (ValueError, SyntaxError, RecursionError):
                    continue
                for item in ast.walk(tree):
                    if isinstance(item, ast.Call) and isinstance(item.func, ast.Name):
                        if item.func.id not in {"print", "len", "range"}:
                            calls[ast.get_source_segment(code, item)] = None
            else:
                for name, _ in iter_calls(strip_literals(code)):
                    if name not in {"if", "while", "for", "return"}:
                        calls[f"`{name}`"] = None
    return " ".join(calls)
