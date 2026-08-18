"""Integration-ish tests for CAMonitor with a FAKE epics.PV.

No real Channel Access, no real mail. A fake PV captures the callbacks the
monitor wires up; the tests fire those callbacks (exactly as pyepics would) and
assert which emails the monitor sends via a RecordingNotifier.
"""

from __future__ import annotations

import textwrap

import pytest

# epics is imported at module import of pv_alarm.monitor; skip gracefully if
# pyepics is unavailable (importing it does NOT open any CA connection).
pytest.importorskip("epics")

from pv_alarm.config import load_config  # noqa: E402
from pv_alarm.monitor import CAMonitor  # noqa: E402
from pv_alarm.notifier import RecordingNotifier  # noqa: E402
from pv_alarm.statemachine import MAJOR, MINOR, NO_ALARM  # noqa: E402

PV_NAME = "LN:C:DewarPressHighLive"


class FakePV:
    """Minimal stand-in for epics.PV that records and exposes callbacks."""

    def __init__(self, name, callback, connection_callback):
        self.pvname = name
        self.callback = callback
        self.connection_callback = connection_callback
        self.connected = False
        self.disconnected = False

    # --- helpers used by tests to simulate CA events ---
    def fire_connection(self, conn: bool):
        self.connected = conn
        self.connection_callback(pvname=self.pvname, conn=conn)

    def fire_value(self, severity, value="v", status="s", timestamp=None):
        self.callback(
            pvname=self.pvname,
            value=value,
            severity=severity,
            status=status,
            timestamp=timestamp,
        )

    def disconnect(self):
        self.disconnected = True


def write_config(tmp_path, **overrides) -> str:
    body = textwrap.dedent(
        """
        [pv]
        name = "LN:C:DewarPressHighLive"
        [ca]
        addr_list = "10.0.0.1"
        auto_addr_list = "YES"
        [alarm]
        min_severity = "MINOR"
        renotify_interval_s = 3600
        disconnect_grace_s = 45
        flap_suppress_s = 300
        send_clear_email = true
        alert_on_invalid = true
        alert_on_disconnect = true
        [email]
        smtp_method = "sendmail"
        from_addr = "from@example.org"
        recipients = ["to@example.org"]
        subject_prefix = "[DEWAR ALARM]"
        [heartbeat]
        enabled = true
        file = "logs/heartbeat"
        stale_after_s = 900
        """
    )
    path = tmp_path / "config.toml"
    path.write_text(body)
    return str(path)


@pytest.fixture
def wired(tmp_path, clock):
    """Return (monitor, fake_pv, notifier) with setup() already run.

    Single-PV config; the notifier_factory returns one shared RecordingNotifier
    so the existing single-PV assertions on ``notifier.messages`` keep working.
    """
    settings = load_config(write_config(tmp_path))
    notifier = RecordingNotifier()
    created = {}

    def pv_factory(name, callback, connection_callback):
        pv = FakePV(name, callback, connection_callback)
        created["pv"] = pv
        return pv

    monitor = CAMonitor(
        settings,
        lambda email_config: notifier,  # notifier_factory -> shared notifier
        clock=clock,
        pv_factory=pv_factory,
        lockfile=tmp_path / "run" / "test.lock",
    )
    assert monitor.setup() is True
    return monitor, created["pv"], notifier


# --- multi-PV helpers ---------------------------------------------------------

TWO_PV_CONFIG = textwrap.dedent(
    """
    [ca]
    addr_list = "10.0.0.1"
    auto_addr_list = "YES"
    [alarm]
    min_severity = "MINOR"
    renotify_interval_s = 3600
    disconnect_grace_s = 45
    flap_suppress_s = 300
    send_clear_email = true
    alert_on_invalid = true
    alert_on_disconnect = true
    connect_grace_s = 60
    alert_on_never_connect = true
    [email]
    smtp_method = "sendmail"
    from_addr = "from@example.org"
    recipients = ["global@example.org"]
    subject_prefix = "[DEWAR ALARM]"
    [[pv]]
    name = "PV:A"
    recipients = ["a@example.org"]
    [[pv]]
    name = "PV:B"
    recipients = ["b@example.org"]
    [heartbeat]
    enabled = true
    file = "logs/heartbeat"
    stale_after_s = 900
    """
)


