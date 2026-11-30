"""The network watchdog's ladder, against a fake host: no network, no root."""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import netwatch  # noqa: E402

GW, NAS, IF, OTHER = "192.0.2.1", "192.0.2.50", "eth-wired", "wl-other"


class FakeSystem(netwatch.System):
    def __init__(self):
        self.clock = 1_000_000.0
        self.up = 3600.0
        self.reach = {GW: True, NAS: True}
        self.carrier_up = True
        self.commands = []
        self.lines = []
        self.other_route = True
        self.drop_other_route_on = None    # a command that makes the other interface lose its route

    def run(self, args):
        self.commands.append(list(args))
        if args[0] == "ping":
            return (0 if self.reach.get(args[-1]) else 1), ""
        if args[:3] == ["ip", "-j", "link"]:
            return 0, json.dumps([{"ifname": "lo", "link_type": "loopback"},
                                  {"ifname": IF, "link_type": "ether"},
                                  {"ifname": OTHER, "link_type": "ether"},
                                  {"ifname": "veth1", "link_type": "ether"}])
        if args[:4] == ["ip", "-j", "-4", "addr"]:
            return 0, json.dumps([{"addr_info": [{"local": "192.0.2.10", "prefixlen": 24}]}])
        if args[:4] == ["ip", "-j", "-4", "route"]:
            dev = args[-1]
            if dev == OTHER and not self.other_route:
                return 0, "[]"
            return 0, json.dumps([{"dst": "default", "gateway": GW},
                                  {"dst": "192.0.2.0/24", "protocol": "kernel", "scope": "link"}])
        if self.drop_other_route_on and args[:len(self.drop_other_route_on)] == self.drop_other_route_on:
            self.other_route = False
        return 0, ""

    def now(self):
        return self.clock

    def uptime_s(self):
        return self.up

    def carrier(self, iface):
        return self.carrier_up if iface == IF else True

    def sleep(self, seconds):
        self.clock += seconds

    def log(self, line):
        self.lines.append(line)


def repairs(system):
    """Commands that change the host (not probes)."""
    return [c for c in system.commands if c[0] != "ping" and c[:2] != ["ip", "-j"]]


@pytest.fixture
def env(tmp_path):
    return {"NETWATCH_IFACE": IF, "NETWATCH_GATEWAY": GW, "NETWATCH_NAS": NAS,
            "NETWATCH_STATE_FILE": str(tmp_path / "state.json"),
            "NETWATCH_STATUS_FILE": str(tmp_path / "status.json")}


def minutes(cfg, system, n):
    out = None
    for _ in range(n):
        out = netwatch.run_once(cfg, system)
        system.clock += 60
        system.up += 60
    return out


def test_a_missing_or_bad_setting_fails_with_its_name(env):
    for name in ("NETWATCH_IFACE", "NETWATCH_GATEWAY"):
        with pytest.raises(netwatch.ConfigError, match=name):
            netwatch.load_config({k: v for k, v in env.items() if k != name})
    with pytest.raises(netwatch.ConfigError, match="NETWATCH_REBOOT"):
        netwatch.load_config({**env, "NETWATCH_REBOOT": "yes"})
    with pytest.raises(netwatch.ConfigError, match="NETWATCH_STEP_RESTART_NM"):
        netwatch.load_config({**env, "NETWATCH_STEP_RESTART_NM": "two"})
    assert netwatch.main([], {k: v for k, v in env.items() if k != "NETWATCH_IFACE"}) == 2


def test_shipped_defaults_are_dry_run_repairs_and_no_reboot(env):
    cfg = netwatch.load_config(env)
    assert (cfg.actions, cfg.reboot) == ("dry-run", "off")


def test_healthy_host_does_nothing_and_writes_a_status_file(env):
    cfg, system = netwatch.load_config(env), FakeSystem()
    status = minutes(cfg, system, 3)
    assert status["state"] == "ok" and status["gateway_ok"] and status["nas_ok"]
    assert repairs(system) == []
    # every probe goes out of the wired interface
    assert all(c[c.index("-I") + 1] == IF for c in system.commands if c[0] == "ping")
    on_disk = json.loads(Path(env["NETWATCH_STATUS_FILE"]).read_text())
    assert on_disk["state"] == "ok" and on_disk["modes"] == {"actions": "dry-run", "reboot": "off"}


