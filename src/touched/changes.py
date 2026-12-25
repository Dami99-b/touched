"""Work out what a change can reach.

Three rules decide whether a test has to run again:

1. Calls.   The test ran a function whose body changed.
2. Names.   The test ran a function that uses a name whose value changed. A changed name is
            followed through other definitions: if B is made from A, then B changed too.
3. Imports. Something changed that names cannot describe, such as a function called while a
            file is imported. Then every test that imports the file runs.
"""

from __future__ import annotations

import difflib
import os
import sys
from collections import Counter, defaultdict
from collections.abc import Callable
from functools import cached_property

from .classes import Classes
from .lookups import HERE, Uses
from .project import PYTEST_SETTINGS, ImportGraph, Project
from .record import Key, Result, Seen
from .source import Definition, Function, Source, is_plain_base

LiveClass = Callable[[str, str], type | None]

# These names steer pytest itself, so no code needs to mention them.
PYTEST_NAMES = ("pytest_", "collect_ignore")


class Names:
    """Names that changed, and the code that can see them. Each name has a reason to show."""

    def __init__(self, graph: ImportGraph, classes: Classes, is_handed_on: Callable[[str], bool]):
        self.graph = graph
        self.classes = classes
        self.is_handed_on = is_handed_on  # whether some code treats a module as an ordinary object
        self.found: dict[Key, str] = {}  # (file, "TIMEOUT") or (file, "Client.retries")
        self.top: dict[str, dict[str, str]] = defaultdict(dict)  # file -> names outside classes
        self.inner: dict[str, dict[str, str]] = defaultdict(dict)  # file -> names inside classes
        self.any: dict[str, str] = {}  # every changed name, wherever it is
        self.members: dict[str, dict[Key, str]] = defaultdict(dict)  # name -> classes that have it
        self.owners: dict[Key, str] = {}  # classes that have a changed name, and their subclasses

    def add(self, path: str, name: str, reason: str) -> bool:
        if (path, name) in self.found:
            return False
        self.found[path, name] = reason
        owner, _, last = name.rpartition(".")
        self.any.setdefault(last, reason)
        if owner:
            self.inner[path].setdefault(last, reason)
            self.members[last].setdefault((path, owner), reason)
        else:
            self.top[path].setdefault(last, reason)
        while owner and last != "__doc__":
            for key in self.classes.below((path, owner)):
                self.owners.setdefault(key, reason)
            owner = owner.rpartition(".")[0]
        return True

    def in_file(self, path: str) -> dict[str, str]:
        return {**self.inner.get(path, {}), **self.top.get(path, {})}

    def seen_by(self, path: str, uses: Uses, owner: str = "") -> tuple[str, str] | None:
        """The changed name that some code uses, and why it changed. The owner is the class it is in."""
        for names in (self.top.get(path, {}), self.inner.get(path, {})):
            for name in uses.globals & names.keys():
                return name, names[name]
        for dots, dotted in uses.imported | uses.chains:
            for target, rest in self.graph.targets(path, dots, dotted):
                name = rest.partition(".")[0]
                if name in self.top.get(target, {}):
                    return name, self.top[target][name]
        for name in uses.own & self.members.keys():
            for other, reason in self.members[name].items():
                if self.classes.related((path, owner), other):
                    return name, reason
        for name in uses.attributes & self.any.keys():
            if found := self._reason_for_attribute(name):
                return name, found
        for name in uses.keywords & self.members.keys():
            for reason in self.members[name].values():
                return name, reason
        return self._handed_on(path, uses)

    def in_strings(self, path: str, uses: Uses, words: frozenset[str]) -> tuple[str, str] | None:
        """A changed name that is written as a string, as in ["timeout"] or globals()["timeout"]."""
        by_file = uses.lists or not uses.globals.isdisjoint(("eval", "exec"))
        # "user.name" is about two attributes, but "app.settings" is a module and was looked at already.
        paths = [word for word in words if "." in word and not any(self.graph.targets(path, 0, word))]
        for name in words.union(*(dotted.split(".") for dotted in paths)) & self.any.keys():
            if reason := self._reason_for_attribute(name, path if by_file else ""):
                return name, reason
        if uses.dynamic:  # getattr(self, "do_" + command) can find "do_quit"
            pieces = tuple(word for word in words if len(word) > 2 and "_" in (word[0], word[-1]))
            for name, reason in self.any.items() if pieces else ():
                if name.startswith(pieces) or name.endswith(pieces):
                    return name, reason
        return None

    def _reason_for_attribute(self, name: str, near: str = "") -> str | None:
        """Why x.name may be something else now, when nobody knows what x is."""
        for reason in self.members.get(name, {}).values():
            return reason
        for path, names in self.top.items():
            if name in names and (path == near or path.endswith("conftest.py") or self.is_handed_on(path)):
                return names[name]
        return None

    def _handed_on(self, path: str, uses: Uses) -> tuple[str, str] | None:
        """Code that gets a whole class or module, as in from_object(Config), can read every name in it."""
        for dots, dotted in uses.passed:
            classes = {(path, dotted)} if dots == HERE else set()
            for target, rest in self.graph.targets(path, dots, dotted) if dots != HERE else ():
                if rest:
                    classes |= self.classes.resolve((target, "x"), rest)
                for reason in self.top.get(target, {}).values() if not rest else ():
                    return target, reason
            for key in classes & self.owners.keys():
                return key[1], self.owners[key]
        return None


