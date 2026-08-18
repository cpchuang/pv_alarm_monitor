"""Unit tests for notifiers and action templating.

subprocess and smtplib are mocked; no real mail is sent.
"""

from __future__ import annotations

import smtplib
import subprocess

import pytest

from pv_alarm.notifier import (
    RecordingNotifier,
    SendmailNotifier,
    SmtplibNotifier,
    format_action,
)
from pv_alarm.statemachine import INVALID, MAJOR, Action, ActionKind


# --- SendmailNotifier ---------------------------------------------------------


def test_sendmail_argv_and_message(monkeypatch):
    captured = {}

    class Result:
        returncode = 0
        stderr = b""

    def fake_run(argv, **kwargs):
        captured["argv"] = argv
        captured["input"] = kwargs.get("input")
        return Result()

    monkeypatch.setattr(subprocess, "run", fake_run)

    n = SendmailNotifier("from@example.org", ["a@example.org", "b@example.org"])
    ok = n.send("Subj Line", "Hello body")
    assert ok is True

    assert captured["argv"] == ["/usr/sbin/sendmail", "-t", "-i"]
    msg = captured["input"].decode("utf-8")
    assert "To: a@example.org, b@example.org" in msg
    assert "From: from@example.org" in msg
    assert "Subject: Subj Line" in msg
    assert "Date: " in msg
    assert "Hello body" in msg


def test_sendmail_nonzero_exit_logs_no_raise(monkeypatch, caplog):
    class Result:
        returncode = 75
        stderr = b"deferred: queue full"

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: Result())
    n = SendmailNotifier("from@example.org", ["a@example.org"])
    with caplog.at_level("ERROR"):
        ok = n.send("s", "b")
    assert ok is False
    assert any("sendmail exited 75" in r.message for r in caplog.records)


def test_sendmail_oserror_handled(monkeypatch, caplog):
    def boom(*a, **k):
        raise FileNotFoundError("no sendmail here")

    monkeypatch.setattr(subprocess, "run", boom)
    n = SendmailNotifier("from@example.org", ["a@example.org"])
    with caplog.at_level("ERROR"):
        ok = n.send("s", "b")
    assert ok is False


def test_sendmail_timeout_handled(monkeypatch):
    def boom(*a, **k):
        raise subprocess.TimeoutExpired(cmd="sendmail", timeout=30)

    monkeypatch.setattr(subprocess, "run", boom)
    n = SendmailNotifier("from@example.org", ["a@example.org"])
    assert n.send("s", "b") is False


def test_sendmail_embedded_newline_returns_false_without_running(monkeypatch, caplog):
    # FIX 2a: a CR/LF in a header field (header injection) makes build_message
    # raise ValueError; send() must log it and return False, NOT raise, and must
    # never reach subprocess.run.
    def must_not_run(*a, **k):
        raise AssertionError("subprocess.run must not be reached")

    monkeypatch.setattr(subprocess, "run", must_not_run)
    n = SendmailNotifier("from@example.org\r\nBcc: evil@example.org", ["a@example.org"])
    with caplog.at_level("ERROR"):
        ok = n.send("Subj", "Body")
    assert ok is False
    assert any("sendmail invocation failed" in r.message for r in caplog.records)


def test_sendmail_embedded_newline_in_subject_returns_false(monkeypatch):
    def must_not_run(*a, **k):
        raise AssertionError("subprocess.run must not be reached")

    monkeypatch.setattr(subprocess, "run", must_not_run)
    n = SendmailNotifier("from@example.org", ["a@example.org"])
    assert n.send("Subj\nBcc: evil@example.org", "Body") is False


# --- SmtplibNotifier ----------------------------------------------------------


class FakeSMTP:
    instances: list["FakeSMTP"] = []

    def __init__(self, host, port, timeout=None):
        self.host = host
        self.port = port
        self.sent = []
        self.quit_called = False
        FakeSMTP.instances.append(self)

    def send_message(self, msg, from_addr, to_addrs):
        self.sent.append((from_addr, list(to_addrs), msg))

    def quit(self):
        self.quit_called = True


