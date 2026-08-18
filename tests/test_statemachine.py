"""Unit tests for the pure AlarmStateMachine.

No epics, no smtp -- just the state machine driven with a fake clock.
Every behaviour row from the design brief is asserted here.
"""

from __future__ import annotations

import pytest

from pv_alarm.statemachine import (
    INVALID,
    MAJOR,
    MINOR,
    NO_ALARM,
    ActionKind,
    AlarmStateMachine,
    State,
)


def make_sm(**overrides) -> AlarmStateMachine:
    params = dict(
        min_severity=MINOR,
        renotify_interval_s=3600.0,
        disconnect_grace_s=45.0,
        flap_suppress_s=300.0,
        send_clear_email=True,
        alert_on_invalid=True,
        alert_on_disconnect=True,
    )
    params.update(overrides)
    return AlarmStateMachine(**params)


def kinds(actions) -> list[ActionKind]:
    return [a.kind for a in actions]


# --- startup ------------------------------------------------------------------


def test_startup_in_normal_logs_only(clock):
    sm = make_sm()
    assert sm.on_connection(True, now=clock()) == []
    actions = sm.on_value(NO_ALARM, "NO_ALARM", "OK", None, now=clock())
    assert actions == []
    assert sm.state is State.NORMAL


def test_startup_in_alarm_emits_once(clock):
    sm = make_sm()
    assert sm.on_connection(True, now=clock()) == []
    actions = sm.on_value(MAJOR, "HIHI", "HIGH", None, now=clock())
    assert kinds(actions) == [ActionKind.STARTUP_IN_ALARM]
    assert actions[0].severity == MAJOR
    assert sm.state is State.ALARM
    # A subsequent same-severity update does NOT re-emit startup.
    assert sm.on_value(MAJOR, "HIHI", "HIGH", None, now=clock()) == []


# --- NORMAL -> ALARM and cooldown/escalation ----------------------------------


def _to_normal(sm, clock):
    sm.on_connection(True, now=clock())
    sm.on_value(NO_ALARM, "NO_ALARM", "OK", None, now=clock())


def test_normal_to_alarm_emails_immediately(clock):
    sm = make_sm()
    _to_normal(sm, clock)
    actions = sm.on_value(MINOR, "HIGH", "warn", None, now=clock())
    assert kinds(actions) == [ActionKind.ALARM]
    assert sm.state is State.ALARM
    assert sm.alarm_since == clock()
    assert sm.last_notified == clock()


def test_alarm_same_severity_no_email_per_update(clock):
    sm = make_sm()
    _to_normal(sm, clock)
    sm.on_value(MINOR, "HIGH", "warn", None, now=clock())
    clock.advance(10)
    # same severity, another monitor update -> no email
    assert sm.on_value(MINOR, "HIGH", "warn", None, now=clock()) == []


def test_renotify_only_after_interval(clock):
    sm = make_sm(renotify_interval_s=3600.0)
    _to_normal(sm, clock)
    sm.on_value(MINOR, "HIGH", "warn", None, now=clock())
    # before interval: tick is silent
    clock.advance(3599)
    assert sm.tick(now=clock()) == []
    # at/after interval: one RENOTIFY, and last_notified resets
    clock.advance(1)
    actions = sm.tick(now=clock())
    assert kinds(actions) == [ActionKind.RENOTIFY]
    assert sm.last_notified == clock()
    # not again immediately
    clock.advance(1)
    assert sm.tick(now=clock()) == []


def test_escalation_emails_within_cooldown(clock):
    sm = make_sm()
    _to_normal(sm, clock)
    sm.on_value(MINOR, "HIGH", "warn", None, now=clock())
    clock.advance(5)  # well within renotify cooldown
    actions = sm.on_value(MAJOR, "HIHI", "high", None, now=clock())
    assert kinds(actions) == [ActionKind.ESCALATE]
    assert actions[0].severity == MAJOR
    assert sm.last_notified == clock()


def test_deescalation_still_alarm_no_email(clock):
    sm = make_sm()
    _to_normal(sm, clock)
    sm.on_value(MAJOR, "HIHI", "high", None, now=clock())
    # MAJOR -> MINOR while still in alarm: no email
    assert sm.on_value(MINOR, "HIGH", "warn", None, now=clock()) == []
    assert sm.state is State.ALARM


# --- clear --------------------------------------------------------------------


def test_alarm_to_normal_clear_with_duration(clock):
    sm = make_sm()
    _to_normal(sm, clock)
    sm.on_value(MAJOR, "HIHI", "high", None, now=clock())
    clock.advance(120)
    actions = sm.on_value(NO_ALARM, "NO_ALARM", "OK", None, now=clock())
    assert kinds(actions) == [ActionKind.CLEAR]
    assert actions[0].duration == pytest.approx(120.0)
    assert sm.state is State.NORMAL


