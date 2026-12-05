"""Shared pytest setup for the v2 test suite."""

from __future__ import annotations

import sys
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

if TYPE_CHECKING:
    from mas.evals.fixture_server import FixtureServer


@pytest.fixture(scope="session")
def fixture_server() -> Iterator[FixtureServer]:
    """One loopback fixture server for the whole session, closed on the way out."""
    from mas.evals.fixture_server import FixtureServer

    with FixtureServer() as server:
        yield server
