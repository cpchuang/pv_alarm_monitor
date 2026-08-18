"""Unit tests for multi-PV config loading, merge, validation, and describe().

No epics, no mail -- pure tomllib parsing + validation.
"""

from __future__ import annotations

import textwrap

import pytest

from pv_alarm.config import ConfigError, describe, load_config

# Global sections shared by most fixtures. PV block(s) are appended per test.
GLOBAL = """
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
"""

HEARTBEAT = """
[heartbeat]
enabled = true
file = "logs/heartbeat"
stale_after_s = 900
"""


def write(tmp_path, body: str) -> str:
    path = tmp_path / "config.toml"
    path.write_text(textwrap.dedent(body))
    return str(path)


def load(tmp_path, *, global_=GLOBAL, pv: str, heartbeat: str = HEARTBEAT):
    return load_config(write(tmp_path, global_ + pv + heartbeat))


# --- parsing: [[pv]] and backward-compat [pv] ---------------------------------


def test_double_bracket_pv_parses(tmp_path):
    settings = load(
        tmp_path,
        pv="""
        [[pv]]
        name = "PV:A"
        [[pv]]
        name = "PV:B"
        """,
    )
    assert [p.name for p in settings.pvs] == ["PV:A", "PV:B"]
    # Both inherit the global alarm/email defaults.
    assert settings.pvs[0].alarm.min_severity == "MINOR"
    assert settings.pvs[0].email.recipients == ("global@example.org",)


def test_single_pv_table_backward_compat(tmp_path):
    settings = load(
        tmp_path,
        pv="""
        [pv]
        name = "LN:C:DewarPressHighLive"
        """,
    )
    assert len(settings.pvs) == 1
    p = settings.pvs[0]
    assert p.name == "LN:C:DewarPressHighLive"
    assert p.alarm.min_severity == "MINOR"
    assert p.email.recipients == ("global@example.org",)
    assert p.email.subject_prefix == "[DEWAR ALARM]"


# --- override merge -----------------------------------------------------------


def test_override_merge_overridden_win_others_inherit(tmp_path):
    settings = load(
        tmp_path,
        pv="""
        [[pv]]
        name = "PV:A"
        min_severity = "MAJOR"
        subject_prefix = "[UNIT A]"
        renotify_interval_s = 60
        """,
    )
    p = settings.pvs[0]
    # overridden win
    assert p.alarm.min_severity == "MAJOR"
    assert p.alarm.min_severity_int == 2  # recomputed from effective min_severity
    assert p.email.subject_prefix == "[UNIT A]"
    assert p.alarm.renotify_interval_s == 60.0
    # non-overridden inherit from global
    assert p.alarm.disconnect_grace_s == 45.0
    assert p.email.from_addr == "from@example.org"
    assert p.email.recipients == ("global@example.org",)
    assert p.email.smtp_method == "sendmail"  # global-only key inherited


def test_recipients_override_is_full_replace(tmp_path):
    settings = load(
        tmp_path,
        pv="""
        [[pv]]
        name = "PV:A"
        recipients = ["only-a@example.org"]
        """,
    )
    # full replace -- the global recipient is NOT present.
    assert settings.pvs[0].email.recipients == ("only-a@example.org",)


# --- never-connect keys -------------------------------------------------------


def test_connect_grace_defaults_when_absent(tmp_path):
    # Global [alarm] omits the two new keys -> built-in defaults apply.
    settings = load(
        tmp_path,
        pv="""
        [[pv]]
        name = "PV:A"
        """,
    )
    assert settings.alarm.connect_grace_s == 60.0
    assert settings.alarm.alert_on_never_connect is True
    assert settings.pvs[0].alarm.connect_grace_s == 60.0
    assert settings.pvs[0].alarm.alert_on_never_connect is True


