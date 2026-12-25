"""Split a Python file into the parts that can change on their own.

A file has two kinds of parts:

* functions, which only matter to code that calls them;
* definitions, which are everything else that runs when the file is imported: imports,
  constants, class attributes, and the first line of each function and class.

Each part knows which names it uses. That is how a change to a constant is followed to the
functions that read it.
"""

from __future__ import annotations

import ast
import hashlib
import json
import marshal
import re
from collections import defaultdict
from collections.abc import Iterable, Iterator
from types import CodeType
from typing import Any, Literal, NamedTuple

from .caches import FunctionNode, fills
from .lookups import HERE, Aliases, Import, Lookups, Uses, aliases_in, join, last_name

CO_OPTIMIZED = 0x01  # set on functions, not on modules or class bodies
RUNS_CODE = (
    ast.Call, ast.BinOp, ast.UnaryOp, ast.Compare, ast.Subscript, ast.For, ast.While, ast.With, ast.Assert, ast.Delete,
    ast.AugAssign, ast.comprehension, ast.FormattedValue,
)

# Decorators that only change the function or class they sit on.
SAFE_DECORATORS = {
    "abstractmethod", "asynccontextmanager", "cache", "cached_property", "classmethod",
    "contextmanager", "coroutine", "dataclass", "deleter", "deprecated", "final", "fixture",
    "getter", "lru_cache", "overload", "override", "property", "runtime_checkable", "setter",
    "singledispatchmethod", "staticmethod", "total_ordering", "unique", "wraps",
}
CACHE_DECORATOR = re.compile("cache|memo|lazy|once|reify", re.IGNORECASE)

# Bases that neither read the attributes of a class nor call its methods by name.
PLAIN_BASES = {"ABC", "ABCMeta", "Generic", "Protocol", "object"}

Kind = Literal[
    "function", "class", "import",
    "value",
    "constant",  # a value that can be replaced but not modified
    "type",  # a type variable
    "hint",  # a docstring or type hint
    "code",  # anything else that runs on import, such as a call or a loop
]


class Function(NamedTuple):
    name: str  # "send" or "Client.send"
    body: str  # digest of the compiled body, so comments and formatting do not count
    uses: Uses
    cached: bool = False  # has a decorator that keeps its result


class Definition(NamedTuple):
    binds: tuple[str, ...]  # names it sets: "TIMEOUT", or "Client.retries" inside a class
    text: str  # digest of the statement
    uses: Uses
    kind: Kind
    acts: frozenset[str] = frozenset()  # objects it may change on import, and functions it calls: "register()"
    ordered: bool = True  # False when moving it around in the file changes nothing
    whole: bool = False  # inside a class: matters to the class as a whole
    calls: bool = False  # runs other code on import: a call, an operator or a decorator
    bases: tuple[str, ...] = ()  # for a class: its bases as they are written, such as "json.JSONEncoder"

    def without_passing(self, names: Iterable[Import]) -> Definition:
        return self._replace(uses=self.uses._replace(passed=self.uses.passed.difference(names)))


class Source(NamedTuple):
    functions: dict[str, Function]
    definitions: list[Definition]
    imports: frozenset[Import]
    fills: dict[str, frozenset[int]]  # function -> lines that fill a cache by hand

    def parts(self) -> list[Function | Definition]:
        return [*self.functions.values(), *self.definitions]


def digest(data: bytes) -> str:
    return hashlib.blake2b(data, digest_size=10).hexdigest()


def is_plain_base(name: str) -> bool:
    name = name.rpartition(".")[2]
    return name in PLAIN_BASES or name.endswith(("Error", "Exception", "Warning"))


def parse(data: bytes, path: str = "<unknown>") -> Source:
    """Read one file. Raises SyntaxError or ValueError if it is not valid Python."""
    tree = ast.parse(data, path)
    nodes = list(ast.walk(tree))
    reader = _Reader(tree, aliases_in(nodes))
    source = Source({}, reader.definitions, frozenset(_imports(nodes)), dict(fills(tree.body)))
    _drop_docstrings(nodes)
    for name, code in _functions(compile(tree, path, "exec", dont_inherit=True)):
        uses, outside = reader.bodies[name].uses(), _outside_names(code)
        uses = uses._replace(
            globals=uses.globals & outside,
            passed=frozenset(p for p in uses.passed if p[0] != HERE or p[1].partition(".")[0] in outside),
        )
        body = _fingerprint(code)
        if known := source.functions.get(name):  # a property and its setter share one name
            uses = uses._replace(
                globals=uses.globals | known.uses.globals, passed=uses.passed | known.uses.passed
            )
            body = digest((known.body + body).encode())
        source.functions[name] = Function(name, body, uses, name in reader.cached)
    return source


