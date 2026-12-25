"""Change one thing in a small project and check which tests touched picks."""

from __future__ import annotations

# ---- functions ----------------------------------------------------------------------------


def test_only_tests_that_ran_the_changed_function(sandbox):
    sandbox.record({
        "shop.py": """
            def price(n): return n * 2
            def tax(n): return n + 1
        """,
        "test_shop.py": """
            import shop
            def test_price(): assert shop.price(1) == 2
            def test_tax(): assert shop.tax(1) == 2
        """,
    })
    assert sandbox.runs() == set()
    sandbox.edit("shop.py", "n * 2", "n * 3")
    assert sandbox.runs() == {"test_price"}


def test_comments_docstrings_and_formatting_do_not_count(sandbox):
    sandbox.record({
        "shop.py": '''
            def price(n):
                """How much."""
                return n * 2
        ''',
        "test_shop.py": """
            import shop
            def test_price(): assert shop.price(1) == 2
        """,
    })
    sandbox.write({"shop.py": '''
        # Prices.


        def price(n):
            """How much it costs."""

            return (n * 2)  # doubled
    '''})
    assert sandbox.runs() == set()


def test_a_new_test_and_a_changed_test_run(sandbox):
    sandbox.record({"test_a.py": "def test_one(): assert int(1)\ndef test_two(): assert int(2)\n"})
    sandbox.edit("test_a.py", "assert int(2)", "assert int(3)\ndef test_three(): pass")
    assert sandbox.runs() == {"test_two", "test_three"}


def test_code_in_a_thread_or_a_generator_counts(sandbox):
    sandbox.record({
        "work.py": """
            def job(out): out.append(1)
            def numbers(): yield 1
        """,
        "test_work.py": """
            import threading, work
            def test_thread():
                out = []
                thread = threading.Thread(target=work.job, args=[out])
                thread.start(); thread.join()
                assert out == [1]
            def test_generator(): assert list(work.numbers()) == [1]
            def test_nothing(): pass
        """,
    })
    sandbox.edit("work.py", "append(1)", "append(2)")
    sandbox.edit("work.py", "yield 1", "yield 2")
    assert sandbox.runs() == {"test_thread", "test_generator"}


# ---- names --------------------------------------------------------------------------------


def test_a_constant_is_followed_through_files_and_other_constants(sandbox):
    sandbox.record({
        "settings.py": "MINUTES = 2\nRETRIES = 3\n",
        "limits.py": "import settings\nSECONDS = settings.MINUTES * 60\n",
        "client.py": """
            from limits import SECONDS
            from settings import RETRIES
            def wait(): return SECONDS
            def retry(): return RETRIES
        """,
        "test_client.py": """
            import client
            def test_wait(): assert client.wait()
            def test_retry(): assert client.retry()
        """,
    })
    sandbox.edit("settings.py", "MINUTES = 2", "MINUTES = 5")
    assert sandbox.runs() == {"test_wait"}


def test_a_class_attribute_and_a_default_argument(sandbox):
    sandbox.record({
        "client.py": """
            class Client:
                retries = 3
                name = "c"
                def send(self): return self.retries
                def title(self): return self.name
            def connect(port=80): return port
        """,
        "test_client.py": """
            from client import Client, connect
            def test_send(): assert Client().send()
            def test_title(): assert Client().title()
            def test_connect(): assert connect()
        """,
    })
    sandbox.edit("client.py", "retries = 3", "retries = 4")
    assert sandbox.runs() == {"test_send"}
    sandbox.edit("client.py", "retries = 4", "retries = 3")
    sandbox.edit("client.py", "port=80", "port=81")
    assert sandbox.runs() == {"test_connect"}


def test_a_method_that_starts_to_override_its_parent(sandbox):
    sandbox.record({
        "shapes.py": """
            class Shape:
                def area(self): return 1
                def describe(self): return self.area()
            class Square(Shape): pass
            class Circle(Shape): pass
        """,
        "test_shapes.py": """
            import shapes
            def test_square(): assert shapes.Square().describe() == 1
            def test_other(): assert shapes.Shape
        """,
    })
    sandbox.edit("shapes.py", "class Square(Shape): pass", "class Square(Shape):\n    def area(self): return 2")
    assert sandbox.runs() == {"test_square"}


