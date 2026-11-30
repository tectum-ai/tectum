"""Syslog parsing: a raw datagram becomes a structured event. Pure functions.

Understands RFC 5424 (``<PRI>1 TIMESTAMP HOST APP PROCID MSGID SD MSG``) and the older
BSD form (``<PRI>Mmm dd hh:mm:ss HOST TAG[pid]: MSG``), and degrades gracefully on
anything else: a line with no recognisable header is still stored, as its own message.
Nothing here trusts the content: it is text to file, never text to act on.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

SEVERITIES = ("critical", "high", "medium", "low", "info")
SEVERITY_RANK = {name: rank for rank, name in enumerate(reversed(SEVERITIES))}  # info=0 .. critical=4
# syslog severity number -> the five levels used here
_SEVERITY_OF = {0: "critical", 1: "critical", 2: "critical", 3: "high", 4: "medium",
                5: "low", 6: "info", 7: "info"}

_PRI = re.compile(r"^<(\d{1,3})>")
_RFC5424 = re.compile(
    r"^1 (?P<ts>\S+) (?P<host>\S+) (?P<app>\S+) (?P<procid>\S+) (?P<msgid>\S+) "
    r"(?P<sd>-|(?:\[(?:[^\]\\]|\\.)*\])+)(?: (?P<msg>.*))?$", re.DOTALL)
_BSD = re.compile(
    r"^(?P<ts>[A-Z][a-z]{2} [ \d]\d \d\d:\d\d:\d\d) (?P<host>[^\s:\[\]]+) (?P<rest>.*)$", re.DOTALL)
_TAG = re.compile(r"^(?P<app>[A-Za-z0-9_./()-]{1,48})(?:\[(?P<pid>[^\]]{1,16})\])?: ?(?P<msg>.*)$",
                  re.DOTALL)
_IPV4 = re.compile(r"(?<![\d.])((?:25[0-5]|2[0-4]\d|1?\d?\d)(?:\.(?:25[0-5]|2[0-4]\d|1?\d?\d)){3})(?![\d.])")
_KV_SRC = re.compile(r"\b(?:SRC|src|src_ip|srcip|source)[=:]\s*\"?([0-9A-Fa-f:.]{3,45})")
_KV_DST = re.compile(r"\b(?:DST|dst|dst_ip|dstip|dest|destination)[=:]\s*\"?([0-9A-Fa-f:.]{3,45})")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]")
_FUTURE_SLACK = timedelta(days=1)
_PAST_SLACK = timedelta(days=31)
_MONTHS = {m: i for i, m in enumerate(
    "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split(), 1)}

# Generic subsystem hints, by program name then by words in the message.
_APP_SUBSYSTEM = (
    (("sshd", "sudo", "su", "login", "pam", "polkit", "systemd-logind"), "auth"),
    (("kernel", "iptables", "nftables", "ufw", "firewalld", "pf", "suricata", "snort"), "firewall"),
    (("hostapd", "wpa_supplicant", "wevent"), "wireless"),
    (("dnsmasq", "named", "unbound", "dhcpd", "dhclient", "dhcpcd", "chronyd", "ntpd"), "network"),
    (("cron", "crond", "systemd", "init"), "system"),
)
_WORD_SUBSYSTEM = (
    (re.compile(r"\b(?:iptables|nftables|DROP|REJECT|firewall)\b"), "firewall"),
    (re.compile(r"\b(?:authentication failure|failed password|invalid user|session opened)\b", re.I), "auth"),
)


@dataclass
class Event:
    message: str
    event_time: datetime
    received_at: datetime
    origin: str = "syslog"
    source_addr: str = ""
    host: str = ""
    app: str = ""
    subsystem: str = "system"
    severity: str = "info"
    severity_num: int | None = None
    facility: int | None = None
    event_key: str = ""
    src_addr: str | None = None
    dst_addr: str | None = None
    raw: str = ""
    header: str = field(default="none", repr=False)  # rfc5424 | bsd | none: how it was read

    def row(self) -> tuple:
        return (self.received_at, self.event_time, self.origin, self.source_addr, self.host,
                self.app, self.subsystem, self.severity, self.severity_num, self.facility,
                self.event_key, self.src_addr, self.dst_addr, self.message, self.raw)


def clean(text: str) -> str:
    return _CONTROL.sub("", text).strip()


def _parse_pri(text: str) -> tuple[int | None, int | None, str]:
    match = _PRI.match(text)
    if not match:
        return None, None, text
    pri = int(match.group(1))
    if pri > 191:  # facility 0-23, severity 0-7
        return None, None, text
    return pri >> 3, pri & 7, text[match.end():]


def _time_5424(value: str, now: datetime) -> datetime | None:
    if value == "-":
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _time_bsd(value: str, now: datetime) -> datetime | None:
    """BSD timestamps carry no year and no zone: assume UTC and the year that puts the
    event closest to now (a December event read in January belongs to last year)."""
    try:
        month = _MONTHS[value[:3]]
        day, clock = int(value[4:6]), value[7:]
        hour, minute, second = (int(x) for x in clock.split(":"))
        candidate = datetime(now.year, month, day, hour, minute, second, tzinfo=timezone.utc)
    except (KeyError, ValueError):
        return None
    if candidate - now > _FUTURE_SLACK:
        candidate = candidate.replace(year=now.year - 1)
    return candidate


def _sane_time(parsed: datetime | None, now: datetime) -> datetime:
    """A sender with a broken clock must not push events into the far past or the future.
    Late delivery is normal (a device that buffered while offline), so the past gets a
    month of slack; the future gets a day."""
    if parsed is None or parsed - now > _FUTURE_SLACK or now - parsed > _PAST_SLACK:
        return now
    return parsed


def addresses(message: str) -> tuple[str | None, str | None]:
    """Source and destination mentioned in a message, best effort: SRC=/DST= style pairs
    when present, otherwise the first two IPv4 addresses."""
    src, dst = _KV_SRC.search(message), _KV_DST.search(message)
    if src or dst:
        return (src.group(1) if src else None), (dst.group(1) if dst else None)
    found = _IPV4.findall(message)
    return (found[0] if found else None), (found[1] if len(found) > 1 else None)


def subsystem_of(app: str, message: str) -> str:
    name = app.lower().split("/")[-1]
    for names, subsystem in _APP_SUBSYSTEM:
        if any(name == n or name.startswith(n + "-") or name.startswith(n + "[") for n in names):
            return subsystem
    for pattern, subsystem in _WORD_SUBSYSTEM:
        if pattern.search(message):
            return subsystem
    return "system"


def parse_syslog(data: bytes, source_addr: str, now: datetime | None = None,
                 max_message_chars: int = 2048) -> Event:
    """Never raises: whatever arrives becomes an event."""
    now = now or datetime.now(timezone.utc)
    text = clean(data.decode("utf-8", errors="replace"))
    facility, severity_num, body = _parse_pri(text)
    host = app = ""
    stamp: datetime | None = None
    header = "none"
    message = body

    match = _RFC5424.match(body)
    if match:
        header = "rfc5424"
        stamp = _time_5424(match["ts"], now)
        host = "" if match["host"] == "-" else match["host"]
        app = "" if match["app"] == "-" else match["app"]
        message = (match["msg"] or "").removeprefix("\ufeff")
    else:
        match = _BSD.match(body)
        if match:
            header = "bsd"
            stamp = _time_bsd(match["ts"], now)
            host = match["host"]
            tag = _TAG.match(match["rest"])
            if tag:
                app, message = tag["app"], tag["msg"]
            else:
                message = match["rest"]
        else:
            tag = _TAG.match(body)  # some devices send "<PRI>tag: message" with no header at all
            if tag and severity_num is not None:
                app, message = tag["app"], tag["msg"]

    message = message.strip() or body.strip() or "(empty)"
    src, dst = addresses(message)
    return Event(
        message=message[:max_message_chars],
        event_time=_sane_time(stamp, now),
        received_at=now,
        origin="syslog",
        source_addr=source_addr,
        host=host[:255] or source_addr.rsplit(":", 1)[0],
        app=app[:64],
        subsystem=subsystem_of(app, message),
        severity=_SEVERITY_OF.get(severity_num, "info") if severity_num is not None else "info",
        severity_num=severity_num,
        facility=facility,
        src_addr=src,
        dst_addr=dst,
        raw=text[: max(max_message_chars, 256) * 2],
        header=header,
    )
