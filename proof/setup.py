"""Clone the projects and install what their tests need. This needs git and uv.

    python proof/setup.py flask rich
"""

from __future__ import annotations

import subprocess
import sys

from suite import HERE, PROJECTS, Suite


def main(names: list[str]) -> None:
    for name in names or PROJECTS:
        suite = Suite(name)
        if not suite.repository.exists():
            url = suite.config["url"]
            subprocess.run(["git", "clone", "-q", "--recurse-submodules", url, suite.repository], check=True)
        if not suite.python.exists():
            subprocess.run(["uv", "venv", "-q", "-p", "3.13", suite.python.parents[1]], check=True)
            packages = ["pytest", "pytest-testmon", "-e", HERE.parent.resolve(), *suite.config["install"]]
            subprocess.run(["uv", "pip", "install", "-q", "-p", suite.python, *packages], cwd=suite.folder, check=True)
        run = suite.run()
        print(name, f"{sum(run.passed.values())} tests pass in {run.wall:.1f}s" if run else "does not run", flush=True)


if __name__ == "__main__":
    main(sys.argv[1:])
