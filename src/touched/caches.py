"""Find code that fills a cache by hand.

    if self._parser is None:
        self._parser = make_parser()

Only the first test that gets here runs make_parser. Every later test uses what it made, so those
tests depend on make_parser too, although they never call it.
"""

from __future__ import annotations

import ast
from collections import Counter
from collections.abc import Iterable, Iterator
from functools import cache

from .lookups import last_name

FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef
ADDERS = {"append", "add", "update", "setdefault", "extend", "insert"}


def fills(nodes: Iterable[ast.AST], prefix: str = "") -> Iterator[tuple[str, frozenset[int]]]:
    """For each function that keeps a value for later calls: the lines that make and store it."""
    for node in nodes:
        if isinstance(node, FunctionNode):
            lines = _fill_lines(node)
            if lines:
                yield prefix + node.name, frozenset(lines)
            yield from fills(node.body, f"{prefix}{node.name}.<locals>.")
        elif isinstance(node, ast.ClassDef):
            yield from fills(node.body, f"{prefix}{node.name}.")
        elif isinstance(node, ast.stmt | ast.ExceptHandler | ast.match_case):
            yield from fills(ast.iter_child_nodes(node), prefix)


def _fill_lines(function: FunctionNode) -> set[int]:
    everything = list(_nodes(function.body))
    shared = {name for node in everything if isinstance(node, ast.Global) for name in node.names}
    local = {node.arg for node in ast.walk(function.args) if isinstance(node, ast.arg)} | {
        node.id for node in everything if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)
    } - shared
    lines: set[int] = set()

    @cache
    def reads() -> Counter[str]:
        return _read(function.body)

    def add(block: list[ast.stmt]) -> None:
        lines.update(range(block[0].lineno, (block[-1].end_lineno or block[-1].lineno) + 1))

    def visit(block: list[ast.stmt], may_be_skipped: bool) -> None:
        stored = _stored(block, local) if may_be_skipped else set()
        if stored:
            own = _read(block)
            if any(reads()[place] > own[place] for place in stored):  # the rest of the function reads it
                add(block)
        for index, node in enumerate(block):
            if isinstance(node, FunctionNode | ast.ClassDef):
                continue
            if isinstance(node, ast.If) and isinstance(node.body[-1], ast.Return):
                # if key in cache: return cache[key]
                rest = block[index + 1:]
                if _stored(rest, local) & _read([node]).keys():
                    add(rest)
            for name in ("body", "orelse", "finalbody"):
                visit(getattr(node, name, []), may_be_skipped or isinstance(node, ast.If) or name == "orelse")
            for handler in getattr(node, "handlers", []):
                visit(handler.body, True)

    visit(function.body, False)
    return lines


def _nodes(nodes: Iterable[ast.AST]) -> Iterator[ast.AST]:
    """Everything below these nodes, but not inside other functions."""
    stack = list(nodes)
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, FunctionNode | ast.Lambda | ast.ClassDef):
            stack.extend(ast.iter_child_nodes(node))


def _stored(nodes: Iterable[ast.AST], local: set[str]) -> set[str]:
    """Places that outlive the call: "self._x" for self._x[key] = 1, or a global name."""
    targets: list[ast.AST] = []
    found: set[str] = set()
    for node in _nodes(nodes):
        if isinstance(node, ast.Assign):
            targets += node.targets
        elif isinstance(node, ast.AnnAssign | ast.AugAssign):
            targets.append(node.target)
        elif isinstance(node, ast.Call):
            if last_name(node) in ADDERS and isinstance(node.func, ast.Attribute):
                targets.append(node.func.value)
            elif last_name(node) in ("setattr", "__setattr__"):
                found |= _named(node.args[-3:])
    for target in targets:
        while isinstance(target, ast.Subscript):
            target = target.value
        if isinstance(target, ast.Attribute) or (isinstance(target, ast.Name) and target.id not in local):
            found.add(ast.unparse(target))
    return found


def _read(nodes: Iterable[ast.AST]) -> Counter[str]:
    """How often each place is read."""
    found: Counter[str] = Counter()
    for node in _nodes(nodes):
        if isinstance(node, ast.Attribute | ast.Name) and isinstance(node.ctx, ast.Load):
            found[ast.unparse(node)] += 1
        elif isinstance(node, ast.Call) and last_name(node) in ("hasattr", "getattr"):
            found.update(_named(node.args))
    return found


def _named(arguments: list[ast.expr]) -> set[str]:
    """"self._x" for the arguments of setattr(self, "_x", value)."""
    match arguments:
        case [owner, ast.Constant(value=str(name)), *_]:
            return {f"{ast.unparse(owner)}.{name}"}
    return set()