def test_file_server_down_alone_is_degraded_and_repairs_nothing(env):
    cfg, system = netwatch.load_config({**env, "NETWATCH_ACTIONS": "on"}), FakeSystem()
    system.reach[NAS] = False
    status = minutes(cfg, system, 15)
    assert status["state"] == "degraded" and status["failures"] == 0
    assert repairs(system) == []


def test_the_ladder_in_dry_run_logs_every_step_once_and_changes_nothing(env):
    cfg = netwatch.load_config({**env, "NETWATCH_REBOOT": "dry-run"})
    system = FakeSystem()
    system.reach[GW] = False
    minutes(cfg, system, 2)
    assert not any("DRY-RUN" in l for l in system.lines)          # 2 failures: nothing due yet
    minutes(cfg, system, 1)                                       # 3rd failure
    assert any("DRY-RUN step reapply: would run: nmcli device reapply eth-wired" in l for l in system.lines)
    status = minutes(cfg, system, 13)                             # 16 runs: failing for 15 minutes
    dry = [l for l in system.lines if "DRY-RUN" in l]
    assert [l.split("step ")[1].split(":")[0] for l in dry] == ["reapply", "restart_nm", "reset_link", "reboot"]
    assert repairs(system) == []                                  # nothing ran
    assert status["steps_this_incident"] == ["reapply", "restart_nm", "reset_link", "reboot"]
    assert status["state"] == "failing"


def test_live_repairs_run_one_step_per_minute_in_order(env):
    cfg = netwatch.load_config({**env, "NETWATCH_ACTIONS": "on"})
    system = FakeSystem()
    system.reach[GW] = False
    minutes(cfg, system, 10)
    assert repairs(system) == [
        ["nmcli", "device", "reapply", IF],
        ["systemctl", "restart", "NetworkManager.service"],
        ["ip", "link", "set", "dev", IF, "down"],
        ["ip", "link", "set", "dev", IF, "up"],
    ]
    # reboot is off by default: logged as not taken, never run
    minutes(cfg, system, 10)
    assert ["systemctl", "reboot"] not in system.commands
    assert any("reboot not taken: reboot step is off" in l for l in system.lines)


def test_recovery_closes_the_incident_and_the_next_one_starts_from_the_bottom(env):
    cfg = netwatch.load_config({**env, "NETWATCH_ACTIONS": "on"})
    system = FakeSystem()
    system.reach[GW] = False
    minutes(cfg, system, 4)                    # reapply taken
    system.reach[GW] = True
    status = minutes(cfg, system, 1)
    assert status["state"] == "ok" and status["failures"] == 0 and status["steps_this_incident"] == []
    assert status["incidents"][0]["steps"] == ["reapply"] and status["incidents"][0]["failures"] == 4
    assert any("recovered after 4 failed checks" in l for l in system.lines)
    system.reach[GW] = False
    system.commands.clear()
    minutes(cfg, system, 3)
    assert repairs(system) == [["nmcli", "device", "reapply", IF]]


def test_no_carrier_counts_as_a_failure_without_pinging(env):
    cfg, system = netwatch.load_config(env), FakeSystem()
    system.carrier_up = False
    status = minutes(cfg, system, 1)
    assert status["failures"] == 1 and status["carrier"] is False
    assert not any(c[0] == "ping" for c in system.commands)
    assert any("no carrier" in l for l in system.lines)


def reboot_env(env, **more):
    return netwatch.load_config({**env, "NETWATCH_ACTIONS": "on", "NETWATCH_REBOOT": "on", **more})


