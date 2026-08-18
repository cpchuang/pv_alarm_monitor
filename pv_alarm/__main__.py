"""Command-line entry point: ``python -m pv_alarm``.

Modes:
    (default)        run the monitor
    --check-config   load + validate config, print effective CA env + config, exit
    --test-email     send one test email via the configured notifier, exit
    --dry-run        run the monitor but log emails instead of sending them

``epics`` / the monitor are imported lazily (only for the run modes) so that
--check-config and --test-email work in an environment without pyepics, and so
the EPICS CA environment is exported *before* libca initializes.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

from . import __version__
from .config import ConfigError, EmailConfig, Settings, describe, load_config
from .logging_setup import setup_logging
from .notifier import LoggingNotifier, Notifier, make_notifier

logger = logging.getLogger(__name__)

DEFAULT_CONFIG = Path(__file__).resolve().parent.parent / "config.toml"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pv_alarm",
        description="Channel Access alarm monitor for one or more EPICS PVs.",
    )
    parser.add_argument(
        "--config",
        default=str(DEFAULT_CONFIG),
        help="path to config.toml (default: %(default)s)",
    )
    parser.add_argument(
        "--check-config",
        action="store_true",
        help="load and validate config, print effective CA env + settings, then exit",
    )
    parser.add_argument(
        "--test-email",
        action="store_true",
        help="send a single test email via the configured notifier, then exit",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="run the monitor but log emails instead of sending them",
    )
    parser.add_argument("--version", action="version", version=f"pv_alarm {__version__}")
    return parser


def _export_ca_env(settings: Settings) -> None:
    """Export EPICS CA env from config, so config is authoritative in-process.

    run_monitor.sh sets the same values before Python starts (required for
    cron/systemd, which don't inherit the interactive shell); this call makes a
    direct ``python -m pv_alarm`` honour config too, and must happen before
    ``epics`` is imported.
    """
    os.environ["EPICS_CA_ADDR_LIST"] = settings.ca.addr_list
    os.environ["EPICS_CA_AUTO_ADDR_LIST"] = settings.ca.auto_addr_list


def _cmd_check_config(settings: Settings) -> int:
    print(describe(settings))
    return 0


def _cmd_test_email(settings: Settings) -> int:
    """Send ONE test email per DISTINCT recipient set across all PVs.

    PVs that route to the same ``(from_addr, recipients, smtp_method)`` share a
    single test email; the body names every PV that maps to that set.
    """
    # Group PVs by their distinct effective delivery target.
    groups: dict[tuple[str, tuple[str, ...], str], list[str]] = {}
    email_by_key: dict[tuple[str, tuple[str, ...], str], EmailConfig] = {}
    for pv in settings.pvs:
        key = (pv.email.from_addr, tuple(pv.email.recipients), pv.email.smtp_method)
        groups.setdefault(key, []).append(pv.name)
        email_by_key.setdefault(key, pv.email)

    total = len(groups)
    logger.info("sending %d test email(s) (one per distinct recipient set)", total)

    failures = 0
    for key, pv_names in groups.items():
        email_config = email_by_key[key]
        notifier = make_notifier(email_config)
        pvs_str = ", ".join(pv_names)
        subject = f"{email_config.subject_prefix} TEST EMAIL ({pvs_str})"
        body = (
            "This is a test email from the pv_alarm monitor.\n\n"
            f"PV(s):      {pvs_str}\n"
            f"From:       {email_config.from_addr}\n"
            f"Recipients: {', '.join(email_config.recipients)}\n"
            f"Method:     {email_config.smtp_method}\n\n"
            "If you received this, mail delivery is working.\n"
            "-- pv_alarm monitor"
        )
        if notifier.send(subject, body):
            logger.info(
                "test email sent to %s (PVs: %s)", ", ".join(email_config.recipients), pvs_str
            )
        else:
            failures += 1
            logger.error(
                "test email FAILED to %s (PVs: %s)", ", ".join(email_config.recipients), pvs_str
            )

    print(
        f"Sent {total - failures}/{total} test email(s) across "
        f"{total} distinct recipient set(s):"
    )
    for key, pv_names in groups.items():
        recipients = key[1]
        print(f"  - {', '.join(recipients)}  <-  {', '.join(pv_names)}")
    return 1 if failures else 0


def _cmd_run(settings: Settings, *, dry_run: bool) -> int:
    # Export CA env BEFORE importing epics/monitor.
    _export_ca_env(settings)

    if dry_run:
        logger.info("running in --dry-run mode: emails will be logged, not sent")

        def notifier_factory(email_config: EmailConfig) -> Notifier:
            return LoggingNotifier(make_notifier(email_config))

    else:
        notifier_factory = make_notifier

    # Deferred import so epics/libca only load for the run path.
    from .monitor import CAMonitor

    monitor = CAMonitor(settings, notifier_factory)
    monitor.install_signal_handlers()
    return monitor.run()


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        settings = load_config(args.config)
    except ConfigError as exc:
        # config errors must be loud and clear, even before logging is set up.
        print(f"CONFIG ERROR: {exc}", file=sys.stderr)
        return 2

    setup_logging(settings.base_dir)

    if args.check_config:
        return _cmd_check_config(settings)
    if args.test_email:
        return _cmd_test_email(settings)
    return _cmd_run(settings, dry_run=args.dry_run)


if __name__ == "__main__":
    raise SystemExit(main())