def test_connect_grace_global_and_per_pv_override(tmp_path):
    global_ = GLOBAL.replace(
        "alert_on_disconnect = true",
        "alert_on_disconnect = true\nconnect_grace_s = 30\nalert_on_never_connect = false",
    )
    settings = load(
        tmp_path,
        global_=global_,
        pv="""
        [[pv]]
        name = "PV:A"
        [[pv]]
        name = "PV:B"
        connect_grace_s = 5
        alert_on_never_connect = true
        """,
    )
    # global values
    assert settings.alarm.connect_grace_s == 30.0
    assert settings.alarm.alert_on_never_connect is False
    # PV:A inherits global
    assert settings.pvs[0].alarm.connect_grace_s == 30.0
    assert settings.pvs[0].alarm.alert_on_never_connect is False
    # PV:B overrides both
    assert settings.pvs[1].alarm.connect_grace_s == 5.0
    assert settings.pvs[1].alarm.alert_on_never_connect is True


# --- validation errors --------------------------------------------------------


def test_bad_per_pv_severity_names_pv(tmp_path):
    with pytest.raises(ConfigError) as exc:
        load(
            tmp_path,
            pv="""
            [[pv]]
            name = "PV:B"
            min_severity = "BOGUS"
            """,
        )
    msg = str(exc.value)
    assert "PV:B" in msg
    assert "min_severity" in msg


def test_missing_name_reports_index(tmp_path):
    with pytest.raises(ConfigError) as exc:
        load(
            tmp_path,
            pv="""
            [[pv]]
            name = "PV:A"
            [[pv]]
            min_severity = "MAJOR"
            """,
        )
    msg = str(exc.value)
    assert "#1" in msg
    assert "name" in msg


def test_duplicate_name_rejected(tmp_path):
    with pytest.raises(ConfigError) as exc:
        load(
            tmp_path,
            pv="""
            [[pv]]
            name = "PV:DUP"
            [[pv]]
            name = "PV:DUP"
            """,
        )
    assert "duplicate" in str(exc.value).lower()
    assert "PV:DUP" in str(exc.value)


def test_global_only_key_under_pv_rejected(tmp_path):
    # smtp_method is global-only; placing it under [[pv]] is a hard error.
    with pytest.raises(ConfigError) as exc:
        load(
            tmp_path,
            pv="""
            [[pv]]
            name = "PV:A"
            smtp_method = "smtplib"
            """,
        )
    msg = str(exc.value)
    assert "PV:A" in msg
    assert "smtp_method" in msg


def test_typo_key_under_pv_rejected(tmp_path):
    with pytest.raises(ConfigError) as exc:
        load(
            tmp_path,
            pv="""
            [[pv]]
            name = "PV:A"
            min_sevrity = "MAJOR"
            """,
        )
    msg = str(exc.value)
    assert "PV:A" in msg
    assert "min_sevrity" in msg


def test_empty_pv_list_rejected(tmp_path):
    with pytest.raises(ConfigError) as exc:
        load(tmp_path, pv="\npv = []\n")
    assert "pv" in str(exc.value).lower()


def test_no_pv_section_rejected(tmp_path):
    with pytest.raises(ConfigError) as exc:
        load_config(write(tmp_path, GLOBAL + HEARTBEAT))
    assert "[pv]" in str(exc.value) or "[[pv]]" in str(exc.value)


def test_empty_per_pv_recipients_rejected(tmp_path):
    with pytest.raises(ConfigError) as exc:
        load(
            tmp_path,
            pv="""
            [[pv]]
            name = "PV:A"
            recipients = []
            """,
        )
    msg = str(exc.value)
    assert "PV:A" in msg
    assert "recipients" in msg


# --- control-character rejection (FIX 2b) -------------------------------------


def test_control_char_in_from_addr_rejected(tmp_path):
    global_ = GLOBAL.replace(
        'from_addr = "from@example.org"',
        'from_addr = "from@example.org\\nBcc: evil@example.org"',
    )
    with pytest.raises(ConfigError) as exc:
        load(tmp_path, global_=global_, pv='\n[[pv]]\nname = "PV:A"\n')
    assert "from_addr" in str(exc.value)


def test_control_char_in_recipient_rejected(tmp_path):
    global_ = GLOBAL.replace(
        'recipients = ["global@example.org"]',
        'recipients = ["ok@example.org", "evil@example.org\\r\\nBcc: x@example.org"]',
    )
    with pytest.raises(ConfigError) as exc:
        load(tmp_path, global_=global_, pv='\n[[pv]]\nname = "PV:A"\n')
    assert "recipients" in str(exc.value)


