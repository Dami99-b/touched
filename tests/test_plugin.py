"""How the plugin behaves from the command line."""

from __future__ import annotations

import pytest

FILES = {
    "shop.py": """
        def price(n): return n * 2
        def tax(n): return n + 1
    """,
    "test_shop.py": """
        import pytest, shop
        def test_price(): assert shop.price(1) == 2
        def test_tax(): assert shop.tax(1) == 2
        @pytest.mark.slow
        def test_slow(): assert shop.price(2) == 4
    """,
    "pytest.ini": """
        [pytest]
        markers = slow
    """,
}


def test_the_first_run_records_and_the_next_one_skips(sandbox):
    sandbox.write(FILES)
    result = sandbox.pytest("--touched")
    result.assert_outcomes(passed=3)
    result.stdout.fnmatch_lines(["Recorded 3 tests.*"])
    result = sandbox.pytest("--touched")
    result.assert_outcomes(deselected=3)
    assert result.ret == 0
    result.stdout.fnmatch_lines(["Nothing you changed can break a test. Skipped all 3*"])


def test_reasons_are_shown(sandbox):
    sandbox.record(FILES)
    sandbox.edit("shop.py", "n + 1", "n + 1.0")
    result = sandbox.pytest("--touched")
    result.assert_outcomes(passed=1, deselected=2)
    result.stdout.fnmatch_lines(["Ran 1 of 3 tests.*", "*1  tax changed in shop.py"])
    sandbox.pytest("--touched").assert_outcomes(deselected=3)


def test_a_failed_test_runs_until_it_passes(sandbox):
    sandbox.record(FILES)
    sandbox.edit("shop.py", "n + 1", "n + 2")
    for _ in range(2):
        result = sandbox.pytest("--touched")
        result.assert_outcomes(failed=1, deselected=2)
        assert result.ret == 1
    result.stdout.fnmatch_lines(["*1  failed last time"])
    sandbox.edit("shop.py", "n + 2", "n + 1")
    sandbox.pytest("--touched").assert_outcomes(passed=1, deselected=2)
    sandbox.pytest("--touched").assert_outcomes(deselected=3)


def test_asking_does_not_change_anything(sandbox):
    sandbox.record(FILES)
    sandbox.edit("shop.py", "n + 1", "n + 1.0")
    assert sandbox.runs() == sandbox.runs() == {"test_tax"}


def test_touched_all_runs_everything(sandbox):
    sandbox.record(FILES)
    sandbox.pytest("--touched-all").assert_outcomes(passed=3)


def test_tests_that_did_not_get_to_run_stay_picked(sandbox):
    sandbox.record(FILES)
    sandbox.edit("shop.py", "n * 2", "n + n")
    sandbox.pytest("--touched", "-m", "not slow").assert_outcomes(passed=1, deselected=2)
    assert sandbox.runs() == {"test_slow"}
    sandbox.pytest("--touched", "-k", "tax").assert_outcomes(deselected=3)
    assert sandbox.runs() == {"test_slow"}
    sandbox.edit("shop.py", "n + 1", "n + 3")
    sandbox.pytest("--touched", "-x").assert_outcomes(failed=1, deselected=1)
    assert sandbox.runs() == {"test_tax", "test_slow"}


def test_running_a_part_keeps_what_is_known_about_the_rest(sandbox):
    sandbox.record(FILES)
    sandbox.pytest("--touched", "test_shop.py::test_tax")
    assert sandbox.runs() == set()


def test_a_deleted_test_is_forgotten(sandbox):
    sandbox.record(FILES)
    sandbox.edit("test_shop.py", "def test_tax(): assert shop.tax(1) == 2\n", "")
    sandbox.pytest("--touched").assert_outcomes(deselected=2)
    sandbox.write({"test_shop.py": FILES["test_shop.py"]})
    assert sandbox.runs() == {"test_tax"}


def test_undoing_a_change(sandbox):
    sandbox.record(FILES)
    sandbox.edit("shop.py", "n + 1", "n + 1.0")
    sandbox.pytest("--touched").assert_outcomes(passed=1, deselected=2)
    sandbox.edit("shop.py", "n + 1.0", "n + 1")
    assert sandbox.runs() == {"test_tax"}


def test_without_the_option_nothing_happens(sandbox):
    sandbox.write(FILES)
    result = sandbox.pytest()
    result.assert_outcomes(passed=3)
    result.stdout.no_fnmatch_line("*touched ---*")
    assert not (sandbox.path / ".touched").exists()


def test_doctests(sandbox):
    sandbox.record({
        "shop.py": '''
            def price(n):
                """
                >>> price(2)
                4
                """
                return n * 2
        ''',
    }, "--doctest-modules")
    assert sandbox.runs("--doctest-modules") == set()
    sandbox.edit("shop.py", "return n * 2", "return n + n")
    assert sandbox.runs("--doctest-modules") == {"shop.price"}


def test_a_project_inside_a_bigger_repository(sandbox):
    """Code outside pytest's own folder counts too."""
    sandbox.write({
        ".git/HEAD": "",
        "shared/common.py": "def one(): return 1\n",
        "api/pytest.ini": "[pytest]\npythonpath = ../shared\n",
        "api/test_api.py": "import common\ndef test_one(): assert common.one() == 1\ndef test_other(): pass\n",
    })
    api = str(sandbox.path / "api")
    assert sandbox.pytest("--touched", "--rootdir", api, "-c", f"{api}/pytest.ini", api).ret == 0
    sandbox.edit("shared/common.py", "return 1", "return 1.0")
    assert sandbox.runs("--rootdir", api, "-c", f"{api}/pytest.ini", api) == {"test_one"}


def test_xdist(sandbox):
    pytest.importorskip("xdist")
    sandbox.write(FILES)
    sandbox.pytest("--touched", "-n", "2").assert_outcomes(passed=3)
    result = sandbox.pytest("--touched", "-n", "2")
    assert result.ret == 0
    result.stdout.fnmatch_lines(["Nothing you changed can break a test. Skipped all 3*"])
    sandbox.edit("shop.py", "n * 2", "n + n")
    result = sandbox.pytest("--touched", "-n", "2")
    result.assert_outcomes(passed=2)
    result.stdout.fnmatch_lines(["Ran 2 of 3 tests.*", "*2  price changed in shop.py"])
    assert sandbox.runs() == set()


def test_coverage_can_run_at_the_same_time(sandbox):
    pytest.importorskip("pytest_cov")
    sandbox.write(FILES)
    result = sandbox.pytest("--touched", "--cov=shop")
    result.assert_outcomes(passed=3)
    result.stdout.fnmatch_lines(["shop.py*100%*"])
    sandbox.edit("shop.py", "n * 2", "n + n")
    assert sandbox.runs() == {"test_price", "test_slow"}
