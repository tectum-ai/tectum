#!/usr/bin/env python3
"""Network watchdog for a model host. Run once a minute by a systemd timer.

Each run probes the gateway (and, for information, the file server) through the wired
interface only, keeps a count of consecutive failed runs, and climbs a ladder of
repairs, each step at most once per incident:

    1. re-apply the wired connection   (nmcli device reapply <if>)
    2. restart NetworkManager
    3. reset the wired link            (ip link set <if> down, then up)
    4. reboot, only when ALL hold: the reboot step is "on", the failure has lasted
       NETWATCH_REBOOT_AFTER_S, uptime is over NETWATCH_MIN_UPTIME_S, and the watchdog
       has not rebooted the host within NETWATCH_REBOOT_COOLDOWN_S.

Repairs (steps 1-3) follow NETWATCH_ACTIONS and the reboot follows NETWATCH_REBOOT:
"on" does it, "dry-run" logs exactly what it would do, "off" skips the step.
The shipped default is dry-run for repairs and off for the reboot.

Only the gateway decides. A file server that does not answer while the gateway does is
reported as degraded and repairs nothing: restarting this host's network does not
bring a file server back.

Every step is logged to the journal (stdout with a syslog priority prefix) and the
result of each run is written as JSON to NETWATCH_STATUS_FILE for the host agent.
Python standard library only; every system call goes through `System` so the logic
can be tested without a network.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

VERSION = "1"
MODES = ("off", "dry-run", "on")
# sd-daemon(3) priority prefixes: journald reads them from a service's stdout.
ERR, WARNING, NOTICE, INFO = "<3>", "<4>", "<5>", "<6>"


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Config:
    iface: str
    gateway: str
    nas: str = ""
    actions: str = "dry-run"
    reboot: str = "off"
    step_reapply: int = 3          # consecutive failed runs (about one a minute)
    step_restart_nm: int = 6
    step_reset_link: int = 10
    reboot_after_s: float = 900.0
    min_uptime_s: float = 1800.0
    reboot_cooldown_s: float = 7200.0
    ping_count: int = 2
    ping_timeout_s: int = 2
    state_file: str = "/var/lib/tectum-netwatch/state.json"
    status_file: str = "/var/lib/tectum-netwatch/status.json"


def _int(env: Mapping[str, str], name: str, default: int, low: int = 1) -> int:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a whole number, got {raw!r}") from None
    if value < low:
        raise ConfigError(f"{name} must be at least {low}")
    return value


def load_config(env: Mapping[str, str]) -> Config:
    """Fail with the variable named when a required setting is missing or wrong."""
    for name in ("NETWATCH_IFACE", "NETWATCH_GATEWAY"):
        if not env.get(name, "").strip():
            raise ConfigError(f"{name} is not set (see /etc/tectum/model-host.env)")
    modes = {}
    for name, default in (("NETWATCH_ACTIONS", "dry-run"), ("NETWATCH_REBOOT", "off")):
        value = env.get(name, "").strip() or default
        if value not in MODES:
            raise ConfigError(f"{name} must be one of {', '.join(MODES)}, got {value!r}")
        modes[name] = value
    cfg = Config(
        iface=env["NETWATCH_IFACE"].strip(), gateway=env["NETWATCH_GATEWAY"].strip(),
        nas=env.get("NETWATCH_NAS", "").strip(),
        actions=modes["NETWATCH_ACTIONS"], reboot=modes["NETWATCH_REBOOT"],
        step_reapply=_int(env, "NETWATCH_STEP_REAPPLY", 3),
        step_restart_nm=_int(env, "NETWATCH_STEP_RESTART_NM", 6),
        step_reset_link=_int(env, "NETWATCH_STEP_RESET_LINK", 10),
        reboot_after_s=float(_int(env, "NETWATCH_REBOOT_AFTER_S", 900, 60)),
        min_uptime_s=float(_int(env, "NETWATCH_MIN_UPTIME_S", 1800, 0)),
        reboot_cooldown_s=float(_int(env, "NETWATCH_REBOOT_COOLDOWN_S", 7200, 0)),
        state_file=env.get("NETWATCH_STATE_FILE", "").strip() or Config.state_file,
        status_file=env.get("NETWATCH_STATUS_FILE", "").strip() or Config.status_file,
    )
    if not cfg.step_reapply < cfg.step_restart_nm < cfg.step_reset_link:
        raise ConfigError("NETWATCH_STEP_REAPPLY < NETWATCH_STEP_RESTART_NM < NETWATCH_STEP_RESET_LINK must hold")
    return cfg


# ── the host, behind one seam ────────────────────────────────────────────────────────

class System:
    """Everything that touches the host. Tests replace it."""

    def __init__(self, timeout_s: float = 20.0) -> None:
        self.timeout_s = timeout_s

    def run(self, args: list[str]) -> tuple[int, str]:
        try:
            proc = subprocess.run(args, capture_output=True, text=True, timeout=self.timeout_s)
        except FileNotFoundError:
            return 127, f"{args[0]}: not found"
        except subprocess.TimeoutExpired:
            return 124, f"{args[0]}: no answer within {self.timeout_s:g}s"
        return proc.returncode, (proc.stdout + proc.stderr).strip()

    def now(self) -> float:
        return time.time()

    def uptime_s(self) -> float:
        try:
            return float(Path("/proc/uptime").read_text().split()[0])
        except (OSError, ValueError, IndexError):
            return 0.0

    def carrier(self, iface: str) -> bool | None:
        try:
            return Path(f"/sys/class/net/{iface}/carrier").read_text().strip() == "1"
        except OSError:
            return None   # interface absent, or down (reading carrier then fails)

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    def log(self, line: str) -> None:
        print(line, flush=True)


# ── probes ───────────────────────────────────────────────────────────────────────────

def ping(system: System, cfg: Config, target: str) -> bool:
    code, _ = system.run(["ping", "-n", "-q", "-c", str(cfg.ping_count), "-W", str(cfg.ping_timeout_s),
                          "-I", cfg.iface, target])
    return code == 0


def iface_view(system: System, name: str) -> dict[str, Any]:
    """Addresses and routes of one interface, as `ip -j` reports them. Read-only."""
    out: dict[str, Any] = {"name": name, "carrier": system.carrier(name), "addresses": [],
                           "default_route": False, "subnet_route": False}
    code, text = system.run(["ip", "-j", "-4", "addr", "show", "dev", name])
    if code == 0:
        try:
            for link in json.loads(text or "[]"):
                for a in link.get("addr_info", []):
                    if a.get("local"):
                        out["addresses"].append(f"{a['local']}/{a.get('prefixlen', '')}")
        except (ValueError, AttributeError, TypeError):
            pass
    code, text = system.run(["ip", "-j", "-4", "route", "show", "dev", name])
    if code == 0:
        try:
            for r in json.loads(text or "[]"):
                if r.get("dst") == "default":
                    out["default_route"] = True
                elif r.get("protocol") == "kernel" or r.get("scope") == "link":
                    out["subnet_route"] = True
        except (ValueError, AttributeError, TypeError):
            pass
    return out


def other_interfaces(system: System, iface: str) -> list[str]:
    """Physical interfaces besides the watched one (for the record, never touched)."""
    code, text = system.run(["ip", "-j", "link", "show"])
    names: list[str] = []
    if code == 0:
        try:
            for link in json.loads(text or "[]"):
                name = link.get("ifname", "")
                if name and name != iface and name != "lo" and link.get("link_type") == "ether" \
                        and not name.startswith(("veth", "docker", "br-", "virbr")):
                    names.append(name)
        except (ValueError, AttributeError, TypeError):
            pass
    return names


# ── state ────────────────────────────────────────────────────────────────────────────

@dataclass
class State:
    failures: int = 0                         # consecutive failed runs
    failing_since: float | None = None
    steps: list[str] = field(default_factory=list)   # steps taken in this incident
    last_reboot_at: float | None = None       # by the watchdog, ever (survives reboots)
    last_ok_at: float | None = None
    incidents: list[dict[str, Any]] = field(default_factory=list)   # the last few, newest first

    @classmethod
    def load(cls, path: str) -> "State":
        try:
            data = json.loads(Path(path).read_text())
        except (OSError, ValueError):
            return cls()
        if not isinstance(data, dict):
            return cls()
        st = cls()
        st.failures = int(data.get("failures") or 0)
        st.failing_since = data.get("failing_since")
        st.steps = [s for s in data.get("steps") or [] if isinstance(s, str)]
        st.last_reboot_at = data.get("last_reboot_at")
        st.last_ok_at = data.get("last_ok_at")
        st.incidents = [i for i in data.get("incidents") or [] if isinstance(i, dict)][:10]
        return st

    def save(self, path: str) -> None:
        write_json(path, {"failures": self.failures, "failing_since": self.failing_since,
                          "steps": self.steps, "last_reboot_at": self.last_reboot_at,
                          "last_ok_at": self.last_ok_at, "incidents": self.incidents[:10]})


def write_json(path: str, data: Any) -> None:
    """Atomic: a reader never sees half a file."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True))
    os.chmod(tmp, 0o644)
    os.replace(tmp, target)


