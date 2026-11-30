from datetime import datetime, timezone

import pytest

from tectum_sense.parser import addresses, parse_syslog, subsystem_of
from tectum_sense.vendors import REGISTRY, select
from tectum_sense.vendors.unifi import refine

NOW = datetime(2026, 11, 14, 12, 0, 0, tzinfo=timezone.utc)


def parse(raw: bytes, source="198.51.100.7:514", **kw):
    return parse_syslog(raw, source, NOW, **kw)


def test_rfc5424():
    e = parse(b'<34>1 2026-11-14T11:59:30.250Z gw1 sshd 4242 ID47 '
              b'[origin ip="203.0.113.9"] \xef\xbb\xbfFailed password for root from 203.0.113.9 port 4022')
    assert (e.header, e.host, e.app, e.facility, e.severity_num, e.severity) == (
        "rfc5424", "gw1", "sshd", 4, 2, "critical")
    assert e.event_time == datetime(2026, 11, 14, 11, 59, 30, 250000, tzinfo=timezone.utc)
    assert e.message == "Failed password for root from 203.0.113.9 port 4022"
    assert e.subsystem == "auth" and e.src_addr == "203.0.113.9" and e.dst_addr is None
    assert e.source_addr == "198.51.100.7:514" and e.raw.startswith("<34>1 2026-11-14")
    nil = parse(b"<165>1 - - - - - - only a message")
    assert (nil.header, nil.host, nil.app, nil.message) == ("rfc5424", "198.51.100.7", "", "only a message")
    assert nil.event_time == NOW and nil.severity == "low"  # 165 = local4.notice
    offset = parse(b"<14>1 2026-11-14T13:59:00+02:00 h app - - - m")
    assert offset.event_time == datetime(2026, 11, 14, 11, 59, tzinfo=timezone.utc)


def test_bsd():
    e = parse(b"<13>Nov 14 11:58:01 ap-attic hostapd[812]: wlan0: STA aa:bb:cc:dd:ee:ff associated")
    assert (e.header, e.host, e.app, e.severity, e.subsystem) == ("bsd", "ap-attic", "hostapd", "low", "wireless")
    assert e.message == "wlan0: STA aa:bb:cc:dd:ee:ff associated"
    assert e.event_time == datetime(2026, 11, 14, 11, 58, 1, tzinfo=timezone.utc)
    single = parse(b"<30>Nov  4 03:02:01 nas cron: job done")  # day padded with a space
    assert (single.host, single.app, single.event_time.day) == ("nas", "cron", 4)  # ten days late: kept
    assert parse(b"<30>Sep  1 03:02:01 nas cron: far too old").event_time == NOW
    no_tag = parse(b"<4>Nov 14 11:00:00 router link down on port 3")
    assert (no_tag.host, no_tag.app, no_tag.message) == ("router", "", "link down on port 3")
    kernel = parse(b"<4>Nov 14 11:59:00 fw kernel: [1234.5] IN=eth0 OUT= SRC=198.51.100.20 "
                   b"DST=203.0.113.5 PROTO=TCP DPT=22 DROP")
    assert (kernel.subsystem, kernel.src_addr, kernel.dst_addr) == ("firewall", "198.51.100.20", "203.0.113.5")


def test_year_rollover_and_broken_clocks():
    january = datetime(2027, 1, 1, 0, 5, tzinfo=timezone.utc)
    e = parse_syslog(b"<13>Dec 31 23:59:58 h app: late", "s", january)
    assert e.event_time == datetime(2026, 12, 31, 23, 59, 58, tzinfo=timezone.utc)
    # A sender whose clock is years off must not scatter events through time.
    assert parse(b"<13>1 1999-01-01T00:00:00Z h app - - - old").event_time == NOW
    assert parse(b"<13>1 2040-01-01T00:00:00Z h app - - - future").event_time == NOW
    assert parse(b"<13>1 not-a-time h app - - - m").event_time == NOW


