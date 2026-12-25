"""Watch which project code runs, using sys.monitoring (Python 3.12 and later).

Python calls us when a function starts for the first time in a test. We then silence that function
until the next test, so a function called a million times costs one callback.
"""

from __future__ import annotations

import dis
import gc
import os
import sys
import weakref
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from types import CodeType, FrameType, FunctionType

from .project import Project
from .source import CO_OPTIMIZED

monitoring = sys.monitoring
START = monitoring.events.PY_START | monitoring.events.PY_RESUME
RETURN = monitoring.events.PY_RETURN
LINE = monitoring.events.LINE

Key = tuple[str, str]  # (file, function), such as ("src/app.py", "Client.send")
# (library, number of the object that opened the file, file), as when a jinja2 loader opens "index.html".
LibraryRead = tuple[str, int, str]

# Starting another program means running code that this process cannot see.
LAUNCH_EVENTS = {
    "subprocess.Popen", "os.system", "os.fork", "os.forkpty", "os.posix_spawn", "os.exec", "os.spawn",
    "pty.spawn", "_winapi.CreateProcess",
}
LIST_EVENTS = {"os.listdir", "os.scandir", "glob.glob"}

# A cache is watched while it is filled this many times. Later fills run the same functions.
FILLS_WATCHED = 20

STDLIB = os.path.dirname(os.path.realpath(os.__file__))
SITE_PACKAGES = f"{os.sep}site-packages{os.sep}"
# Code that sits between the project and the interpreter in every test, and asks for nothing itself.
TEST_TOOLS = {"_pytest", "pytest", "pluggy", os.path.dirname(os.path.realpath(__file__))}
COLLECTOR = os.path.join("_pytest", "pathlib.py")  # imports test files and conftest.py
# These read source files and list the folders of sys.path, but not because a test needs them.
IMPORT_SYSTEM = (
    "linecache.py", "tokenize.py", os.path.join("_pytest", "assertion", "rewrite.py"),
    os.path.join("importlib", "metadata", "__init__.py"), os.path.join("pkg_resources", "__init__.py"),
)


@dataclass(slots=True)
class Trace:
    """What one test, or one shared fixture, used."""

    functions: set[Key] = field(default_factory=set)
    files: set[str] = field(default_factory=set)  # data files read and folders listed
    launches: bool = False  # started another program
    caches: set[str] = field(default_factory=set)  # names of cached functions that it looked up
    library_reads: set[LibraryRead] = field(default_factory=set)

    def add(self, other: Trace) -> None:
        self.functions |= other.functions
        self.files |= other.files
        self.launches |= other.launches
        self.caches |= other.caches
        self.library_reads |= other.library_reads


@dataclass(slots=True)
class Result:
    """What is known about one test after it ran."""

    trace: Trace = field(default_factory=Trace)
    passed: bool = True
    seconds: float = 0.0
    fixtures: tuple[str, ...] = ()
    snapshot: int = 0  # the version of the project that it ran on


@dataclass(slots=True)
class Seen:
    """What happened outside the tests, mostly while importing."""

    functions: set[Key] = field(default_factory=set)
    edges: set[tuple[str, str]] = field(default_factory=set)  # (importer, imported): "" means a library
    reads: set[tuple[str, str]] = field(default_factory=set)  # (file, data that it read)
    loaded: set[str] = field(default_factory=set)  # project files that were imported

    def add(self, other: Seen) -> None:
        self.functions |= other.functions
        self.edges |= other.edges
        self.reads |= other.reads
        self.loaded |= other.loaded