# ── the ladder ───────────────────────────────────────────────────────────────────────

def ladder(cfg: Config) -> list[tuple[str, int, list[list[str]]]]:
    """(step, consecutive failures at which it is due, the commands it runs)."""
    return [
        ("reapply", cfg.step_reapply, [["nmcli", "device", "reapply", cfg.iface]]),
        ("restart_nm", cfg.step_restart_nm, [["systemctl", "restart", "NetworkManager.service"]]),
        ("reset_link", cfg.step_reset_link, [["ip", "link", "set", "dev", cfg.iface, "down"],
                                             ["ip", "link", "set", "dev", cfg.iface, "up"]]),
    ]


def reboot_blockers(cfg: Config, st: State, now: float, uptime_s: float) -> list[str]:
    """Why the reboot step may not run now. Empty = it may."""
    why = []
    if cfg.reboot == "off":
        why.append("reboot step is off (NETWATCH_REBOOT)")
    lasted = now - st.failing_since if st.failing_since is not None else 0.0
    if lasted < cfg.reboot_after_s:
        why.append(f"failure has lasted {lasted:.0f}s of the {cfg.reboot_after_s:.0f}s required")
    if uptime_s < cfg.min_uptime_s:
        why.append(f"uptime {uptime_s:.0f}s is under {cfg.min_uptime_s:.0f}s")
    if st.last_reboot_at is not None and now - st.last_reboot_at < cfg.reboot_cooldown_s:
        why.append(f"the watchdog rebooted {now - st.last_reboot_at:.0f}s ago "
                   f"(cooldown {cfg.reboot_cooldown_s:.0f}s)")
    return why


