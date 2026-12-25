"""Splitting a file into functions and definitions."""

from __future__ import annotations

import textwrap

import pytest

from touched.lookups import HERE
from touched.source import Definition, Source, dump, load, parse


def read(text: str) -> Source:
    return parse(textwrap.dedent(text).encode())


def definition(source: Source, name: str) -> Definition:
    return next(d for d in source.definitions if name in d.binds)


@pytest.mark.parametrize(("before", "after"), [
    ("def f(a): return a", "# hi\n\ndef f(a):\n    return a  # same"),
    ("def f(a): return a", 'def f(a):\n    """New docstring."""\n    return a'),
    ("def f(a): return a + 1", "def f(a): return (a + 1)"),
    ("def f(a): return {'x', 'y', 'z'} & a", "\n\ndef f(a): return {'x', 'y', 'z'} & a"),
])
def test_the_same_function(before, after):
    assert read(before).functions["f"].body == read(after).functions["f"].body


@pytest.mark.parametrize(("before", "after"), [
    ("def f(a): return a", "def f(a): return -a"),
    ("def f(a): return a", "def f(a, b): return a"),
    ("def f(a): return lambda: a", "def f(a): return lambda: -a"),
    ("def f(a): yield a", "async def f(a): yield a"),
])
def test_another_function(before, after):
    one, two = read(before), read(after)
    assert one.functions["f"].body != two.functions["f"].body or one.definitions != two.definitions


def test_functions_are_found_wherever_they_are():
    source = read("""
        class Client:
            def send(self):
                def inner(): pass
            class Options:
                def check(self): pass
        if True:
            def late(): pass
        def generic[T](x: T) -> T: return x
        limit = lambda: 3
    """)
    assert set(source.functions) == {"Client.send", "Client.Options.check", "late", "generic"}


def test_a_property_and_its_setter_count_as_one():
    text = """
        class Client:
            @property
            def port(self): return self._port
            @port.setter
            def port(self, value): self._port = {}
    """
    one, two = read(text.format("value")), read(text.format("int(value)"))
    assert list(one.functions) == ["Client.port"]
    assert one.functions["Client.port"].body != two.functions["Client.port"].body


def test_names_that_a_function_uses():
    uses = read("""
        import os.path
        from . import settings
        from .models import User as Person
        class Client:
            def send(self, data, *, timeout=None):
                print(LIMIT, os.path.join(data.name), settings.DEBUG)
                self.retry(timeout)
                register(Person, key="blue")
                return getattr(self, "do_" + data.kind)
    """).functions["Client.send"].uses
    assert uses.globals >= {"print", "LIMIT", "os", "settings", "Person"}
    assert "data" not in uses.globals  # a local variable
    assert uses.own == {"retry"}
    assert uses.attributes >= {"name", "DEBUG", "kind"}
    assert uses.keywords == {"key"}
    assert uses.words >= {"blue", "do_"}
    assert uses.chains >= {(0, "os.path.join"), (1, "settings.DEBUG"), (1, "models.User")}
    assert (1, "models.User") in uses.passed
    assert (HERE, "timeout") not in uses.passed
    assert uses.dynamic


def test_classes_that_are_handed_on():
    uses = read("""
        class Config: pass
        def create(app):
            if isinstance(app, Config): raise Config.Error
            app.use(Config)
            return Config(), "app.settings:Test", "a normal sentence"
    """).functions["create"].uses
    assert uses.passed == {(HERE, "Config"), (0, "app.settings.Test")}
    assert uses.words == {"app.settings.Test"}


def test_definitions():
    source = read('''
        """About this file."""
        from .a import b, c as d
        LIMIT: int = 3
        ROUTES = {}
        T = TypeVar("T")
        class Client(json.JSONEncoder, metaclass=Meta):
            retries = 3
        @app.route("/")
        def index(size=LIMIT): "Home."
        @register
        def other(): pass
        for n in range(3): ROUTES[n] = n
    ''')
    kinds = {name: d.kind for d in source.definitions for name in d.binds}
    assert kinds == {
        "__doc__": "hint", "b": "import", "d": "import", "__annotations__": "hint", "LIMIT": "constant",
        "T": "type", "Client": "class", "Client.retries": "constant", "index": "function", "index.__doc__": "hint",
        "other": "function", "n": "code", "ROUTES": "code",
    }
    assert definition(source, "Client").bases == ("json.JSONEncoder", "Meta")
    assert definition(source, "index").acts == {"app"}
    assert definition(source, "index").uses.globals >= {"LIMIT", "app"}
    assert definition(source, "other").acts == {"register()"}
    assert definition(source, "n").acts >= {"ROUTES", "range"}


def test_code_that_does_not_run_on_import():
    source = read("""
        if TYPE_CHECKING:
            from a import A
        else:
            A = object
        if __name__ == "__main__":
            main()
        try:
            import fast
        except ImportError:
            fast = None
    """)
    assert [(d.kind, d.binds) for d in source.definitions] == [
        ("value", ("A",)), ("import", ("fast",)), ("constant", ("fast",)),
    ]


def test_the_condition_around_a_definition_counts():
    one, two = read("if A:\n    x = 1"), read("if B:\n    x = 1")
    assert one.definitions[0].text != two.definitions[0].text
    assert one.definitions[0].uses.globals == {"A"}


def test_saving_and_loading():
    source = read("""
        import os
        from . import a
        class B(a.C):
            x = 1
            @cached_property
            def f(self):
                if self._y is None: self._y = make()
                return self._y, os.sep, a.d
    """)
    assert source.functions["B.f"].cached
    assert source.fills
    assert load(dump(source)) == source


def test_code_that_is_not_python():
    with pytest.raises(SyntaxError):
        read("def f(:")