def test_control_char_in_subject_prefix_rejected(tmp_path):
    global_ = GLOBAL.replace(
        'subject_prefix = "[DEWAR ALARM]"',
        'subject_prefix = "[DEWAR\\nALARM]"',
    )
    with pytest.raises(ConfigError) as exc:
        load(tmp_path, global_=global_, pv='\n[[pv]]\nname = "PV:A"\n')
    assert "subject_prefix" in str(exc.value)


def test_control_char_in_pv_name_rejected(tmp_path):
    with pytest.raises(ConfigError) as exc:
        load(
            tmp_path,
            pv="""
            [[pv]]
            name = "PV:A\\nBcc: x"
            """,
        )
    assert "name" in str(exc.value)


# --- global unknown-key rejection (FIX 4) -------------------------------------


def test_typo_key_under_global_alarm_rejected(tmp_path):
    # "conect_grace_s" (typo of connect_grace_s) must fail loudly instead of
    # being silently discarded and falling back to the default.
    global_ = GLOBAL.replace(
        "alert_on_disconnect = true",
        "alert_on_disconnect = true\nconect_grace_s = 999999",
    )
    with pytest.raises(ConfigError) as exc:
        load(tmp_path, global_=global_, pv='\n[[pv]]\nname = "PV:A"\n')
    msg = str(exc.value)
    assert "alarm" in msg
    assert "conect_grace_s" in msg


def test_typo_key_under_global_email_rejected(tmp_path):
    global_ = GLOBAL.replace(
        'subject_prefix = "[DEWAR ALARM]"',
        'subject_prefix = "[DEWAR ALARM]"\nsmtp_hst = "localhost"',
    )
    with pytest.raises(ConfigError) as exc:
        load(tmp_path, global_=global_, pv='\n[[pv]]\nname = "PV:A"\n')
    msg = str(exc.value)
    assert "email" in msg
    assert "smtp_hst" in msg


def test_global_only_email_keys_allowed_in_global(tmp_path):
    # The global allow-list is a SUPERSET of the per-PV one: smtp_host/smtp_port
    # ARE valid in the global [email] table (they are rejected only under [[pv]]).
    global_ = GLOBAL.replace(
        'subject_prefix = "[DEWAR ALARM]"',
        'subject_prefix = "[DEWAR ALARM]"\nsmtp_host = "mail.example.org"\nsmtp_port = 2525',
    )
    settings = load(tmp_path, global_=global_, pv='\n[[pv]]\nname = "PV:A"\n')
    assert settings.email.smtp_host == "mail.example.org"
    assert settings.email.smtp_port == 2525


# --- global sections still required -------------------------------------------


def test_missing_global_alarm_rejected(tmp_path):
    body = GLOBAL.replace(
        "[alarm]\nmin_severity = \"MINOR\"", "[alarm-disabled]\nmin_severity = \"MINOR\""
    )
    with pytest.raises(ConfigError) as exc:
        load_config(
            write(tmp_path, body + '\n[[pv]]\nname = "PV:A"\n' + HEARTBEAT)
        )
    assert "alarm" in str(exc.value)


def test_missing_global_email_rejected(tmp_path):
    body = GLOBAL.replace("[email]", "[email-disabled]")
    with pytest.raises(ConfigError) as exc:
        load_config(
            write(tmp_path, body + '\n[[pv]]\nname = "PV:A"\n' + HEARTBEAT)
        )
    assert "email" in str(exc.value)


# --- describe() ---------------------------------------------------------------


def test_describe_smoke_lists_pvs_and_effective_severity(tmp_path):
    settings = load(
        tmp_path,
        pv="""
        [[pv]]
        name = "PV:A"
        [[pv]]
        name = "PV:B"
        min_severity = "MAJOR"
        """,
    )
    out = describe(settings)
    assert "PV:A" in out
    assert "PV:B" in out
    # effective min_severity present for both, and the override marker shows.
    assert "min_severity" in out
    assert "MAJOR" in out
    assert "override" in out
    assert "inherited" in out
    # never-connect keys surfaced in the summary.
    assert "connect_grace_s" in out
    assert "alert_on_never_connect" in out