def test_a_name_put_together_while_running(sandbox):
    sandbox.record({
        "shell.py": """
            class Shell:
                def do_quit(self): return "bye"
                def run(self, command):
                    return getattr(self, "do_" + command, lambda: "unknown")()
        """,
        "test_shell.py": """
            from shell import Shell
            def test_unknown(): assert Shell().run("help") == "unknown"
            def test_nothing(): pass
        """,
    })
    sandbox.edit("shell.py", "class Shell:", "class Shell:\n    def do_help(self): return 'help'")
    assert sandbox.runs() == {"test_unknown"}


def test_names_in_strings(sandbox):
    sandbox.record({
        "limits.py": "TIMEOUT = 3\nRETRIES = 4\n",
        "test_limits.py": """
            import limits
            from unittest import mock
            SIZE = 5
            def test_patch(monkeypatch): monkeypatch.setattr(limits, "TIMEOUT", 1)
            def test_mock():
                with mock.patch("limits.RETRIES", 1): pass
            def test_globals(): assert globals()["SIZE"]
            def test_plain(): assert {"SIZE": 1, "TIMEOUT": 2, "RETRIES": 3}
        """,
    })
    sandbox.edit("limits.py", "TIMEOUT", "TIMEOUTS")
    assert sandbox.runs() == {"test_patch"}
    sandbox.edit("limits.py", "TIMEOUTS", "TIMEOUT")
    sandbox.edit("limits.py", "RETRIES", "TRIES")
    assert sandbox.runs() == {"test_mock"}
    sandbox.edit("limits.py", "TRIES", "RETRIES")
    sandbox.edit("test_limits.py", "SIZE = 5", "SIZE = 6")
    assert sandbox.runs() == {"test_globals"}


def test_a_list_of_names(sandbox):
    sandbox.record({
        "models.py": """
            class User:
                name = "ada"
                age = 36
        """,
        "show.py": """
            FIELDS = ["name", "age"]
            def last(): return "age"
            def show(item): return [getattr(item, field) for field in FIELDS]
            def show_last(item): return getattr(item, last())
            def title(): return last(), "age" in FIELDS
        """,
        "test_show.py": """
            import models, show
            def test_show(): assert show.show(models.User())
            def test_show_last(): assert show.show_last(models.User())
            def test_title(): assert show.title()
        """,
    })
    sandbox.edit("models.py", "36", "37")
    assert sandbox.runs() == {"test_show", "test_show_last"}


def test_settings_read_by_a_library(sandbox):
    """No code mentions DEBUG: a library goes through the class with dir()."""
    sandbox.record({
        "config.py": """
            class Config:
                DEBUG = False
            class TestConfig(Config):
                NAME = "test"
        """,
        "app.py": """
            import pprint
            from config import TestConfig
            def load(source): return {n: getattr(source, n) for n in dir(source) if n.isupper()}
            def create(): return load(TestConfig)
            def version(): return 1
        """,
        "test_app.py": """
            import app
            def test_create(): assert app.create()
            def test_version(): assert app.version()
        """,
    })
    sandbox.edit("config.py", "DEBUG = False", "DEBUG = True")
    assert sandbox.runs() == {"test_create"}


def test_a_settings_module_that_is_handed_on(sandbox):
    sandbox.record({
        "settings.py": "DEBUG = False\n",
        "app.py": """
            import settings
            def create(): return {n: getattr(settings, n) for n in vars(settings) if n.isupper()}
            def version(): return 1
        """,
        "test_app.py": """
            import app
            def test_create(): assert app.create()
            def test_version(): assert app.version()
        """,
    })
    sandbox.edit("settings.py", "DEBUG = False", "DEBUG = True")
    assert sandbox.runs() == {"test_create"}


# ---- imports ------------------------------------------------------------------------------


