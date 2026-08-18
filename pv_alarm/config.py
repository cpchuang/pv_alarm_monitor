"""Configuration loading and validation for the pv_alarm monitor.

Uses the Python 3.11+ stdlib ``tomllib`` (no third-party TOML dependency). All
config is validated eagerly and turned into typed, frozen dataclasses so the
rest of the program can rely on well-formed values. Relative paths (the
heartbeat file, log dir, lockfile) are resolved against the directory that
contains ``config.toml``.

Multi-PV model
--------------
The monitor watches one or more PVs in a single process. The global ``[alarm]``
and ``[email]`` sections define *defaults*; each ``[[pv]]`` block may override a
selected subset of those keys. A single ``[pv]`` table is still accepted for
backward compatibility (normalized to a one-element list). See
``config.example.toml`` for the overridable-vs-global-only split.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .statemachine import MIN_SEVERITY_MAP


class ConfigError(Exception):
    """Raised when the config file is missing keys or has invalid values."""


# --- defaults for keys that did not exist in the original single-PV config ----
#
# These two alarm keys are OPTIONAL (so pre-existing config files keep loading);
# every other pre-existing alarm/email key remains required in the global
# sections. Per-PV blocks inherit whatever the global section resolves to.
DEFAULT_CONNECT_GRACE_S = 60.0
DEFAULT_ALERT_ON_NEVER_CONNECT = True

_MISSING = object()

#: Keys accepted in the global ``[alarm]`` table. Every one of these is also
#: per-PV overridable (see ``_OVERRIDABLE_PV_KEYS``); there are no alarm keys
#: that are global-only.
_ALLOWED_ALARM_KEYS = frozenset(
    {
        "min_severity",
        "renotify_interval_s",
        "disconnect_grace_s",
        "flap_suppress_s",
        "send_clear_email",
        "alert_on_invalid",
        "alert_on_disconnect",
        "connect_grace_s",
        "alert_on_never_connect",
    }
)
#: Email keys a ``[[pv]]`` block may override.
_OVERRIDABLE_EMAIL_KEYS = frozenset({"recipients", "subject_prefix", "from_addr"})
#: Email keys that are global-only (never valid inside a ``[[pv]]`` block).
_GLOBAL_ONLY_EMAIL_KEYS = frozenset({"smtp_method", "smtp_host", "smtp_port"})
#: Keys accepted in the global ``[email]`` table (superset of the overridable
#: ones, adding the global-only smtp_* keys).
_ALLOWED_EMAIL_KEYS = _OVERRIDABLE_EMAIL_KEYS | _GLOBAL_ONLY_EMAIL_KEYS

#: Keys a ``[[pv]]`` block may override (every alarm key plus the overridable
#: email keys; the smtp_* keys stay global-only). The global allow-lists above
#: are therefore a SUPERSET of this per-PV set.
_OVERRIDABLE_PV_KEYS = _ALLOWED_ALARM_KEYS | _OVERRIDABLE_EMAIL_KEYS
#: All keys permitted inside a ``[[pv]]`` block.
_ALLOWED_PV_KEYS = frozenset({"name"}) | _OVERRIDABLE_PV_KEYS

#: Control characters banned from header-bound config strings (from_addr,
#: recipients, subject_prefix, PV name). Embedded CR/LF would enable header
#: injection and crash EmailMessage at send time; reject them at load time.
_FORBIDDEN_CONTROL_CHARS = ("\r", "\n", "\0")


# --- typed sections -----------------------------------------------------------


@dataclass(frozen=True)
class CAConfig:
    addr_list: str
    auto_addr_list: str


@dataclass(frozen=True)
class AlarmConfig:
    min_severity: str
    min_severity_int: int
    renotify_interval_s: float
    disconnect_grace_s: float
    flap_suppress_s: float
    send_clear_email: bool
    alert_on_invalid: bool
    alert_on_disconnect: bool
    connect_grace_s: float
    alert_on_never_connect: bool


@dataclass(frozen=True)
class EmailConfig:
    smtp_method: str
    from_addr: str
    recipients: tuple[str, ...]
    subject_prefix: str
    smtp_host: str = "localhost"
    smtp_port: int = 25


@dataclass(frozen=True)
class PVSettings:
    """Effective (merged) per-PV configuration.

    ``alarm`` and ``email`` are the *effective* values after applying any
    per-PV overrides on top of the global defaults.
    """

    name: str
    alarm: AlarmConfig
    email: EmailConfig


@dataclass(frozen=True)
class HeartbeatConfig:
    enabled: bool
    file: Path
    stale_after_s: float


@dataclass(frozen=True)
class Settings:
    pvs: tuple[PVSettings, ...]
    ca: CAConfig
    alarm: AlarmConfig  # global defaults (also used by --check-config / --test-email / heartbeat)
    email: EmailConfig  # global defaults
    heartbeat: HeartbeatConfig
    base_dir: Path
    config_path: Path


# --- validation helpers -------------------------------------------------------


def _reject_unknown_keys(
    section: dict[str, Any], sect_name: str, allowed: frozenset[str]
) -> None:
    """Raise ConfigError if ``section`` contains any key outside ``allowed``.

    Used to make typo'd keys fail loudly (at --check-config) instead of being
    silently discarded and falling back to a default.
    """
    unknown = set(section) - allowed
    if unknown:
        raise ConfigError(
            f"[{sect_name}] has unknown key(s): {', '.join(sorted(unknown))} "
            f"(allowed keys: {', '.join(sorted(allowed))})"
        )


def _reject_control_chars(value: str, field_label: str) -> None:
    """Raise ConfigError if ``value`` contains a CR, LF, or NUL character.

    ``field_label`` should already be the human-readable field name (e.g.
    ``[email].from_addr``) so the message points at the offending value.
    """
    if any(ch in value for ch in _FORBIDDEN_CONTROL_CHARS):
        raise ConfigError(
            f"{field_label} must not contain control characters (CR/LF/NUL)"
        )


def _require_section(data: dict[str, Any], name: str) -> dict[str, Any]:
    section = data.get(name)
    if section is None:
        raise ConfigError(f"missing required [{name}] section")
    if not isinstance(section, dict):
        raise ConfigError(f"[{name}] must be a table")
    return section


def _get(section: dict[str, Any], sect_name: str, key: str, expected: type) -> Any:
    if key not in section:
        raise ConfigError(f"missing required key [{sect_name}].{key}")
    value = section[key]
    # bool is a subclass of int -- guard against accidental type confusion.
    if expected is bool and not isinstance(value, bool):
        raise ConfigError(f"[{sect_name}].{key} must be a boolean, got {type(value).__name__}")
    if expected in (int, float) and isinstance(value, bool):
        raise ConfigError(f"[{sect_name}].{key} must be a number, got boolean")
    if not isinstance(value, expected):
        raise ConfigError(
            f"[{sect_name}].{key} must be {expected.__name__}, got {type(value).__name__}"
        )
    return value


def _get_number(section: dict[str, Any], sect_name: str, key: str) -> float:
    if key not in section:
        raise ConfigError(f"missing required key [{sect_name}].{key}")
    value = section[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"[{sect_name}].{key} must be a number")
    if value < 0:
        raise ConfigError(f"[{sect_name}].{key} must be non-negative")
    return float(value)


# --- section builders (shared by global + per-PV modes) -----------------------


def _build_alarm(
    section: dict[str, Any], *, defaults: AlarmConfig | None = None, ctx: str = ""
) -> AlarmConfig:
    """Build an :class:`AlarmConfig` from ``section``.

    ``defaults=None`` (GLOBAL mode): every pre-existing key is required.
    ``defaults=<AlarmConfig>`` (PER-PV mode): every key is optional and inherits
    from ``defaults`` when absent; ``ctx`` names the PV for error messages.

    The same validation helpers run in both modes so per-PV values are checked
    identically to global ones. ``min_severity_int`` is always recomputed from
    the EFFECTIVE ``min_severity``.
    """
    per_pv = defaults is not None
    label = f'pv "{ctx}"' if per_pv else "alarm"

    def num(key: str, fallback: Any = _MISSING) -> float:
        if key in section:
            return _get_number(section, label, key)
        if per_pv:
            return float(getattr(defaults, key))
        if fallback is not _MISSING:
            return float(fallback)
        return _get_number(section, label, key)  # key absent -> raises missing-required

    def flag(key: str, fallback: Any = _MISSING) -> bool:
        if key in section:
            return _get(section, label, key, bool)
        if per_pv:
            return bool(getattr(defaults, key))
        if fallback is not _MISSING:
            return bool(fallback)
        return _get(section, label, key, bool)  # key absent -> raises missing-required

    if "min_severity" in section:
        min_sev = _get(section, label, "min_severity", str).strip().upper()
        if min_sev not in MIN_SEVERITY_MAP:
            raise ConfigError(
                f'[{label}].min_severity must be one of {sorted(MIN_SEVERITY_MAP)}, '
                f'got "{min_sev}"'
            )
    elif per_pv:
        min_sev = defaults.min_severity
    else:
        raise ConfigError(f"missing required key [{label}].min_severity")

    return AlarmConfig(
        min_severity=min_sev,
        min_severity_int=MIN_SEVERITY_MAP[min_sev],
        renotify_interval_s=num("renotify_interval_s"),
        disconnect_grace_s=num("disconnect_grace_s"),
        flap_suppress_s=num("flap_suppress_s"),
        send_clear_email=flag("send_clear_email"),
        alert_on_invalid=flag("alert_on_invalid"),
        alert_on_disconnect=flag("alert_on_disconnect"),
        connect_grace_s=num("connect_grace_s", fallback=DEFAULT_CONNECT_GRACE_S),
        alert_on_never_connect=flag(
            "alert_on_never_connect", fallback=DEFAULT_ALERT_ON_NEVER_CONNECT
        ),
    )


def _build_email(
    section: dict[str, Any], *, defaults: EmailConfig | None = None, ctx: str = ""
) -> EmailConfig:
    """Build an :class:`EmailConfig` from ``section``.

    ``defaults=None`` (GLOBAL mode): every required key must be present.
    ``defaults=<EmailConfig>`` (PER-PV mode): overridable keys are optional and
    inherit from ``defaults`` when absent. ``recipients`` overrides are a FULL
    REPLACE (not append). ``ctx`` names the PV for error messages.
    """
    per_pv = defaults is not None
    label = f'pv "{ctx}"' if per_pv else "email"

    # smtp_method (global-only key; never appears under a validated [[pv]])
    if "smtp_method" in section:
        smtp_method = _get(section, label, "smtp_method", str).strip().lower()
        if smtp_method not in ("sendmail", "smtplib"):
            raise ConfigError(f'[{label}].smtp_method must be "sendmail" or "smtplib"')
    elif per_pv:
        smtp_method = defaults.smtp_method
    else:
        raise ConfigError(f"missing required key [{label}].smtp_method")

    # from_addr
    if "from_addr" in section:
        from_addr = _get(section, label, "from_addr", str).strip()
        if not from_addr:
            raise ConfigError(f"[{label}].from_addr must not be empty")
        _reject_control_chars(from_addr, f"[{label}].from_addr")
    elif per_pv:
        from_addr = defaults.from_addr
    else:
        raise ConfigError(f"missing required key [{label}].from_addr")

    # recipients (override = full replace)
    if "recipients" in section:
        recipients_raw = section.get("recipients")
        if not isinstance(recipients_raw, list) or not recipients_raw:
            raise ConfigError(f"[{label}].recipients must be a non-empty list of strings")
        recipients: list[str] = []
        for item in recipients_raw:
            if not isinstance(item, str) or not item.strip():
                raise ConfigError(f"[{label}].recipients entries must be non-empty strings")
            item_clean = item.strip()
            _reject_control_chars(item_clean, f"[{label}].recipients entry")
            recipients.append(item_clean)
        recipients_t: tuple[str, ...] = tuple(recipients)
    elif per_pv:
        recipients_t = defaults.recipients
    else:
        raise ConfigError(f"[{label}].recipients must be a non-empty list of strings")

    # subject_prefix
    if "subject_prefix" in section:
        subject_prefix = _get(section, label, "subject_prefix", str)
        _reject_control_chars(subject_prefix, f"[{label}].subject_prefix")
    elif per_pv:
        subject_prefix = defaults.subject_prefix
    else:
        raise ConfigError(f"missing required key [{label}].subject_prefix")

    # smtp_host (global-only key; default localhost)
    if "smtp_host" in section:
        smtp_host = section.get("smtp_host")
        if not isinstance(smtp_host, str) or not smtp_host.strip():
            raise ConfigError(f"[{label}].smtp_host must be a non-empty string")
        smtp_host = smtp_host.strip()
    elif per_pv:
        smtp_host = defaults.smtp_host
    else:
        smtp_host = "localhost"

    # smtp_port (global-only key; default 25)
    if "smtp_port" in section:
        smtp_port = section.get("smtp_port")
        if isinstance(smtp_port, bool) or not isinstance(smtp_port, int):
            raise ConfigError(f"[{label}].smtp_port must be an integer")
    elif per_pv:
        smtp_port = defaults.smtp_port
    else:
        smtp_port = 25

    return EmailConfig(
        smtp_method=smtp_method,
        from_addr=from_addr,
        recipients=recipients_t,
        subject_prefix=subject_prefix,
        smtp_host=smtp_host,
        smtp_port=smtp_port,
    )


# --- public API ---------------------------------------------------------------


def load_config(path: str | Path) -> Settings:
    """Load, validate, and return :class:`Settings` from a TOML file.

    Raises :class:`ConfigError` (with a clear message) on any problem.
    """
    config_path = Path(path).expanduser().resolve()
    if not config_path.is_file():
        raise ConfigError(f"config file not found: {config_path}")

    try:
        with config_path.open("rb") as fh:
            data = tomllib.load(fh)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"could not parse {config_path}: {exc}") from exc
    except OSError as exc:
        raise ConfigError(f"could not read {config_path}: {exc}") from exc

    base_dir = config_path.parent

    # [ca]
    ca_sec = _require_section(data, "ca")
    ca = CAConfig(
        addr_list=_get(ca_sec, "ca", "addr_list", str).strip(),
        auto_addr_list=_get(ca_sec, "ca", "auto_addr_list", str).strip().upper(),
    )
    if ca.auto_addr_list not in ("YES", "NO"):
        raise ConfigError('[ca].auto_addr_list must be "YES" or "NO"')

    # global [alarm] / [email] -- these are the DEFAULTS for every PV. Reject
    # typo'd/unknown keys here too (the global allow-lists are a superset of the
    # per-PV set, since globals may also set the global-only keys).
    al_sec = _require_section(data, "alarm")
    _reject_unknown_keys(al_sec, "alarm", _ALLOWED_ALARM_KEYS)
    alarm = _build_alarm(al_sec)
    em_sec = _require_section(data, "email")
    _reject_unknown_keys(em_sec, "email", _ALLOWED_EMAIL_KEYS)
    email = _build_email(em_sec)

    # [pv] (table) or [[pv]] (array of tables). Normalize to a list of tables.
    pv_raw = data.get("pv")
    if pv_raw is None:
        raise ConfigError("missing required [pv] or [[pv]] section")
    if isinstance(pv_raw, dict):
        pv_tables: list[Any] = [pv_raw]
    elif isinstance(pv_raw, list):
        pv_tables = pv_raw
    else:
        raise ConfigError("[pv] must be a table ([pv]) or an array of tables ([[pv]])")
    if not pv_tables:
        raise ConfigError("at least one [[pv]] section is required")

    pvs: list[PVSettings] = []
    seen: set[str] = set()
    for idx, pv_table in enumerate(pv_tables):
        if not isinstance(pv_table, dict):
            raise ConfigError(f"[[pv]] entry #{idx} must be a table")
        name_raw = pv_table.get("name")
        if name_raw is None:
            raise ConfigError(f"[[pv]] entry #{idx} is missing required key 'name'")
        if not isinstance(name_raw, str) or not name_raw.strip():
            raise ConfigError(f"[[pv]] entry #{idx} 'name' must be a non-empty string")
        pv_name = name_raw.strip()
        _reject_control_chars(pv_name, f"[[pv]] entry #{idx} 'name'")

        unknown = set(pv_table) - _ALLOWED_PV_KEYS
        if unknown:
            raise ConfigError(
                f'pv "{pv_name}" has unknown key(s): {", ".join(sorted(unknown))} '
                f"(allowed per-PV keys: {', '.join(sorted(_ALLOWED_PV_KEYS))})"
            )

        if pv_name in seen:
            raise ConfigError(f'duplicate PV name "{pv_name}"')
        seen.add(pv_name)

        pv_alarm = _build_alarm(pv_table, defaults=alarm, ctx=pv_name)
        pv_email = _build_email(pv_table, defaults=email, ctx=pv_name)
        if not pv_email.recipients:
            raise ConfigError(f'pv "{pv_name}" has an empty effective recipient list')
        pvs.append(PVSettings(name=pv_name, alarm=pv_alarm, email=pv_email))

    # [heartbeat]
    hb_sec = _require_section(data, "heartbeat")
    hb_enabled = _get(hb_sec, "heartbeat", "enabled", bool)
    hb_file_raw = _get(hb_sec, "heartbeat", "file", str).strip()
    if not hb_file_raw:
        raise ConfigError("[heartbeat].file must not be empty")
    hb_file = Path(hb_file_raw)
    if not hb_file.is_absolute():
        hb_file = (base_dir / hb_file).resolve()
    heartbeat = HeartbeatConfig(
        enabled=hb_enabled,
        file=hb_file,
        stale_after_s=_get_number(hb_sec, "heartbeat", "stale_after_s"),
    )

    return Settings(
        pvs=tuple(pvs),
        ca=ca,
        alarm=alarm,
        email=email,
        heartbeat=heartbeat,
        base_dir=base_dir,
        config_path=config_path,
    )


def describe(settings: Settings) -> str:
    """Return a human-readable summary of effective settings (for --check-config).

    Shows the global CA env, the global ``[alarm]`` / ``[email]`` defaults, then
    each PV's EFFECTIVE alarm+email config with an ``[override]`` / ``[inherited]``
    marker per value (compared to the global default), then ``[heartbeat]``.
    """
    g_al = settings.alarm
    g_em = settings.email

    def mark(effective: Any, default: Any) -> str:
        return "override" if effective != default else "inherited"

    lines = [
        f"config file:        {settings.config_path}",
        f"base dir:           {settings.base_dir}",
        "",
        "[effective EPICS CA environment]",
        f"  EPICS_CA_ADDR_LIST      = {settings.ca.addr_list}",
        f"  EPICS_CA_AUTO_ADDR_LIST = {settings.ca.auto_addr_list}",
        "",
        "[alarm] (global defaults)",
        f"  min_severity           = {g_al.min_severity} (int={g_al.min_severity_int})",
        f"  renotify_interval_s    = {g_al.renotify_interval_s}",
        f"  disconnect_grace_s     = {g_al.disconnect_grace_s}",
        f"  flap_suppress_s        = {g_al.flap_suppress_s}",
        f"  send_clear_email       = {g_al.send_clear_email}",
        f"  alert_on_invalid       = {g_al.alert_on_invalid}",
        f"  alert_on_disconnect    = {g_al.alert_on_disconnect}",
        f"  connect_grace_s        = {g_al.connect_grace_s}",
        f"  alert_on_never_connect = {g_al.alert_on_never_connect}",
        "",
        "[email] (global defaults)",
        f"  smtp_method    = {g_em.smtp_method}",
        f"  from_addr      = {g_em.from_addr}",
        f"  recipients     = {', '.join(g_em.recipients)}",
        f"  subject_prefix = {g_em.subject_prefix}",
        f"  smtp_host      = {g_em.smtp_host}",
        f"  smtp_port      = {g_em.smtp_port}",
        "",
        f"watching {len(settings.pvs)} PV(s) (effective config; [override]/[inherited] vs global):",
    ]

    for pv in settings.pvs:
        a = pv.alarm
        e = pv.email
        lines.append("")
        lines.append(f"[[pv]] name = {pv.name}")
        lines.append(
            f"  min_severity           = {a.min_severity} (int={a.min_severity_int}) "
            f"[{mark(a.min_severity, g_al.min_severity)}]"
        )
        lines.append(
            f"  renotify_interval_s    = {a.renotify_interval_s} "
            f"[{mark(a.renotify_interval_s, g_al.renotify_interval_s)}]"
        )
        lines.append(
            f"  disconnect_grace_s     = {a.disconnect_grace_s} "
            f"[{mark(a.disconnect_grace_s, g_al.disconnect_grace_s)}]"
        )
        lines.append(
            f"  flap_suppress_s        = {a.flap_suppress_s} "
            f"[{mark(a.flap_suppress_s, g_al.flap_suppress_s)}]"
        )
        lines.append(
            f"  connect_grace_s        = {a.connect_grace_s} "
            f"[{mark(a.connect_grace_s, g_al.connect_grace_s)}]"
        )
        lines.append(
            f"  send_clear_email       = {a.send_clear_email} "
            f"[{mark(a.send_clear_email, g_al.send_clear_email)}]"
        )
        lines.append(
            f"  alert_on_invalid       = {a.alert_on_invalid} "
            f"[{mark(a.alert_on_invalid, g_al.alert_on_invalid)}]"
        )
        lines.append(
            f"  alert_on_disconnect    = {a.alert_on_disconnect} "
            f"[{mark(a.alert_on_disconnect, g_al.alert_on_disconnect)}]"
        )
        lines.append(
            f"  alert_on_never_connect = {a.alert_on_never_connect} "
            f"[{mark(a.alert_on_never_connect, g_al.alert_on_never_connect)}]"
        )
        lines.append(
            f"  from_addr              = {e.from_addr} "
            f"[{mark(e.from_addr, g_em.from_addr)}]"
        )
        lines.append(
            f"  recipients             = {', '.join(e.recipients)} "
            f"[{mark(e.recipients, g_em.recipients)}]"
        )
        lines.append(
            f"  subject_prefix         = {e.subject_prefix} "
            f"[{mark(e.subject_prefix, g_em.subject_prefix)}]"
        )
        lines.append(
            f"  smtp_method            = {e.smtp_method} "
            f"[{mark(e.smtp_method, g_em.smtp_method)}]"
        )

    lines.append("")
    lines.append("[heartbeat]")
    lines.append(f"  enabled       = {settings.heartbeat.enabled}")
    lines.append(f"  file          = {settings.heartbeat.file}")
    lines.append(f"  stale_after_s = {settings.heartbeat.stale_after_s}")
    return "\n".join(lines)
