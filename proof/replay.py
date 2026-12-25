"""Replay real commits: would touched have run every test whose result changed?

For each commit, touched picks tests with what it recorded on the commit before. Then the whole
suite runs. Every test that newly passes or newly fails must be among the picked ones.

    python proof/replay.py flask --commits 100
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path

from suite import HERE, Suite


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("project")
    parser.add_argument("--commits", type=int, default=50)
    parser.add_argument("--out", type=Path, default=HERE / "results" / "commits")
    options = parser.parse_args()
    suite = Suite(options.project)
    branch = suite.git("rev-parse", "--abbrev-ref", "origin/HEAD")
    folder = suite.config.get("folder", ".")
    history = ["log", "--first-parent", "--format=%H", f"-{options.commits + 1}", branch, "--", f"{folder}/*.py"]
    commits = suite.git(*history).split()[::-1]
    options.out.mkdir(parents=True, exist_ok=True)
    results = options.out / f"{suite.name}.jsonl"
    if results.exists() and (lines := results.read_text().splitlines()):  # from a run that was stopped
        commits = commits[commits.index(json.loads(lines[-1])["commit"]):]
    try:
        suite.restore(commits[0])
        before = suite.run("--touched-all")
        with results.open("a") as log:
            for commit in commits[1:]:
                suite.restore(commit)
                asked = suite.run("--touched", "--collect-only")
                full = suite.run("--touched-all")
                if not before or not asked or not full or asked.errors or full.errors:
                    print(suite.name, commit[:9], "cannot be collected", flush=True)
                    before = full
                    continue
                picked = set(asked.picked) & full.passed.keys()
                changed = {t for t in full.passed.keys() & before.passed.keys() if full.passed[t] != before.passed[t]}
                missed = sorted(changed - picked)
                if missed:  # a flaky test changes without any reason
                    again = suite.run()
                    missed = [t for t in missed if again and again.passed.get(t) == full.passed[t]]
                files = suite.git("diff", "--name-only", "HEAD~1").splitlines()
                entry = {
                    "project": suite.name, "commit": commit, "title": suite.git("log", "-1", "--format=%s")[:90],
                    "python_files": sum(file.endswith(".py") for file in files),
                    "tests": len(full.passed), "new_tests": len(full.passed.keys() - before.passed.keys()),
                    "picked": len(picked), "seconds": round(sum(full.seconds.values()), 2),
                    "picked_seconds": round(sum(full.seconds[test] for test in picked), 2),
                    "question_seconds": round(asked.wall, 2), "changed": len(changed), "missed": missed,
                    "reasons": Counter(asked.reasons.values()).most_common(3),
                }
                log.write(json.dumps(entry) + "\n")
                log.flush()
                if missed:
                    print("MISSED", entry, flush=True)
                before = full
    finally:
        suite.restore(branch)


if __name__ == "__main__":
    main()
