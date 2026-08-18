"""Shared pytest fixtures and helpers.

Ensures the package is importable and provides a fake, injectable clock so the
time-based logic can be tested deterministically without real sleeps.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

# Make `import pv_alarm` work when running pytest from anywhere.
BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))


class FakeClock:
    """A monotonic, manually-advanced clock. Call it to read; .advance() to move."""

    def __init__(self, start: float = 1_000_000.0) -> None:
        self._t = float(start)

    def __call__(self) -> float:
        return self._t

    def advance(self, seconds: float) -> float:
        self._t += float(seconds)
        return self._t

    def set(self, value: float) -> float:
        self._t = float(value)
        return self._t


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()