class Recorder:
    def __init__(self, project: Project):
        self.project = project
        self.root = os.path.join(project.root, "")
        self.seen = Seen()
        self.once: dict[Key, Trace] = {}  # what ran while a cache was being filled
        self.library_reads: Counter[LibraryRead] = Counter()
        self._outside = Trace(functions=self.seen.functions)
        self._trace = self._outside
        # Code objects are looked up by id, because equal ones can sit in different files.
        self._hits: list[CodeType] = []
        self._silent: dict[int, CodeType] = {}
        self._keys: dict[int, tuple[CodeType, Key]] = {}
        self._events: dict[int, int] = {}
        self._cached: set[int] = set()
        self._fills: dict[int, frozenset[int]] = {}
        self._lookups: dict[int, dict[int, set[str]]] = {}  # line -> names of cached functions on it
        self._times: Counter[int] = Counter()
        # Imports and cache fills in progress: (code or frame, function, trace to go back to)
        self._running_once: list[tuple[CodeType | FrameType, Key | None, Trace]] = []
        self._paths: dict[str, str | None] = {}
        self._libraries: dict[str, str] = {}
        self._loaders: dict[int, tuple[weakref.ref[object], int]] = {}
        self._reading = False  # we are opening a file ourselves
        self._tool = -1

    # ---- switching on and off -------------------------------------------------------------

    def start(self) -> None:
        for tool in (3, 4, 2, 0, 5, 1):  # 3 and 4 are free for anyone, the rest have usual owners
            if monitoring.get_tool(tool) is None:
                break
        else:
            raise RuntimeError("every sys.monitoring slot is taken by another tool")
        self._tool = tool
        monitoring.use_tool_id(tool, "touched")
        monitoring.register_callback(tool, monitoring.events.PY_START, self._on_start)
        monitoring.register_callback(tool, monitoring.events.PY_RESUME, self._on_start)
        monitoring.register_callback(tool, RETURN, self._on_return)
        monitoring.register_callback(tool, LINE, self._on_line)
        self._watch_loaded_code()
        _listen(self)

    def stop(self) -> None:
        self._flush()
        _listen(None)
        monitoring.free_tool_id(self._tool)

    # ---- scopes ---------------------------------------------------------------------------

    @contextmanager
    def scope(self) -> Iterator[Trace]:
        """Record into a new trace. A fixture's trace also counts for the test it runs in."""
        self._flush()
        self._wake_all()
        outer, self._trace = self._trace, Trace()
        running, self._running_once = self._running_once, []
        try:
            yield self._trace
        finally:
            while self._running_once:  # an exception ended them
                self._end()
            self._flush()
            if outer is not self._outside:
                outer.add(self._trace)
            self._trace = outer
            self._running_once = running

    def _flush(self) -> None:
        hits, self._hits = self._hits, []
        self._trace.functions.update(self._keys[id(code)][1] for code in hits)

    # ---- functions ------------------------------------------------------------------------

    def _silence(self, code: CodeType) -> object:
        """What a callback returns to not be called again for the same place in the code."""
        self._silent[id(code)] = code
        return monitoring.DISABLE

    def _wake(self, code: CodeType) -> None:
        # Python has restart_events() for this, but it slows down all code and not only ours.
        monitoring.set_local_events(self._tool, code, 0)
        monitoring.set_local_events(self._tool, code, self._events[id(code)])

    def _wake_all(self) -> None:
        silent, self._silent = self._silent, {}
        for code in silent.values():
            self._wake(code)

    def _on_start(self, code: CodeType, _offset: int) -> object:
        self._hits.append(code)
        is_cache = id(code) in self._cached and not any(entry[0] is code for entry in self._running_once)
        if is_cache and self._still_watching(code):
            self._begin(code, self._keys[id(code)][1])
            return None
        return self._silence(code)

    def _on_line(self, code: CodeType, line: int) -> object:
        """Watch the lines around "if self._x is None: self._x = make()"."""
        frame = sys._getframe(1)
        self._trace.caches |= self._lookups.get(id(code), {}).get(line, set())
        filling = bool(self._running_once) and self._running_once[-1][0] is frame
        starts = line in self._fills.get(id(code), ())
        if starts and not filling and self._still_watching(code):
            self._begin(frame, self._keys[id(code)][1])
        elif filling and not starts:
            self._end()
        return self._silence(code)

    def _on_return(self, code: CodeType, _offset: int, _value: object) -> object:
        frame = sys._getframe(1)
        while any(entry[0] is code or entry[0] is frame for entry in self._running_once):
            self._end()
        return self._silence(code) if id(code) in self._keys else monitoring.DISABLE  # a file runs only once

    def _still_watching(self, code: CodeType) -> bool:
        self._times[id(code)] += 1
        if self._times[id(code)] <= FILLS_WATCHED:
            return True
        self._fills.pop(id(code), None)
        self._cached.discard(id(code))
        self._events[id(code)] = START | LINE if id(code) in self._lookups else START
        self._wake(code)
        return False

    def _begin(self, owner: CodeType | FrameType, key: Key | None) -> None:
        """An import or a cache fill starts. Its code runs now, but later tests rely on it too."""
        self._flush()
        self._wake_all()
        self._running_once.append((owner, key, self._trace))
        self._trace = Trace()

    def _end(self) -> None:
        self._flush()
        owner, key, outer = self._running_once.pop()
        if isinstance(owner, FrameType):
            self._wake(owner.f_code)  # the same function may fill another cache in this test
        if key:
            self.once.setdefault(key, Trace()).add(self._trace)
        else:
            self.seen.functions |= self._trace.functions
        outer.add(self._trace)
        self._trace = outer

    def _watch(self, code: CodeType, path: str) -> None:
        """Turn events on for every function in a file."""
        self._reading = True
        source = self.project.source(path)
        self._reading = False
        cached = {name for name, function in source.functions.items() if function.cached} if source else set()
        fills = source.fills if source else {}
        stack = [code]
        while stack:
            item = stack.pop()
            stack.extend(const for const in item.co_consts if isinstance(const, CodeType))
            if item.co_flags & CO_OPTIMIZED and id(item) not in self._keys:
                self._keys[id(item)] = item, (path, _function_name(item))
                events: int = START
                if item.co_qualname in cached:
                    self._cached.add(id(item))
                    events |= RETURN
                if item.co_qualname in fills:
                    self._fills[id(item)] = fills[item.co_qualname]
                    events |= RETURN | LINE
                if lookups := self._cache_lookups(item):
                    self._lookups[id(item)] = lookups
                    events |= LINE
                self._events[id(item)] = events
                monitoring.set_local_events(self._tool, item, events)

    def _cache_lookups(self, code: CodeType) -> dict[int, set[str]]:
        """The lines that mention a function with a caching decorator."""
        lines: dict[int, set[str]] = {}
        words = {*code.co_names, *(const for const in code.co_consts if isinstance(const, str))}
        if words.isdisjoint(self.project.cached_names):
            return lines
        for step in dis.get_instructions(code):
            names = self.project.cached_names.get(step.argval) if isinstance(step.argval, str) else None
            if names and step.positions and step.positions.lineno:
                lines.setdefault(step.positions.lineno, set()).update(names)
        return lines

    def _watch_loaded_code(self) -> None:
        """Cover project files that were imported before we started."""
        for item in gc.get_objects():
            if type(item) is FunctionType:
                path = self._source_path(item.__code__.co_filename)
                if path:
                    self.seen.loaded.add(path)
                    self._watch(item.__code__, path)

    # ---- imports, data files and other programs -------------------------------------------

    def _on_exec(self, code: object) -> None:
        if not isinstance(code, CodeType) or code.co_name != "<module>":
            return
        path = self._source_path(code.co_filename)
        if path is None:
            return
        self.seen.loaded.add(path)
        self._watch(code, path)
        monitoring.set_local_events(self._tool, code, RETURN)
        self._begin(code, None)
        importer = self._importer(sys._getframe(2))
        if importer is not None and importer != path:
            self.seen.edges.add((importer, path))

    def _importer(self, frame: FrameType | None) -> str | None:
        """The project file that asked for an import, "" for a library, or None for a collected test file."""
        while frame:
            filename = frame.f_code.co_filename
            path = self._source_path(filename)
            if path:
                return path
            if filename.endswith(COLLECTOR):
                return None
            if self._library(filename):
                return ""
            frame = frame.f_back
        return ""

    def _on_file(self, name: object, listing: bool) -> None:
        path = self._data_path(name, listing)
        frame: FrameType | None = sys._getframe(2)
        if path is None or self._reading or _is_import(frame):
            return
        self._trace.files.add(path)
        asker = ""
        library = []
        while frame:
            source = self._source_path(frame.f_code.co_filename)
            if source:
                asker = asker or source
                if frame.f_code.co_name == "<module>":
                    self.seen.reads.add((source, path))
                    break
            elif not asker and self._library(frame.f_code.co_filename):
                library.append(frame)
            frame = frame.f_back
        else:
            if asker and self._trace is self._outside:  # such as a hook in conftest.py
                self.seen.reads.add((asker, path))
        if library:
            self._on_library_file(library, path)

    def _on_library_file(self, frames: list[FrameType], path: str) -> None:
        """A library may keep this file in memory. If it does, later tests use the file without opening it.

        So watch the functions of the library that led here. Any test that calls one asked for a file.
        """
        opener = frames[0].f_code.co_filename
        package = self._library(opener)
        inside = os.path.dirname(os.path.dirname(opener))  # "django/template" for django/template/loaders/x.py
        area = inside if package in inside.split(os.sep) else package
        loader = 0
        for frame in frames:
            code = frame.f_code
            if area not in code.co_filename:
                continue
            if not loader and code.co_argcount and code.co_varnames[0] == "self":
                loader = self._number_of(frame.f_locals["self"])
            if id(code) not in self._keys:
                self._keys[id(code)] = code, (area, "")
                self._events[id(code)] = START
                monitoring.set_local_events(self._tool, code, START)
        self._trace.functions.add((area, ""))
        self._trace.library_reads.add((area, loader, path))
        self.library_reads[area, loader, path] += 1

    def _number_of(self, item: object) -> int:
        """A number for an object. Unlike id(), it is never used again for another object."""
        reference, number = self._loaders.get(id(item), (None, 0))
        if reference is None or reference() is not item:
            try:
                number = len(self._loaders) + 1
                self._loaders[id(item)] = weakref.ref(item), number
            except TypeError:  # not every object allows this
                return 0
        return number

    def _on_extension(self, filename: str) -> None:
        """A compiled module is not Python code, so the file that imports it depends on it as data."""
        path = self._inside(filename)
        if path:
            self.seen.reads.add((self._importer(sys._getframe(2)) or "", path))

    def _on_launch(self) -> None:
        self._trace.launches = True

    # ---- paths ----------------------------------------------------------------------------

    def _source_path(self, filename: str) -> str | None:
        """The path inside the project, or None for code that is not part of it."""
        if filename not in self._paths:
            path = self._inside(filename)
            self._paths[filename] = path if path and self.project.is_source(path) else None
        return self._paths[filename]

    def _data_path(self, name: object, listing: bool) -> str | None:
        if name is None and listing:
            name = "."
        if not isinstance(name, str | bytes | os.PathLike):
            return None  # the number of an open file
        path = self._inside(os.fsdecode(name))
        if path is None or not self.project.is_data(path):
            return None
        return path + "/" if listing else path

    def _inside(self, filename: str) -> str | None:
        if filename.startswith(("<", ":")):  # "<string>" and ":memory:" are not files
            return None
        full = os.path.join(os.path.realpath(filename), "")
        if not full.startswith(self.root):
            return None
        return full[len(self.root):-1].replace(os.sep, "/") or "."

    def _library(self, filename: str) -> str:
        """The installed package a file belongs to, or "" for Python itself and for the test tools."""
        if filename not in self._libraries:
            package = filename.partition(SITE_PACKAGES)[2].partition(os.sep)[0] or os.path.dirname(filename)
            ours = filename.startswith("<") or package in TEST_TOOLS or package.startswith(STDLIB)
            self._libraries[filename] = "" if ours else package
        return self._libraries[filename]


