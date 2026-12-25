"""The files of a project, and which file imports which."""

from __future__ import annotations

import configparser
import os
import re
import tomllib
from collections import defaultdict
from collections.abc import Iterable, Iterator, MutableMapping
from pathlib import Path

from .source import Source, digest, parse

# A function below a decorator such as @lru_cache(maxsize=None). A wrong match only costs a little time.
CACHED = re.compile(
    rb"^[ \t]*@[^\n]*(?:cache|memo|lazy|once|reify)[^\n]*\n(?:[^\n]*\n){0,9}?[ \t]*(?:async[ \t]+)?def[ \t]+(\w+)",
    re.IGNORECASE | re.MULTILINE,
)
ALIAS = re.compile(rb"(\w+)[ \t]+as[ \t]+(\w+)")
IGNORED_FOLDERS = {"__pycache__", "node_modules", "site-packages", "build", "dist", "venv", "env"}
PYTEST_SETTINGS = "(pytest settings)"  # not a file, but it is compared like one
PYTEST_FILES = ("pytest.toml", ".pytest.toml", "pytest.ini", ".pytest.ini", "pyproject.toml", "tox.ini", "setup.cfg")


class Project:
    def __init__(self, root: str | Path, remembered: MutableMapping[str, Source] | None = None):
        self.root = os.path.realpath(root)
        self._sources = {} if remembered is None else remembered  # digest -> Source
        self.files: dict[str, str] = {}  # Python file -> digest
        cached: set[bytes] = set()
        aliases: set[tuple[bytes, bytes]] = set()
        for path in self._python_files():
            data = Path(self.root, path).read_bytes()
            self.files[path] = digest(data)
            cached.update(CACHED.findall(data))
            aliases.update(ALIAS.findall(data))
        # Functions with a caching decorator, by every name that code can use for them.
        self.cached_names = {name.decode(): {name.decode()} for name in cached}
        for name, alias in aliases:
            if name in cached:
                self.cached_names.setdefault(alias.decode(), set()).add(name.decode())

    def is_source(self, path: str) -> bool:
        return path.endswith(".py") and not any(map(_is_ignored, path.split("/")[:-1]))

    def is_data(self, path: str) -> bool:
        """Whether a test that reads this file should run again when it changes."""
        *folders, name = path.split("/")
        return not any(map(_is_ignored, folders)) and name != "__pycache__" and not name.endswith((".pyc", ".pyo"))

    def _python_files(self) -> Iterator[str]:
        for folder, folders, names in os.walk(self.root):
            folders[:] = [
                f for f in folders if not _is_ignored(f) and not os.path.exists(os.path.join(folder, f, "pyvenv.cfg"))
            ]
            inside = os.path.relpath(folder, self.root).replace(os.sep, "/")
            for name in names:
                if name.endswith(".py"):
                    yield name if inside == "." else f"{inside}/{name}"

    def digest(self, path: str) -> str:
        """The content of a file, or the names in a folder when the path ends with a slash."""
        full = os.path.join(self.root, path)
        if path.endswith(PYTEST_SETTINGS):
            return digest(_pytest_settings(Path(full).parent).encode())
        try:
            if os.path.isdir(full):
                names = sorted(n for n in os.listdir(full) if n not in IGNORED_FOLDERS and not n.startswith("."))
                return digest("\n".join(names).encode())
            with open(full, "rb") as file:
                return digest(file.read())
        except OSError:
            return "missing"

    def source(self, path: str, version: str | None = None) -> Source | None:
        """The parsed file, or None if it cannot be parsed or that version is not known."""
        current = self.files.get(path)
        version = version or current
        if version is None:
            return None
        if version not in self._sources:
            if version != current:
                return None
            try:
                data = Path(self.root, path).read_bytes()
                if digest(data) != version:  # edited since this run started
                    return None
                self._sources[version] = parse(data, path)
            except (SyntaxError, ValueError, OSError, RecursionError):
                return None
        return self._sources[version]