def test_no_clear_email_when_disabled(clock):
    sm = make_sm(send_clear_email=False)
    _to_normal(sm, clock)
    sm.on_value(MAJOR, "HIHI", "high", None, now=clock())
    assert sm.on_value(NO_ALARM, "NO_ALARM", "OK", None, now=clock()) == []
    assert sm.state is State.NORMAL


# --- flapping -----------------------------------------------------------------


def test_flap_single_notice_and_suppression(clock):
    sm = make_sm(flap_suppress_s=300.0)
    _to_normal(sm, clock)
    # cycle 1: a real alarm + clear
    assert kinds(sm.on_value(MINOR, "HIGH", "w", None, now=clock())) == [ActionKind.ALARM]
    clock.advance(5)
    assert kinds(sm.on_value(NO_ALARM, "OK", "ok", None, now=clock())) == [ActionKind.CLEAR]

    # cycle 2 (within flap window): single FLAP notice instead of a fresh ALARM
    clock.advance(5)
    assert kinds(sm.on_value(MINOR, "HIGH", "w", None, now=clock())) == [ActionKind.FLAP]
    clock.advance(5)
    # clear during flapping is suppressed
    assert sm.on_value(NO_ALARM, "OK", "ok", None, now=clock()) == []

    # cycle 3 (still within window): no further notices -- single flapping notice
    clock.advance(5)
    assert sm.on_value(MINOR, "HIGH", "w", None, now=clock()) == []
    clock.advance(5)
    assert sm.on_value(NO_ALARM, "OK", "ok", None, now=clock()) == []


def test_flap_resolves_after_stable_normal(clock):
    sm = make_sm(flap_suppress_s=300.0)
    _to_normal(sm, clock)
    sm.on_value(MINOR, "HIGH", "w", None, now=clock())
    clock.advance(1)
    sm.on_value(NO_ALARM, "OK", "ok", None, now=clock())
    clock.advance(1)
    sm.on_value(MINOR, "HIGH", "w", None, now=clock())  # FLAP
    clock.advance(1)
    sm.on_value(NO_ALARM, "OK", "ok", None, now=clock())  # suppressed
    assert sm.flapping is True
    # stay normal beyond flap_suppress_s -> flapping resolves in tick
    clock.advance(301)
    sm.tick(now=clock())
    assert sm.flapping is False
    # a new alarm now is a fresh ALARM again
    clock.advance(1)
    assert kinds(sm.on_value(MINOR, "HIGH", "w", None, now=clock())) == [ActionKind.ALARM]


# --- disconnect / reconnect ---------------------------------------------------


def test_disconnect_alert_only_after_grace(clock):
    sm = make_sm(disconnect_grace_s=45.0)
    _to_normal(sm, clock)
    assert sm.on_connection(False, now=clock()) == []
    assert sm.state is State.DISCONNECTED
    clock.advance(44)
    assert sm.tick(now=clock()) == []  # still within grace
    clock.advance(1)  # now 45s
    actions = sm.tick(now=clock())
    assert kinds(actions) == [ActionKind.DISCONNECT]
    assert actions[0].duration == pytest.approx(45.0)
    # does not repeat
    clock.advance(10)
    assert sm.tick(now=clock()) == []


def test_reconnect_within_grace_cancels_disconnect(clock):
    sm = make_sm(disconnect_grace_s=45.0)
    _to_normal(sm, clock)
    sm.on_connection(False, now=clock())
    clock.advance(20)  # within grace
    assert sm.on_connection(True, now=clock()) == []  # no DISCONNECT, no RECONNECT
    clock.advance(60)
    assert sm.tick(now=clock()) == []  # nothing fires later either


def test_reconnect_notice_after_disconnect_alert(clock):
    sm = make_sm(disconnect_grace_s=45.0)
    _to_normal(sm, clock)
    sm.on_connection(False, now=clock())
    clock.advance(45)
    assert kinds(sm.tick(now=clock())) == [ActionKind.DISCONNECT]
    clock.advance(5)
    actions = sm.on_connection(True, now=clock())
    assert kinds(actions) == [ActionKind.RECONNECT]


def test_reconnect_in_alarm_treated_as_fresh_alarm(clock):
    sm = make_sm(disconnect_grace_s=45.0)
    _to_normal(sm, clock)
    sm.on_value(MAJOR, "HIHI", "high", None, now=clock())  # ALARM (email)
    sm.on_connection(False, now=clock())  # comms lost -- NO clear email
    clock.advance(45)
    assert kinds(sm.tick(now=clock())) == [ActionKind.DISCONNECT]
    clock.advance(5)
    assert kinds(sm.on_connection(True, now=clock())) == [ActionKind.RECONNECT]
    # value comes back still in alarm -> fresh ALARM
    actions = sm.on_value(MAJOR, "HIHI", "high", None, now=clock())
    assert kinds(actions) == [ActionKind.ALARM]