APP = {
    "app/__init__.py": """
        from .core import app
        from . import views
    """,
    "app/core.py": """
        class App:
            def __init__(self): self.routes = {}
            def route(self, path):
                def add(view):
                    self.routes[path] = view
                    return view
                return add
            def get(self, path): return self.routes[path]() if path in self.routes else 404
        app = App()
    """,
    "app/views.py": """
        from .core import app
        @app.route("/")
        def index(): return "home"
        @app.route("/about")
        def about(): return "about"
    """,
    "app/extra.py": """
        from .core import app
        @app.route("/extra")
        def extra(): return "extra"
    """,
    "tools.py": "def add(a, b): return a + b\n",
    "test_app.py": """
        from app import app
        def test_index(): assert app.get("/") == "home"
        def test_missing(): assert app.get("/extra") == 404
    """,
    "test_tools.py": """
        import tools
        def test_add(): assert tools.add(1, 2) == 3
    """,
}


def test_a_route_that_moves(sandbox):
    sandbox.record(APP)
    sandbox.edit("app/views.py", '"/about"', '"/extra"')
    assert sandbox.runs() == {"test_index", "test_missing"}


def test_the_body_of_a_route(sandbox):
    sandbox.record(APP)
    sandbox.edit("app/views.py", 'return "about"', 'return "us"')
    assert sandbox.runs() == set()
    sandbox.edit("app/views.py", 'return "home"', 'return "hi"')
    assert sandbox.runs() == {"test_index"}


def test_importing_a_file_that_nothing_imported_before(sandbox):
    sandbox.record(APP)
    sandbox.edit("app/__init__.py", "import views", "import views, extra")
    assert sandbox.runs() == {"test_index", "test_missing"}


def test_a_file_that_is_imported_late(sandbox):
    """Only a test can tell whether the new version of late.py still imports."""
    sandbox.record({
        "late.py": "import json\ndef dump(): return json.dumps(1)\n",
        "app.py": """
            def show():
                from late import dump
                return dump()
            def version(): return 1
        """,
        "test_app.py": """
            import app
            def test_show(): assert app.show()
            def test_version(): assert app.version()
        """,
    })
    sandbox.edit("late.py", "import json", "import json, os")
    assert sandbox.runs() == {"test_show"}


def test_no_longer_importing_a_file(sandbox):
    sandbox.record(APP)
    sandbox.edit("app/__init__.py", "from . import views\n", "")
    assert sandbox.runs() == {"test_index", "test_missing"}


def test_a_function_called_on_import(sandbox):
    sandbox.record({
        "table.py": """
            def make(n): return [n] * 3
            TABLE = make(1)
            def total(): return sum(TABLE)
            def one(): return 1
        """,
        "test_table.py": """
            import table
            def test_total(): assert table.total()
            def test_one(): assert table.one()
        """,
    })
    sandbox.edit("table.py", "[n] * 3", "[n] * 4")
    assert sandbox.runs() == {"test_total"}


def test_a_file_that_is_removed_or_broken(sandbox):
    sandbox.record(APP)
    (sandbox.path / "app/views.py").write_text("def index(:\n")
    result = sandbox.pytest("--touched")
    assert result.ret == 2
    result.stdout.fnmatch_lines(["*SyntaxError*"])
    sandbox.write({"app/views.py": APP["app/views.py"]})
    assert sandbox.runs() == set()
    (sandbox.path / "tools.py").unlink()
    assert sandbox.pytest("--touched").ret == 2


# ---- work that runs once ------------------------------------------------------------------


def test_every_kind_of_cache(sandbox):
    """The first test fills the cache, but the second one depends on it too."""
    sandbox.record({
        "caches.py": """
            from functools import cached_property, lru_cache
            _config = None
            def read(): return {"a": 1}
            def config():
                global _config
                if _config is None:
                    _config = read()
                return _config
            def slow(): return 2
            @lru_cache
            def fast(): return slow()
            def total(): return 3
            class Box:
                @cached_property
                def size(self): return total()
                def twice(self): return self.size * 2
            box = Box()
        """,
        "test_caches.py": """
            import caches
            def test_config_1(): assert caches.config()
            def test_config_2(): assert caches.config()
            def test_fast_1(): assert caches.fast()
            def test_fast_2(): assert caches.fast()
            def test_box_1(): assert caches.box.twice()
            def test_box_2(): assert caches.box.twice()
        """,
    })
    sandbox.edit("caches.py", '{"a": 1}', '{"a": 2}')
    assert sandbox.runs() == {"test_config_1", "test_config_2"}
    sandbox.edit("caches.py", '{"a": 2}', '{"a": 1}')
    sandbox.edit("caches.py", "return 2", "return 4")
    assert sandbox.runs() == {"test_fast_1", "test_fast_2"}
    sandbox.edit("caches.py", "return 4", "return 2")
    sandbox.edit("caches.py", "return 3", "return 5")
    assert sandbox.runs() == {"test_box_1", "test_box_2"}


