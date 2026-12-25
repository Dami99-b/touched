"""Write the data behind the page: for every function and constant of a project, the tests touched would run.

Each answer comes from touched itself: change that one place, and ask its rules.

    python proof/explore.py flask
"""

from __future__ import annotations

import ast
import base64
import importlib
import json
import sys
from collections.abc import Iterator
from pathlib import Path

from suite import HERE, Suite

from touched.changes import Changes, LiveClass, find_live_class
from touched.project import Project
from touched.record import Seen
from touched.source import parse
from touched.store import Store

PROJECTS = {
    "flask": ("Flask", "src/flask", "https://github.com/pallets/flask", "BSD-3-Clause"),
    "rich": ("Rich", "rich", "https://github.com/Textualize/rich", "MIT"),
    "django-rest-framework": (
        "Django REST framework", "rest_framework", "https://github.com/encode/django-rest-framework", "BSD-3-Clause",
    ),
}
FUNCTIONS = ast.FunctionDef | ast.AsyncFunctionDef


def places(body: list[ast.stmt], owner: str = "") -> Iterator[tuple[ast.stmt, str, str]]:
    """The functions and constants of a file: (statement, name, kind). Classes come first, without a kind."""
    for node in body:
        match node:
            case ast.FunctionDef(name=name) | ast.AsyncFunctionDef(name=name):
                if not any(ast.unparse(decorator).endswith("overload") for decorator in node.decorator_list):
                    yield node, owner + name, "function"
            case ast.ClassDef(name=name):
                yield node, owner + name, ""
                yield from places(node.body, f"{owner}{name}.")
            case ast.Assign(targets=[ast.Name(id=name)]) | ast.AnnAssign(target=ast.Name(id=name), value=ast.expr()):
                if name != "__all__":
                    yield node, owner + name, "constant"


def edited(text: str, node: ast.stmt) -> str:
    """The file after a small edit in one place."""
    lines = text.splitlines(keepends=True)
    if isinstance(node, FUNCTIONS):
        end = node.end_lineno or node.lineno
        if lines[node.body[0].lineno - 1][:node.body[0].col_offset].strip():  # def f(): return 1
            lines[end - 1] = lines[end - 1].rstrip("\n") + "; edited = None\n"
        else:
            lines.insert(end, "\n" + " " * node.body[0].col_offset + "edited = None\n")
    else:
        assert isinstance(node, ast.Assign | ast.AnnAssign)
        assert node.value
        start, end = node.value.lineno - 1, (node.value.end_lineno or 1) - 1
        last = lines[end].encode()
        lines[end] = (last[:node.value.end_col_offset] + b", 'edited')" + last[node.value.end_col_offset:]).decode()
        line = lines[start].encode()
        lines[start] = (line[:node.value.col_offset] + b"(" + line[node.value.col_offset:]).decode()
    return "".join(lines)


class Explorer:
    def __init__(self, suite: Suite, package: str):
        self.suite = suite
        database = max((suite.folder / ".touched").glob("*.db"), key=lambda path: path.stat().st_mtime)
        self.store = Store(database)
        self.project = Project(suite.repository, self.store.sources)
        self.tests = self.store.tests()
        self.names = sorted(self.tests)
        self.seen: Seen = self.store.seen()
        self.old = self.store.snapshot(max(result.snapshot for result in self.tests.values()))
        self.live: LiveClass = find_live_class(self.project)
        self.files = sorted(path for path in self.seen.loaded if path.startswith(f"{package}/"))

    def picked(self, path: str, text: str) -> list[str]:
        digest = self.project.files[path]
        self.project._sources["edited"] = parse(text.encode(), path)
        self.project.files[path] = "edited"
        try:
            changes = Changes(self.project, self.old, self.seen, self.seen.loaded, self.live)
        finally:
            self.project.files[path] = digest
        return [
            name for name, known in self.tests.items() if known.passed
            and changes.reason_to_run(name, known, set(known.fixtures))
        ]

    def file(self, path: str) -> dict[str, object]:
        text = (self.suite.repository / path).read_text()
        lines = text.splitlines()
        found = []
        for node, name, kind in places(ast.parse(text).body):
            first = min([node.lineno, *(d.lineno for d in getattr(node, "decorator_list", []))])
            end = node.end_lineno or first
            if isinstance(node, FUNCTIONS | ast.ClassDef):
                body = node.body[1:] if ast.get_docstring(node) else node.body  # the page leaves docstrings out
                header = max(node.body[0].lineno - 1, node.lineno)
                rest = lines[max(body[0].lineno - 1, header):end] if body and kind else []
            else:
                header, rest = end, []
            head = lines[first - 1:header]
            if kind == "constant" and len(head) > 8:  # a long table
                head = [*head[:6], "    ...", head[-1]]
            part: dict[str, object] = {"name": name, "line": first, "head": head}
            if kind:
                part |= {"kind": kind, "rest": rest, "tests": self.pack(self.picked(path, edited(text, node)))}
            found.append(part)
        return {"path": path, "parts": found}

    def pack(self, tests: list[str]) -> str:
        """One bit for each test."""
        chosen = set(tests)
        bits = sum(1 << number for number, name in enumerate(self.names) if name in chosen)
        return base64.b64encode(bits.to_bytes(len(self.names) // 8 + 1, "little")).decode()


def main(name: str) -> None:
    title, package, url, licence = PROJECTS[name]
    suite = Suite(name)
    suite.restore()
    suite.run("--touched-all")
    sys.path[:0] = [str(suite.folder / "src"), str(suite.folder)]
    for path in sorted((suite.folder / package).rglob("*.py")):
        if path.stem == "__main__":
            continue
        module = ".".join(path.relative_to(suite.folder / Path(package).parent).with_suffix("").parts)
        try:
            importlib.import_module(module.removesuffix(".__init__"))
        except Exception as error:  # some modules only work with optional packages
            print(f"{module}: {error}")
    explorer = Explorer(suite, package)
    out = HERE.parent / "site" / "data" / name
    out.mkdir(parents=True, exist_ok=True)
    index = []
    for number, path in enumerate(explorer.files):
        data = explorer.file(path)
        if any("kind" in part for part in data["parts"]):
            (out / f"{number}.json").write_text(json.dumps(data, separators=(",", ":")))
            index.append({"path": path, "file": f"{number}.json", "parts": len(data["parts"])})
            print(path, len(data["parts"]), flush=True)
    (out / "index.json").write_text(json.dumps({
        "title": title, "url": url, "licence": licence, "commit": suite.git("rev-parse", "HEAD"),
        "tests": explorer.names, "seconds": [round(explorer.tests[n].seconds, 4) for n in explorer.names],
        "files": index,
    }, separators=(",", ":")))


if __name__ == "__main__":
    main(sys.argv[1])
