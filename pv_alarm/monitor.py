"""Channel Access monitor: wires epics.PV callbacks to pure state machines.

One process watches N PVs. Each PV has its own :class:`PVWatch` holding a pure
:class:`AlarmStateMachine`, its effective :class:`PVSettings`, its notifier, and
(once created) the ``epics.PV`` object. The process shares a SINGLE action queue,
a single lock, a single heartbeat file, and a single ``fcntl.flock`` guard.

Threading model (important):

* pyepics fires ``callback`` / ``connection_callback`` on the CA background
  thread. Those handlers do the *minimum*: look up the watch by ``pvname``, take
  the lock, advance that PV's pure state machine, and enqueue the resulting
  ``(pvname, Action)`` items onto a ``queue.Queue``. They never send email and
  never block.
* The main thread runs :meth:`run`, which drains the queue (dispatching emails
  and log lines to the right per-PV notifier), calls ``tick(now)`` on a fixed
  interval to handle time-based transitions for every PV, and touches the ONE
  heartbeat file each tick.

A ``fcntl.flock`` guard makes it safe to have both the systemd unit and the cron
``@reboot`` fallback armed simultaneously -- only one instance holds the lock and
runs; the other exits cleanly.

This is the ONLY module that imports ``epics``.
"""

from __future__ import annotations

import fcntl
import logging
import os
import queue
import signal
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import epics

from .config import EmailConfig, PVSettings, Settings
from .notifier import Notifier, format_action
from .statemachine import Action, AlarmStateMachine

logger = logging.getLogger(__name__)

#: How often (seconds) the main loop calls tick() and touches the heartbeat.
TICK_INTERVAL_S = 5.0
#: Main loop poll granularity (seconds) -- keeps shutdown responsive.
LOOP_POLL_S = 0.5

PVFactory = Callable[[str, Callable[..., None], Callable[..., None]], Any]
NotifierFactory = Callable[[EmailConfig], Notifier]


@dataclass
class PVWatch:
    """Everything the monitor needs to watch one PV."""

    name: str
    sm: AlarmStateMachine
    notifier: Notifier
    settings: PVSettings
    pv: Any = field(default=None)