def test_a_cache_that_a_library_asks(sandbox):
    """This is how FastAPI apps share their settings: no line of the project calls the cache."""
    sandbox.write_library("framework", """
        views = {}
        class Depends:
            def __init__(self, function): self.function = function
        def get(path): return lambda view: views.setdefault(path, view)
        def request(path): return views[path](*[d.function() for d in views[path].__defaults__ or ()])
    """)
    sandbox.record({
        "main.py": """
            from functools import lru_cache
            from framework import Depends, get
            def read(): return {"name": "app"}
            @lru_cache
            def settings(): return read()
            @get("/info")
            def info(found=Depends(settings)): return found["name"]
            @get("/all")
            def everything(found=Depends(settings)): return found
            @get("/ping")
            def ping(): return "pong"
        """,
        "test_main.py": """
            import main
            from framework import request
            def test_info(): assert request("/info")
            def test_all(): assert request("/all")
            def test_ping(): assert request("/ping")
        """,
    })
    sandbox.edit("main.py", '"app"', '"new app"')
    assert sandbox.runs() == {"test_info", "test_all"}


def test_a_cache_with_another_name(sandbox):
    sandbox.record({
        "config.py": "import functools\ndef read(): return 1\n@functools.cache\ndef settings(): return read()\n",
        "app.py": """
            from config import settings as get
            def one(): return get()
            def two(): return get()
            def three(use=False):
                if use:
                    return get()
                return 3
        """,
        "test_app.py": """
            import app
            def test_one(): assert app.one()
            def test_two(): assert app.two()
            def test_three(): assert app.three()
        """,
    })
    sandbox.edit("config.py", "return 1", "return 2")
    assert sandbox.runs() == {"test_one", "test_two"}


def test_a_fixture_shared_by_many_tests(sandbox):
    sandbox.record({
        "db.py": "def connect(): return {}\ndef close(): pass\n",
        "conftest.py": """
            import db, pytest
            @pytest.fixture(scope="session")
            def database():
                yield db.connect()
                db.close()
        """,
        "test_db.py": """
            def test_one(database): pass
            def test_two(database): pass
            def test_three(): pass
        """,
    })
    sandbox.edit("db.py", "return {}", "return {1: 2}")
    assert sandbox.runs() == {"test_one", "test_two"}


def test_setup_and_teardown_of_modules_and_classes(sandbox):
    sandbox.record({
        "db.py": "def connect(): return 1\ndef create(): return 2\n",
        "test_db.py": """
            import unittest, db
            def setup_module(): db.connect()
            def test_one(): pass
            def test_two(): pass
            class TestThree(unittest.TestCase):
                @classmethod
                def setUpClass(cls): cls.table = db.create()
                def test_three(self): assert self.table
                def test_four(self): assert self.table
        """,
    })
    sandbox.edit("db.py", "return 2", "return 3")
    assert sandbox.runs() == {"test_three", "test_four"}
    sandbox.edit("db.py", "return 1", "return 4")
    assert sandbox.runs() == {"test_one", "test_two", "test_three", "test_four"}


def test_an_import_inside_a_test(sandbox):
    sandbox.record({
        "late.py": "def make(): return 1\nVALUE = make()\ndef value(): return VALUE\n",
        "test_late.py": """
            def test_first():
                import late
                assert late.value()
            def test_second():
                import late
                assert late.value()
            def test_third(): pass
        """,
    })
    sandbox.edit("late.py", "return 1", "return 2")
    assert sandbox.runs() == {"test_first", "test_second"}


# ---- pytest itself ------------------------------------------------------------------------


