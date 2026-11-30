"""UniFi-style syslog lines.

These carry an event key in brackets (``[EVT_IPS_IpsAlert]``, ``[EVT_FW_RuleBlocked]``),
and intrusion-detection hits often arrive at informational syslog severity. This
parser records the key, maps its family to a subsystem and lifts IDS hits to at
least medium.
"""

from __future__ import annotations

import re

from ..parser import SEVERITY_RANK, Event

_KEY = re.compile(r"\[(EVT_[A-Za-z0-9_]+)\]")
_IDS_WORDS = re.compile(r"\bET\s+[A-Z_]+\b|\b(?:ATTACK|EXPLOIT|TROJAN|MALWARE)\b")
_FAMILIES = (("EVT_IPS", "ids"), ("EVT_FW", "firewall"), ("EVT_WU", "wireless"),
             ("EVT_AP", "wireless"), ("EVT_AD", "auth"), ("EVT_LU", "auth"))


def refine(event: Event) -> None:
    match = _KEY.search(event.message)
    key = match.group(1) if match else ("EVT_IPS_IpsAlert" if _IDS_WORDS.search(event.message) else "")
    if not key:
        return
    event.event_key = key[:64]
    for prefix, subsystem in _FAMILIES:
        if key.startswith(prefix):
            event.subsystem = subsystem
            break
    if event.subsystem == "ids" and SEVERITY_RANK[event.severity] < SEVERITY_RANK["medium"]:
        event.severity = "medium"
