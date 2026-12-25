"""Run the test suite of a real project and read what happened."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).parent
PROJECTS = tomllib.loads((HERE / "projects.toml").read_text())
WORK = Path(os.environ.get("PROOF_WORK", HERE / "work"))  # where the projects are cloned


@dataclass
class Run:
    """One run of pytest. With --collect-only, only "picked" and "reasons" mean something."""

    picked: list[str]
    passed: dict[str, bool]
    errors: list[str]  # files that could not be imported
    seconds: dict[str, float]
    reasons: dict[str, str]
    loaded: list[str]
    wall: float = 0.0


class Suite:
    def __init__(self, name: str):
        self.name = name
        self.config = PROJECTS[name]
        self.repository = WORK / "projects" / name
        self.folder = self.repository / self.config.get("folder", "")
        self.python = WORK / "envs" / name / "bin" / "python"
        self.timeout = 900.0

    def git(self, *args: str) -> str:
        command = ["git", *args]
        return subprocess.run(command, cwd=self.repository, check=True, capture_output=True, text=True).stdout.strip()

    def restore(self, commit: str = "") -> None:
        """Undo every edit, including files that a broken test wrote."""
        self.git("checkout", "-q", "-f", *([commit] if commit else ["--", "."]))
        self.git("clean", "-fdq", "-e", ".touched", "-e", ".testmondata*")
        if self.config.get("submodules"):
            self.git("submodule", "update", "-q", "--init")

    def run(self, *flags: str, only: list[str] | None = None) -> Run | None:
        """Run pytest, or return None if it took too long or crashed."""
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder, "outcomes.json")
            environment = {key: value for key, value in os.environ.items() if "proxy" not in key.lower()}
            environment |= {
                "OUTCOMES": str(out), "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONPATH": os.pathsep.join(filter(None, [os.environ.get("PYTHONPATH"), str(HERE.resolve())])),
            }
            command = [self.python, "-m", "pytest", "-q", "-p", "outcomes", "-p", "no:cacheprovider", *flags]
            start = time.perf_counter()
            try:
                subprocess.run(
                    [*command, *self.config.get("tests", []), *(only or [])], cwd=self.folder, env=environment,
                    timeout=self.timeout, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
            except subprocess.TimeoutExpired:
                return None
            return Run(**json.loads(out.read_text()), wall=time.perf_counter() - start) if out.exists() else None
