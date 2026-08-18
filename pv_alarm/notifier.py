"""Email notifiers and action -> subject/body templating.

Notifiers never raise on a delivery failure -- they log an ERROR and return
``False`` so a transient mail problem can never crash the monitor.
"""

from __future__ import annotations

import abc
import datetime as _dt
import logging
import smtplib
import subprocess
from email.message import EmailMessage
from email.utils import formatdate
from typing import TYPE_CHECKING

from .statemachine import Action, ActionKind, severity_name

if TYPE_CHECKING:  # avoid importing config at runtime for lightweight tests
    from .config import EmailConfig

logger = logging.getLogger(__name__)

SENDMAIL_PATH = "/usr/sbin/sendmail"


# --- message construction -----------------------------------------------------


def build_message(
    from_addr: str,
    recipients: list[str] | tuple[str, ...],
    subject: str,
    body: str,
) -> EmailMessage:
    """Build a well-formed RFC-822 message with From/To/Subject/Date headers."""
    msg = EmailMessage()
    msg["From"] = from_addr
    msg["To"] = ", ".join(recipients)
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg.set_content(body)
    return msg


def _fmt_ts(ts: float | None) -> str:
    if ts is None:
        return "n/a"
    try:
        return _dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S %Z").strip()
    except (OverflowError, OSError, ValueError):
        return str(ts)


