"""Plant random bugs in a real project and check that touched picks every test that breaks.

For each bug: ask touched which tests it would run, then run the whole suite. A test that fails
but was not picked is a miss.

    python proof/plant.py flask --bugs 100
"""

from __future__ import annotations

import argparse
import ast
import json
import random
from collections.abc import Iterator
from pathlib import Path
from typing import NamedTuple

from suite import HERE, Run, Suite

FLIP = {
    ast.Eq: ast.NotEq, ast.NotEq: ast.Eq, ast.Lt: ast.GtE, ast.GtE: ast.Lt, ast.Gt: ast.LtE, ast.LtE: ast.Gt,
    ast.Is: ast.IsNot, ast.IsNot: ast.Is, ast.In: ast.NotIn, ast.NotIn: ast.In,
    ast.Add: ast.Sub, ast.Sub: ast.Add, ast.Mult: ast.FloorDiv, ast.And: ast.Or, ast.Or: ast.And,
}
NOT_CODE = {"tests", "test", "testing", "docs", "examples"}
FUNCTIONS = ast.FunctionDef | ast.AsyncFunctionDef


class Bug(NamedTuple):
    path: str
    node: ast.AST  # the code to replace
    new: str
    what: str
    outside: bool  # not inside a function, so it runs when the file is imported


def bugs_in(path: str, node: ast.AST, outside: bool = True) -> Iterator[Bug]:
    """Every small bug that can be planted in this code."""
    if isinstance(node, ast.JoinedStr):
        return
    if isinstance(node, ast.Compare) and type(node.ops[0]) in FLIP and len(node.ops) == 1:
        flipped = ast.Compare(node.left, [FLIP[type(node.ops[0])]()], node.comparators)
        yield Bug(path, node, f"({ast.unparse(flipped)})", "comparison flipped", outside)
    elif isinstance(node, ast.BinOp) and type(node.op) in FLIP:
        swapped = ast.BinOp(node.left, FLIP[type(node.op)](), node.right)
        yield Bug(path, node, f"({ast.unparse(swapped)})", "operator swapped", outside)
    elif isinstance(node, ast.BoolOp):
        swapped = ast.BoolOp(FLIP[type(node.op)](), node.values)
        yield Bug(path, node, f"({ast.unparse(swapped)})", "operator swapped", outside)
    elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        yield Bug(path, node, f"bool({ast.unparse(node.operand)})", "not removed", outside)
    elif isinstance(node, ast.Constant):
        match node.value:
            case bool(value):
                yield Bug(path, node, repr(not value), "constant changed", outside)
            case int(value):
                yield Bug(path, node, repr(value + 1), "constant changed", outside)
            case str(value) if value and node.end_lineno == node.lineno:
                yield Bug(path, node, repr(value + "x"), "constant changed", outside)
    elif isinstance(node, ast.Return) and node.value is not None:
        yield Bug(path, node, "return None", "return value dropped", outside)
    elif isinstance(node, ast.If | ast.IfExp):
        yield Bug(path, node.test, f"(not ({ast.unparse(node.test)}))", "condition inverted", outside)
    elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
        yield Bug(path, node, "pass", "call removed", outside)
    elif outside and isinstance(node, ast.Assign | ast.AnnAssign | ast.Import | ast.ImportFrom):
        yield Bug(path, node, "pass", "definition removed", outside)
    elif outside and isinstance(node, FUNCTIONS):
        for decorator in node.decorator_list:
            yield Bug(path, decorator, "(lambda f: f)", "decorator removed", outside)
        if node.args.args and node.args.args[-1].arg not in ("self", "cls"):
            yield Bug(path, node.args.args[-1], f"{node.args.args[-1].arg}_x", "parameter renamed", outside)
    for name, value in ast.iter_fields(node):
        body = value if isinstance(value, list) else [value]
        if name == "body" and body and isinstance(node, FUNCTIONS | ast.ClassDef | ast.Module):
            body = body[1:] if isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) else body
        for child in body:
            if isinstance(child, ast.AST):
                yield from bugs_in(path, child, outside and not (isinstance(node, FUNCTIONS) and name == "body"))


def splice(text: str, node: ast.AST, new: str) -> str:
    """Replace one node in the source text and leave everything else alone."""
    lines = text.encode().splitlines(keepends=True)
    start = sum(map(len, lines[: node.lineno - 1])) + node.col_offset
    end = sum(map(len, lines[: node.end_lineno - 1])) + node.end_col_offset
    data = b"".join(lines)
    return (data[:start] + new.encode() + data[end:]).decode()


