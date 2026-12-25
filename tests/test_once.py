"""Giving credit for work that one test did and others rely on."""

from __future__ import annotations

from collections import Counter

from touched.once import credit_caches, credit_library_files
from touched.record import Trace


def test_a_cache_inside_a_cache():
    use, outer, inner, deep = (("a.py", name) for name in ("use", "outer", "inner", "deep"))
    once = {outer: Trace({inner}, caches={"inner"}), inner: Trace({deep})}
    first, later = Trace({use, outer, inner, deep}, caches={"outer", "inner"}), Trace({use}, caches={"outer"})
    other = Trace({use, deep})
    credit_caches([first, later, other], once)
    assert later == first
    assert other == Trace({use, deep})


def reads(*files: str, loader: int = 1) -> Trace:
    return Trace({("jinja2", "")}, set(files), library_reads={("jinja2", loader, file) for file in files})


def credit(*traces: Trace) -> list[set[str]]:
    credit_library_files(traces, Counter(read for trace in traces for read in trace.library_reads))
    assert not any(("jinja2", "") in trace.functions for trace in traces)
    return [trace.files for trace in traces]


def test_a_library_that_keeps_templates_in_memory():
    """The second page does not open base.html again, but it needs it. The third one opens nothing."""
    everything = {"index.html", "base.html", "page.html"}
    plain = Trace({("views.py", "plain")})
    assert credit(reads("index.html", "base.html"), reads("page.html"), reads(), plain) == [
        everything, everything, everything, set(),
    ]


def test_a_library_that_opens_files_every_time():
    assert credit(reads("index.html", "base.html"), reads("page.html", "base.html")) == [
        {"index.html", "base.html"}, {"page.html", "base.html"},
    ]


def test_a_new_app_for_every_test():
    assert credit(reads("index.html", loader=1), reads("page.html", loader=2)) == [{"index.html"}, {"page.html"}]
