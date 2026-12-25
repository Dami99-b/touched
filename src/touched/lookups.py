"""Find the names that a piece of code looks up."""

from __future__ import annotations

import ast
import builtins
import re
import sys
from collections import defaultdict
from collections.abc import Iterable
from typing import NamedTuple

Import = tuple[int, str]  # "from ..a import b" is (2, "a.b"), and "import a.b" is (0, "a.b")
Aliases = dict[str, set[Import]]  # a name in this file -> what it was imported as
HERE = -1  # used in place of the number of dots for a name from the same file

# Calls that read a docstring or type hints, and the name they really look at.
READERS = {
    "getdoc": "__doc__", "help": "__doc__", "pydoc": "__doc__", "doctest": "__doc__",
    "get_type_hints": "__annotations__", "signature": "__annotations__", "Signature": "__annotations__",
    "get_annotations": "__annotations__", "getfullargspec": "__annotations__",
}

# Calls that look a name up while the program runs, so the name may not be written anywhere.
# The number is the position of the name among the arguments.
LOOKUPS = {
    "getattr": 1, "hasattr": 1, "setattr": 1, "delattr": 1, "__getattribute__": 1, "__getattr__": 1,
    "attrgetter": 0, "methodcaller": 0, "import_module": 0, "__import__": 0,
}
# Calls that go through every name of a class or module.
LISTINGS = {"dir", "vars", "getmembers", "globals", "iter_modules", "walk_packages"}
# Calls that open a module or object only to look at one name, which is written next to it.
PATCHERS = {"setattr", "delattr", "getattr", "hasattr", "object", "reload"}
# Calls that only compare a class.
CHECKS = {"isinstance", "issubclass", "cast", "super"}
# Methods of strings, dictionaries and lists. In row.get("name"), the name is not that of an attribute.
PLAIN_METHODS = {name for kind in (str, bytes, dict, list, set) for name in dir(kind)}

WORD = re.compile(r"[^\W\d]\w*")
PATH = re.compile(r"[^\W\d]\w*([.:][^\W\d]\w*)+\Z")  # "app.settings" or "app.main:app"
CODE = re.compile(r"[{(=$]")  # "{{ user.name }}" or "print(limit)"


class Uses(NamedTuple):
    """The names that some code looks up, by the way it finds them."""

    globals: frozenset[str] = frozenset()  # plain names, found in the same file
    attributes: frozenset[str] = frozenset()  # x.name
    own: frozenset[str] = frozenset()  # self.name, cls.name and super().name
    keywords: frozenset[str] = frozenset()  # f(name=1), which may set an attribute
    words: frozenset[str] = frozenset()  # names in strings, as in {"name": 1}
    asked: frozenset[str] = frozenset()  # the ones that are given to a call, as in attrgetter("user.name")
    imported: frozenset[Import] = frozenset()  # names in import statements
    chains: frozenset[Import] = frozenset()  # "app.config" in code, when app was imported
    passed: frozenset[Import] = frozenset()  # handed to other code as a whole: from_object(Config)
    dynamic: bool = False  # puts a name together while running, as in getattr(x, "do_" + command)
    lists: bool = False  # goes through every name, as in dir(x)

    def names(self) -> Iterable[str]:
        """Every name that is written somewhere in the code."""
        yield from self.globals | self.attributes | self.own | self.keywords
        for dotted in (*self.words, *(name for _, name in self.imported | self.chains)):
            yield from dotted.split(".")