# ---- functions ----------------------------------------------------------------------------


def _functions(code: CodeType) -> Iterator[tuple[str, CodeType]]:
    """Every function that is not inside another function."""
    for const in code.co_consts:
        if isinstance(const, CodeType):
            if not const.co_flags & CO_OPTIMIZED or const.co_name.startswith("<generic parameters"):
                yield from _functions(const)
            elif not const.co_name.startswith(("<", "__annotate")):
                yield const.co_qualname, const


def _fingerprint(code: CodeType) -> str:
    # Version 2 of the format has no back-references, so equal code gives equal bytes.
    return digest(marshal.dumps(_without_position(code), 2))


def _without_position(code: CodeType) -> CodeType:
    return code.replace(
        co_filename="",
        co_firstlineno=1,
        co_linetable=b"",
        co_consts=tuple(_without_position(c) if isinstance(c, CodeType) else c for c in code.co_consts),
    )


def _outside_names(code: CodeType) -> set[str]:
    """Names that are not local variables."""
    names = set(code.co_names)
    for const in code.co_consts:
        if isinstance(const, CodeType):
            names |= _outside_names(const)
    return names


def _drop_docstrings(nodes: Iterable[ast.AST]) -> None:
    """Docstrings are definitions, so take them out of the function bodies."""
    for node in nodes:
        # A decorator may read the docstring while the file is imported, so there it stays.
        if isinstance(node, FunctionNode) and not node.decorator_list and _docstring(node) is not None:
            node.body = node.body[1:] or [ast.copy_location(ast.Pass(), node.body[0])]


def _docstring(node: FunctionNode) -> str | None:
    return ast.get_docstring(node, clean=False)


# ---- definitions --------------------------------------------------------------------------


Guard = tuple[str | ast.AST, ...]  # the "if", "try" or "with" around a statement


