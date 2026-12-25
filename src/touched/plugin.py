"""The pytest plugin: record what each test uses, then skip the tests a change cannot reach."""

from __future__ import annotations

import importlib.metadata
import json
import os
import platform
import sys
from collections import Counter
from collections.abc import Callable, Generator, Iterable
from dataclasses import astuple
from pathlib import Path

import pytest

from . import __version__
from .changes import Changes, find_live_class
from .once import caches_for_everyone, credit_caches, credit_library_files
from .project import PYTEST_SETTINGS, Project
from .record import Recorder, Result, Seen, Trace
from .source import digest
from .store import FORMAT, Store

FOLDER = ".touched"


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("touched", "run only the tests that a change can break")
    group.addoption("--touched", action="store_true", help="run only the tests your change can break")
    group.addoption("--touched-all", action="store_true", help="run every test and record what each one uses")


@pytest.hookimpl(tryfirst=True)
def pytest_load_initial_conftests(early_config: pytest.Config) -> None:
    options = early_config.known_args_namespace
    if (options.touched or options.touched_all) and not options.help:
        # Start before any project code is imported.
        early_config.pluginmanager.register(Touched(early_config), "touched-session")


class Touched:
    def __init__(self, config: pytest.Config):
        self.config = config
        self.run_all = bool(config.known_args_namespace.touched_all)
        self.prefix = _prefix(config.rootpath)  # pytest's own folder inside the repository
        self.store = Store(config.rootpath / FOLDER / f"{environment(config.rootpath)}.db")
        self.project = Project(_repository(config.rootpath), self.store.sources)
        self.before = self.store.tests()
        self.seen = self.store.seen()
        self.reasons: dict[str, str] = {}  # test -> why it runs
        self.skipped: list[str] = []
        self.collected: set[str] = set()
        self.ran: dict[str, Result] = {}
        self.finished: set[str] = set()
        self.shared: dict[int, Trace] = {}  # what module and session fixtures used
        self.recorder = Recorder(self.project)
        self.recorder.start()
        config.add_cleanup(self._stop)

    def _stop(self) -> None:
        self.recorder.stop()
        self.store.close()

    # ---- choosing tests -------------------------------------------------------------------

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_collection_modifyitems(
        self, config: pytest.Config, items: list[pytest.Item]
    ) -> Generator[None, object, object]:
        self.collected = {item.nodeid for item in items}
        result = yield
        reasons = self._reasons_for(items)
        skipped = [item for item in items if item.nodeid not in reasons]
        self.reasons = reasons
        if skipped and not self.run_all:
            self.skipped = [item.nodeid for item in skipped]
            items[:] = [item for item in items if item.nodeid in reasons]
            config.hook.pytest_deselected(items=skipped)
        return result

    def _reasons_for(self, items: list[pytest.Item]) -> dict[str, str]:
        """Why each test has to run. Tests that are left out cannot be affected."""
        live_class = find_live_class(self.project)
        changes: dict[int, Changes] = {}  # tests that last ran on the same version share the work
        reasons = {}
        for item in items:
            known = self.before.get(item.nodeid)
            if known is None:
                reasons[item.nodeid] = "new test"
                continue
            if known.snapshot not in changes:
                old, loaded = self.store.snapshot(known.snapshot), self.recorder.seen.loaded
                changes[known.snapshot] = Changes(self.project, old, self.seen, loaded, live_class)
            fixtures = set(getattr(item, "fixturenames", ()))
            why = changes[known.snapshot].reason_to_run(item.nodeid, known, fixtures, self.prefix)
            if why:
                reasons[item.nodeid] = why
        return reasons

    # ---- recording ------------------------------------------------------------------------

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_protocol(self, item: pytest.Item) -> Generator[None, object, object]:
        with self.recorder.scope() as trace:
            result = yield
        entry = self.ran.setdefault(item.nodeid, Result())
        entry.trace.add(trace)
        for fixture in _fixtures(item):
            if id(fixture) in self.shared:
                entry.trace.add(self.shared[id(fixture)])
        file = item.nodeid.partition("::")[0]
        if not file.endswith(".py") or not isinstance(item, pytest.Function):
            entry.trace.files.add(self.prefix + file)  # such as a doctest: run it when the file changes
        entry.fixtures = tuple(sorted(set(getattr(item, "fixturenames", ()))))
        self.finished.add(item.nodeid)
        return result

    @pytest.hookimpl(wrapper=True)
    def pytest_fixture_setup(self, fixturedef: pytest.FixtureDef[object]) -> Generator[None, object, object]:
        if fixturedef.scope == "function":
            return (yield)
        # Several tests share this fixture, but only the first one runs its code.
        with self.recorder.scope() as trace:
            try:
                return (yield)
            finally:
                self.shared[id(fixturedef)] = trace

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        if hasattr(report, "node"):
            return  # from a worker of pytest-xdist, which sends its own results
        entry = self.ran.setdefault(report.nodeid, Result())
        entry.seconds += report.duration
        entry.passed &= not report.failed

    # ---- saving ---------------------------------------------------------------------------

    @pytest.hookimpl(trylast=True)
    def pytest_sessionfinish(self, session: pytest.Session) -> None:
        self.ran = {name: result for name, result in self.ran.items() if name in self.finished}
        traces = [result.trace for result in self.ran.values()]
        sources = [source for path in self.recorder.seen.loaded if (source := self.project.source(path))]
        self.recorder.seen.functions |= caches_for_everyone(self.recorder.once, sources)
        credit_caches(traces, self.recorder.once)
        credit_library_files(traces, self.recorder.library_reads)
        if self._is_worker():
            session.config.workeroutput["touched"] = self._for_controller()  # type: ignore[attr-defined]
            return
        if not session.config.option.collectonly:
            self._save()
        if session.exitstatus == pytest.ExitCode.NO_TESTS_COLLECTED and self.skipped:
            session.exitstatus = pytest.ExitCode.OK

    def _save(self) -> None:
        seen = Seen()
        if not self.before.keys() <= self.ran.keys():
            seen.add(self.seen)
        seen.add(self.recorder.seen)
        seen.loaded &= self.project.files.keys()
        files = dict(self.project.files)
        data = {file for result in [*self.ran.values(), *self.before.values()] for file in result.trace.files}
        data |= {file for _, file in seen.reads} | {self.prefix + PYTEST_SETTINGS}
        files.update((path, self.project.digest(path)) for path in data)
        self.store.save(self.ran, self.skipped, filter(self._is_gone, self.before), files, seen)

    def _is_gone(self, test: str) -> bool:
        """Whether a test that used to exist was deleted or renamed."""
        file = test.partition("::")[0]
        if file.endswith(".py") and self.prefix + file not in self.project.files:
            return True
        option = self.config.option
        if test in self.collected or getattr(option, "lf", False) or any("::" in str(arg) for arg in self.config.args):
            return False
        return any(name.startswith(f"{file}::") for name in self.collected)

    # ---- pytest-xdist: the workers run the tests, and the controller saves the results ----

    def _is_worker(self) -> bool:
        return hasattr(self.config, "workerinput")

    def _for_controller(self) -> dict[str, object]:
        return {
            "ran": {name: astuple(result) for name, result in self.ran.items()},
            "seen": astuple(self.recorder.seen),
            "reasons": self.reasons, "skipped": self.skipped, "collected": self.collected,
        }

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node: object) -> None:
        data = getattr(node, "workeroutput", {}).get("touched")
        if data is None:
            return
        for name, (trace, *rest) in data["ran"].items():
            self.ran[name] = Result(Trace(*trace), *rest)
            self.finished.add(name)
        self.recorder.seen.add(Seen(*data["seen"]))
        self.reasons, self.skipped, self.collected = data["reasons"], data["skipped"], data["collected"]

    # ---- telling people -------------------------------------------------------------------

    def pytest_terminal_summary(self, terminalreporter: pytest.TerminalReporter) -> None:
        if self._is_worker():
            return
        write = terminalreporter.write_line
        terminalreporter.section("touched", sep="-")
        total = len(self.skipped) + len(self.reasons)
        saved = sum(self.before[name].seconds for name in self.skipped if name in self.before)
        if self.config.option.collectonly:
            write(f"{len(self.reasons)} of {total} tests would run.")
        elif self.run_all or not self.before:
            write(f"Recorded {len(self.ran)} tests. Next time, --touched runs only the affected ones.")
            return
        elif not self.reasons:
            write(f"Nothing you changed can break a test. Skipped all {total}, which took {saved:.1f}s last time.")
        else:
            write(f"Ran {len(self.reasons)} of {total} tests. The others took {saved:.1f}s last time.")
        self._write_reasons(write)

    def _write_reasons(self, write: Callable[[str], None]) -> None:
        reasons = Counter(self.reasons.values()).most_common()
        shown = len(reasons) if self.config.option.verbose > 0 else 5
        for why, count in reasons[:shown]:
            write(f"  {count:>5}  {why}")
        if len(reasons) > shown:
            write(f"         and {len(reasons) - shown} other reasons (-v shows them)")


