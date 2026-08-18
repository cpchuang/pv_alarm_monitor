"""Pure alarm state machine for the PV alarm monitor.

This module contains NO I/O: no epics, no smtp, no logging side effects, no
direct clock reads. Every method takes an explicit ``now`` (a float epoch
timestamp, e.g. ``time.time()``) so the logic is fully deterministic and
unit-testable. Each event method returns a ``list[Action]`` describing what the
caller (the monitor) should do; the caller is responsible for turning Actions
into emails/log lines.

EPICS alarm severities (the thing we key on -- NOT the value string):

    NO_ALARM = 0
    MINOR    = 1
    MAJOR    = 2
    INVALID  = 3
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

# --- EPICS severity constants -------------------------------------------------

NO_ALARM = 0
MINOR = 1
MAJOR = 2
INVALID = 3

SEVERITY_NAMES: dict[int, str] = {
    NO_ALARM: "NO_ALARM",
    MINOR: "MINOR",
    MAJOR: "MAJOR",
    INVALID: "INVALID",
}

#: Accepted ``min_severity`` config strings mapped to their integer severity.
MIN_SEVERITY_MAP: dict[str, int] = {"MINOR": MINOR, "MAJOR": MAJOR}


def severity_name(severity: int | None) -> str:
    """Human-readable name for an EPICS severity int."""
    if severity is None:
        return "UNKNOWN"
    return SEVERITY_NAMES.get(severity, f"SEVR({severity})")


# --- Actions ------------------------------------------------------------------


class ActionKind(Enum):
    """The kind of thing the monitor should do in response to an event.

    Note: ``FLAP`` is not in the original enum list from the design brief; it was
    added to represent the required "single flapping notice" behaviour cleanly.
    See the module/README notes and the deviation report.
    """

    ALARM = "ALARM"
    RENOTIFY = "RENOTIFY"
    ESCALATE = "ESCALATE"
    CLEAR = "CLEAR"
    DISCONNECT = "DISCONNECT"
    RECONNECT = "RECONNECT"
    STARTUP_IN_ALARM = "STARTUP_IN_ALARM"
    FLAP = "FLAP"
    NEVER_CONNECTED = "NEVER_CONNECTED"


@dataclass(frozen=True)
class Action:
    """A single instruction produced by the state machine.

    Fields are optional because different kinds carry different payloads. The
    notifier turns an Action into a subject/body using these fields plus config
    (PV name, subject prefix).
    """

    kind: ActionKind
    severity: int | None = None
    severity_name: str = ""
    status: Any = None
    value: Any = None
    timestamp: float | None = None
    duration: float | None = None
    is_invalid: bool = False
    message: str = ""

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"Action({self.kind.name}, sev={self.severity_name!r}, "
            f"value={self.value!r}, duration={self.duration!r})"
        )


# --- States -------------------------------------------------------------------


class State(Enum):
    INIT = "INIT"  # nothing seen yet (before first value)
    NORMAL = "NORMAL"  # connected, SEVR == NO_ALARM
    ALARM = "ALARM"  # connected, SEVR >= min_severity
    DISCONNECTED = "DISCONNECTED"  # CA down


# --- State machine ------------------------------------------------------------


@dataclass
class AlarmStateMachine:
    """Pure alarm state machine.

    Construct directly with the tunables below, or via :meth:`from_settings`.
    """

    min_severity: int = MINOR
    renotify_interval_s: float = 3600.0
    disconnect_grace_s: float = 45.0
    flap_suppress_s: float = 300.0
    send_clear_email: bool = True
    alert_on_invalid: bool = True
    alert_on_disconnect: bool = True
    connect_grace_s: float = 60.0
    alert_on_never_connect: bool = True

    # --- runtime state (not configuration) ---
    state: State = field(default=State.INIT, init=False)
    connected: bool = field(default=False, init=False)
    current_severity: int | None = field(default=None, init=False)
    current_status: Any = field(default=None, init=False)
    current_value: Any = field(default=None, init=False)
    alarm_since: float | None = field(default=None, init=False)
    last_notified: float | None = field(default=None, init=False)
    last_clear_time: float | None = field(default=None, init=False)
    flapping: bool = field(default=False, init=False)
    disconnect_since: float | None = field(default=None, init=False)
    disconnect_alerted: bool = field(default=False, init=False)
    #: When the monitor started watching this PV (set via note_start). Used to
    #: detect a PV that never connects at all (typo'd name / IOC down at start).
    started_at: float | None = field(default=None, init=False)
    #: True once the never-connect alert has fired (state is then DISCONNECTED
    #: with this marker, so the normal DISCONNECT path does NOT also fire).
    never_connected: bool = field(default=False, init=False)

    @classmethod
    def from_settings(cls, settings: Any) -> "AlarmStateMachine":
        """Build a state machine from a config object exposing ``.alarm``.

        Accepts either a global ``Settings`` or a per-PV ``PVSettings`` -- both
        expose an ``.alarm`` :class:`AlarmConfig`.
        """
        alarm = settings.alarm
        return cls(
            min_severity=alarm.min_severity_int,
            renotify_interval_s=alarm.renotify_interval_s,
            disconnect_grace_s=alarm.disconnect_grace_s,
            flap_suppress_s=alarm.flap_suppress_s,
            send_clear_email=alarm.send_clear_email,
            alert_on_invalid=alarm.alert_on_invalid,
            alert_on_disconnect=alarm.alert_on_disconnect,
            connect_grace_s=alarm.connect_grace_s,
            alert_on_never_connect=alarm.alert_on_never_connect,
        )

    def note_start(self, now: float) -> None:
        """Record the start baseline for never-connect detection.

        Idempotent: the first call wins, so re-invoking it (e.g. if setup runs
        again) does not reset the grace clock.
        """
        if self.started_at is None:
            self.started_at = now

    # --- helpers ---

    def _is_alarm(self, severity: int) -> bool:
        """Whether ``severity`` should be treated as an alarm.

        INVALID is special-cased so that ``alert_on_invalid`` can disable it even
        though INVALID (3) is numerically >= any ``min_severity``.
        """
        if severity == INVALID:
            return self.alert_on_invalid
        return severity >= self.min_severity

    def _mk(self, kind: ActionKind, *, duration: float | None = None) -> Action:
        sev = self.current_severity
        return Action(
            kind=kind,
            severity=sev,
            severity_name=severity_name(sev),
            status=self.current_status,
            value=self.current_value,
            timestamp=None,
            duration=duration,
            is_invalid=(sev == INVALID),
        )

    # --- events ---

    def on_value(
        self,
        severity: int,
        status: Any,
        value: Any,
        timestamp: float | None,
        now: float,
    ) -> list[Action]:
        """Handle a new monitor update from the PV."""
        if severity is None:
            severity = NO_ALARM
        self.connected = True
        self.current_status = status
        self.current_value = value
        is_alarm = self._is_alarm(severity)

        # --- first value ever seen: INIT, or a PV that had been flagged as
        #     "never connected" now finally producing a value ---
        first_value = self.state is State.INIT or (
            self.state is State.DISCONNECTED and self.never_connected
        )
        if first_value:
            self.never_connected = False
            self.disconnect_since = None
            self.disconnect_alerted = False
            self.current_severity = severity
            if is_alarm:
                self.state = State.ALARM
                self.alarm_since = now
                self.last_notified = now
                self.flapping = False
                return [self._mk(ActionKind.STARTUP_IN_ALARM)]
            self.state = State.NORMAL
            return []  # startup in normal -> log only

        # --- DISCONNECTED: a value arrived (connection cb may have been missed) ---
        if self.state is State.DISCONNECTED:
            outage = (
                (now - self.disconnect_since) if self.disconnect_since is not None else None
            )
            self.disconnect_since = None
            self.current_severity = severity
            self.flapping = False
            self.last_clear_time = None
            actions: list[Action] = []
            # If we already told an operator the PV was DISCONNECTED, a value
            # arriving without an intervening on_connection(True) callback still
            # means comms are back -- confirm the recovery (mirrors on_connection).
            if self.disconnect_alerted and self.alert_on_disconnect:
                actions.append(
                    Action(
                        kind=ActionKind.RECONNECT,
                        duration=outage,
                        severity_name=severity_name(None),
                    )
                )
            self.disconnect_alerted = False
            if is_alarm:
                self.state = State.ALARM
                self.alarm_since = now
                self.last_notified = now
                actions.append(self._mk(ActionKind.ALARM))
                return actions
            self.state = State.NORMAL
            return actions

        # --- NORMAL ---
        if self.state is State.NORMAL:
            if not is_alarm:
                self.current_severity = severity
                return []
            # NORMAL -> ALARM
            self.current_severity = severity
            self.state = State.ALARM
            self.alarm_since = now
            self.last_notified = now
            is_flap = (
                self.last_clear_time is not None
                and (now - self.last_clear_time) < self.flap_suppress_s
            )
            if is_flap:
                if not self.flapping:
                    self.flapping = True
                    return [self._mk(ActionKind.FLAP)]
                return []  # already announced flapping -> single notice
            self.flapping = False
            return [self._mk(ActionKind.ALARM)]

        # --- ALARM ---
        if self.state is State.ALARM:
            if severity == INVALID and not self.alert_on_invalid:
                # An active alarm produced an INVALID (unreliable) reading while
                # INVALID alerting is disabled. Hold in ALARM: do NOT emit a
                # false CLEAR, and keep the last real alarm severity so later
                # escalation/clear logic and "still in alarm" reminders stay
                # correct once genuine readings resume.
                return []
            if is_alarm:
                prev = self.current_severity if self.current_severity is not None else severity
                self.current_severity = severity
                if severity > prev:
                    # escalation: email immediately even within cooldown
                    self.last_notified = now
                    self.flapping = False
                    return [self._mk(ActionKind.ESCALATE)]
                # same or de-escalated but still an alarm: no email
                return []
            # ALARM -> NORMAL (clear)
            duration = (now - self.alarm_since) if self.alarm_since is not None else 0.0
            was_flapping = self.flapping
            self.state = State.NORMAL
            self.current_severity = severity
            self.last_clear_time = now
            self.alarm_since = None
            self.last_notified = None
            if was_flapping:
                return []  # suppress clear spam during a flapping episode
            if self.send_clear_email:
                return [self._mk(ActionKind.CLEAR, duration=duration)]
            return []

        return []  # pragma: no cover - unreachable

    def on_connection(self, connected: bool, now: float) -> list[Action]:
        """Handle a CA connection state change."""
        if connected:
            if self.connected:
                return []  # already connected
            self.connected = True
            if self.state is State.DISCONNECTED and not self.never_connected:
                # Genuine reconnect after a real prior connection.
                outage = (
                    (now - self.disconnect_since)
                    if self.disconnect_since is not None
                    else None
                )
                self.disconnect_since = None
                actions: list[Action] = []
                if self.disconnect_alerted and self.alert_on_disconnect:
                    actions.append(
                        Action(
                            kind=ActionKind.RECONNECT,
                            duration=outage,
                            severity_name=severity_name(None),
                        )
                    )
                self.disconnect_alerted = False
                # Re-evaluate fresh once the next value arrives.
                self.state = State.NORMAL
                self.current_severity = None
                self.flapping = False
                self.last_clear_time = None
                self.alarm_since = None
                self.last_notified = None
                return actions
            # First-ever connect (state INIT) OR the first connect after a
            # never-connected alert. Reset to INIT so the next value uses the
            # normal startup semantics (startup-in-alarm once / startup-normal
            # log-only); no RECONNECT is sent because it was never connected.
            self.state = State.INIT
            self.never_connected = False
            self.disconnect_since = None
            self.disconnect_alerted = False
            self.current_severity = None
            self.flapping = False
            self.last_clear_time = None
            self.alarm_since = None
            self.last_notified = None
            return []

        # connected == False
        if not self.connected:
            return []  # already disconnected / never connected
        self.connected = False
        self.state = State.DISCONNECTED
        self.never_connected = False  # this is a real disconnect, not never-connect
        self.disconnect_since = now
        self.disconnect_alerted = False
        # Reset alarm bookkeeping so a reconnect is evaluated fresh; do NOT emit
        # a CLEAR here -- losing comms is not the same as the alarm resolving.
        self.alarm_since = None
        self.last_notified = None
        self.flapping = False
        self.last_clear_time = None
        self.current_severity = None
        return []

    def tick(self, now: float) -> list[Action]:
        """Handle time-based transitions. Called on a fixed interval."""
        actions: list[Action] = []

        # Never-connect expiry: the PV has never connected within the grace
        # period (typo'd name / IOC down at startup). Emit ONE alert and move to
        # DISCONNECTED with the never_connected marker so the normal DISCONNECT
        # path (which needs disconnect_since) does NOT also fire and it will not
        # re-alert.
        if (
            self.state is State.INIT
            and self.alert_on_never_connect
            and self.started_at is not None
            and (now - self.started_at) >= self.connect_grace_s
        ):
            duration = now - self.started_at
            self.state = State.DISCONNECTED
            self.never_connected = True
            self.disconnect_alerted = True
            self.disconnect_since = None
            actions.append(
                Action(
                    kind=ActionKind.NEVER_CONNECTED,
                    duration=duration,
                    severity_name=severity_name(None),
                )
            )
            return actions

        # Disconnect grace expiry.
        if (
            self.state is State.DISCONNECTED
            and not self.disconnect_alerted
            and self.disconnect_since is not None
            and self.alert_on_disconnect
            and (now - self.disconnect_since) >= self.disconnect_grace_s
        ):
            self.disconnect_alerted = True
            actions.append(
                Action(
                    kind=ActionKind.DISCONNECT,
                    duration=now - self.disconnect_since,
                    severity_name=severity_name(None),
                )
            )

        # Re-notify while still in alarm.
        if (
            self.state is State.ALARM
            and self.last_notified is not None
            and (now - self.last_notified) >= self.renotify_interval_s
        ):
            self.last_notified = now
            self.flapping = False  # a sustained alarm is not "flapping"
            actions.append(self._mk(ActionKind.RENOTIFY))

        # Flap resolution: stayed NORMAL long enough after a flapping episode.
        if (
            self.flapping
            and self.state is State.NORMAL
            and self.last_clear_time is not None
            and (now - self.last_clear_time) >= self.flap_suppress_s
        ):
            self.flapping = False
            self.last_clear_time = None

        return actions