class _Reader:
    """Collects the definitions of a file, and the names that each function looks up."""

    def __init__(self, tree: ast.Module, aliases: Aliases):
        self.aliases = aliases
        self.definitions: list[Definition] = []
        self.bodies: dict[str, Lookups] = defaultdict(lambda: Lookups(self.aliases, in_function=True))
        self.cached: set[str] = set()
        self._block(tree.body, "", ())

    def _block(self, body: Iterable[ast.stmt], owner: str, guard: Guard) -> None:
        """Read statements that run on import. The owner is "" or the class around them, such as "Client."."""
        for node in body:
            match node:
                case ast.FunctionDef() | ast.AsyncFunctionDef():
                    self._function(node, owner, guard)
                case ast.ClassDef():
                    self._class(node, owner, guard)
                case ast.Import() | ast.ImportFrom():
                    self._import(node, owner, guard)
                case ast.If(test=test):
                    if not _never_runs_on_import(test):
                        self._block(node.body, owner, (*guard, "if", test))
                    self._block(node.orelse, owner, (*guard, "else", test))
                case ast.Try() | ast.TryStar():
                    self._block(node.body, owner, (*guard, "try"))
                    for handler in node.handlers:
                        self._block(handler.body, owner, (*guard, "except", handler.type or ""))
                    self._block([*node.orelse, *node.finalbody], owner, (*guard, "else"))
                case ast.With():
                    self._block(node.body, owner, (*guard, "with", *(item.context_expr for item in node.items)))
                case ast.AnnAssign(target=ast.Name(id=name)):
                    self._add("hint", [f"{owner}__annotations__"], guard, [name, node.annotation], [node.annotation])
                    self._add(_value_kind(node.value), [owner + name], guard, [name, node.value], [node.value])
                case ast.Assign() | ast.AugAssign() | ast.AnnAssign() | ast.TypeAlias():
                    names = _bound(node, owner)
                    kind = _value_kind(node.value)
                    # Only a star import reads __all__, and those are followed name by name.
                    self._add(kind, names, guard, [node], [] if kind == "type" or names == ["__all__"] else [node])
                case ast.Expr(value=ast.Constant()):
                    self._add("hint", [f"{owner}__doc__"], guard, [node.value], [])
                case ast.Pass():
                    pass
                case _:  # a call, a loop or a "del": it can change the objects that it uses
                    self._add("code", _bound(node, owner), guard, [node], [node])
                    self.definitions[-1] = self.definitions[-1]._replace(acts=Lookups().read([node]).uses().globals)

    def _add(
        self, kind: Kind, binds: Iterable[str], guard: Guard, says: Iterable[str | ast.AST | None],
        runs: Iterable[ast.AST | None], **more: Any,
    ) -> None:
        text = "|".join(ast.dump(p) if isinstance(p, ast.AST) else p or "" for p in (*guard, kind, *says))
        nodes = [node for node in (*runs, *guard) if isinstance(node, ast.AST)]
        calls = kind != "hint" and any(isinstance(n, RUNS_CODE) for node in nodes for n in ast.walk(node))
        more.setdefault("calls", calls)
        uses = Lookups(self.aliases).read(nodes).uses()
        if kind == "hint":  # it names classes, but gives them to nobody
            uses = uses._replace(passed=frozenset())
        self.definitions.append(Definition(tuple(binds), digest(text.encode()), uses, kind, **more))

    def _function(self, node: FunctionNode, owner: str, guard: Guard) -> None:
        name = owner + node.name
        doc = _docstring(node)
        decorators = [last_name(d) for d in node.decorator_list]
        if owner and node.args.args and "staticmethod" not in decorators:
            self.bodies[name].self_name = node.args.args[0].arg
        self.bodies[name].read(node.body if doc is None else node.body[1:])
        if any(map(CACHE_DECORATOR.search, decorators)):
            self.cached.add(name)
        strange = [d for d in node.decorator_list if not _is_safe_decorator(d)]
        header = [*node.decorator_list, *node.type_params, *node.args.defaults, *node.args.kw_defaults]
        self._add(
            "function", [name], guard, [type(node).__name__, name, _parameters(node.args), *header], header,
            acts=_changed_by(strange), ordered=bool(strange), whole="abstractmethod" in decorators,
            calls=bool(strange) or any(isinstance(n, RUNS_CODE) for h in header if h for n in ast.walk(h)),
        )
        if doc:
            self._add("hint", [f"{name}.__doc__"], guard, [doc], [], ordered=False)
        hints = [a.annotation for a in ast.walk(node.args) if isinstance(a, ast.arg)] + [node.returns]
        if any(hints):
            self._add("hint", [f"{name}.__annotations__"], guard, hints, hints, ordered=False)

    def _class(self, node: ast.ClassDef, owner: str, guard: Guard) -> None:
        name = owner + node.name
        strange = [d for d in node.decorator_list if not _is_safe_decorator(d)]
        header = [*node.decorator_list, *node.bases, *node.keywords, *node.type_params]
        bases = [*node.bases, *(k.value for k in node.keywords if k.arg == "metaclass")]
        self._add(
            "class", [name], guard, [name, *header], header,
            acts=_changed_by(strange), ordered=bool(strange),
            whole=not {last_name(d) for d in node.decorator_list} <= {"final", "runtime_checkable"},
            bases=tuple(ast.unparse(b.value if isinstance(b, ast.Subscript) else b) for b in bases),
        )
        only_inherited = Lookups(self.aliases).read(node.bases).passed
        self.definitions[-1] = self.definitions[-1].without_passing(only_inherited)
        self._block(node.body, f"{name}.", guard)

    def _import(self, node: ast.Import | ast.ImportFrom, owner: str, guard: Guard) -> None:
        for alias in node.names:
            one: ast.stmt
            if isinstance(node, ast.Import):
                one = ast.Import([alias])
                loads = {(0, alias.name if alias.asname else alias.name.partition(".")[0])}
            else:
                one = ast.ImportFrom(node.module, [alias], node.level)
                loads = set()
            self._add("import", [owner + (alias.asname or alias.name).split(".")[0]], guard, [one], [one])
            last = self.definitions[-1]
            self.definitions[-1] = last._replace(uses=last.uses._replace(chains=last.uses.chains | loads))


def _never_runs_on_import(test: ast.expr) -> bool:
    """if TYPE_CHECKING: and if __name__ == "__main__":"""
    if isinstance(test, ast.Compare):
        return isinstance(test.left, ast.Name) and test.left.id == "__name__" and isinstance(test.ops[0], ast.Eq)
    return last_name(test) == "TYPE_CHECKING"