class Changes:
    """Everything that a change from one version of the project to the current one can reach.

    The dictionaries map what was reached to a short reason, for people to read.
    """

    def __init__(self, project: Project, old: dict[str, str], seen: Seen, loaded: set[str], live_class: LiveClass):
        self.project = project
        self.old = old  # file -> digest, from when the tests ran
        self.seen = seen
        self.loaded = loaded  # files that are imported right now
        self.live_class = live_class
        # Files that no test run ever imported cannot matter to a test.
        self.relevant = sorted(p for p in seen.loaded | loaded if p in project.files or p in old)
        self.graph = ImportGraph(project, self.relevant, seen.edges)
        self.classes = Classes(self.graph, [(p, s) for p in self.relevant for s in self._versions(p)])
        self.functions: dict[Key, str] = {}  # rule 1, and later rule 2
        self.names = Names(self.graph, self.classes, self._is_handed_on)
        # Functions and classes that behave differently. Only code that runs on import has to know.
        self.while_importing = Names(self.graph, self.classes, self._is_handed_on)
        # Constants and functions that hold a changed name as a string: FIELDS = ["timeout"]. They did
        # not change themselves, but code such as getattr(client, field) gets something else.
        self.quoted = Names(self.graph, self.classes, self._is_handed_on)
        self.files: dict[str, str] = {}  # rule 3: files whose import does something new
        self.data: dict[str, str] = {}
        self._news = False
        self.changed_files = sorted(
            path for path in old.keys() | project.files.keys()
            if old.get(path, "missing") != (project.files.get(path) or project.digest(path))
        )
        for path in self.changed_files:
            self._compare(path)
        self._follow_names()

    def reason_to_run(self, test: str, known: Result, fixtures: set[str], prefix: str = "") -> str | None:
        """Why a test such as "tests/test_app.py::TestApp::test_index[1]" has to run again, if it has to.

        The prefix is the path from the repository to the folder that pytest runs in.
        """
        if not known.passed:
            return "failed last time"
        if not self.changed_files:
            return None
        if prefix + PYTEST_SETTINGS in self.data:
            return "the pytest settings changed"
        for key in known.trace.functions & self.functions.keys():
            return self.functions[key]
        for path in known.trace.files & self.data.keys():
            return self.data[path]
        if fixtures != set(known.fixtures):
            return "uses other fixtures than last time"
        file, *names = (prefix + test.partition("[")[0]).split("::")
        conftests = _conftests(file)
        for path in (file, *conftests):
            nearby = self.names.in_file(path)
            for name in nearby.keys() & (fixtures.union(names, ["pytestmark"]) if path == file else fixtures):
                return nearby[name]
        if self.files:
            files = {"", file, *conftests, *(path for path, _ in known.trace.functions)}
            for path, why in self.files.items():
                if not files.isdisjoint(self.graph.dependents(path)):
                    return why
        if known.trace.launches:
            return f"starts another program, and {self.changed_files[0]} changed"
        return None

    def _versions(self, path: str) -> list[Source]:
        """The file as it is now and as it was."""
        now = self.project.source(path)
        before = self.project.source(path, self.old[path]) if path in self.old else None
        return [source for source in (now, before if before is not now else None) if source]

    # ---- comparing one file ---------------------------------------------------------------

    def _compare(self, path: str) -> None:
        reason = f"{path} changed"
        self.data[path] = reason  # for tests that read it as a file
        for reader, file in self.seen.reads:
            if file == path:
                self.files[reader] = f"{reason}, and {reader or 'a library'} reads it on import"
        if not path.endswith(".py") or path not in self.relevant:
            return
        if path not in self.old:
            if path.endswith("conftest.py"):
                self.files[path] = f"{path} is new"
            self._blame_importers(path, f"{path} is new")
            return
        before = self.project.source(path, self.old[path])
        after = self.project.source(path) if path in self.project.files else None
        if after is None or before is None:
            reason = f"{path} {'cannot be compared' if path in self.project.files else 'was removed'}"
            self.files[path] = reason
            self._blame_importers(path, reason)
            return
        for name, function in before.functions.items():
            now = after.functions.get(name)
            if now is None or now.body != function.body:
                self._function_changed(path, name, f"{name} changed in {path}")
        changed = _changed_definitions(before.definitions, after.definitions)
        for definition in changed:
            self._definition_changed(path, definition)
            if definition.kind == "import" and self._has_new_effects(path, definition):
                self.files.setdefault(path, f"{definition.binds[0]} changed in {path}")
        if changed and path not in self.loaded:
            self._may_not_import(path, reason, set())

    def _may_not_import(self, path: str, reason: str, visited: set[str]) -> None:
        """Nothing has imported the new version of this file yet, so every function that does may fail."""
        visited.add(path)
        for importer in self.graph.importers.get(path, ()):
            source = self.project.source(importer) if path in self.graph.imports.get(importer, ()) else None
            if source is None:  # a library, or a call such as import_module(name)
                self.files.setdefault(path, reason)
                continue
            for function in source.functions.values():
                if self._imports(importer, function.uses, path):
                    self.functions.setdefault((importer, function.name), reason)
            at_the_top = any(d.kind == "import" and self._imports(importer, d.uses, path) for d in source.definitions)
            if at_the_top and importer not in self.loaded | visited:
                self._may_not_import(importer, reason, visited)

    def _imports(self, path: str, uses: Uses, wanted: str) -> bool:
        found = (target for dots, name in uses.imported for target, _ in self.graph.targets(path, dots, name))
        return wanted in found

    def _blame_importers(self, path: str, reason: str) -> None:
        for importer in self.graph.importers.get(path, ()):
            if importer not in self.changed_files:
                self.files.setdefault(importer, reason)

    def _function_changed(self, path: str, name: str, reason: str) -> None:
        self.functions.setdefault((path, name), reason)
        if (path, name) in self.seen.functions:  # it ran on import, so what was made with it changed too
            self._behaves_differently(path, name, reason)

    def _behaves_differently(self, path: str, name: str, reason: str) -> None:
        self._news |= self.while_importing.add(path, name, reason)
        owner, _, last = name.rpartition(".")
        if owner and last.startswith("__"):  # making or using an object calls these by themselves
            self._news |= self.while_importing.add(path, owner, reason)
        if path.endswith("conftest.py") or name.startswith("pytest_"):
            self.files.setdefault(path, reason)

    def _definition_changed(self, path: str, definition: Definition, reason: str | None = None) -> None:
        if definition.kind == "function":  # its default arguments and decorators matter to every call
            name = definition.binds[0]
            self.functions.setdefault((path, name), reason or f"{name} changed in {path}")
        for name in definition.binds:
            self._name_changed(path, name, reason or f"{name} changed in {path}")
            if definition.whole and "." in name:
                self._name_changed(path, name.rpartition(".")[0], reason or f"{name} changed in {path}")
        reason = reason or f"code that runs on import changed in {path}"
        for name in definition.acts:
            self._object_changed(path, name, reason, definition, set())
        steers = any(name.startswith(PYTEST_NAMES) for name in definition.binds)
        if steers or (definition.kind == "class" and self._reacts(path, definition)):
            self.files.setdefault(path, reason)

    def _object_changed(self, path: str, name: str, reason: str, cause: Definition, visited: set[Key]) -> None:
        """A call on import, such as app.route("/") or register(view), may change the objects it uses."""
        if (path, name) in visited:
            return
        direct = not visited or (cause.kind == "code" and name in cause.acts)
        visited.add((path, name))
        source = self.project.source(path)
        only_called = name.endswith("()")
        name = name.removesuffix("()")
        for definition in source.definitions if source else ():
            if name not in definition.binds:
                continue
            if definition.kind in ("value", "code"):
                if not only_called:
                    self._name_changed(path, name, reason)
            elif definition.kind == "import":
                found = False
                for dots, dotted in definition.uses.imported:
                    for target, rest in self.graph.targets(path, dots, dotted):
                        found = True
                        # For a whole module, look at what the statement takes from it: registry.add(view).
                        for used in [rest] if rest else cause.uses.attributes:
                            self._object_changed(target, used + "()" * only_called, reason, cause, visited)
                if not found and direct and cause.kind == "code":
                    self.files.setdefault(path, reason)  # a library was called, which could do anything
            elif definition.kind in ("function", "class") and source:
                for function in source.functions.values():
                    if function.name == name or function.name.startswith(f"{name}.__"):
                        for used in function.uses.globals:
                            self._object_changed(path, used, reason, cause, visited)

    def _has_new_effects(self, path: str, definition: Definition) -> bool:
        """Whether an import that was added or removed loads code that does something to other files."""
        for dots, dotted in definition.uses.imported | definition.uses.chains:
            for target, _ in self.graph.targets(path, dots, dotted):
                if self._came_or_went(target):
                    for file in filter(self._came_or_went, self.graph.dependencies(target)):
                        for source in self._versions(file):
                            if any(d.acts or (d.kind == "class" and self._reacts(file, d)) for d in source.definitions):
                                return True
        return False

    def _came_or_went(self, path: str) -> bool:
        return (path in self.seen.loaded) != (path in self.loaded)

    # ---- following names ------------------------------------------------------------------

    def _name_changed(self, path: str, name: str, reason: str) -> None:
        if not self.names.add(path, name, reason):
            return
        self._news = True
        owner, _, last = name.rpartition(".")
        if not owner:
            if path in self._used_by_libraries:
                self.files.setdefault(path, reason)
            return
        source = self.project.source(path)
        for definition in source.definitions if source else ():
            if definition.binds != (owner,):
                continue
            if definition.kind == "function":  # its docstring or type hints changed
                if any(self._is_foreign(path, name) for name in definition.acts):
                    self._name_changed(path, owner, reason)
            elif definition.kind == "class":
                if self._reacts(path, definition):
                    self.files.setdefault(path, reason)
                # Python, a decorator or a library may look at this name without anyone writing it.
                dunder = last.startswith("__") and last.endswith("__")
                unwritten = last not in ("__doc__", "__annotations__") if dunder else last not in self._mentioned
                if unwritten or definition.whole or self.classes.has_foreign_base((path, owner)):
                    self._name_changed(path, owner, reason)

    def _follow_names(self) -> None:
        sources = [(p, s) for p in self.relevant if (s := self.project.source(p))] if self._news else []
        done: set[int] = set()
        while self._news:
            self._news = False
            for path, source in sources:
                for definition in source.definitions:
                    if definition.binds == ("*",):
                        self._follow_star(path, definition)
                    elif id(definition) not in done:
                        self._visit(path, definition, done)
            for path, name in self.seen.functions:
                function = self._function(path, name)
                if not function or (path, name) in self.while_importing.found:
                    continue
                if found := self._found_by(path, function):
                    self._function_changed(path, name, found[1])
                elif found := self.while_importing.seen_by(path, function.uses, _class_of(name)):
                    # It calls something that changed. A test that does so has recorded that itself.
                    self._behaves_differently(path, name, found[1])
        if self.names.found:
            self._find_users()

    def _found_by(self, path: str, function: Function) -> tuple[str, str] | None:
        """The changed name that a function looks up, in any way."""
        owner, uses = _class_of(function.name), function.uses
        looks_up = uses.dynamic or uses.lists
        found = self.names.seen_by(path, uses, owner)
        found = found or self.names.in_strings(path, uses, uses.words if looks_up else uses.asked)
        return found or (self.quoted.seen_by(path, uses, owner) if looks_up else None)

    def _visit(self, path: str, definition: Definition, done: set[int]) -> None:
        uses = definition.uses
        found = self.names.seen_by(path, uses) or self.names.in_strings(path, uses, uses.asked)
        if quoted := self.names.in_strings(path, uses, uses.words):
            for bound in definition.binds:
                self._news |= self.quoted.add(path, bound, quoted[1])
        if found:
            done.add(id(definition))
            self._definition_changed(path, definition, found[1])
        elif found := self.while_importing.seen_by(path, uses):
            name, reason = found
            inherits = definition.kind == "class" and any(name in b.split(".") for b in definition.bases)
            if inherits or not definition.calls:
                # Another name for the same function, or a subclass that inherits it. No value changed yet.
                for bound in definition.binds if definition.kind != "hint" else ():
                    self._news |= self.while_importing.add(path, bound, reason)
            else:
                done.add(id(definition))
                self._definition_changed(path, definition, reason)

    def _follow_star(self, path: str, definition: Definition) -> None:
        for dots, dotted in definition.uses.imported:
            for target, rest in self.graph.targets(path, dots, dotted):
                if rest == "*":
                    for name, reason in list(self.names.top.get(target, {}).items()):
                        self._name_changed(path, name, reason)

    def _find_users(self) -> None:
        """Rule 2: the functions that use a changed name."""
        sources = [(p, s) for p in self.relevant if p in self.old and (s := self.project.source(p, self.old[p]))]
        for path, source in sources:
            for function in source.functions.values():
                if quoted := self.names.in_strings(path, function.uses, function.uses.words):
                    self.quoted.add(path, function.name, quoted[1])
        for path, source in sources:
            classes = {_class_of(name) for file, name in self.names.found if file == path}
            for function in source.functions.values():
                key = path, function.name
                if key not in self.functions:
                    if found := self._found_by(path, function):
                        name, why = found
                        direct = name in why.partition(" changed")[0]
                        self.functions[key] = why if direct else f"{why} and {name} depends on it"
                    elif function.uses.lists and _class_of(function.name) in classes:
                        self.functions[key] = f"names changed in {path}"

    # ---- facts about the project ----------------------------------------------------------

    @cached_property
    def _mentioned(self) -> set[str]:
        """Names that some code mentions. If a class has another one, a library must be what reads it."""
        return {
            name for path in self.relevant for source in self._versions(path)
            for part in source.parts() for name in part.uses.names()
        }

    @cached_property
    def _used_by_libraries(self) -> set[str]:
        """Files that a library or pytest imported by itself, such as Django's settings."""
        plugins = {p for p, name in self.seen.functions if name.startswith("pytest_") and not p.endswith("conftest.py")}
        return plugins | {imported for importer, imported in self.seen.edges if not importer}

    @cached_property
    def _handed_on(self) -> set[str]:
        """Modules that some code uses as an object: check(app), and not only app.name."""
        return self._used_by_libraries | {
            target for path in self.relevant for source in self._versions(path) for part in source.parts()
            for dots, dotted in part.uses.passed if dots != HERE
            for target, rest in self.graph.targets(path, dots, dotted) if not rest
        }

    def _is_handed_on(self, path: str) -> bool:
        return path in self._handed_on

    def _function(self, path: str, name: str) -> Function | None:
        source = self.project.source(path)
        return source.functions.get(name) if source else None

    def _is_foreign(self, path: str, decorator: str) -> bool:
        """Whether a decorator comes from a library, which may read docstrings and type hints."""
        source = self.project.source(path)
        for definition in source.definitions if source else ():
            if decorator.removesuffix("()") in definition.binds:
                if definition.kind == "function":
                    return False
                if definition.kind == "import":
                    return not any(
                        rest and self._function(target, rest)
                        for dots, dotted in definition.uses.imported
                        for target, rest in self.graph.targets(path, dots, dotted)
                    )
        return True

    def _reacts(self, path: str, definition: Definition) -> bool:
        """Whether making this class runs other code, as a plugin registry does."""
        if all(map(is_plain_base, definition.bases)):
            return False
        cls = self.live_class(path, definition.binds[0])
        return cls is None or _runs_code_when_subclassed(cls)


