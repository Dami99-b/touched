"""Give credit for work that one test did and other tests rely on.

The first test that needs a cached value runs the code that makes it. The next tests only read the
value, but a change to that code can break them too. The same goes for a file that a library keeps
in memory, such as a template in a web app that all the tests share.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable

from .record import Key, LibraryRead, Trace
from .source import Source


def credit_caches(traces: Iterable[Trace], once: dict[Key, Trace]) -> None:
    """Add what ran while a cache was filled to every test that uses the cache."""
    by_name: dict[str, list[Key]] = defaultdict(list)
    for key in once:
        by_name[key[1].rpartition(".")[2]].append(key)
    for trace in traces:
        # Either the test ran the code around the cache, or it looked up a function that has a decorator
        # such as @cache, which answers without calling the function.
        queue = [*(trace.functions & once.keys()), *(key for name in trace.caches for key in by_name[name])]
        done: set[Key] = set()
        while queue:
            key = queue.pop()
            if key not in done:
                done.add(key)
                trace.add(once[key])
                trace.functions.add(key)
                queue += once[key].functions & once.keys()
                queue += (key for name in once[key].caches for key in by_name[name])


def caches_for_everyone(once: dict[Key, Trace], sources: Iterable[Source]) -> set[Key]:
    """What ran to fill a cache that code hands on, as in Depends(get_settings).

    A library may then ask the cache in any test, without a line of the project that says so.
    """
    handed_on = {
        dotted.rpartition(".")[2] for source in sources for part in source.parts() for _, dotted in part.uses.passed
    }
    keys = [key for key in once if key[1].rpartition(".")[2] in handed_on]
    return {function for key in keys for function in (key, *once[key].functions)}


def credit_library_files(traces: Iterable[Trace], opened: Counter[LibraryRead]) -> None:
    """Add files that a library kept in memory to every test that may have used them."""
    loaders: dict[str, dict[int, Counter[str]]] = defaultdict(lambda: defaultdict(Counter))
    for (library, loader, file), times in opened.items():
        loaders[library][loader][file] = times
    for trace in traces:
        for library in {library for library, function in trace.functions if not function}:
            own = {loader for name, loader, _ in trace.library_reads if name == library}
            for loader, files in loaders[library].items():
                # An object that opens the same file twice does not keep it.
                keeps = loader in own and max(files.values()) == 1
                if keeps or not own:
                    trace.files |= files.keys()
        trace.functions = {key for key in trace.functions if key[1]}  # the library itself is not part of the project