def _is_ignored(folder: str) -> bool:
    return folder.startswith(".") or folder in IGNORED_FOLDERS or folder.endswith(".egg-info")


def _pytest_settings(folder: Path) -> str:
    """The settings that pytest reads. The rest of pyproject.toml has nothing to do with tests."""
    found = []
    for name in PYTEST_FILES:
        try:
            text = (folder / name).read_text("utf-8")
            if name == "pyproject.toml":
                text = repr(tomllib.loads(text).get("tool", {}).get("pytest"))
            elif name in ("tox.ini", "setup.cfg"):
                parser = configparser.RawConfigParser()
                parser.read_string(text)
                text = repr([parser.items(s) for s in ("pytest", "tool:pytest") if parser.has_section(s)])
        except (OSError, ValueError, configparser.Error):
            continue
        found.append(f"{name}: {text}")
    return "\n".join(found)


# ---- imports ------------------------------------------------------------------------------


class ImportGraph:
    """Who imports whom, from the import statements plus what was seen while running."""

    def __init__(self, project: Project, files: Iterable[str], seen: Iterable[tuple[str, str]] = ()):
        self.files = set(files)
        self._by_name: dict[str, set[str]] = defaultdict(set)
        packages = {path.rpartition("/")[0] for path in self.files if path.endswith("__init__.py")}
        for path in self.files:
            for name in _module_names(path, packages):
                self._by_name[name].add(path)
        self.imports: dict[str, set[str]] = defaultdict(set)  # only what the statements say
        for path in self.files:
            source = project.source(path)
            self.imports[path].update(package for package in _packages(path) if package in self.files)
            for dots, name in source.imports if source else ():
                self.imports[path].update(target for target, _ in self.targets(path, dots, name))
        self.importers: dict[str, set[str]] = defaultdict(set)
        for path, targets in self.imports.items():
            for target in targets:
                self.importers[target].add(path)
        for path, target in seen:
            self.importers[target].add(path)

    def targets(self, path: str, dots: int, name: str) -> Iterator[tuple[str, str]]:
        """The files an import loads, each with the part of the name that is left to look up in it."""
        parts = name.split(".") if name else []
        for end in range(len(parts), -1 if dots > 0 else 0, -1):
            if dots > 0:
                folder = path.split("/")[:-1]
                stem = "/".join(folder[:len(folder) - (dots - 1)] + parts[:end])
                candidates = {f"{stem}.py", f"{stem}/__init__.py" if stem else "__init__.py"} & self.files
            else:
                candidates = self._by_name.get(".".join(parts[:end]), set())
            for candidate in candidates:
                yield candidate, ".".join(parts[end:])

    def dependents(self, path: str) -> set[str]:
        """The file itself and every file that imports it, directly or not. "" stands for a library."""
        return _reach(path, self.importers)

    def dependencies(self, path: str) -> set[str]:
        """The file itself and every file that it imports, directly or not."""
        return _reach(path, self.imports)


def _reach(start: str, steps: dict[str, set[str]]) -> set[str]:
    found, queue = {start}, [start]
    while queue:
        new = steps.get(queue.pop(), set()) - found
        found |= new
        queue += new
    return found


def _packages(path: str) -> Iterator[str]:
    """The __init__.py files that run before this file can be imported."""
    parts = path.split("/")[:-1]
    for end in range(1, len(parts) + 1):
        package = "/".join([*parts[:end], "__init__.py"])
        if package != path:
            yield package


def _module_names(path: str, packages: set[str]) -> Iterator[str]:
    """Names a file can be imported by: "app.db" for src/app/db.py, if src/app is a package."""
    parts = path.removesuffix(".py").removesuffix("/__init__").split("/")
    start = len(parts) - 1
    while start > 0 and "/".join(parts[:start]) in packages:
        start -= 1
    for first in range(start, -1, -1):
        yield ".".join(parts[first:])