class Lookups:
    """Collects names from syntax trees."""

    def __init__(self, aliases: Aliases | None = None, in_function: bool = False):
        self.aliases = aliases or {}
        self.in_function = in_function
        self.self_name = ""  # the first argument, if this is a method
        self.globals: set[str] = set()
        self.attributes: set[str] = set()
        self.own: set[str] = set()
        self.keywords: set[str] = set()
        self.words: set[str] = set()
        self.asked: set[str] = set()
        self.imported: set[Import] = set()
        self.chains: set[Import] = set()
        self.passed: set[Import] = set()
        self.dynamic = False
        self.lists = False

    def uses(self) -> Uses:
        return Uses(
            frozenset(self.globals), frozenset(self.attributes), frozenset(self.own),
            frozenset(self.keywords), frozenset(self.words), frozenset(self.asked),
            frozenset(self.imported), frozenset(self.chains), frozenset(self.passed), self.dynamic, self.lists,
        )

    def read(self, nodes: Iterable[ast.AST | None]) -> Lookups:
        stack = [node for node in nodes if node]
        only_looked_at: set[int] = set()
        while stack:
            node = stack.pop()
            only_looked_at.update(map(id, _only_looked_at(node)))
            if isinstance(node, ast.Name | ast.Attribute):
                stack.extend(self._chain(node, passed=id(node) not in only_looked_at))
                continue
            if isinstance(node, ast.Constant):
                if isinstance(node.value, str):
                    self.words.update(_names_in(node.value))
                    if PATH.match(node.value):
                        self.chains.add((0, node.value.replace(":", ".")))
                        self.passed.add((0, node.value.replace(":", ".")))
            elif isinstance(node, ast.Call):
                called = last_name(node)
                self.lists |= called in LISTINGS
                if not self._is_standard(node.func):
                    self.asked.update(_strings_given_to(node))
                if called in LOOKUPS:
                    name = node.args[LOOKUPS[called]:][:1]
                    self.dynamic |= not all(isinstance(argument, ast.Constant) for argument in name)
                if called in PATCHERS and node.args:
                    match node.args:
                        case [owner, ast.Constant(value=str(attribute)), *_]:
                            stack.extend(self._chain(ast.Attribute(owner, attribute, ast.Load())))
                        case [owner, *_]:
                            stack.extend(self._chain(owner, followed=False))
                    stack.extend([node.func, *node.args[1:], *node.keywords])
                    continue
            elif isinstance(node, ast.keyword):
                if node.arg:
                    self.keywords.add(node.arg)
            elif isinstance(node, ast.Import):
                self.imported.update((0, alias.name) for alias in node.names)
                self.attributes.update(part for alias in node.names for part in alias.name.split(".")[1:])
            elif isinstance(node, ast.ImportFrom):
                self.imported.update((node.level, join(node.module, alias.name)) for alias in node.names)
            elif isinstance(node, ast.Global):
                self.globals.update(node.names)
            elif isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant):
                if last_name(node.value) not in {*LISTINGS, "__dict__"}:  # row["name"] is not row.name
                    stack.append(node.value)
                    continue
            elif isinstance(node, ast.AnnAssign) and self.in_function:
                stack.extend(part for part in (node.target, node.value) if part)
                continue  # Python ignores the type hints of local variables
            stack.extend(ast.iter_child_nodes(node))
        return self

    def _is_standard(self, function: ast.AST) -> bool:
        """Whether this is a function of Python itself. Those do not look names up, except the ones above."""
        if isinstance(function, ast.Attribute) and function.attr in PLAIN_METHODS:
            return True
        while isinstance(function, ast.Attribute):
            function = function.value
        name = function.id if isinstance(function, ast.Name) else ""
        modules = {dotted.partition(".")[0] for dots, dotted in self.aliases.get(name, ()) if not dots}
        return hasattr(builtins, name) or bool(modules & sys.stdlib_module_names)

    def _chain(self, node: ast.AST, passed: bool = False, followed: bool = True) -> list[ast.AST]:
        """Read "a.b.c" in one go. Returns what still has to be read, such as the call in "f().b"."""
        parts: list[str] = []
        while isinstance(node, ast.Attribute):
            parts.append(node.attr)
            node = node.value
        name = node.id if isinstance(node, ast.Name) else None
        if parts and ((name and name == self.self_name) or (isinstance(node, ast.Call) and last_name(node) == "super")):
            self.own.add(parts.pop())
        elif isinstance(node, ast.Name):
            if not isinstance(node.ctx, ast.Store):
                self.globals.add(node.id)
            if followed:
                imported = [(dots, join(whole, *reversed(parts))) for dots, whole in self.aliases.get(node.id, ())]
                self.chains.update(imported)
                if passed and isinstance(node.ctx, ast.Load):
                    self.passed.update(imported or [(HERE, join(node.id, *reversed(parts)))])
        self.attributes.update(parts)
        self.attributes.update(READERS[part] for part in [*parts, name] if part in READERS)
        return [] if name else [node]


def _names_in(text: str) -> list[str]:
    """The names that a string may stand for. A sentence, a file name or a web address has none."""
    if text.isidentifier() or PATH.match(text):
        return [text.replace(":", ".")]
    return WORD.findall(text) if CODE.search(text) else []


def _strings_given_to(call: ast.Call) -> Iterable[str]:
    for argument in [*call.args, *(keyword.value for keyword in call.keywords)]:
        for item in argument.elts if isinstance(argument, ast.List | ast.Tuple | ast.Set) else [argument]:
            if isinstance(item, ast.Constant) and isinstance(item.value, str):
                yield from _names_in(item.value)


def _only_looked_at(node: ast.AST) -> Iterable[ast.AST]:
    """The parts of a statement that use a class without handing it on."""
    match node:
        case ast.Call():
            yield node.func
            for argument in node.args if last_name(node) in CHECKS else ():
                yield from ast.walk(argument)
        case ast.ExceptHandler(type=ast.AST() as caught):
            yield from ast.walk(caught)
        case ast.Raise(exc=ast.AST() as raised):
            yield raised
        case ast.Subscript(value=value):
            yield value
        case ast.AnnAssign(annotation=hint):
            yield from ast.walk(hint)
        case ast.ClassDef(bases=bases):
            for base in bases:
                yield from ast.walk(base)


def aliases_in(nodes: Iterable[ast.AST]) -> Aliases:
    found: Aliases = defaultdict(set)
    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                whole = alias.name if alias.asname else alias.name.partition(".")[0]
                found[alias.asname or whole].add((0, whole))
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                found[alias.asname or alias.name].add((node.level, join(node.module, alias.name)))
    return dict(found)


def join(*parts: str | None) -> str:
    return ".".join(part for part in parts if part)


def last_name(node: ast.AST) -> str:
    """"fixture" for fixture, pytest.fixture and pytest.fixture(scope="module")."""
    while isinstance(node, ast.Call):
        node = node.func
    if isinstance(node, ast.Attribute):
        return node.attr
    return node.id if isinstance(node, ast.Name) else ""