def test_fixtures_that_are_added_changed_and_replaced(sandbox):
    files = {
        "conftest.py": """
            import pytest
            @pytest.fixture
            def user(): return "ada"
        """,
        "test_a.py": "def test_user(user): assert user\ndef test_plain(): pass\n",
        "sub/conftest.py": "",
        "sub/test_b.py": "def test_user_b(user): assert user\ndef test_plain_b(): pass\n",
    }
    sandbox.record(files)
    sandbox.edit("conftest.py", '"ada"', '"eve"')
    assert sandbox.runs() == {"test_user", "test_user_b"}
    sandbox.write(files)
    sandbox.write({"sub/conftest.py": "import pytest\n@pytest.fixture\ndef user(): return 'bob'\n"})
    assert sandbox.runs() == {"test_user_b"}
    sandbox.write({"sub/conftest.py": "import pytest\n@pytest.fixture(autouse=True)\ndef clean(): pass\n"})
    assert sandbox.runs() == {"test_user_b", "test_plain_b"}
    sandbox.write(files)
    sandbox.write({"conftest.py": files["conftest.py"], "third/conftest.py": ""})
    assert sandbox.runs() == set()


def test_a_new_conftest(sandbox):
    sandbox.record({"test_a.py": "def test_a(): pass\n", "sub/test_b.py": "def test_b(): pass\n"})
    sandbox.write({"sub/conftest.py": "import os\n"})
    assert sandbox.runs() == {"test_b"}


def test_parametrize(sandbox):
    sandbox.record({
        "test_a.py": """
            import pytest
            CASES = [(1, 1), (2, 2)]
            @pytest.mark.parametrize("a, b", CASES, ids=["one", "two"])
            def test_same(a, b): assert a == b
            def test_plain(): pass
        """,
    })
    sandbox.edit("test_a.py", "(2, 2)", "(3, 3)")
    assert sandbox.runs() == {"test_same[one]", "test_same[two]"}


def test_hooks_and_settings_affect_everything_below_them(sandbox):
    sandbox.record({
        "pytest.ini": "[pytest]\n",
        "one/conftest.py": "",
        "one/test_a.py": "def test_a(): pass\n",
        "two/test_b.py": "def test_b(): pass\n",
    })
    sandbox.write({"one/conftest.py": "def pytest_runtest_setup(item): pass\n"})
    assert sandbox.runs() == {"test_a"}
    sandbox.write({"pytest.ini": "[pytest]\naddopts = -ra\n"})
    assert sandbox.runs() == {"test_a", "test_b"}


# ---- other files and programs -------------------------------------------------------------


def test_data_files_and_folders(sandbox):
    sandbox.record({
        "data/users.json": "[1]",
        "data/notes.txt": "hello",
        "app.py": """
            import importlib.metadata, json, pathlib
            HERE = pathlib.Path(__file__).parent
            LIMITS = json.loads((HERE / "limits.json").read_text())
            NAMES = open(HERE / "names.txt").read()
            VERSION = importlib.metadata.version("pytest")
            def users(): return json.loads((HERE / "data/users.json").read_text())
            def names(): return sorted(p.name for p in (HERE / "data").iterdir())
        """,
        "limits.json": "{}",
        "names.txt": "ada",
        "test_app.py": """
            import app
            def test_users(): assert app.users()
            def test_names(): assert app.names()
            def test_other(): assert 1
        """,
        "test_far.py": "def test_far(): pass\n",
    })
    sandbox.write({"data/notes.txt": "bye", "unrelated.txt": ""})
    assert sandbox.runs() == set()
    sandbox.write({"data/users.json": "[2]"})
    assert sandbox.runs() == {"test_users"}
    sandbox.write({"data/users.json": "[1]", "data/new.txt": ""})
    assert sandbox.runs() == {"test_names"}
    (sandbox.path / "data/new.txt").unlink()
    sandbox.write({"limits.json": '{"a": 1}'})
    assert sandbox.runs() == {"test_users", "test_names", "test_other"}
    sandbox.write({"limits.json": "{}", "names.txt": "eve"})
    assert sandbox.runs() == {"test_users", "test_names", "test_other"}


