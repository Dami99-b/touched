"""A small pytest plugin that writes down which tests were picked and which ones passed."""

import json
import os

picked = []
passed = {}
errors = []
seconds = {}


def pytest_collection_finish(session):
    picked.extend(item.nodeid for item in session.items)


def pytest_collectreport(report):
    if report.failed:
        errors.append(report.nodeid)


def pytest_runtest_logreport(report):
    passed[report.nodeid] = passed.get(report.nodeid, True) and not report.failed
    seconds[report.nodeid] = seconds.get(report.nodeid, 0) + report.duration


def pytest_sessionfinish(session):
    touched = session.config.pluginmanager.getplugin("touched-session")
    with open(os.environ["OUTCOMES"], "w") as file:
        json.dump({
            "picked": picked, "passed": passed, "errors": errors, "seconds": seconds,
            "reasons": touched.reasons if touched else {},
            "loaded": sorted(touched.recorder.seen.loaded) if touched else [],
        }, file)