# ---- helpers ------------------------------------------------------------------------------


def _fixtures(item: pytest.Item) -> Iterable[object]:
    """Every fixture a test used, including those it asked for while running."""
    request = getattr(item, "_request", None)
    yield from getattr(request, "_fixture_defs", {}).values()
    info = getattr(item, "_fixtureinfo", None)
    for definitions in getattr(info, "name2fixturedefs", {}).values():
        yield from definitions


def _repository(folder: Path) -> Path:
    """The whole repository, so that code outside pytest's folder counts too."""
    for candidate in (folder, *folder.parents):
        if (candidate / ".git").exists() or (candidate / ".hg").exists():
            return candidate
    return folder


def _prefix(rootpath: Path) -> str:
    """The path from the repository to pytest's root: "" or "packages/api/"."""
    inside = Path(os.path.realpath(rootpath)).relative_to(os.path.realpath(_repository(rootpath))).as_posix()
    return "" if inside == "." else f"{inside}/"


def environment(rootpath: Path) -> str:
    """A name for this Python and its installed packages. A change to either starts from scratch."""
    root = os.path.join(os.path.realpath(_repository(rootpath)), "")
    packages = []
    for package in importlib.metadata.distributions():
        folder = os.path.realpath(str(package.locate_file("")))
        editable = json.loads(package.read_text("direct_url.json") or "{}").get("dir_info", {}).get("editable")
        if not editable and (not folder.startswith(root) or "site-packages" in folder):
            packages.append(f"{package.name}={package.version}")
    text = "\n".join([__version__, FORMAT, sys.version, platform.platform(), *sorted(packages)])
    return f"{sys.implementation.cache_tag}-{digest(text.encode())[:8]}"
