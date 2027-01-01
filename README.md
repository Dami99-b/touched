# touched

[![CI](https://github.com/Dami99-b/touched/actions/workflows/ci.yml/badge.svg)](https://github.com/Dami99-b/touched/actions/workflows/ci.yml)

Run only the tests your change can break.

touched is a [pytest](https://pytest.org) plugin. It remembers what every test used. After an edit, it works out which tests that edit can reach and skips the rest.

```console
$ pip install git+https://github.com/Dami99-b/touched

$ pytest --touched                       # the first run records every test
Recorded 494 tests. Next time, --touched runs only the affected ones.
======================== 494 passed in 6.56s ========================

$ pytest --touched                       # after an edit in Flask.url_for()
Ran 28 of 494 tests. The others took 1.6s last time.
     28  Flask.url_for changed in src/flask/app.py
================= 28 passed, 466 deselected in 0.51s =================
```

It needs Python 3.12 or later. Results are kept in a `.touched` folder, which belongs in your `.gitignore`.

| Command | What it does |
| --- | --- |
| `pytest --touched` | Runs the tests that your change can break, new tests, and tests that failed last time |
| `pytest --touched --collect-only -q` | Lists them, with the reasons, and runs nothing |
| `pytest --touched-all` | Runs every test and records it again |

## How it decides

**A function changed.** Run the tests that ran that function. touched records this with [`sys.monitoring`](https://docs.python.org/3/library/sys.monitoring.html): Python reports a function the first time a test enters it, and is then told to be quiet about it until the next test. A function that runs a million times costs as much as one that runs once.

**A constant, a default argument or a class attribute changed.** No test "runs" a constant, so touched looks at names. It reads which names each function uses, and runs the tests that ran a function using the changed one. If `SECONDS = MINUTES * 60`, then changing `MINUTES` changes `SECONDS` too, also in another file.

**Something changed that runs when a file is imported,** such as `@app.route("/")` or `register(plugin)`. touched follows the call to the object that it changes. If the call goes into a library, which could do anything, every test that imports the file runs.

Comments, docstrings and formatting do not count. These things do:

- **Data files.** A test that opens `users.json` runs again when `users.json` changes, and so does a test that lists a folder when a file appears in it.
- **Work that is done once.** The first test fills a cache or sets up a session fixture, and the others only use it. All of them depend on the code that did the work. The same goes for a template that Jinja keeps in memory.
- **Other programs.** touched cannot see inside them, so a test that starts one runs after every change to the project's code.
- **Fixtures, hooks, settings and installed packages.**

## What it cannot see

- Things outside the project: environment variables, the clock, a database server, a website.
- A name that is put together while the program runs, when no part of it is written in the code.
- A library that keeps the *result* of one of your functions for later tests.

Run the whole suite in CI before you merge, as you would with any tool of this kind. Locally, touched tells you about the break in seconds.

## How it was checked

[`proof/plant.py`](proof/plant.py) plants one small bug at a time in a real project, such as a flipped comparison or a changed constant. It asks touched which tests to run, then runs all of them to see which ones really break.

100 bugs were planted in Flask, which has 494 tests. With 4 of them the tests hang. Of the other 96, 56 break at least one test, and touched had picked every test that breaks. For the median bug it ran 4% of the tests. pytest-testmon got the same bugs. It ran 17% of the tests and missed one that breaks. [All 100 bugs and answers](proof/results/bugs/flask.jsonl) are in the repository.

```console
$ python proof/setup.py flask        # needs git and uv
$ python proof/plant.py flask --bugs 50 --testmon
$ python proof/report.py
```

CI plants 40 other bugs after every push.

## Using it in CI

Keep the `.touched` folder between runs:

```yaml
- uses: actions/cache@v4
  with:
    path: .touched
    key: touched-${{ github.sha }}
    restore-keys: touched-
- run: pytest --touched
```

A different Python version, operating system or set of installed packages starts from scratch. It works together with pytest-xdist (`-n auto`) and pytest-cov.

## How the code is laid out

| File | What is in it |
| --- | --- |
| [`plugin.py`](src/touched/plugin.py) | The pytest hooks: choose tests, record them, print the summary |
| [`record.py`](src/touched/record.py) | Which functions run, which files are opened, what is imported |
| [`source.py`](src/touched/source.py) | Splits a file into functions and definitions, so that comments do not count |
| [`lookups.py`](src/touched/lookups.py) | The names a piece of code uses, and how it finds them |
| [`changes.py`](src/touched/changes.py) | The three rules above |
| [`caches.py`](src/touched/caches.py), [`once.py`](src/touched/once.py) | Work that is done once and used by many tests |
| [`project.py`](src/touched/project.py), [`classes.py`](src/touched/classes.py) | Files, imports and inheritance |
| [`store.py`](src/touched/store.py) | Results in SQLite |

```console
$ pip install -e . --group dev
$ pytest -n auto && mypy && ruff check
```
