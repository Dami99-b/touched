"""Print what the results say, as Markdown for the README.

    python proof/report.py
"""

from __future__ import annotations

import json
from collections.abc import Callable
from statistics import median
from typing import Any

from suite import HERE

Entry = dict[str, Any]


def read(kind: str) -> dict[str, list[Entry]]:
    files = sorted((HERE / "results" / kind).glob("*.jsonl"))
    return {file.stem: [json.loads(line) for line in file.read_text().splitlines()] for file in files}


def percent(value: float) -> str:
    return f"{100 * value:.1f}%" if 0 < value < 0.095 else f"{100 * value:.0f}%"


def count(projects: dict[str, list[Entry]]) -> str:
    return f"{len(projects)} open source project{'s' if len(projects) != 1 else ''}"


def table(
    head: list[str], projects: dict[str, list[Entry]], row: Callable[[list[Entry]], list[str]]
) -> dict[str, Any]:
    everything = [entry for entries in projects.values() for entry in entries]
    return {
        "head": head, "rows": [[name, *row(entries)] for name, entries in projects.items()],
        "foot": ["Together", *row(everything)] if len(projects) > 1 else None,
    }


def bugs() -> dict[str, Any]:
    projects = {name: [e for e in entries if "broken" in e] for name, entries in read("bugs").items()}
    everything = [entry for entries in projects.values() for entry in entries]
    caught = [entry for entry in everything if entry["broken"]]
    compared = [entry for entry in caught if "testmon" in entry]

    def complete(entries: list[Entry], tool: str) -> int:
        return sum(not entry[f"{tool}_missed"] for entry in entries)

    def row(entries: list[Entry]) -> list[str]:
        found = [entry for entry in entries if entry["broken"]]
        return [
            str(len(entries)), str(len(found)), str(complete(found, "touched")), str(complete(found, "testmon")),
            percent(median(entry["touched"] / entry["tests"] for entry in entries)),
            percent(median(entry["testmon"] / entry["tests"] for entry in entries)),
        ]

    head = ["Project", "Planted", "Break a test", "touched", "testmon", "touched", "testmon"]
    groups = [["", 1], ["Bugs", 2], ["Every broken test ran", 2], ["Tests run (median)", 2]]
    return table(head, projects, row) | {"groups": groups, "text": (
        f"{len(everything):,} random bugs were planted in {count(projects)}, one at a time: a "
        f"flipped comparison, a changed constant, a removed import. After each one, touched picked its tests, and "
        f"then the whole suite ran to see what really breaks. {len(caught):,} of the bugs break at least one test. "
        f"For {complete(caught, 'touched'):,} of those, touched had picked every test that breaks. "
        f"pytest-testmon, the best known tool of this kind, did so for {complete(compared, 'testmon'):,}."
    )}


def commits() -> dict[str, Any]:
    projects = read("commits")
    everything = [entry for entries in projects.values() for entry in entries]
    changed, missed = sum(e["changed"] for e in everything), sum(len(e["missed"]) for e in everything)

    def row(entries: list[Entry]) -> list[str]:
        whole = sum(entry["seconds"] for entry in entries)
        return [
            str(len(entries)), f"{entries[-1]['tests']:,}" if len({e["project"] for e in entries}) == 1 else "",
            percent(median(entry["picked"] / entry["tests"] for entry in entries)),
            percent(1 - sum(entry["picked_seconds"] for entry in entries) / whole),
            str(sum(entry["changed"] for entry in entries)), str(sum(len(entry["missed"]) for entry in entries)),
        ]

    head = ["Project", "Commits", "Tests", "Tests run (median)", "Test time saved", "Results that changed", "Missed"]
    half = percent(median(entry["picked"] / entry["tests"] for entry in everything))
    return table(head, projects, row) | {"text": (
        f"Then {len(everything):,} real commits from the history of {count(projects)} were replayed, one after "
        f"the other. For half of them, touched ran {half} of the tests or less. The result of {changed:,} "
        f"tests changed along the way, and touched missed {missed or 'none'} of those."
    )}


def markdown(data: dict[str, Any]) -> str:
    head = list(data["head"])
    names = [name for name, columns in data.get("groups", []) for _ in range(columns)]
    for column, name in enumerate(names):
        head[column] = f"{name}: {head[column]}" if name else head[column]
    rows = [head, ["---", *["---:"] * (len(head) - 1)], *data["rows"]]
    if data["foot"]:
        rows.append([f"**{cell}**" if cell else "" for cell in data["foot"]])
    return data["text"] + "\n\n" + "\n".join(f"| {' | '.join(row)} |" for row in rows)


def main() -> None:
    sections = [section() for kind, section in (("bugs", bugs), ("commits", commits)) if read(kind)]
    print(*map(markdown, sections), sep="\n\n")


if __name__ == "__main__":
    main()