class CAMonitor:
    """Owns N PV watches, one action queue, and the main loop."""

    def __init__(
        self,
        settings: Settings,
        notifier_factory: NotifierFactory,
        *,
        clock: Callable[[], float] = time.time,
        pv_factory: PVFactory | None = None,
        lockfile: str | Path | None = None,
    ) -> None:
        self.settings = settings
        self.notifier_factory = notifier_factory
        self.clock = clock

        # Build one watch per configured PV. Each gets its own state machine and
        # its own notifier (built from that PV's effective [email] config).
        self._watches: dict[str, PVWatch] = {}
        for pv in settings.pvs:
            self._watches[pv.name] = PVWatch(
                name=pv.name,
                sm=AlarmStateMachine.from_settings(pv),
                notifier=notifier_factory(pv.email),
                settings=pv,
            )

        self._queue: "queue.Queue[tuple[str, Action]]" = queue.Queue()
        self._lock = threading.Lock()
        self._stop = threading.Event()

        self._pv_factory: PVFactory = pv_factory or self._default_pv_factory

        self._lockfile_path = (
            Path(lockfile)
            if lockfile is not None
            else (settings.base_dir / "run" / "pv_alarm.lock")
        )
        self._lock_fd: int | None = None
        self._hb_path: Path = settings.heartbeat.file

    # --- PV factory -----------------------------------------------------------

    def _default_pv_factory(
        self,
        name: str,
        callback: Callable[..., None],
        connection_callback: Callable[..., None],
    ) -> Any:
        # form='time' delivers severity/status/timestamp on each update.
        return epics.PV(
            name,
            form="time",
            auto_monitor=True,
            callback=callback,
            connection_callback=connection_callback,
        )

    # --- single-instance lock -------------------------------------------------

    def acquire_lock(self) -> bool:
        """Try to acquire the exclusive flock. Return False if already held."""
        self._lockfile_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self._lockfile_path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
        self._lock_fd = fd
        return True

    def release_lock(self) -> None:
        if self._lock_fd is not None:
            try:
                fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
            except OSError:  # pragma: no cover - defensive
                pass
            os.close(self._lock_fd)
            self._lock_fd = None

    # --- CA callbacks (run on the CA thread) ----------------------------------

    def _on_value_change(
        self,
        pvname: str | None = None,
        value: Any = None,
        severity: int | None = None,
        status: Any = None,
        timestamp: float | None = None,
        **_: Any,
    ) -> None:
        try:
            watch = self._watches.get(pvname)  # type: ignore[arg-type]
            if watch is None:
                logger.warning(
                    "value callback for unknown PV %r (known: %s)",
                    pvname,
                    list(self._watches),
                )
                return
            sev = 0 if severity is None else int(severity)
            with self._lock:
                actions = watch.sm.on_value(
                    severity=sev,
                    status=status,
                    value=value,
                    timestamp=timestamp,
                    now=self.clock(),
                )
            self._enqueue(watch.name, actions, source=f"value(sev={sev}, val={value!r})")
        except Exception:  # pragma: no cover - never let a callback kill the thread
            logger.exception("error in value callback for %s", pvname)

    def _on_connection_change(
        self, pvname: str | None = None, conn: bool = False, **_: Any
    ) -> None:
        try:
            watch = self._watches.get(pvname)  # type: ignore[arg-type]
            if watch is None:
                logger.warning(
                    "connection callback for unknown PV %r (known: %s)",
                    pvname,
                    list(self._watches),
                )
                return
            with self._lock:
                actions = watch.sm.on_connection(bool(conn), now=self.clock())
            logger.info("connection change for %s: connected=%s", pvname, bool(conn))
            self._enqueue(watch.name, actions, source=f"connection(conn={bool(conn)})")
        except Exception:  # pragma: no cover
            logger.exception("error in connection callback for %s", pvname)

    def _enqueue(self, pvname: str, actions: list[Action], *, source: str) -> None:
        for action in actions:
            logger.debug("enqueue %s for %s from %s", action.kind.name, pvname, source)
            self._queue.put((pvname, action))

    # --- dispatch (main thread) ----------------------------------------------

    def dispatch_pending(self) -> int:
        """Drain the action queue, sending an email per Action. Returns count."""
        count = 0
        while True:
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                break
            self._dispatch_one(item)
            count += 1
        return count

    def _dispatch_one(self, item: tuple[str, Action]) -> None:
        pvname, action = item
        watch = self._watches.get(pvname)
        if watch is None:  # pragma: no cover - defensive; enqueue validates first
            logger.error(
                "dispatch for unknown PV %r; dropping action %s", pvname, action.kind.name
            )
            return
        # Per-item isolation: one PV's mail failure must not stop the others.
        try:
            subject, body = format_action(
                action,
                pv_name=watch.name,
                subject_prefix=watch.settings.email.subject_prefix,
            )
            logger.warning("ACTION %s for %s -> emailing: %s", action.kind.name, pvname, subject)
            ok = watch.notifier.send(subject, body)
            if not ok:
                logger.error("failed to send email for action %s (%s)", action.kind.name, pvname)
        except Exception:
            logger.exception("error dispatching action %s for %s", action.kind.name, pvname)

    # --- periodic tick (main thread) -----------------------------------------

    def tick(self) -> None:
        """Advance every PV's time-based logic, then touch the ONE heartbeat.

        Each PV's tick is isolated: a failure in one must not prevent the others
        from ticking, and the heartbeat is written unconditionally afterwards so
        the dead-man's-switch keeps reflecting a live process.
        """
        now = self.clock()
        for watch in self._watches.values():
            try:
                with self._lock:
                    actions = watch.sm.tick(now=now)
                self._enqueue(watch.name, actions, source="tick")
            except Exception:
                logger.exception("error in tick for %s", watch.name)
        self._touch_heartbeat()

    def _touch_heartbeat(self) -> None:
        if not self.settings.heartbeat.enabled:
            return
        try:
            self._hb_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self._hb_path, "w", encoding="utf-8") as fh:
                fh.write(f"{self.clock():.3f}\n")
        except OSError as exc:  # pragma: no cover - defensive
            logger.error("could not write heartbeat file %s: %s", self._hb_path, exc)

    # --- lifecycle ------------------------------------------------------------

    def setup(self) -> bool:
        """Acquire the lock and create every PV with callbacks wired.

        Returns False if another instance already holds the lock. Per-PV creation
        is isolated: if one ``epics.PV`` fails to construct it is logged and left
        as ``pv=None`` (its never-connect grace clock still runs, so a permanent
        failure still raises an alert).
        """
        if not self.acquire_lock():
            logger.warning(
                "another instance is already running (lock held: %s); exiting.",
                self._lockfile_path,
            )
            return False

        logger.info("pv_alarm monitor starting (pid=%s)", os.getpid())
        logger.info(
            "effective CA env: EPICS_CA_ADDR_LIST=%r EPICS_CA_AUTO_ADDR_LIST=%r",
            os.environ.get("EPICS_CA_ADDR_LIST", "<unset>"),
            os.environ.get("EPICS_CA_AUTO_ADDR_LIST", "<unset>"),
        )

        now = self.clock()
        created = 0
        for watch in self._watches.values():
            try:
                watch.pv = self._pv_factory(
                    watch.name, self._on_value_change, self._on_connection_change
                )
                created += 1
            except Exception:
                logger.exception(
                    "failed to create epics.PV for %s; it will NOT be watched", watch.name
                )
                watch.pv = None
            # Start the never-connect grace clock regardless of construction
            # success -- a PV whose object failed to build never connects either.
            watch.sm.note_start(now)

        if created == 0:
            logger.critical(
                "no PVs could be created; monitor stays running but watches nothing"
            )

        logger.info("watching %d PV(s):", len(self._watches))
        for watch in self._watches.values():
            logger.info(
                "  %s (min_severity=%s, recipients=%s)",
                watch.name,
                watch.settings.alarm.min_severity,
                ", ".join(watch.settings.email.recipients),
            )
        for watch in self._watches.values():
            connected = getattr(watch.pv, "connected", None) if watch.pv is not None else None
            logger.info("initial connection state for %s: connected=%s", watch.name, connected)
        return True

    def request_stop(self) -> None:
        self._stop.set()

    def install_signal_handlers(self) -> None:
        def _handler(signum: int, _frame: Any) -> None:
            logger.info("received signal %s; shutting down", signum)
            self.request_stop()

        signal.signal(signal.SIGINT, _handler)
        signal.signal(signal.SIGTERM, _handler)

    def run(self) -> int:
        """Main loop. Returns a process exit code."""
        if not self.setup():
            return 0  # another instance owns the lock -- clean, expected exit

        last_tick = 0.0
        try:
            while not self._stop.is_set():
                self.dispatch_pending()
                now = time.monotonic()
                if now - last_tick >= TICK_INTERVAL_S:
                    self.tick()
                    last_tick = now
                self._stop.wait(LOOP_POLL_S)
            # final drain so queued actions aren't lost on shutdown
            self.dispatch_pending()
        finally:
            self._cleanup()
        logger.info("pv_alarm monitor stopped")
        return 0

    def _cleanup(self) -> None:
        for watch in self._watches.values():
            if watch.pv is not None:
                try:
                    watch.pv.disconnect()
                except Exception:  # pragma: no cover - best effort
                    pass
        self.release_lock()