def test_disconnect_while_in_alarm_emits_no_clear(clock):
    sm = make_sm()
    _to_normal(sm, clock)
    sm.on_value(MAJOR, "HIHI", "high", None, now=clock())
    assert sm.on_connection(False, now=clock()) == []  # no CLEAR on comms loss


def test_disconnect_disabled_no_alert(clock):
    sm = make_sm(alert_on_disconnect=False, disconnect_grace_s=1.0)
    _to_normal(sm, clock)
    sm.on_connection(False, now=clock())
    clock.advance(100)
    assert sm.tick(now=clock()) == []
    # and no reconnect notice either
    assert sm.on_connection(True, now=clock()) == []


# --- INVALID and min_severity -------------------------------------------------


def test_invalid_while_connected_is_alarm_with_distinct_flag(clock):
    sm = make_sm()
    _to_normal(sm, clock)
    actions = sm.on_value(INVALID, "UDF", None, None, now=clock())
    assert kinds(actions) == [ActionKind.ALARM]
    assert actions[0].is_invalid is True
    assert actions[0].severity == INVALID


def test_invalid_ignored_when_alert_on_invalid_false(clock):
    sm = make_sm(alert_on_invalid=False)
    _to_normal(sm, clock)
    # INVALID must NOT trigger an alarm when disabled
    assert sm.on_value(INVALID, "UDF", None, None, now=clock()) == []
    assert sm.state is State.NORMAL


def test_min_severity_major_ignores_minor(clock):
    sm = make_sm(min_severity=MAJOR)
    _to_normal(sm, clock)
    assert sm.on_value(MINOR, "HIGH", "w", None, now=clock()) == []
    assert sm.state is State.NORMAL
    # MAJOR does alarm
    assert kinds(sm.on_value(MAJOR, "HIHI", "high", None, now=clock())) == [ActionKind.ALARM]


def test_alarm_going_invalid_holds_without_false_clear(clock):
    # FIX 1: an active alarm that goes INVALID (unreliable reading) with
    # alert_on_invalid disabled must NOT emit a false "returned to normal" clear.
    sm = make_sm(alert_on_invalid=False)
    _to_normal(sm, clock)
    assert kinds(sm.on_value(MAJOR, "HIHI", "high", None, now=clock())) == [ActionKind.ALARM]
    assert sm.state is State.ALARM
    # INVALID arrives: hold in ALARM, emit nothing, keep the last real severity.
    clock.advance(10)
    assert sm.on_value(INVALID, "UDF", None, None, now=clock()) == []
    assert sm.state is State.ALARM
    assert sm.current_severity == MAJOR
    # A genuine NO_ALARM afterwards clears normally.
    clock.advance(10)
    actions = sm.on_value(NO_ALARM, "NO_ALARM", "OK", None, now=clock())
    assert kinds(actions) == [ActionKind.CLEAR]
    assert sm.state is State.NORMAL


def test_alarm_going_invalid_when_enabled_still_alarms(clock):
    # FIX 1 guard must NOT change the alert_on_invalid=True behaviour: INVALID
    # is a genuine alarm, so escalating MINOR -> INVALID still emits ESCALATE.
    sm = make_sm(alert_on_invalid=True)
    _to_normal(sm, clock)
    assert kinds(sm.on_value(MINOR, "HIGH", "warn", None, now=clock())) == [ActionKind.ALARM]
    clock.advance(5)
    actions = sm.on_value(INVALID, "UDF", None, None, now=clock())
    assert kinds(actions) == [ActionKind.ESCALATE]
    assert actions[0].is_invalid is True
    assert sm.current_severity == INVALID


def test_value_only_recovery_after_disconnect_alert_emits_reconnect(clock):
    # FIX 3: a value arrives with NO intervening on_connection(True) after a
    # DISCONNECT alert -> synthesize a RECONNECT and clear disconnect_alerted.
    sm = make_sm(disconnect_grace_s=45.0)
    _to_normal(sm, clock)
    sm.on_connection(False, now=clock())
    clock.advance(45)
    assert kinds(sm.tick(now=clock())) == [ActionKind.DISCONNECT]
    assert sm.disconnect_alerted is True
    # value-only recovery (recovered value is normal)
    clock.advance(5)
    actions = sm.on_value(NO_ALARM, "NO_ALARM", "OK", None, now=clock())
    assert kinds(actions) == [ActionKind.RECONNECT]
    assert sm.disconnect_alerted is False
    assert sm.state is State.NORMAL