def act(system: System, cfg: Config, step: str, commands: list[list[str]], mode: str) -> dict[str, Any]:
    """Run one step's commands, or log them in dry-run. Records what the other
    interfaces looked like before and after, because on a host with two interfaces on
    one network a repair on one can disturb the other."""
    shown = " ; ".join(" ".join(c) for c in commands)
    if mode == "dry-run":
        system.log(f"{WARNING}netwatch: DRY-RUN step {step}: would run: {shown}")
        return {"step": step, "mode": "dry-run", "commands": shown, "ok": None}
    others = other_interfaces(system, cfg.iface)
    before = {n: iface_view(system, n) for n in others}
    system.log(f"{WARNING}netwatch: step {step}: running: {shown}")
    ok, detail = True, ""
    for i, command in enumerate(commands):
        if i:
            system.sleep(2.0)
        code, out = system.run(command)
        if code != 0:
            ok, detail = False, f"{' '.join(command)} exited {code}: {out[:200]}"
            system.log(f"{ERR}netwatch: step {step} failed: {detail}")
            break
    after = {n: iface_view(system, n) for n in others}
    lost = [n for n in others if before[n]["subnet_route"] and not after[n]["subnet_route"]]
    if lost:
        system.log(f"{WARNING}netwatch: after {step}, these interfaces lost their subnet route: "
                   f"{', '.join(lost)} (two interfaces on one network: see the ARP note in the README)")
    return {"step": step, "mode": "on", "commands": shown, "ok": ok, "detail": detail,
            "other_ifaces_lost_route": lost}


