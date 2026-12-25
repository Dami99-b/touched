"""Files, imports and classes, read from disk."""

from __future__ import annotations

import pytest

from touched.classes import Classes
from touched.project import ImportGraph, Project


@pytest.fixture
def project(tmp_path):
    files = {
        "src/app/__init__.py": "from .shapes import Shape\n",
        "src/app/shapes.py": "class Shape: pass\nclass Square(Shape): pass\n",
        "src/app/sub/__init__.py": "",
        "src/app/sub/round.py": "from .. import shapes\nfrom app import Shape\nclass Circle(shapes.Shape): pass\n"
                                "class Ring(Shape): pass\n",
        "tests/test_app.py": "import app.sub.round\nimport json\n",
        "build/old.py": "",
        ".hidden/x.py": "",
        "venv/pyvenv.cfg": "",
        "venv/y.py": "",
    }
    for name, text in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return Project(tmp_path)


def test_which_files_count(project):
    assert set(project.files) == {
        "src/app/__init__.py", "src/app/shapes.py", "src/app/sub/__init__.py", "src/app/sub/round.py",
        "tests/test_app.py",
    }
    assert project.is_data(".env")
    assert not project.is_data(".git/HEAD")
    assert not project.is_data("a/__pycache__/x.pyc")


def test_a_file_that_was_edited_after_the_start(project, tmp_path):
    (tmp_path / "src/app/shapes.py").write_text("x = 1\n")
    assert project.source("src/app/shapes.py") is None


def test_imports(project):
    graph = ImportGraph(project, project.files)
    assert set(graph.targets("src/app/sub/round.py", 2, "shapes.Shape")) >= {("src/app/shapes.py", "Shape")}
    assert set(graph.targets("tests/test_app.py", 0, "json")) == set()
    assert graph.importers["src/app/shapes.py"] == {"src/app/__init__.py", "src/app/sub/round.py"}
    assert "tests/test_app.py" in graph.dependents("src/app/shapes.py")
    assert graph.dependencies("src/app/shapes.py") >= {"src/app/__init__.py"}


def test_classes_are_followed_through_imports(project):
    classes = Classes(ImportGraph(project, project.files), [(p, project.source(p)) for p in project.files])
    shape, ring = ("src/app/shapes.py", "Shape"), ("src/app/sub/round.py", "Ring")
    assert classes.resolve(("src/app/sub/round.py", "Ring"), "Shape") == {shape}
    assert classes.below(shape) == {
        shape, ring, ("src/app/shapes.py", "Square"), ("src/app/sub/round.py", "Circle"),
    }
    assert not classes.related(ring, ("src/app/shapes.py", "Square"))
    assert not classes.has_foreign_base(ring)
