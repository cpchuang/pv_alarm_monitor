"""pv_alarm -- Channel Access alarm monitor for one or more EPICS PVs.

Kept intentionally lightweight: this package initializer does NOT import the
monitor or ``epics`` so that the pure state-machine and notifier tests can run
in an environment without pyepics / Channel Access.
"""

from __future__ import annotations

__version__ = "1.0.0"
__all__ = ["__version__"]
