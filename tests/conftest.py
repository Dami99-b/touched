from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

pytest_plugins = ["pytester"]


class Sandbox:
    """A small project on disk. Tests in it run in a separate pytest."""

    def __init__(self, pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch):
        self.pytester = pytester
        self.monkeypatch = monkeypatch
        self.path = pytester.path
        monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
        monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
        monkeypatch.delenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", raising=False)

    def write(self, files: dict[str, str]) -> None:
        for name, text in files.items():
            path = self.path / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(textwrap.dedent(text).lstrip("\n"))

    def write_library(self, name: str, text: str) -> None:
        """A package that is installed somewhere else, so it is not part of the project."""
        folder = self.path.parent / f"{self.path.name}-libraries"
        folder.mkdir(exist_ok=True)
        (folder / f"{name}.py").write_text(textwrap.dedent(text))
        self.monkeypatch.setenv("PYTHONPATH", str(folder))

    def edit(self, name: str, old: str, new: str) -> None:
        path = self.path / name
        text = path.read_text()
        assert old in text
        path.write_text(text.replace(old, new))

    def pytest(self, *args: str) -> pytest.RunResult:
        return self.pytester.runpytest_subprocess("-p", "no:cacheprovider", *args)

    def record(self, files: dict[str, str] | None = None, *args: str) -> None:
        """Write a project and run all its tests once."""
        self.write(files or {})
        assert self.pytest("--touched", *args).ret == 0

    def runs(self, *args: str) -> set[str]:
        """The names of the tests that touched picks now."""
        lines = self.pytest("--touched", "--collect-only", "-q", *args).outlines
        return {line.rpartition("::")[2] for line in lines if "::" in line and " " not in line.partition("[")[0]}


@pytest.fixture
def sandbox(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> Sandbox:
    return Sandbox(pytester, monkeypatch)


@pytest.fixture
def package() -> Path:
    return Path(__file__).parents[1] / "src" / "touched"
