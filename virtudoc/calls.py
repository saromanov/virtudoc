"""Static argument binding for simple Python calls. Never import dependency code."""

from __future__ import annotations

import ast
import inspect
import re
from pathlib import Path

_START = re.compile(r"(?<![\w.])([a-zA-Z_]\w*)\(")
_P = inspect.Parameter


def _signature(args: ast.arguments) -> inspect.Signature:
    params = []
    positional = [*args.posonlyargs, *args.args]
    required = len(positional) - len(args.defaults)
    for i, arg in enumerate(positional):
        kind = _P.POSITIONAL_ONLY if i < len(args.posonlyargs) else _P.POSITIONAL_OR_KEYWORD
        params.append(_P(arg.arg, kind, default=_P.empty if i < required else ...))
    if args.vararg:
        params.append(_P(args.vararg.arg, _P.VAR_POSITIONAL))
    for arg, default in zip(args.kwonlyargs, args.kw_defaults, strict=True):
        params.append(_P(arg.arg, _P.KEYWORD_ONLY, default=_P.empty if default is None else ...))
    if args.kwarg:
        params.append(_P(args.kwarg.arg, _P.VAR_KEYWORD))
    return inspect.Signature(params)


def _installed_signature(root: Path, name: str, location: str) -> inspect.Signature | None:
    relative, _, line = location.rpartition(":")
    path = root / relative if root.is_dir() else root
    if path.suffix != ".py" or not path.resolve().is_relative_to(root.resolve()):
        return None
    try:
        tree = ast.parse(path.read_bytes())
        functions = [
            node
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name
        ]
        if (
            len(functions) == 1
            and not functions[0].decorator_list
            and str(functions[0].lineno) == line
        ):
            return _signature(functions[0].args)
    except (OSError, ValueError, SyntaxError, RecursionError):
        pass
    return None


def iter_calls(text: str):
    """Parse bounded call expressions embedded in a question or note."""
    for match in _START.finditer(text):
        if text[max(0, match.start() - 6) : match.start()].endswith(("def ", "class ")):
            continue
        fragment = text[match.start() : match.start() + 512]
        for index, end in enumerate(re.finditer(r"\)", fragment)):
            if index >= 16:
                break
            try:
                expr = ast.parse(fragment[: end.end()], mode="eval").body
            except (SyntaxError, ValueError, RecursionError):
                continue
            if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name):
                yield expr.func.id, expr
            break


def validate_calls(root: Path, locations: dict[str, str], text: str) -> list[dict]:
    results = []
    signatures = {}
    for name, call in iter_calls(text):
        if name not in locations:
            continue
        if name not in signatures:
            signatures[name] = _installed_signature(root, name, locations[name])
        signature = signatures[name]
        item = {"symbol": name, "status": "unknown"}
        results.append(item)
        if signature is None or any(isinstance(arg, ast.Starred) for arg in call.args):
            continue
        kwargs = {kw.arg: None for kw in call.keywords}
        if None in kwargs or len(kwargs) != len(call.keywords):
            continue
        item["signature"] = str(signature)
        try:
            signature.bind(*call.args, **kwargs)
        except TypeError as exc:
            item.update(status="incompatible", reason=str(exc))
        else:
            item["status"] = "compatible"
    return results