@pytest.mark.parametrize("raw", [
    b"", b"   ", b"\x00\x01\x02", b"<", b"<>", b"<999>x", b"<abc>hello", b"\xff\xfe\xfd garbage",
    b"<13>" , b"<13>1", b"<13>1 2026", b"<34>1 2026-11-14T11:59:30Z gw1 sshd 1 - [unterminated",
    b"plain text with no header", b"<13>Nov 14", b"<13>Xyz 99 99:99:99 host tag: m",
    "<13>1 - h a - - - héllo ‮ reversed ​ zero".encode(), b"A" * 70000,
])
def test_anything_becomes_an_event_and_nothing_raises(raw):
    e = parse(raw, max_message_chars=256)
    assert e.message and len(e.message) <= 256 and e.severity in ("critical", "high", "medium", "low", "info")
    assert len(e.raw) <= 512 and "\x00" not in e.message and "‮" not in e.message
    assert e.event_time == NOW and e.host


def test_no_priority_and_headerless_tag():
    plain = parse(b"plain text with no header")
    assert (plain.severity, plain.severity_num, plain.facility, plain.header) == ("info", None, None, "none")
    assert plain.message == "plain text with no header" and plain.host == "198.51.100.7"
    tagged = parse(b"<11>dropbear[77]: Bad password attempt from 203.0.113.44:5022")
    assert (tagged.app, tagged.severity, tagged.src_addr) == ("dropbear", "high", "203.0.113.44")
    assert parse(b"<999>x").severity_num is None  # an impossible priority is not a priority


def test_addresses_and_subsystems():
    assert addresses("from 198.51.100.1 to 203.0.113.2 and 192.0.2.3") == ("198.51.100.1", "203.0.113.2")
    assert addresses("version 1.2.3.4.5 build 999.1.1.1") == (None, None)
    assert addresses("src=2001:db8::1 dst=2001:db8::2 len=40") == ("2001:db8::1", "2001:db8::2")
    assert addresses("nothing here") == (None, None)
    assert subsystem_of("sudo", "x") == "auth" and subsystem_of("dnsmasq-dhcp", "x") == "network"
    assert subsystem_of("myapp", "iptables DROP in") == "firewall"
    assert subsystem_of("myapp", "all quiet") == "system" and subsystem_of("", "") == "system"


def test_vendor_parsers_are_optional_and_pluggable():
    line = b"<38>Nov 14 11:59:00 gateway ids: [EVT_IPS_IpsAlert] ET MALWARE beacon 198.51.100.9 -> 203.0.113.3"
    generic = parse(line)
    assert (generic.event_key, generic.subsystem, generic.severity) == ("", "system", "info")
    refined = parse(line)
    refine(refined)
    assert (refined.event_key, refined.subsystem, refined.severity) == ("EVT_IPS_IpsAlert", "ids", "medium")
    fw = parse(b"<12>Nov 14 11:59:00 gateway fw: [EVT_FW_RuleBlocked] blocked 198.51.100.9")
    refine(fw)
    assert (fw.event_key, fw.subsystem, fw.severity) == ("EVT_FW_RuleBlocked", "firewall", "medium")
    heuristic = parse(b"<38>Nov 14 11:59:00 gateway x: ET SCAN suspicious inbound")
    refine(heuristic)
    assert heuristic.event_key == "EVT_IPS_IpsAlert" and heuristic.severity == "medium"
    critical = parse(b"<33>Nov 14 11:59:00 gateway x: [EVT_IPS_IpsAlert] ET EXPLOIT")
    refine(critical)
    assert critical.severity == "critical"  # never lowered
    untouched = parse(b"<13>Nov 14 11:59:00 nas cron: job done")
    refine(untouched)
    assert (untouched.event_key, untouched.subsystem) == ("", "system")
    chosen, unknown = select(["UniFi", "unifi", "acme"])
    assert chosen == [REGISTRY["unifi"]] and unknown == ["acme"] and select([]) == ([], [])