def _function_name(code: CodeType) -> str:
    return code.co_qualname.partition(".<locals>")[0]


def _is_import(frame: FrameType | None) -> bool:
    """Whether a file is being opened by the import system or for a traceback."""
    for _ in range(4):
        if frame is None or frame.f_code.co_name == "<module>":
            return False
        if frame.f_code.co_filename.startswith("<frozen importlib"):
            return True
        if frame.f_code.co_filename.endswith(IMPORT_SYSTEM):
            return True
        frame = frame.f_back
    return False


# An audit hook can never be removed, so one hook is shared and switched on and off.
_active: Recorder | None = None
_hooked = False


def _listen(recorder: Recorder | None) -> None:
    global _active, _hooked
    _active = recorder
    if recorder and not _hooked:
        _hooked = True
        sys.addaudithook(_audit)


def _audit(event: str, args: tuple[object, ...]) -> None:
    recorder = _active
    if recorder is None:
        return
    if event == "open":
        name, mode, flags = args
        writes = isinstance(mode, str) and any(letter in mode for letter in "wax")
        if not writes and not (mode is None and isinstance(flags, int) and flags & (os.O_WRONLY | os.O_CREAT)):
            recorder._on_file(name, listing=False)
    elif event == "sqlite3.connect":
        recorder._on_file(args[0], listing=False)
    elif event == "exec":
        recorder._on_exec(args[0])
    elif event == "import" and isinstance(args[1], str):
        recorder._on_extension(args[1])
    elif event in LIST_EVENTS:
        recorder._on_file(args[0], listing=True)
    elif event in LAUNCH_EVENTS:
        recorder._on_launch()