def test_a_database_file(sandbox):
    sandbox.record({
        "make.py": """
            import sqlite3, sys
            with sqlite3.connect("shop.db") as db:
                db.execute("create table if not exists t (n)")
                db.execute("insert into t values (?)", (sys.argv[1],))
        """,
        "test_db.py": """
            import sqlite3
            def test_db(): assert sqlite3.connect("shop.db")
            def test_memory(): assert sqlite3.connect(":memory:")
        """,
    })
    sandbox.pytester.runpython_c("import sys; sys.argv = ['', '1']; import make")
    assert sandbox.runs() == {"test_db"}


def test_a_test_that_starts_another_program(sandbox):
    sandbox.record({
        "tool.py": "print('hi')\n",
        "test_tool.py": """
            import subprocess, sys
            def test_tool(): assert subprocess.run([sys.executable, "tool.py"]).returncode == 0
            def test_other(): pass
        """,
    })
    assert sandbox.runs() == set()
    sandbox.edit("tool.py", "hi", "ho")
    assert sandbox.runs() == {"test_tool"}


# ---- libraries ----------------------------------------------------------------------------


def test_a_library_that_imports_the_settings_by_name(sandbox):
    """This is how Django finds its settings and routes."""
    sandbox.write_library("framework", """
        import importlib
        def setup(name): globals()["settings"] = importlib.import_module(name)
        def color(): return settings.COLOR
    """)
    sandbox.record({
        "site_settings.py": "COLOR = 'red'\ndef helper(): return 1\n",
        "conftest.py": "import framework\nframework.setup('site_settings')\n",
        "test_site.py": """
            import framework
            def test_color(): assert framework.color()
            def test_other(): pass
        """,
    })
    assert sandbox.runs() == set()
    sandbox.edit("site_settings.py", "return 1", "return 2")
    assert sandbox.runs() == set()
    sandbox.edit("site_settings.py", "red", "blue")
    assert sandbox.runs() == {"test_color", "test_other"}


def test_a_library_that_keeps_templates_in_memory(sandbox):
    """The second page needs layout.html, but the library does not open it again."""
    sandbox.write_library("templates", """
        cache = {}
        def render(folder, name):
            if name not in cache:
                cache[name] = open(folder / name).read()
            return cache[name] if name == "layout.html" else cache[name] + render(folder, "layout.html")
    """)
    sandbox.record({
        "views.py": """
            import pathlib, templates
            HERE = pathlib.Path(__file__).parent
            def index(): return templates.render(HERE, "index.html")
            def about(): return templates.render(HERE, "about.html")
            def ping(): return "pong"
        """,
        "index.html": "index",
        "about.html": "about",
        "layout.html": "layout",
        "test_views.py": """
            import views
            def test_index(): assert views.index()
            def test_about(): assert views.about()
            def test_ping(): assert views.ping()
        """,
    })
    sandbox.write({"layout.html": "new layout"})
    assert sandbox.runs() == {"test_index", "test_about"}


def test_a_class_that_a_library_calls_by_name(sandbox):
    """The library calls on_message(), and no code of the project says so."""
    sandbox.write_library("bus", """
        class Handler:
            def send(self): return self.on_message() if hasattr(self, "on_message") else None
    """)
    sandbox.record({
        "handlers.py": """
            import bus
            class Echo(bus.Handler): pass
            class Quiet: pass
        """,
        "test_handlers.py": """
            import handlers
            def test_echo(): assert handlers.Echo().send() is None
            def test_quiet(): assert handlers.Quiet()
        """,
    })
    sandbox.edit("handlers.py", "(bus.Handler): pass", "(bus.Handler):\n    def on_message(self): pass")
    assert sandbox.runs() == {"test_echo"}


def test_registering_with_a_library_on_import(sandbox):
    sandbox.write_library("registry", "found = {}\ndef register(name, value): found[name] = value\n")
    sandbox.record({
        "plugins.py": "import registry\nregistry.register('size', 3)\ndef other(): return 1\n",
        "test_plugins.py": """
            import plugins, registry
            def test_size(): assert registry.found["size"]
        """,
        "test_far.py": "def test_far(): pass\n",
    })
    sandbox.edit("plugins.py", "3", "4")
    assert sandbox.runs() == {"test_size"}