def test_value_only_recovery_in_alarm_emits_reconnect_then_alarm(clock):
    # FIX 3: if the recovered value is itself in alarm, RECONNECT is followed by
    # a fresh ALARM (consistent with the on_connection(True) + value flow).
    sm = make_sm(disconnect_grace_s=45.0)
    _to_normal(sm, clock)
    sm.on_connection(False, now=clock())
    clock.advance(45)
    assert kinds(sm.tick(now=clock())) == [ActionKind.DISCONNECT]
    clock.advance(5)
    actions = sm.on_value(MAJOR, "HIHI", "high", None, now=clock())
    assert kinds(actions) == [ActionKind.RECONNECT, ActionKind.ALARM]
    assert sm.disconnect_alerted is False
    assert sm.state is State.ALARM


def test_value_only_recovery_without_alert_no_reconnect(clock):
    # FIX 3: no DISCONNECT alert was sent (within grace) -> no RECONNECT either.
    sm = make_sm(disconnect_grace_s=45.0)
    _to_normal(sm, clock)
    sm.on_connection(False, now=clock())
    clock.advance(20)  # within grace, so no DISCONNECT alert fired
    actions = sm.on_value(NO_ALARM, "NO_ALARM", "OK", None, now=clock())
    assert actions == []
    assert sm.state is State.NORMAL


def test_startup_in_alarm_via_invalid_disabled_is_normal(clock):
    sm = make_sm(alert_on_invalid=False)
    sm.on_connection(True, now=clock())
    # first value is INVALID but alert_on_invalid is off -> normal startup
    assert sm.on_value(INVALID, "UDF", None, None, now=clock()) == []
    assert sm.state is State.NORMAL


# --- never-connect ------------------------------------------------------------


def test_note_start_is_idempotent(clock):
    sm = make_sm(connect_grace_s=60.0)
    sm.note_start(now=clock())
    first = sm.started_at
    clock.advance(30)
    sm.note_start(now=clock())  # first call wins
    assert sm.started_at == first


def test_never_connect_emits_once_after_grace(clock):
    sm = make_sm(connect_grace_s=60.0)
    sm.note_start(now=clock())
    clock.advance(59)
    assert sm.tick(now=clock()) == []  # still within grace
    clock.advance(1)  # now exactly 60s
    actions = sm.tick(now=clock())
    assert kinds(actions) == [ActionKind.NEVER_CONNECTED]
    assert actions[0].duration == pytest.approx(60.0)
    # does not repeat
    clock.advance(120)
    assert sm.tick(now=clock()) == []


def test_never_connect_not_fired_without_note_start(clock):
    sm = make_sm(connect_grace_s=1.0)
    # note_start never called -> started_at stays None -> no alert
    clock.advance(1000)
    assert sm.tick(now=clock()) == []
    assert sm.state is State.INIT


def test_connect_within_grace_no_never_connect(clock):
    sm = make_sm(connect_grace_s=60.0)
    sm.note_start(now=clock())
    clock.advance(10)
    assert sm.on_connection(True, now=clock()) == []  # first connect, wait for value
    assert sm.on_value(NO_ALARM, "NO_ALARM", "OK", None, now=clock()) == []
    assert sm.state is State.NORMAL
    clock.advance(120)  # well past the grace period
    assert sm.tick(now=clock()) == []  # no never-connect alert after connecting


def test_never_connected_then_connects_in_alarm_is_startup(clock):
    sm = make_sm(connect_grace_s=60.0)
    sm.note_start(now=clock())
    clock.advance(60)
    assert kinds(sm.tick(now=clock())) == [ActionKind.NEVER_CONNECTED]
    assert sm.never_connected is True
    # It finally connects: first-connect semantics, NOT a reconnect notice.
    clock.advance(5)
    assert sm.on_connection(True, now=clock()) == []
    assert sm.never_connected is False
    # First value is an alarm -> STARTUP_IN_ALARM (not a fresh ALARM).
    actions = sm.on_value(MAJOR, "HIHI", "high", None, now=clock())
    assert kinds(actions) == [ActionKind.STARTUP_IN_ALARM]
    assert sm.state is State.ALARM


def test_never_connected_then_value_arrives_is_startup(clock):
    # A value can arrive without a preceding connection callback.
    sm = make_sm(connect_grace_s=60.0)
    sm.note_start(now=clock())
    clock.advance(60)
    assert kinds(sm.tick(now=clock())) == [ActionKind.NEVER_CONNECTED]
    clock.advance(5)
    actions = sm.on_value(NO_ALARM, "NO_ALARM", "OK", None, now=clock())
    assert actions == []  # startup-normal -> log only
    assert sm.state is State.NORMAL
    assert sm.never_connected is False


def test_never_connect_disabled(clock):
    sm = make_sm(connect_grace_s=60.0, alert_on_never_connect=False)
    sm.note_start(now=clock())
    clock.advance(600)
    assert sm.tick(now=clock()) == []
    assert sm.state is State.INIT