def build_multi_monitor(tmp_path, clock, config_text=TWO_PV_CONFIG):
    """Build a CAMonitor with per-PV FakePVs and per-PV RecordingNotifiers.

    Returns (monitor, pvs_by_name, notifiers_by_recipients). The PVs are created
    only after setup() runs; notifiers are created eagerly in __init__.
    """
    path = tmp_path / "config.toml"
    path.write_text(config_text)
    settings = load_config(str(path))

    pvs = {}

    def pv_factory(name, callback, connection_callback):
        pv = FakePV(name, callback, connection_callback)
        pvs[name] = pv
        return pv

    notifiers = {}

    def notifier_factory(email_config):
        n = RecordingNotifier()
        notifiers[tuple(email_config.recipients)] = n
        return n

    monitor = CAMonitor(
        settings,
        notifier_factory,
        clock=clock,
        pv_factory=pv_factory,
        lockfile=tmp_path / "run" / "test.lock",
    )
    return monitor, pvs, notifiers


# --- happy path: connect -> alarm -> clear ------------------------------------


def test_connect_alarm_clear(wired, clock):
    monitor, pv, notifier = wired

    pv.fire_connection(True)
    pv.fire_value(NO_ALARM)  # startup normal -> no email
    monitor.dispatch_pending()
    assert notifier.messages == []

    pv.fire_value(MAJOR)  # NORMAL -> ALARM
    monitor.dispatch_pending()
    assert len(notifier.messages) == 1
    assert "ALARM" in notifier.subjects[0]

    clock.advance(90)
    pv.fire_value(NO_ALARM)  # ALARM -> NORMAL (clear)
    monitor.dispatch_pending()
    assert len(notifier.messages) == 2
    assert "CLEARED" in notifier.subjects[1]


def test_startup_in_alarm_emits_once(wired, clock):
    monitor, pv, notifier = wired
    pv.fire_connection(True)
    pv.fire_value(MAJOR)  # first value is an alarm -> STARTUP_IN_ALARM
    monitor.dispatch_pending()
    assert len(notifier.messages) == 1
    assert "STARTUP" in notifier.subjects[0] or "AT STARTUP" in notifier.subjects[0]


def test_renotify_via_tick(wired, clock):
    monitor, pv, notifier = wired
    pv.fire_connection(True)
    pv.fire_value(MINOR)
    monitor.dispatch_pending()
    assert len(notifier.messages) == 1  # initial ALARM

    clock.advance(3600)
    monitor.tick()
    monitor.dispatch_pending()
    assert len(notifier.messages) == 2
    assert "STILL IN ALARM" in notifier.subjects[1]


# --- disconnect -> grace expiry -> reconnect ----------------------------------


def test_disconnect_grace_then_reconnect(wired, clock):
    monitor, pv, notifier = wired
    pv.fire_connection(True)
    pv.fire_value(NO_ALARM)
    monitor.dispatch_pending()
    assert notifier.messages == []

    pv.fire_connection(False)  # comms lost
    monitor.dispatch_pending()
    assert notifier.messages == []  # nothing yet -- within grace

    clock.advance(30)
    monitor.tick()
    monitor.dispatch_pending()
    assert notifier.messages == []  # still within grace

    clock.advance(20)  # total 50s > 45s grace
    monitor.tick()
    monitor.dispatch_pending()
    assert len(notifier.messages) == 1
    assert "DISCONNECTED" in notifier.subjects[0]

    clock.advance(5)
    pv.fire_connection(True)  # reconnect notice
    monitor.dispatch_pending()
    assert len(notifier.messages) == 2
    assert "RECONNECTED" in notifier.subjects[1]

    pv.fire_value(MAJOR)  # reconnect-in-alarm -> fresh ALARM
    monitor.dispatch_pending()
    assert len(notifier.messages) == 3
    assert "ALARM" in notifier.subjects[2]