def test_reboot_waits_for_15_minutes_of_failure(env):
    cfg, system = reboot_env(env), FakeSystem()
    system.reach[GW] = False
    minutes(cfg, system, 15)                   # runs at t=0..14 min: lasted 14 min at the last one
    assert ["systemctl", "reboot"] not in system.commands
    # 14 minutes, plus the 2 s pause inside the link reset
    assert any("failure has lasted 842s of the 900s required" in l for l in system.lines)
    minutes(cfg, system, 1)                    # t=15 min
    assert system.commands[-1] == ["systemctl", "reboot"]
    state = json.loads(Path(env["NETWATCH_STATE_FILE"]).read_text())
    assert state["last_reboot_at"] == system.clock - 60


def test_reboot_needs_30_minutes_of_uptime(env):
    cfg, system = reboot_env(env), FakeSystem()
    system.up = 600.0
    system.reach[GW] = False
    minutes(cfg, system, 16)                   # uptime reaches 1500s: still too young
    assert ["systemctl", "reboot"] not in system.commands
    assert any("uptime 1500s is under 1800s" in l for l in system.lines)
    minutes(cfg, system, 6)                    # 1860s
    assert ["systemctl", "reboot"] in system.commands


def test_no_second_watchdog_reboot_within_two_hours(env):
    cfg, system = reboot_env(env), FakeSystem()
    netwatch.State(last_reboot_at=system.clock - 3600).save(cfg.state_file)   # an hour ago
    system.reach[GW] = False
    minutes(cfg, system, 30)
    assert ["systemctl", "reboot"] not in system.commands
    assert any("the watchdog rebooted" in l and "cooldown 7200s" in l for l in system.lines)
    minutes(cfg, system, 31)                   # now more than two hours since
    assert ["systemctl", "reboot"] in system.commands


def test_reboot_is_taken_once_per_incident(env):
    cfg, system = reboot_env(env, NETWATCH_REBOOT_COOLDOWN_S="0"), FakeSystem()
    system.reach[GW] = False
    minutes(cfg, system, 40)                   # the reboot "did not happen": no second one
    assert system.commands.count(["systemctl", "reboot"]) == 1


def test_a_repair_that_knocks_out_the_other_interface_is_recorded(env):
    cfg, system = netwatch.load_config({**env, "NETWATCH_ACTIONS": "on"}), FakeSystem()
    system.drop_other_route_on = ["nmcli", "device", "reapply"]
    system.reach[GW] = False
    status = minutes(cfg, system, 3)
    assert status["taken_now"][0]["other_ifaces_lost_route"] == [OTHER]
    assert any("lost their subnet route: wl-other" in l for l in system.lines)


def test_missing_wired_routes_are_reported_but_not_repaired(env):
    cfg, system = netwatch.load_config({**env, "NETWATCH_ACTIONS": "on"}), FakeSystem()
    real = system.run

    def no_routes(args):
        if args[:4] == ["ip", "-j", "-4", "route"] and args[-1] == IF:
            system.commands.append(list(args))
            return 0, "[]"
        return real(args)
    system.run = no_routes
    status = minutes(cfg, system, 5)
    assert status["state"] == "ok" and status["wired"]["default_route"] is False
    assert repairs(system) == []
    assert any("has no default or subnet route" in l for l in system.lines)


def test_dry_run_flag_overrides_the_file(env, capsys):
    system = FakeSystem()
    system.reach[GW] = False
    full = {**env, "NETWATCH_ACTIONS": "on", "NETWATCH_REBOOT": "on", "NETWATCH_STEP_REAPPLY": "1",
            "NETWATCH_STEP_RESTART_NM": "2", "NETWATCH_STEP_RESET_LINK": "3"}
    for _ in range(3):
        assert netwatch.main(["--dry-run"], full, lambda: system) == 0
        system.clock += 60
    assert repairs(system) == []
    assert sum("DRY-RUN" in l for l in system.lines) == 3


def test_a_corrupt_state_file_starts_fresh(env):
    Path(env["NETWATCH_STATE_FILE"]).write_text("{not json")
    status = minutes(netwatch.load_config(env), FakeSystem(), 1)
    assert status["state"] == "ok"