def _class_of(function: str) -> str:
    return function.rpartition(".")[0]


def _conftests(path: str) -> list[str]:
    folders = path.split("/")[:-1]
    return ["/".join([*folders[:end], "conftest.py"]) for end in range(len(folders) + 1)]


def _changed_definitions(before: list[Definition], after: list[Definition]) -> list[Definition]:
    old_plain = Counter(d for d in before if not d.ordered)
    new_plain = Counter(d for d in after if not d.ordered)
    changed = [*(old_plain - new_plain), *(new_plain - old_plain)]
    old, new = [d for d in before if d.ordered], [d for d in after if d.ordered]
    matcher = difflib.SequenceMatcher(None, [d.text for d in old], [d.text for d in new], autojunk=False)
    for tag, a1, a2, b1, b2 in matcher.get_opcodes():
        if tag != "equal":
            changed += [*old[a1:a2], *new[b1:b2]]
    return changed


def _runs_code_when_subclassed(cls: type) -> bool:
    harmless = {"type", "ABCMeta", "EnumType", "EnumMeta", "_ProtocolMeta", "_TypedDictMeta", "NamedTupleMeta"}
    if type(cls).__name__ not in harmless:
        return True
    return any(
        "__init_subclass__" in vars(base) and base.__module__ not in {"builtins", "typing", "enum", "abc"}
        for base in cls.__mro__[1:]
    )


def find_live_class(project: Project) -> LiveClass:
    """Look classes up in the modules that this process has imported."""
    modules: dict[str, list[object]] = defaultdict(list)
    for module in list(sys.modules.values()):
        name = getattr(module, "__file__", None)
        if isinstance(name, str):
            modules[name].append(module)

    def find(path: str, name: str) -> type | None:
        for item in modules.get(os.path.join(project.root, *path.split("/")), ()):
            for part in name.split("."):
                item = getattr(item, part, None)
            if isinstance(item, type):
                return item
        return None

    return find
