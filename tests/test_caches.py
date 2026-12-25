"""Finding code that keeps a value for later calls."""

from __future__ import annotations

import ast
import textwrap

import pytest

from touched.caches import fills


def lines(text: str) -> set[int]:
    return {line for _, found in fills(ast.parse(textwrap.dedent(text)).body) for line in found}


@pytest.mark.parametrize("text", [
    """\
    def config():
        global _config
        if _config is None:
            _config = make()  # line 4
        return _config
    """,
    """\
    class A:
        def b(self):
            if not hasattr(self, "_c"):
                object.__setattr__(self, "_c", make())  # line 4
            return self._c
    """,
    """\
    def find(key):
        try: return _seen[key]
        except KeyError:
            _seen[key] = make(key)  # line 4
        return _seen[key]
    """,
    """\
    def find(key):
        if key in _seen:
            return _seen[key]
        value = _seen[key] = make(key); return value  # line 4
    """,
])
def test_a_cache(text):
    assert lines(text) == {4}


@pytest.mark.parametrize("text", [
    """\
    def default(x=None):
        if x is None:
            x = make()
        return x
    """,
    """\
    def count(self):
        self.total = 0
        return self.total
    """,
    """\
    def remember(self, x):
        if x:
            self.last = x
    """,
    """\
    def collect(items):
        found = []
        for item in items:
            if item: found.append(item)
        return found
    """,
])
def test_not_a_cache(text):
    assert lines(text) == set()