def test_reconnect_within_grace_no_emails(wired, clock):
    monitor, pv, notifier = wired
    pv.fire_connection(True)
    pv.fire_value(NO_ALARM)
    pv.fire_connection(False)
    clock.advance(10)
    pv.fire_connection(True)  # reconnect before grace
    pv.fire_value(NO_ALARM)
    monitor.dispatch_pending()
    assert notifier.messages == []


# --- infrastructure: heartbeat + single-instance lock -------------------------


def test_heartbeat_written_on_tick(wired):
    monitor, pv, notifier = wired
    hb = monitor.settings.heartbeat.file
    assert not hb.exists()
    monitor.tick()
    assert hb.exists()
    assert hb.read_text().strip() != ""


def test_single_instance_lock(tmp_path, clock):
    settings = load_config(write_config(tmp_path))
    lockfile = tmp_path / "run" / "test.lock"

    def factory(name, cb, ccb):
        return FakePV(name, cb, ccb)

    def notifier_factory(email_config):
        return RecordingNotifier()

    m1 = CAMonitor(settings, notifier_factory, clock=clock, pv_factory=factory, lockfile=lockfile)
    m2 = CAMonitor(settings, notifier_factory, clock=clock, pv_factory=factory, lockfile=lockfile)

    assert m1.acquire_lock() is True
    assert m2.acquire_lock() is False  # second instance cannot take the lock
    assert m2.setup() is False  # ...and setup declines cleanly
    m1.release_lock()
    assert m2.acquire_lock() is True  # released -> now available
    m2.release_lock()


# --- multi-PV: routing, isolation, one-lock/one-heartbeat, never-connect ------


def test_two_pv_routing(tmp_path, clock):
    monitor, pvs, notifiers = build_multi_monitor(tmp_path, clock)
    assert monitor.setup() is True
    a = notifiers[("a@example.org",)]
    b = notifiers[("b@example.org",)]

    # Event on A -> only A's recipients get mail; B stays silent.
    pvs["PV:A"].fire_connection(True)
    pvs["PV:A"].fire_value(MAJOR)
    monitor.dispatch_pending()
    assert len(a.messages) == 1
    assert "PV:A" in a.subjects[0]
    assert "ALARM" in a.subjects[0]
    assert b.messages == []

    # Now an event on B -> only B.
    pvs["PV:B"].fire_connection(True)
    pvs["PV:B"].fire_value(MAJOR)
    monitor.dispatch_pending()
    assert len(b.messages) == 1
    assert "PV:B" in b.subjects[0]
    assert len(a.messages) == 1  # A unchanged


def test_per_pv_startup_in_alarm(tmp_path, clock):
    monitor, pvs, notifiers = build_multi_monitor(tmp_path, clock)
    assert monitor.setup() is True
    a = notifiers[("a@example.org",)]
    b = notifiers[("b@example.org",)]

    pvs["PV:A"].fire_connection(True)
    pvs["PV:A"].fire_value(MAJOR)  # first value is an alarm -> STARTUP_IN_ALARM
    monitor.dispatch_pending()
    assert len(a.messages) == 1
    assert "STARTUP" in a.subjects[0] or "AT STARTUP" in a.subjects[0]
    assert b.messages == []


def test_tick_failure_isolation(tmp_path, clock):
    """One PV's tick raising must not stop the other's tick or the heartbeat."""
    monitor, pvs, notifiers = build_multi_monitor(tmp_path, clock)
    assert monitor.setup() is True
    a = notifiers[("a@example.org",)]
    b = notifiers[("b@example.org",)]

    # Put B into alarm so a later tick would produce a RENOTIFY for B.
    pvs["PV:B"].fire_connection(True)
    pvs["PV:B"].fire_value(MINOR)
    monitor.dispatch_pending()
    assert len(b.messages) == 1  # initial ALARM

    # Make PV:A's state machine tick blow up.
    def boom(now):
        raise RuntimeError("tick boom")

    monitor._watches["PV:A"].sm.tick = boom

    hb = monitor.settings.heartbeat.file
    if hb.exists():
        hb.unlink()

    clock.advance(3600)
    monitor.tick()  # must not raise despite PV:A
    monitor.dispatch_pending()

    assert len(b.messages) == 2  # B still got its RENOTIFY
    assert "STILL IN ALARM" in b.subjects[1]
    assert hb.exists()  # heartbeat still written after the failing tick


