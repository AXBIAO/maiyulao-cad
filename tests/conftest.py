"""Select a single candidate before importing historical CLI test modules."""
import os
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "eval"))
import common


def pytest_configure(config):
    try:
        binary = common.cad_bin()
    except ValueError as exc:
        raise pytest.UsageError(str(exc)) from exc
    if any(os.getenv(key) for key in common.CLI_KEYS) and not os.access(binary, os.X_OK):
        raise pytest.UsageError(f"Invalid CAD CLI override: {binary}")
    for key in common.CLI_KEYS:
        os.environ[key] = binary