def _fmt_duration(seconds: float | None) -> str:
    if seconds is None:
        return "n/a"
    seconds = int(round(seconds))
    if seconds < 60:
        return f"{seconds}s"
    minutes, secs = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m{secs:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m{secs:02d}s"


#: Short human labels per action kind, used to build the subject line.
_SUBJECT_LABEL: dict[ActionKind, str] = {
    ActionKind.ALARM: "ALARM",
    ActionKind.RENOTIFY: "STILL IN ALARM",
    ActionKind.ESCALATE: "ESCALATED",
    ActionKind.CLEAR: "CLEARED",
    ActionKind.DISCONNECT: "DISCONNECTED (IOC down?)",
    ActionKind.RECONNECT: "RECONNECTED",
    ActionKind.STARTUP_IN_ALARM: "IN ALARM AT STARTUP",
    ActionKind.FLAP: "FLAPPING",
    ActionKind.NEVER_CONNECTED: "PV NEVER CONNECTED",
}


def format_action(action: Action, *, pv_name: str, subject_prefix: str) -> tuple[str, str]:
    """Render an :class:`Action` into an email ``(subject, body)`` pair."""
    label = _SUBJECT_LABEL.get(action.kind, action.kind.name)

    # INVALID gets a distinct subject so an operator can tell "bad reading /
    # comms" apart from a genuine high/low pressure alarm at a glance.
    if action.is_invalid and action.kind in (
        ActionKind.ALARM,
        ActionKind.RENOTIFY,
        ActionKind.ESCALATE,
        ActionKind.STARTUP_IN_ALARM,
    ):
        label = f"INVALID / {label}"

    if action.kind is ActionKind.NEVER_CONNECTED:
        # Distinct word order: the PV name reads as the payload, not a label.
        subject = f"{subject_prefix} PV NEVER CONNECTED: {pv_name}".strip()
    else:
        subject = f"{subject_prefix} {pv_name} {label}".strip()

    lines: list[str] = [
        f"PV:        {pv_name}",
        f"Event:     {action.kind.name}",
    ]
    if action.severity is not None or action.severity_name:
        sev_txt = action.severity_name or severity_name(action.severity)
        lines.append(f"Severity:  {sev_txt}")
    if action.status is not None:
        lines.append(f"Status:    {action.status}")
    if action.value is not None:
        lines.append(f"Value:     {action.value}")
    if action.timestamp is not None:
        lines.append(f"PV time:   {_fmt_ts(action.timestamp)}")

    if action.kind is ActionKind.CLEAR:
        lines.append(f"Alarm duration: {_fmt_duration(action.duration)}")
        lines.append("")
        lines.append("The PV has returned to NO_ALARM (normal).")
    elif action.kind is ActionKind.RENOTIFY:
        lines.append("")
        lines.append("This alarm is still active (periodic reminder).")
    elif action.kind is ActionKind.ESCALATE:
        lines.append("")
        lines.append("The alarm severity has increased.")
    elif action.kind is ActionKind.STARTUP_IN_ALARM:
        lines.append("")
        lines.append("This is the current state at monitor start (not a new alarm).")
    elif action.kind is ActionKind.FLAP:
        lines.append("")
        lines.append(
            "The PV is flapping (repeatedly alarming and clearing). "
            "This is a single notice; further flap cycles are suppressed."
        )
    elif action.kind is ActionKind.DISCONNECT:
        lines.append(f"Outage so far:  {_fmt_duration(action.duration)}")
        lines.append("")
        lines.append(
            "Channel Access lost contact with the PV. The IOC may be down or the "
            "network path is broken."
        )
    elif action.kind is ActionKind.RECONNECT:
        if action.duration is not None:
            lines.append(f"Outage lasted:  {_fmt_duration(action.duration)}")
        lines.append("")
        lines.append("Channel Access has reconnected to the PV.")
    elif action.kind is ActionKind.NEVER_CONNECTED:
        if action.duration is not None:
            lines.append(f"Grace elapsed:  {_fmt_duration(action.duration)}")
        lines.append("")
        lines.append(
            "The monitor never established a Channel Access connection to this PV "
            "within the configured connect grace period. Likely cause: the PV "
            "name is wrong/misspelled, or the IOC serving it is down. This PV is "
            "NOT being watched until it connects."
        )

    if action.message:
        lines.append("")
        lines.append(action.message)

    lines.append("")
    lines.append("-- pv_alarm monitor")
    return subject, "\n".join(lines)


# --- notifiers ----------------------------------------------------------------


class Notifier(abc.ABC):
    """Abstract email sender."""

    @abc.abstractmethod
    def send(self, subject: str, body: str) -> bool:
        """Send an email. Return True on success, False on (logged) failure."""
        raise NotImplementedError


class SendmailNotifier(Notifier):
    """Deliver via the local ``/usr/sbin/sendmail`` binary (postfix)."""

    def __init__(
        self,
        from_addr: str,
        recipients: list[str] | tuple[str, ...],
        sendmail_path: str = SENDMAIL_PATH,
        timeout: float = 30.0,
    ) -> None:
        self.from_addr = from_addr
        self.recipients = list(recipients)
        self.sendmail_path = sendmail_path
        self.timeout = timeout

    def send(self, subject: str, body: str) -> bool:
        # -t : read recipients from the To/Cc/Bcc headers.
        # -i : don't treat a lone "." as end-of-input.
        argv = [self.sendmail_path, "-t", "-i"]
        try:
            # build_message stays inside the try: EmailMessage raises ValueError
            # on a header value with an embedded CR/LF, and the notifier contract
            # is to log-and-return-False rather than raise on any delivery fault.
            msg = build_message(self.from_addr, self.recipients, subject, body)
            result = subprocess.run(
                argv,
                input=msg.as_bytes(),
                capture_output=True,
                timeout=self.timeout,
                check=False,
            )
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            logger.error("sendmail invocation failed (%s): %s", argv, exc)
            return False
        if result.returncode != 0:
            logger.error(
                "sendmail exited %s: %s",
                result.returncode,
                result.stderr.decode("utf-8", "replace").strip(),
            )
            return False
        logger.info("sent mail via sendmail to %s: %s", self.recipients, subject)
        return True


class SmtplibNotifier(Notifier):
    """Deliver via ``smtplib`` to a local relay (default localhost:25)."""

    def __init__(
        self,
        from_addr: str,
        recipients: list[str] | tuple[str, ...],
        host: str = "localhost",
        port: int = 25,
        timeout: float = 30.0,
    ) -> None:
        self.from_addr = from_addr
        self.recipients = list(recipients)
        self.host = host
        self.port = port
        self.timeout = timeout

    def send(self, subject: str, body: str) -> bool:
        try:
            # build_message stays inside the try: EmailMessage raises ValueError
            # on a header value with an embedded CR/LF, and the notifier contract
            # is to log-and-return-False rather than raise on any delivery fault.
            msg = build_message(self.from_addr, self.recipients, subject, body)
            server = smtplib.SMTP(self.host, self.port, timeout=self.timeout)
            try:
                server.send_message(msg, self.from_addr, self.recipients)
            finally:
                server.quit()
        except (OSError, smtplib.SMTPException, ValueError) as exc:
            logger.error("smtplib delivery to %s:%s failed: %s", self.host, self.port, exc)
            return False
        logger.info("sent mail via smtplib to %s: %s", self.recipients, subject)
        return True


class RecordingNotifier(Notifier):
    """Test double: records every message instead of sending it."""

    def __init__(self) -> None:
        self.messages: list[tuple[str, str]] = []

    def send(self, subject: str, body: str) -> bool:
        self.messages.append((subject, body))
        return True

    @property
    def subjects(self) -> list[str]:
        return [s for s, _ in self.messages]


class LoggingNotifier(Notifier):
    """--dry-run notifier: logs what *would* be sent, never delivers."""

    def __init__(self, wrapped: Notifier | None = None) -> None:
        self.wrapped = wrapped
        self.messages: list[tuple[str, str]] = []

    def send(self, subject: str, body: str) -> bool:
        self.messages.append((subject, body))
        logger.info("[DRY-RUN] would send email:\nSubject: %s\n%s", subject, body)
        return True


def make_notifier(email_config: "EmailConfig") -> Notifier:
    """Build the configured notifier from the [email] settings."""
    if email_config.smtp_method == "smtplib":
        return SmtplibNotifier(
            from_addr=email_config.from_addr,
            recipients=email_config.recipients,
            host=email_config.smtp_host,
            port=email_config.smtp_port,
        )
    return SendmailNotifier(
        from_addr=email_config.from_addr,
        recipients=email_config.recipients,
    )
