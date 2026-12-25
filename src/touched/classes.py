"""Which classes of a project belong together, read from the code without importing it."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable

from .project import ImportGraph
from .record import Key
from .source import Definition, Source, is_plain_base


class Classes:
    def __init__(self, graph: ImportGraph, sources: Iterable[tuple[str, Source]]):
        self.graph = graph
        self.found: dict[Key, list[Definition]] = defaultdict(list)  # (file, "Client") -> its first line
        self._imports: dict[Key, list[Definition]] = defaultdict(list)
        for path, source in sources:
            for definition in source.definitions:
                if definition.kind == "class":
                    self.found[path, definition.binds[0]].append(definition)
                elif definition.kind == "import":
                    self._imports[path, definition.binds[0]].append(definition)
        self._subclasses: dict[Key, set[Key]] = defaultdict(set)
        for key in self.found:
            for base in self.bases(key):
                self._subclasses[base].add(key)
        self._below: dict[Key, set[Key]] = {}

    def bases(self, key: Key) -> set[Key]:
        """The bases that are part of the project."""
        return {base for d in self.found.get(key, ()) for name in d.bases for base in self.resolve(key, name)}

    def resolve(self, inside: Key, name: str, visited: frozenset[Key] = frozenset()) -> set[Key]:
        """Find the class behind a name such as "fields.Field", through imports if needed."""
        path, scope = inside
        while scope:  # a class next to this one, or next to the class around it
            scope = scope.rpartition(".")[0]
            if (path, f"{scope}.{name}" if scope else name) in self.found:
                return {(path, f"{scope}.{name}" if scope else name)}
        first, _, rest = name.partition(".")
        if (path, first) in visited:
            return set()
        visited |= {(path, first)}
        classes: set[Key] = set()
        for definition in self._imports.get((path, first), ()):
            for dots, dotted in definition.uses.imported | definition.uses.chains:
                for target, left in self.graph.targets(path, dots, f"{dotted}.{rest}" if rest else dotted):
                    if left:
                        classes |= self.resolve((target, "x"), left, visited)
        return classes

    def below(self, key: Key) -> set[Key]:
        """The class itself and everything that inherits from it."""
        if key not in self._below:
            found, queue = {key}, [key]
            while queue:
                new = self._subclasses.get(queue.pop(), set()) - found
                found |= new
                queue += new
            self._below[key] = found
        return self._below[key]

    def related(self, one: Key, other: Key) -> bool:
        """Whether "self" in a method of one class can be an object that has the other class too."""
        return not self.below(one).isdisjoint(self.below(other))

    def has_foreign_base(self, key: Key, visited: frozenset[Key] = frozenset()) -> bool:
        """Whether code outside the project may use the methods of this class by name."""
        if key in visited:
            return False
        visited |= {key}
        for definition in self.found.get(key, ()):
            for name in definition.bases:
                if not is_plain_base(name):
                    known = self.resolve(key, name)
                    if not known or any(d.whole for k in known for d in self.found[k]):
                        return True
                    if any(self.has_foreign_base(k, visited) for k in known):
                        return True
        return False
