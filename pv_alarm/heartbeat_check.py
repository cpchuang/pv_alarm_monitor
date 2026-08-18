"""Standalone dead-man's-switch for the pv_alarm monitor.

Meant to be run periodically by cron (e.g. ``*/15``). It checks the monitor's
heartbeat file: if the file is missing or its mtime is older than
``[heartbeat].stale_after_s``, it emails an alert (via the same notifier/config
as the monitor) and exits non-zero. Otherwise it exits 0 silently.

Usage:
    python -m pv_alarm.heartbeat_check --config /path/to/config.toml
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from pathlib import Path

from .config import ConfigError, Settings, load_config
from .logging_setup import setup_logging
from .notifier import Notifier, make_notifier

logger = logging.getLogger(__name__)

DEFAULT_CONFIG = Path(__file__).resolve().parent.parent / "config.toml"


def _alert(notifier: Notifier, settings: Settings, subject_suffix: str, body: str) -> bool:
    # Process-level alert: the whole monitor is down, so this is not tied to any
    # single PV. Use the GLOBAL subject_prefix.
    subject = f"{settings.email.subject_prefix} pv_alarm {subject_suffix}"
    return notifier.send(subject, body)


def check_heartbeat(
    settings: Settings,
    now: float | None = None,
    notifier: Notifier | None = None,
) -> int:
    """Return 0 if healthy, 1 if stale/missing (alert sent).

    ``now`` and ``notifier`` are injectable for testing (no monkeypatching):
    ``notifier`` defaults to the global-config notifier when not supplied.
    """
    if now is None:
        now = time.time()
    if notifier is None:
        notifier = make_notifier(settings.email)

    hb = settings.heartbeat
    if not hb.enabled:
        logger.info("heartbeat check disabled in config; nothing to do")
        return 0

    watched = ", ".join(pv.name for pv in settings.pvs) or "(none)"
    path = hb.file
    if not path.exists():
        logger.error("heartbeat file missing: %s", path)
        _alert(
            notifier,
            settings,
            "MONITOR DOWN (no heartbeat file)",
            "The pv_alarm monitor heartbeat file does not exist:\n"
            f"  {path}\n\n"
            f"Watched PVs: {watched}\n\n"
            "The monitor is probably not running. The PVs above are NOT being "
            "watched. Please investigate.\n"
            "-- pv_alarm heartbeat_check",
        )
        return 1

    try:
        mtime = path.stat().st_mtime
    except OSError as exc:
        logger.error("cannot stat heartbeat file %s: %s", path, exc)
        _alert(
            notifier,
            settings,
            "MONITOR HEARTBEAT UNREADABLE",
            f"Could not read the heartbeat file {path}: {exc}\n\n"
            f"Watched PVs: {watched}\n"
            "-- pv_alarm heartbeat_check",
        )
        return 1

    age = now - mtime
    if age > hb.stale_after_s:
        logger.error("heartbeat stale: age=%.0fs > %.0fs", age, hb.stale_after_s)
        _alert(
            notifier,
            settings,
            "MONITOR STALLED (stale heartbeat)",
            "The pv_alarm monitor heartbeat is stale:\n"
            f"  file:          {path}\n"
            f"  age:           {age:.0f}s\n"
            f"  stale_after_s: {hb.stale_after_s:.0f}s\n\n"
            f"Watched PVs: {watched}\n\n"
            "The monitor process may be hung or dead. The PVs above may NOT be "
            "watched. Please investigate.\n"
            "-- pv_alarm heartbeat_check",
        )
        return 1

    logger.info("heartbeat OK: age=%.0fs (<= %.0fs)", age, hb.stale_after_s)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="pv_alarm.heartbeat_check",
        description="Dead-man's-switch: alert if the monitor heartbeat is stale.",
    )
    parser.add_argument("--config", default=str(DEFAULT_CONFIG), help="path to config.toml")
    args = parser.parse_args(argv)

    try:
        settings = load_config(args.config)
    except ConfigError as exc:
        print(f"CONFIG ERROR: {exc}", file=sys.stderr)
        return 2

    setup_logging(settings.base_dir, log_name="heartbeat_check.log")
    return check_heartbeat(settings)


if __name__ == "__main__":
    raise SystemExit(main())
