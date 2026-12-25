"""Keeps the results between runs in one small SQLite file."""

from __future__ import annotations

import json
import sqlite3
import zlib
from collections.abc import Iterable, Iterator, MutableMapping
from dataclasses import astuple
from pathlib import Path
from typing import Any

from .record import Key, Result, Seen, Trace
from .source import Source, digest, dump, load

# What is saved depends on how files are read, so any change to that code starts from scratch.
PARSER = ("caches.py", "lookups.py", "once.py", "record.py", "source.py", "store.py")
FORMAT = digest(b"".join(Path(__file__).with_name(name).read_bytes() for name in PARSER))

SCHEMA = """
create table if not exists meta (key text primary key, value text);
create table if not exists sources (digest text primary key, data blob);
create table if not exists snapshots (id integer primary key, digest text unique, files blob);
create table if not exists functions (id integer primary key, path text, name text, unique (path, name));
create table if not exists traces (
    id integer primary key, digest text unique, functions blob, files text, launches int
);
create table if not exists tests (
    id text primary key, snapshot int, trace int, passed int, seconds real, fixtures text
) without rowid;
"""


class Store:
    def __init__(self, path: str | Path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=30)
        self.db.executescript(SCHEMA)
        self.sources = SavedSources(self.db)
        self._keys: dict[int, Key] = {i: (p, n) for i, p, n in self.db.execute("select id, path, name from functions")}
        self._numbers = {key: number for number, key in self._keys.items()}

    def close(self) -> None:
        self.db.close()

    # ---- reading --------------------------------------------------------------------------

    def tests(self) -> dict[str, Result]:
        rows = self.db.execute("select id, functions, files, launches from traces")
        traces = {
            number: Trace({self._keys[i] for i in _unpack(functions)}, set(json.loads(files)), bool(launches))
            for number, functions, files, launches in rows
        }
        return {
            name: Result(traces[trace], bool(passed), seconds, tuple(json.loads(fixtures)), snapshot)
            for name, snapshot, trace, passed, seconds, fixtures in self.db.execute(
                "select id, snapshot, trace, passed, seconds, fixtures from tests"
            )
        }

    def snapshot(self, number: int) -> dict[str, str]:
        """The digest of every file at the time of a run."""
        row = self.db.execute("select files from snapshots where id = ?", (number,)).fetchone()
        return dict(_unpack(row[0])) if row else {}

    def seen(self) -> Seen:
        row = self.db.execute("select value from meta where key = 'seen'").fetchone()
        if row is None:
            return Seen()
        functions, edges, reads, loaded = json.loads(row[0])
        return Seen(_pairs(functions), _pairs(edges), _pairs(reads), set(loaded))

    # ---- writing --------------------------------------------------------------------------

    def save(
        self, ran: dict[str, Result], still_valid: Iterable[str], gone: Iterable[str], files: dict[str, str], seen: Seen
    ) -> None:
        self.sources.write(files.values())
        with self.db:
            snapshot = self._save_snapshot(files)
            everything = json.dumps(astuple(seen), default=sorted)
            self.db.execute("insert or replace into meta values ('seen', ?)", (everything,))
            self.db.executemany("delete from tests where id = ?", [(name,) for name in gone])
            self.db.executemany(
                "update tests set snapshot = ? where id = ?", [(snapshot, name) for name in still_valid]
            )
            self.db.executemany("insert or replace into tests values (?, ?, ?, ?, ?, ?)", [
                (name, snapshot, self._save_trace(r.trace), int(r.passed), r.seconds, json.dumps(r.fixtures))
                for name, r in ran.items()
            ])
            self._clean_up()

    def _save_snapshot(self, files: dict[str, str]) -> int:
        blob = _pack(sorted(files.items()))
        self.db.execute("insert or ignore into snapshots (digest, files) values (?, ?)", (digest(blob), blob))
        return self._number("snapshots", digest(blob))

    def _save_trace(self, trace: Trace) -> int:
        """Many tests run exactly the same functions, so they share one row."""
        functions = _pack(sorted(self._function_number(key) for key in trace.functions))
        files = json.dumps(sorted(trace.files))
        key = digest(functions + files.encode() + bytes([trace.launches]))
        self.db.execute(
            "insert or ignore into traces (digest, functions, files, launches) values (?, ?, ?, ?)",
            (key, functions, files, int(trace.launches)),
        )
        return self._number("traces", key)

    def _number(self, table: str, key: str) -> int:
        return int(self.db.execute(f"select id from {table} where digest = ?", (key,)).fetchone()[0])

    def _function_number(self, key: Key) -> int:
        if key not in self._numbers:
            number = self.db.execute("insert into functions (path, name) values (?, ?)", key).lastrowid
            assert number is not None
            self._numbers[key] = number
            self._keys[number] = key
        return self._numbers[key]

    def _clean_up(self) -> None:
        self.db.execute("delete from traces where id not in (select trace from tests)")
        self.db.execute("delete from snapshots where id not in (select snapshot from tests)")
        used = {d for (files,) in self.db.execute("select files from snapshots") for _, d in _unpack(files)}
        unused = [(d,) for (d,) in self.db.execute("select digest from sources").fetchall() if d not in used]
        self.db.executemany("delete from sources where digest = ?", unused)


class SavedSources(MutableMapping[str, Source]):
    """Parsed files by digest. They are read from the database only when they are needed."""

    def __init__(self, db: sqlite3.Connection):
        self.db = db
        self.saved = {key for (key,) in db.execute("select digest from sources")}
        self.open: dict[str, Source] = {}

    def __getitem__(self, key: str) -> Source:
        if key not in self.open:
            row = self.db.execute("select data from sources where digest = ?", (key,)).fetchone()
            if row is None:
                raise KeyError(key)
            self.open[key] = load(zlib.decompress(row[0]).decode())
        return self.open[key]

    def __contains__(self, key: object) -> bool:
        return key in self.open or key in self.saved

    def __setitem__(self, key: str, source: Source) -> None:
        self.open[key] = source

    def __delitem__(self, key: str) -> None:
        del self.open[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self.saved | self.open.keys())

    def __len__(self) -> int:
        return len(self.saved | self.open.keys())

    def write(self, keys: Iterable[str]) -> None:
        new = [key for key in keys if key in self.open and key not in self.saved]
        rows = [(key, zlib.compress(dump(self.open[key]).encode(), 3)) for key in new]
        with self.db:
            self.db.executemany("insert or ignore into sources values (?, ?)", rows)


def _pairs(rows: list[list[str]]) -> set[tuple[str, str]]:
    return {(first, second) for first, second in rows}


def _pack(data: object) -> bytes:
    return zlib.compress(json.dumps(data, separators=(",", ":")).encode(), 3)


def _unpack(blob: bytes) -> Any:
    return json.loads(zlib.decompress(blob))