def test_smtplib_sends_and_quits(monkeypatch):
    FakeSMTP.instances.clear()
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)

    n = SmtplibNotifier("from@example.org", ["a@example.org", "b@example.org"])
    ok = n.send("Subject Z", "Body Z")
    assert ok is True

    assert len(FakeSMTP.instances) == 1
    srv = FakeSMTP.instances[0]
    assert srv.host == "localhost" and srv.port == 25
    assert srv.quit_called is True
    from_addr, recipients, msg = srv.sent[0]
    assert from_addr == "from@example.org"
    assert recipients == ["a@example.org", "b@example.org"]
    assert msg["Subject"] == "Subject Z"


def test_smtplib_exception_handled(monkeypatch, caplog):
    def boom(*a, **k):
        raise smtplib.SMTPException("connect refused")

    monkeypatch.setattr(smtplib, "SMTP", boom)
    n = SmtplibNotifier("from@example.org", ["a@example.org"])
    with caplog.at_level("ERROR"):
        ok = n.send("s", "b")
    assert ok is False


def test_smtplib_quit_called_even_on_send_error(monkeypatch):
    class BadSMTP(FakeSMTP):
        def send_message(self, msg, from_addr, to_addrs):
            raise smtplib.SMTPRecipientsRefused({"x": (550, b"no")})

    FakeSMTP.instances.clear()
    monkeypatch.setattr(smtplib, "SMTP", BadSMTP)
    n = SmtplibNotifier("from@example.org", ["a@example.org"])
    assert n.send("s", "b") is False
    assert FakeSMTP.instances[0].quit_called is True


def test_smtplib_embedded_newline_in_recipient_returns_false(monkeypatch, caplog):
    # FIX 2a: a CR/LF in a recipient makes build_message raise ValueError;
    # send() must return False without ever opening an SMTP connection.
    def must_not_connect(*a, **k):
        raise AssertionError("smtplib.SMTP must not be reached")

    monkeypatch.setattr(smtplib, "SMTP", must_not_connect)
    n = SmtplibNotifier("from@example.org", ["a@example.org\r\nBcc: evil@example.org"])
    with caplog.at_level("ERROR"):
        ok = n.send("Subj", "Body")
    assert ok is False
    assert any("smtplib delivery" in r.message for r in caplog.records)


# --- RecordingNotifier --------------------------------------------------------


def test_recording_notifier_records():
    n = RecordingNotifier()
    assert n.send("s1", "b1") is True
    assert n.send("s2", "b2") is True
    assert n.messages == [("s1", "b1"), ("s2", "b2")]
    assert n.subjects == ["s1", "s2"]


# --- format_action ------------------------------------------------------------


def test_format_action_alarm_subject_and_body():
    action = Action(
        kind=ActionKind.ALARM,
        severity=MAJOR,
        severity_name="MAJOR",
        status="HIHI",
        value="HIGH",
    )
    subject, body = format_action(
        action, pv_name="LN:C:DewarPressHighLive", subject_prefix="[DEWAR ALARM]"
    )
    assert subject == "[DEWAR ALARM] LN:C:DewarPressHighLive ALARM"
    assert "LN:C:DewarPressHighLive" in body
    assert "MAJOR" in body
    assert "HIHI" in body


def test_format_action_invalid_has_distinct_subject():
    action = Action(
        kind=ActionKind.ALARM,
        severity=INVALID,
        severity_name="INVALID",
        is_invalid=True,
    )
    subject, _ = format_action(action, pv_name="PV", subject_prefix="[P]")
    assert "INVALID" in subject


def test_format_action_clear_includes_duration():
    action = Action(kind=ActionKind.CLEAR, severity=0, severity_name="NO_ALARM", duration=3661.0)
    subject, body = format_action(action, pv_name="PV", subject_prefix="[P]")
    assert "CLEARED" in subject
    assert "1h01m01s" in body
    assert "returned to NO_ALARM" in body


def test_format_action_disconnect_and_reconnect():
    d_subject, d_body = format_action(
        Action(kind=ActionKind.DISCONNECT, duration=45.0), pv_name="PV", subject_prefix="[P]"
    )
    assert "DISCONNECTED" in d_subject
    assert "Outage" in d_body

    r_subject, r_body = format_action(
        Action(kind=ActionKind.RECONNECT, duration=50.0), pv_name="PV", subject_prefix="[P]"
    )
    assert "RECONNECTED" in r_subject
    assert "reconnected" in r_body.lower()