def test_dispatch_failure_isolation(tmp_path, clock):
    """One PV's notifier raising on send must not stop delivery to the other."""
    monitor, pvs, notifiers = build_multi_monitor(tmp_path, clock)
    assert monitor.setup() is True
    a = notifiers[("a@example.org",)]
    b = notifiers[("b@example.org",)]

    def boom_send(subject, body):
        raise RuntimeError("send boom")

    a.send = boom_send

    pvs["PV:A"].fire_connection(True)
    pvs["PV:A"].fire_value(MAJOR)
    pvs["PV:B"].fire_connection(True)
    pvs["PV:B"].fire_value(MAJOR)
    monitor.dispatch_pending()  # A raises inside _dispatch_one (caught); B delivered

    assert len(b.messages) == 1
    assert "PV:B" in b.subjects[0]


def test_one_lock_and_one_heartbeat_regardless_of_n(tmp_path, clock):
    monitor, pvs, notifiers = build_multi_monitor(tmp_path, clock)
    assert monitor.setup() is True
    assert len(monitor._watches) == 2

    # All watches share the single heartbeat path.
    assert {w for w in (monitor._hb_path,)} == {monitor.settings.heartbeat.file}
    monitor.tick()
    hb = monitor.settings.heartbeat.file
    assert hb.exists()
    # Exactly one heartbeat file in the logs dir.
    assert list(hb.parent.glob("heartbeat*")) == [hb]

    # One lock for the whole process: a second monitor cannot take it.
    monitor2, _pvs2, _n2 = build_multi_monitor(tmp_path, clock)
    assert monitor2.setup() is False


def test_unknown_pvname_callback_logged_no_email(tmp_path, clock, caplog):
    monitor, pvs, notifiers = build_multi_monitor(tmp_path, clock)
    assert monitor.setup() is True

    with caplog.at_level("WARNING"):
        monitor._on_value_change(pvname="PV:UNKNOWN", value="x", severity=MAJOR)
        monitor._on_connection_change(pvname="PV:UNKNOWN", conn=True)
    monitor.dispatch_pending()

    # No email to anyone, and no crash.
    assert all(n.messages == [] for n in notifiers.values())
    assert any("unknown PV" in r.message for r in caplog.records)


def test_never_connect_after_grace(tmp_path, clock):
    monitor, pvs, notifiers = build_multi_monitor(tmp_path, clock)
    assert monitor.setup() is True  # note_start() called for every PV here
    a = notifiers[("a@example.org",)]
    b = notifiers[("b@example.org",)]

    # Neither PV ever fires a connection callback.
    clock.advance(60)  # connect_grace_s
    monitor.tick()
    monitor.dispatch_pending()

    assert len(a.messages) == 1
    assert "NEVER CONNECTED" in a.subjects[0]
    assert "PV:A" in a.subjects[0]
    assert len(b.messages) == 1
    assert "NEVER CONNECTED" in b.subjects[0]

    # Not repeated on subsequent ticks.
    clock.advance(120)
    monitor.tick()
    monitor.dispatch_pending()
    assert len(a.messages) == 1
    assert len(b.messages) == 1


def test_connect_within_grace_no_never_connect(tmp_path, clock):
    monitor, pvs, notifiers = build_multi_monitor(tmp_path, clock)
    assert monitor.setup() is True
    a = notifiers[("a@example.org",)]

    # PV:A connects promptly and reads normal; PV:B never connects.
    pvs["PV:A"].fire_connection(True)
    pvs["PV:A"].fire_value(NO_ALARM)
    monitor.dispatch_pending()

    clock.advance(120)  # well past connect_grace_s
    monitor.tick()
    monitor.dispatch_pending()

    # PV:A connected in time -> no never-connect alert for it.
    assert all("NEVER CONNECTED" not in s for s in a.subjects)
    # (PV:B did fire one, but that is asserted in test_never_connect_after_grace.)