def run_once(cfg: Config, system: System) -> dict[str, Any]:
    now = system.now()
    st = State.load(cfg.state_file)
    carrier = system.carrier(cfg.iface)
    gw_ok = bool(carrier) and ping(system, cfg, cfg.gateway)
    nas_ok = None if not cfg.nas else (gw_ok and ping(system, cfg, cfg.nas))
    wired = iface_view(system, cfg.iface)
    taken: list[dict[str, Any]] = []

    if gw_ok:
        if st.failures:
            lasted = now - (st.failing_since or now)
            system.log(f"{NOTICE}netwatch: {cfg.iface} recovered after {st.failures} failed checks "
                       f"({lasted:.0f}s); steps taken: {', '.join(st.steps) or 'none'}")
            st.incidents.insert(0, {"from": st.failing_since, "to": now, "failures": st.failures,
                                    "steps": list(st.steps)})
        st.failures, st.failing_since, st.steps, st.last_ok_at = 0, None, [], now
        if nas_ok is False:
            system.log(f"{WARNING}netwatch: gateway answers on {cfg.iface} but the file server "
                       f"does not; not a local network fault, nothing repaired")
        state = "ok" if nas_ok is not False else "degraded"
    else:
        st.failures += 1
        if st.failing_since is None:
            st.failing_since = now
        reason = "no carrier" if carrier is False else (
            "interface missing" if carrier is None else "gateway does not answer")
        system.log(f"{WARNING}netwatch: {cfg.iface} check failed ({reason}); "
                   f"{st.failures} in a row, failing for {now - st.failing_since:.0f}s")
        state = "failing"
        for step, due, commands in ladder(cfg):
            if st.failures >= due and step not in st.steps:
                if cfg.actions == "off":
                    system.log(f"{NOTICE}netwatch: step {step} due; repairs are off (NETWATCH_ACTIONS)")
                    st.steps.append(step)
                    continue
                taken.append(act(system, cfg, step, commands, cfg.actions))
                st.steps.append(step)
                break   # one step per run: give it a minute to work
        else:
            if st.failures >= cfg.step_reset_link and "reboot" not in st.steps:
                blockers = reboot_blockers(cfg, st, now, system.uptime_s())
                if not blockers:
                    if cfg.reboot == "dry-run":
                        system.log(f"{ERR}netwatch: DRY-RUN step reboot: would run: systemctl reboot")
                        taken.append({"step": "reboot", "mode": "dry-run", "commands": "systemctl reboot",
                                      "ok": None})
                        st.steps.append("reboot")
                    else:
                        system.log(f"{ERR}netwatch: step reboot: network down for "
                                   f"{now - (st.failing_since or now):.0f}s; rebooting")
                        st.last_reboot_at = now
                        st.steps.append("reboot")
                        st.save(cfg.state_file)   # the cooldown must survive the reboot
                        code, out = system.run(["systemctl", "reboot"])
                        taken.append({"step": "reboot", "mode": "on", "commands": "systemctl reboot",
                                      "ok": code == 0, "detail": out[:200]})
                else:
                    system.log(f"{NOTICE}netwatch: reboot not taken: {'; '.join(blockers)}")

    if not wired["default_route"] or not wired["subnet_route"]:
        missing = [n for n, have in (("default", wired["default_route"]), ("subnet", wired["subnet_route"]))
                   if not have]
        system.log(f"{NOTICE}netwatch: {cfg.iface} has no {' or '.join(missing)} route; traffic "
                   f"leaves by another interface (reported only)")

    st.save(cfg.state_file)
    status = {
        "version": VERSION, "at": now, "state": state, "iface": cfg.iface,
        "carrier": carrier, "gateway_ok": gw_ok, "nas_ok": nas_ok,
        "wired": wired, "failures": st.failures, "failing_since": st.failing_since,
        "steps_this_incident": st.steps, "taken_now": taken, "last_ok_at": st.last_ok_at,
        "last_reboot_at": st.last_reboot_at, "incidents": st.incidents[:5],
        "modes": {"actions": cfg.actions, "reboot": cfg.reboot},
        "ladder": {"reapply": cfg.step_reapply, "restart_nm": cfg.step_restart_nm,
                   "reset_link": cfg.step_reset_link, "reboot_after_s": cfg.reboot_after_s,
                   "min_uptime_s": cfg.min_uptime_s, "reboot_cooldown_s": cfg.reboot_cooldown_s},
    }
    write_json(cfg.status_file, status)
    return status


def main(argv: list[str] | None = None, env: Mapping[str, str] | None = None,
         system_factory: Callable[[], System] = System) -> int:
    argv = sys.argv[1:] if argv is None else argv
    env = dict(os.environ if env is None else env)
    if "--dry-run" in argv:          # force dry-run for both, whatever the file says
        env["NETWATCH_ACTIONS"] = "dry-run" if env.get("NETWATCH_ACTIONS", "dry-run") != "off" else "off"
        env["NETWATCH_REBOOT"] = "dry-run" if env.get("NETWATCH_REBOOT", "off") != "off" else "off"
    try:
        cfg = load_config(env)
    except ConfigError as exc:
        print(f"{ERR}netwatch: configuration: {exc}", flush=True)
        return 2
    status = run_once(cfg, system_factory())
    if "--print" in argv:
        print(json.dumps(status, indent=1, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