def _is_safe_decorator(node: ast.expr) -> bool:
    match node:
        case ast.Call(func=ast.Attribute(value=ast.Attribute(attr="mark"))) | ast.Attribute(
            value=ast.Attribute(attr="mark")
        ):
            return True  # pytest.mark.anything
        case ast.Call() if last_name(node) == "fixture":
            return all(keyword.arg != "autouse" for keyword in node.keywords)
    return last_name(node) in SAFE_DECORATORS


def _changed_by(decorators: Iterable[ast.expr]) -> frozenset[str]:
    """What decorators may change: "app" for @app.route("/"), "register()" for @register."""
    found = set()
    for node in decorators:
        ending = "()"
        while isinstance(node, ast.Call | ast.Attribute):
            if isinstance(node, ast.Attribute):
                ending = ""
            node = node.func if isinstance(node, ast.Call) else node.value
        if isinstance(node, ast.Name):
            found.add(node.id + ending)
    return frozenset(found)


def _value_kind(value: ast.expr | None) -> Kind:
    """Calls on import can modify a list, but not a number: that can only be replaced."""
    if isinstance(value, ast.Call):
        if last_name(value) in ("TypeVar", "TypeVarTuple", "ParamSpec"):
            return "type"
        return "constant" if last_name(value) in ("NewType", "compile", "namedtuple") else "value"
    plain = ast.Constant | ast.Lambda | ast.Subscript | ast.BinOp | ast.UnaryOp | ast.JoinedStr
    return "constant" if value is None or isinstance(value, plain) else "value"


def _parameters(args: ast.arguments) -> str:
    """The parameters without defaults or type hints: "self, a, /, b, *, c"."""
    bare = ast.arguments(
        posonlyargs=[ast.arg(a.arg) for a in args.posonlyargs],
        args=[ast.arg(a.arg) for a in args.args],
        vararg=ast.arg(args.vararg.arg) if args.vararg else None,
        kwonlyargs=[ast.arg(a.arg) for a in args.kwonlyargs],
        kw_defaults=[None] * len(args.kwonlyargs),
        kwarg=ast.arg(args.kwarg.arg) if args.kwarg else None,
        defaults=[],
    )
    return ast.unparse(bare)


def _bound(statement: ast.stmt, owner: str) -> list[str]:
    """The names a statement sets."""
    names: list[str] = []
    stack: list[ast.AST] = [statement]
    while stack:
        node = stack.pop()
        if isinstance(node, FunctionNode | ast.ClassDef):
            names.append(node.name)
        elif isinstance(node, ast.Name | ast.Attribute | ast.Subscript) and not isinstance(node.ctx, ast.Load):
            # app.debug = True changes both "app" and anything read as ".debug".
            target: ast.AST = node
            while isinstance(target, ast.Attribute | ast.Subscript):
                if isinstance(target, ast.Attribute):
                    names.append(target.attr)
                target = target.value
            if isinstance(target, ast.Name):
                names.append(target.id)
        elif not isinstance(node, ast.Lambda | ast.comprehension):
            stack.extend(ast.iter_child_nodes(node))
    return [owner + name for name in dict.fromkeys(names)]


def _imports(nodes: Iterable[ast.AST]) -> Iterator[Import]:
    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield 0, alias.name
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                yield node.level, join(node.module, alias.name)


# ---- saving -------------------------------------------------------------------------------


def dump(source: Source) -> str:
    return json.dumps(source, default=sorted, separators=(",", ":"))  # sets become sorted lists


def load(text: str) -> Source:
    functions, definitions, imports, filled = json.loads(text)
    return Source(
        {name: Function(name, body, _load_uses(uses), cached) for name, body, uses, cached in functions.values()},
        [
            Definition(tuple(binds), text, _load_uses(uses), kind, frozenset(acts), ordered, whole, calls, tuple(bases))
            for binds, text, uses, kind, acts, ordered, whole, calls, bases in definitions
        ],
        _load_imports(imports),
        {name: frozenset(lines) for name, lines in filled.items()},
    )


def _load_uses(data: list[Any]) -> Uses:
    *names, imported, chains, passed, dynamic, lists = data
    return Uses._make([
        *map(frozenset, names), _load_imports(imported), _load_imports(chains), _load_imports(passed), dynamic, lists,
    ])


def _load_imports(data: list[list[Any]]) -> frozenset[Import]:
    return frozenset((dots, name) for dots, name in data)
