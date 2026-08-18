"""Unit tests for the standalone heartbeat dead-man's-switch.

Uses an injected notifier (RecordingNotifier) and an injected ``now`` -- no real
mail, no real clock, no monkeypatching of time.
"""

from __future__ import annotations

import os
import textwrap

import pytest

from pv_alarm.config import load_config
from pv_alarm.heartbeat_check import check_heartbeat
from pv_alarm.notifier import RecordingNotifier

NOW = 2_000_000.0

CONFIG = """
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
recipients = ["global@example.org"]
subject_prefix = "[DEWAR ALARM]"
[[pv]]
name = "PV:A"
[[pv]]
name = "PV:B"
recipients = ["oncall@example.org"]
[heartbeat]
enabled = {enabled}
file = "logs/heartbeat"
stale_after_s = 900
"""


def make_settings(tmp_path, *, enabled: bool = True):
    path = tmp_path / "config.toml"
    path.write_text(textwrap.dedent(CONFIG.format(enabled=str(enabled).lower())))
    return load_config(str(path))


def touch_heartbeat(settings, *, mtime: float) -> None:
    hb = settings.heartbeat.file
    hb.parent.mkdir(parents=True, exist_ok=True)
    hb.write_text("ok\n")
    os.utime(hb, (mtime, mtime))


def test_healthy_returns_zero_no_email(tmp_path):
    settings = make_settings(tmp_path)
    touch_heartbeat(settings, mtime=NOW - 10)  # age 10s << 900s
    notifier = RecordingNotifier()

    rc = check_heartbeat(settings, now=NOW, notifier=notifier)

    assert rc == 0
    assert notifier.messages == []


def test_missing_file_alerts(tmp_path):
    settings = make_settings(tmp_path)
    # heartbeat file never created
    notifier = RecordingNotifier()

    rc = check_heartbeat(settings, now=NOW, notifier=notifier)

    assert rc == 1
    assert len(notifier.messages) == 1
    subject, body = notifier.messages[0]
    # process-level subject: global prefix, no PV name in the subject.
    assert subject.startswith("[DEWAR ALARM] pv_alarm")
    assert "no heartbeat file" in subject
    # body enumerates all watched PVs.
    assert "PV:A" in body
    assert "PV:B" in body


def test_stale_file_alerts(tmp_path):
    settings = make_settings(tmp_path)
    touch_heartbeat(settings, mtime=NOW - 1000)  # age 1000s > 900s
    notifier = RecordingNotifier()

    rc = check_heartbeat(settings, now=NOW, notifier=notifier)

    assert rc == 1
    assert len(notifier.messages) == 1
    subject, body = notifier.messages[0]
    assert "STALLED" in subject
    assert "PV:A" in body and "PV:B" in body


def test_disabled_returns_zero_no_email(tmp_path):
    settings = make_settings(tmp_path, enabled=False)
    # no heartbeat file at all, but the check is disabled -> silent OK.
    notifier = RecordingNotifier()

    rc = check_heartbeat(settings, now=NOW, notifier=notifier)

    assert rc == 0
    assert notifier.messages == []


def test_unreadable_file_alerts(tmp_path, monkeypatch):
    settings = make_settings(tmp_path)
    touch_heartbeat(settings, mtime=NOW - 10)
    notifier = RecordingNotifier()

    # Simulate a file that exists() sees but stat() cannot read (e.g. EACCES).
    cls = type(settings.heartbeat.file)
    monkeypatch.setattr(cls, "exists", lambda self: True)

    def boom_stat(self, *args, **kwargs):
        raise OSError("simulated unreadable")

    monkeypatch.setattr(cls, "stat", boom_stat)

    rc = check_heartbeat(settings, now=NOW, notifier=notifier)

    assert rc == 1
    assert len(notifier.messages) == 1
    subject, _ = notifier.messages[0]
    assert "UNREADABLE" in subject
