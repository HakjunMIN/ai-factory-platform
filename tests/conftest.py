"""Registers the live-test options here so `pytest`, `pytest tests` and `pytest tests/live` all accept them.

pytest reads pytest_addoption only from conftest files loaded at startup; tests/live/conftest.py is not one of
them when the run starts at the project root. The guard itself lives in tests/live/conftest.py.
"""


def pytest_addoption(parser):
    group = parser.getgroup("live", "live Azure tests")
    group.addoption("--run-live", action="store_true", default=False, help="run tests against a deployed environment")
    group.addoption("--context", default=None, help="ARM outputs JSON of the approved deployment under test")
