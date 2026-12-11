"""Guard for tests that call deployed Azure resources.

Without --run-live the tests in this directory are skipped and reported as not executed. With --run-live,
a missing or unreadable --context, or a missing credential named in a module's LIVE_REQUIRED_ENV, stops the
run with a usage error instead of a partial pass.
"""

import os
from pathlib import Path

import pytest

from scripts.lib.context import ConfigurationError, DeploymentContext, load_context

LIVE_DIR = Path(__file__).resolve().parent
_CONTEXT = pytest.StashKey[DeploymentContext]()
NOT_EXECUTED = "live Azure test not executed: pass --run-live --context <deployment outputs JSON>"


def _live(items):
    return [item for item in items if LIVE_DIR in Path(str(item.path)).resolve().parents]


def pytest_collection_modifyitems(config, items):
    live = _live(items)
    if not live:
        return
    if not config.getoption("--run-live", default=False):
        for item in live:
            item.add_marker(pytest.mark.skip(reason=NOT_EXECUTED))
        return
    path = config.getoption("--context", default=None)
    if not path:
        raise pytest.UsageError("--run-live requires --context <deployment outputs JSON>")
    try:
        config.stash[_CONTEXT] = load_context(Path(path))
    except (ConfigurationError, OSError, ValueError) as error:
        raise pytest.UsageError(f"--context {path}: {error}") from error
    required = sorted({name for item in live for name in getattr(item.module, "LIVE_REQUIRED_ENV", ())})
    missing = [name for name in required if not os.environ.get(name)]
    if missing:
        raise pytest.UsageError(f"--run-live requires environment variables: {', '.join(missing)}")



@pytest.fixture(scope="session")
def live_context(pytestconfig) -> DeploymentContext:
    return pytestconfig.stash[_CONTEXT]