class Proof:
    """The state of a project before any bug, and what both tools recorded about it."""

    def __init__(self, suite: Suite, testmon: bool):
        self.suite = suite
        suite.restore()
        recorded, again = suite.run("--touched-all"), suite.run()
        if not recorded or not again or again.errors:
            raise SystemExit(f"{suite.name}: the tests do not run")
        self.wall = again.wall
        self.seconds = again.seconds
        self.steady = {test for test, ok in recorded.passed.items() if ok and again.passed.get(test)}
        self.loaded = recorded.loaded
        self.testmon = suite.folder / ".testmondata" if testmon else None
        if self.testmon:
            self.testmon.unlink(missing_ok=True)
            suite.run("--testmon")
            self.testmon_data = self.testmon.read_bytes()
        suite.timeout = self.wall * 5 + 60

    def try_bug(self, bug: Bug) -> dict[str, object]:
        self._plant(bug)
        try:
            return self._try_bug(bug)
        finally:
            self.suite.restore()

    def _plant(self, bug: Bug) -> None:
        self.suite.restore()
        file = self.suite.repository / bug.path
        file.write_text(splice(file.read_text(), bug.node, bug.new))

    def _try_bug(self, bug: Bug) -> dict[str, object]:
        entry: dict[str, object] = {
            "project": self.suite.name, "file": bug.path, "line": bug.node.lineno, "what": bug.what,
            "new": bug.new[:80], "outside": bug.outside,
            "tests": len(self.steady), "seconds": round(sum(self.seconds.values()), 2),
        }
        picked = self.suite.run("--touched", "--collect-only")
        theirs = None
        if self.testmon:
            theirs = self.suite.run("--testmon", "--collect-only")
            self.testmon.write_bytes(self.testmon_data)
        full = self.suite.run()
        if not picked or not full:
            return entry | {"skipped": "the tests hang"}
        entry |= {"question_seconds": round(picked.wall, 2)}
        if full.errors:  # nobody can overlook a file that does not import
            return entry | {"stops_import": True, "noticed": bool(picked.errors)}
        # Tests that no longer exist do not count: a constant can be part of the name of a test.
        broken = {test for test in self.steady if full.passed.get(test) is False}
        entry |= {"broken": len(broken)} | self._judge("touched", picked, broken, bug)
        return entry | (self._judge("testmon", theirs, broken, bug) if theirs else {})

    def _judge(self, tool: str, run: Run, broken: set[str], bug: Bug) -> dict[str, object]:
        picked = self.steady & set(run.picked)
        missed = sorted(broken - picked)
        if missed:
            # Some tests only fail because a broken test ran before them and left a mess.
            self._plant(bug)
            alone = self.suite.run(only=missed) if len(missed) < 500 else None
            missed = [test for test in missed if not (alone and alone.passed.get(test))]
        return {
            tool: len(picked), f"{tool}_seconds": round(sum(self.seconds.get(test, 0) for test in picked), 2),
            f"{tool}_missed": len(missed), f"{tool}_slipped_through": bool(missed) and not broken & picked,
            f"{tool}_examples": missed[:3],
        }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("project")
    parser.add_argument("--bugs", type=int, default=100)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--testmon", action="store_true", help="ask pytest-testmon the same question")
    parser.add_argument("--out", type=Path, default=HERE / "results" / "bugs")
    options = parser.parse_args()
    suite = Suite(options.project)
    proof = Proof(suite, options.testmon)
    print(f"{suite.name}: {len(proof.steady)} tests, {proof.wall:.1f}s", flush=True)
    prefix = suite.config.get("folder", "")
    places: dict[bool, list[Bug]] = {True: [], False: []}
    for path in proof.loaded:
        inside = path.removeprefix(prefix).strip("/").split("/")
        if path.startswith(prefix) and not NOT_CODE & set(inside) and inside[-1] not in ("conftest.py", "setup.py"):
            for bug in bugs_in(path, ast.parse((suite.repository / path).read_text())):
                places[bug.outside].append(bug)
    dice = random.Random(options.seed)
    options.out.mkdir(parents=True, exist_ok=True)
    results = options.out / f"{suite.name}.jsonl"
    done = len(results.read_text().splitlines()) if results.exists() else 0  # from a run that was stopped
    with results.open("a") as log:
        for number in range(options.bugs):
            half = number % 2 == 0 and bool(places[True])  # half of the bugs go outside functions
            bug = dice.choice(places[half])
            if number < done:
                continue
            entry = proof.try_bug(bug)
            log.write(json.dumps(entry) + "\n")
            log.flush()
            if entry.get("touched_missed"):
                print("MISSED", entry, flush=True)


if __name__ == "__main__":
    main()
