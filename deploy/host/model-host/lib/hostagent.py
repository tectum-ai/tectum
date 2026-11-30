#!/usr/bin/env python3
"""Read-only host agent: what a person needs to see when the model host is in trouble.

    GET /health                    {"ok": true, "version": ...}
    GET /status                    RAM, swap, load, interfaces, network watchdog, GPUs with
                                   their processes, Ollama's loaded models (and whether any
                                   runs partly on the CPU), ComfyUI, key units, and a list
                                   of problems, each with where to look
    GET /unit?name=U               one unit: state, restarts, last error lines, journal tail
    GET /journal?unit=U&n=N        the last N journal lines of an allowed unit

It changes nothing on the host: no POST, no commands that write. Like every Tectum LAN
listener it refuses (421) requests that carry Cloudflare headers, so a tunnel pointed at
it by mistake gets nothing. Python standard library only.
"""

from __future__ import annotations

import json
import os
import re
import socket
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hostlib  # noqa: E402

VERSION = "0.1.0"
CF_HEADERS = ("cf-access-jwt-assertion", "cf-connecting-ip", "cf-ray")
MIB = 1024 ** 2
GIB = 1024 ** 3
GPU_QUERY = ["nvidia-smi", "--query-gpu=index,uuid,name,memory.total,memory.used",
             "--format=csv,noheader,nounits"]
APP_QUERY = ["nvidia-smi", "--query-compute-apps=gpu_uuid,pid,process_name,used_memory",
             "--format=csv,noheader,nounits"]
BLOB = re.compile(r"sha256[-:]([0-9a-f]{64})")
VIRTUAL_PREFIXES = ("veth", "docker", "br-", "virbr", "lo", "tailscale", "wg", "tun", "tap")


class ConfigError(Exception):
    pass


def _units(raw: str) -> tuple[str, ...]:
    return tuple(hostlib.unit_name(u) for u in raw.replace(",", " ").split() if hostlib.valid_unit(u))


class Config:
    def __init__(self, env: Mapping[str, str]) -> None:
        try:
            self.port = int(env.get("HOSTAGENT_PORT", "") or 4780)
        except ValueError:
            raise ConfigError("HOSTAGENT_PORT must be a port number") from None
        self.bind = env.get("HOSTAGENT_BIND", "").strip() or "0.0.0.0"
        # the agent's own names first, then the shared ones in model-host.env
        self.ollama_url = (env.get("HOSTAGENT_OLLAMA_URL", "").strip()
                           or env.get("OLLAMA_URL", "").strip()).rstrip("/")
        self.comfy_url = (env.get("HOSTAGENT_COMFY_URL", "").strip()
                          or env.get("COMFYUI_URL", "").strip()).rstrip("/")
        self.comfy_unit = hostlib.unit_name(env.get("HOSTAGENT_COMFY_UNIT", "").strip() or "comfyui")
        self.ollama_unit = hostlib.unit_name(env.get("HOSTAGENT_OLLAMA_UNIT", "").strip() or "ollama")
        self.units = _units(env.get("HOSTAGENT_UNITS", "")) or (
            self.ollama_unit, self.comfy_unit, "tectum-netwatch.service", "earlyoom.service",
            "docker.service", "NetworkManager.service")
        self.journal_units = tuple(dict.fromkeys(
            self.units + _units(env.get("HOSTAGENT_JOURNAL_UNITS", ""))))
        self.watchdog_file = env.get("NETWATCH_STATUS_FILE", "").strip() or \
            "/var/lib/tectum-netwatch/status.json"
        self.wired_iface = env.get("NETWATCH_IFACE", "").strip()
        self.cgroup_root = (env.get("HOSTAGENT_CGROUP_ROOT", "").strip() or "/sys/fs/cgroup").rstrip("/")
        try:
            self.split_tolerance = float(env.get("HOSTAGENT_SPLIT_TOLERANCE", "") or 0.02)
            self.swap_warn = float(env.get("HOSTAGENT_SWAP_WARN", "") or 0.5)
            self.swap_red = float(env.get("HOSTAGENT_SWAP_RED", "") or 0.85)
            self.mem_red = float(env.get("HOSTAGENT_MEM_AVAILABLE_RED", "") or 0.08)
            # A unit at its MemoryHigh is throttled, not killed: the kernel slows every
            # allocation instead. With nowhere to swap to, that looks like a hang.
            self.throttle_high = float(env.get("HOSTAGENT_THROTTLE_HIGH_SHARE", "") or 0.97)
            self.throttle_swap = float(env.get("HOSTAGENT_THROTTLE_SWAP_SHARE", "") or 0.95)
            self.throttle_stall = float(env.get("HOSTAGENT_THROTTLE_STALL_PCT", "") or 10.0)
        except ValueError:
            raise ConfigError("HOSTAGENT_* thresholds must be numbers") from None


# ── collectors (each never raises; a failure is reported in the data) ────────────────

class Collector:
    def __init__(self, cfg: Config, runner: hostlib.Runner = hostlib.run,
                 getter: Callable[[str], Any] = hostlib.http_json,
                 read: Callable[[str], str] = lambda p: Path(p).read_text(),
                 clock: Callable[[], float] = time.time,
                 exists: Callable[[str], bool] = os.path.exists) -> None:
        self.cfg = cfg
        self.exists = exists
        self.run = runner
        self.get = getter
        self.read = read
        self.clock = clock

    def _read(self, path: str) -> str | None:
        try:
            return self.read(path)
        except OSError:
            return None

    def memory(self) -> dict[str, Any]:
        text = self._read("/proc/meminfo") or ""
        kb: dict[str, int] = {}
        for line in text.splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                kb[parts[0].rstrip(":")] = int(parts[1])
        if "MemTotal" not in kb:
            return {"error": "meminfo not readable"}
        g = lambda k: round(kb.get(k, 0) * 1024 / GIB, 2)  # noqa: E731
        total, avail = g("MemTotal"), g("MemAvailable")
        swap_total, swap_free = g("SwapTotal"), g("SwapFree")
        return {"total_gb": total, "available_gb": avail, "used_gb": round(total - avail, 2),
                "swap_total_gb": swap_total, "swap_used_gb": round(swap_total - swap_free, 2)}

    def load(self) -> dict[str, Any]:
        parts = (self._read("/proc/loadavg") or "").split()
        try:
            return {"1m": float(parts[0]), "5m": float(parts[1]), "15m": float(parts[2]),
                    "cpus": os.cpu_count()}
        except (IndexError, ValueError):
            return {"error": "loadavg not readable", "cpus": os.cpu_count()}

    def uptime_s(self) -> float | None:
        try:
            return float((self._read("/proc/uptime") or "").split()[0])
        except (IndexError, ValueError):
            return None

    def nics(self) -> list[dict[str, Any]]:
        code, text = self.run(["ip", "-j", "addr", "show"], 5.0)
        try:
            links = json.loads(text) if code == 0 else []
        except ValueError:
            links = []
        code, text = self.run(["ip", "-j", "-4", "route", "show"], 5.0)
        try:
            routes = json.loads(text) if code == 0 else []
        except ValueError:
            routes = []
        out = []
        for link in links:
            name = link.get("ifname", "")
            if not name or name.startswith(VIRTUAL_PREFIXES) or link.get("link_type") != "ether":
                continue
            base = f"/sys/class/net/{name}"
            speed = (self._read(f"{base}/speed") or "").strip()
            mine = [r for r in routes if r.get("dev") == name]
            out.append({
                "name": name,
                "state": link.get("operstate", "UNKNOWN"),
                "carrier": (self._read(f"{base}/carrier") or "").strip() == "1",
                "wireless": self.exists(f"{base}/wireless"),
                "speed_mbps": int(speed) if speed.lstrip("-").isdigit() and int(speed) > 0 else None,
                "mac": link.get("address"),
                "addresses": [f"{a['local']}/{a.get('prefixlen')}" for a in link.get("addr_info", [])
                              if a.get("family") == "inet" and a.get("local")],
                "default_route": any(r.get("dst") == "default" for r in mine),
                "subnet_route": any(r.get("dst") != "default" and r.get("protocol") == "kernel" for r in mine),
                "metric": next((r.get("metric") for r in mine if r.get("dst") == "default"), None),
                "watched": name == self.cfg.wired_iface,
            })
        return out

    def watchdog(self) -> dict[str, Any]:
        text = self._read(self.cfg.watchdog_file)
        if text is None:
            return {"installed": False}
        try:
            data = json.loads(text)
        except ValueError:
            return {"installed": True, "error": "status file is not JSON"}
        age = self.clock() - float(data.get("at") or 0)
        data["installed"] = True
        data["age_s"] = round(age)
        data["stale"] = age > 180
        return data

    def _unit_of(self, pid: int) -> str | None:
        text = self._read(f"/proc/{pid}/cgroup") or ""
        path = text.strip().split("::", 1)[-1]
        for part in reversed(path.split("/")):
            if part.endswith((".service", ".scope")):
                return part
        return None

    def _model_of(self, pid: int, name: str) -> str | None:
        """A model server process (llama-server, ollama): `sha256-<hex>` of the weights it
        loaded, from its `--model` argument, so the arbiter can tell which model is on which
        card. The blob id only, never the path."""
        if not any(n in name.lower() for n in ("llama-server", "ollama")):
            return None
        raw = self._read(f"/proc/{pid}/cmdline")
        argv = [a for a in (raw or "").split("\0") if a]
        for i, arg in enumerate(argv):
            path = argv[i + 1] if arg in ("--model", "-m") and i + 1 < len(argv) else (
                arg.split("=", 1)[1] if arg.startswith("--model=") else None)
            if path:
                m = BLOB.search(path)
                return f"sha256-{m.group(1)}" if m else None
        return None

    def gpus(self) -> dict[str, Any]:
        code, text = self.run(GPU_QUERY, 8.0)
        if code != 0:
            return {"available": False, "error": text[:200] or f"nvidia-smi exit {code}", "cards": []}
        cards = []
        for line in text.splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 5 and parts[0].isdigit():
                try:
                    total, used = float(parts[-2]), float(parts[-1])
                except ValueError:
                    total = used = 0.0
                cards.append({"index": int(parts[0]), "uuid": parts[1], "name": ", ".join(parts[2:-2]),
                              "total_gb": round(total * MIB / 1e9, 2), "used_gb": round(used * MIB / 1e9, 2),
                              "processes": []})
        by_uuid = {c["uuid"]: c for c in cards}
        code, text = self.run(APP_QUERY, 8.0)
        for line in text.splitlines() if code == 0 else []:
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 4 and parts[1].isdigit() and parts[0] in by_uuid:
                pid = int(parts[1])
                try:
                    used = float(parts[-1])
                except ValueError:
                    used = 0.0
                name = ", ".join(parts[2:-1])
                entry = {"pid": pid, "name": name.split()[0] if name else "?",
                         "used_gb": round(used * MIB / 1e9, 2), "unit": self._unit_of(pid)}
                model = self._model_of(pid, entry["name"])
                if model:
                    entry["model"] = model
                by_uuid[parts[0]]["processes"].append(entry)
        for card in cards:
            card["processes"].sort(key=lambda p: -p["used_gb"])
        return {"available": True, "cards": cards}

    def ollama(self) -> dict[str, Any]:
        if not self.cfg.ollama_url:
            return {"watched": False}
        try:
            body = self.get(f"{self.cfg.ollama_url}/api/ps")
        except (OSError, ValueError) as exc:
            return {"watched": True, "reachable": False, "error": type(exc).__name__, "models": []}
        models = []
        for m in body.get("models", []) if isinstance(body, dict) else []:
            if not isinstance(m, dict) or not isinstance(m.get("name"), str):
                continue
            size = m.get("size") if isinstance(m.get("size"), (int, float)) else 0
            vram = m.get("size_vram") if isinstance(m.get("size_vram"), (int, float)) else size
            split = size > 0 and vram < size * (1 - self.cfg.split_tolerance)
            models.append({"name": m["name"], "size_gb": round(size / 1e9, 2), "vram_gb": round(vram / 1e9, 2),
                           "cpu_gb": round(max(0, size - vram) / 1e9, 2), "split": split,
                           "gpu_share": round(vram / size, 3) if size else None,
                           "expires_at": m.get("expires_at"), "context": m.get("context_length")})
        return {"watched": True, "reachable": True, "models": models}

    def comfyui(self) -> dict[str, Any]:
        out: dict[str, Any] = {"unit": hostlib.unit_status(self.cfg.comfy_unit, self.run)}
        if not self.cfg.comfy_url:
            return out
        q = hostlib.comfy_queue(self.cfg.comfy_url, self.get)
        out["reachable"] = q is not None
        if q is not None:
            out["running"], out["pending"] = q
        try:
            stats = self.get(f"{self.cfg.comfy_url}/system_stats")
            devices = stats.get("devices") if isinstance(stats, dict) else None
            out["healthy"] = isinstance(devices, list)
            out["torch_vram_gb"] = round(sum(d.get("torch_vram_total", 0) for d in devices
                                             if isinstance(d, dict)) / 1e9, 2) if devices else None
        except (OSError, ValueError):
            out["healthy"] = False
        return out

    def memory_pressure(self, cgroup: str | None) -> dict[str, Any] | None:
        """A cgroup's memory stall (PSI, % of time) and how often it hit memory.high.
        `full`: every task in the group was waiting on memory at once."""
        if not cgroup or not cgroup.startswith("/") or ".." in cgroup:
            return None
        base = f"{self.cfg.cgroup_root}{cgroup}"
        text = self._read(f"{base}/memory.pressure")
        if text is None:
            return None
        out: dict[str, Any] = {}
        for line in text.splitlines():
            kind, *fields = line.split()
            vals = dict(f.split("=", 1) for f in fields if "=" in f)
            try:
                out[f"{kind}_avg10"], out[f"{kind}_avg60"] = float(vals["avg10"]), float(vals["avg60"])
            except (KeyError, ValueError):
                continue
        for line in (self._read(f"{base}/memory.events") or "").splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[1].isdigit() and parts[0] in ("high", "oom_kill"):
                out["high_events" if parts[0] == "high" else "oom_kills"] = int(parts[1])
        return out or None

    def units(self) -> list[dict[str, Any]]:
        out = []
        for u in self.cfg.units:
            st = hostlib.unit_status(u, self.run)
            if st.get("found") and st.get("cgroup"):
                st["pressure"] = self.memory_pressure(st["cgroup"])
            out.append(st)
        return out

    def status(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "host": socket.gethostname(), "version": VERSION,
            "at": datetime.fromtimestamp(self.clock(), tz=timezone.utc).isoformat(),
            "uptime_s": self.uptime_s(), "memory": self.memory(), "load": self.load(),
            "nics": self.nics(), "watchdog": self.watchdog(), "gpus": self.gpus(),
            "ollama": self.ollama(), "comfyui": self.comfyui(), "units": self.units(),
        }
        data["problems"] = problems(data, self.cfg)
        return data


# ── what turns a card red ────────────────────────────────────────────────────────────

def throttled(u: Mapping[str, Any], cfg: Config, host_swap_full: bool) -> tuple[str, str] | None:
    """(severity, detail) when a unit sits at its MemoryHigh, else None.

    Red when it also cannot get out: its swap allowance (or the host's swap) is used up,
    or its tasks spend a tenth of their time stalled on memory. That is the state where
    a model server stops answering without crashing, so nothing else flags it."""
    high, cur = u.get("memory_high_gb"), u.get("memory_gb")
    if not u.get("found") or u.get("active") != "active" or not high or cur is None \
            or cur < high * cfg.throttle_high:
        return None
    swap, swap_max = u.get("swap_gb"), u.get("swap_max_gb")
    own_swap_full = swap is not None and swap_max is not None and swap >= swap_max * cfg.throttle_swap
    pressure = u.get("pressure") or {}
    stall = max(pressure.get("full_avg10", 0.0), pressure.get("full_avg60", 0.0))
    stuck = own_swap_full or host_swap_full or stall >= cfg.throttle_stall
    bits = [f"{cur:.1f} of MemoryHigh {high:.1f} GB"]
    if swap is not None and swap_max is not None:
        bits.append(f"swap {swap:.1f} of {swap_max:.1f} GB" + (" (full)" if own_swap_full else ""))
    if host_swap_full:
        bits.append("host swap full")
    if pressure:
        bits.append(f"stalled {stall:.0f}% of the time")
    bits.append("throttled, not killed: requests hang. Free memory or restart it when idle"
                if stuck else "reclaim is keeping up for now")
    return ("red" if stuck else "amber"), "; ".join(bits)


def problems(data: Mapping[str, Any], cfg: Config) -> list[dict[str, Any]]:
    """Each: {id, severity (red|amber), title, detail, unit (where to look, or None)}."""
    out: list[dict[str, Any]] = []

    def add(pid: str, severity: str, title: str, detail: str = "", unit: str | None = None) -> None:
        out.append({"id": pid, "severity": severity, "title": title, "detail": detail, "unit": unit})

    mem = data.get("memory") or {}
    if mem.get("total_gb"):
        if mem["available_gb"] / mem["total_gb"] < cfg.mem_red:
            add("memory", "red", "Memory nearly exhausted",
                f"{mem['available_gb']:.1f} of {mem['total_gb']:.1f} GB available")
        if mem.get("swap_total_gb"):
            share = mem["swap_used_gb"] / mem["swap_total_gb"]
            if share >= cfg.swap_warn:
                add("swap", "red" if share >= cfg.swap_red else "amber", "Swap in heavy use",
                    f"{mem['swap_used_gb']:.1f} of {mem['swap_total_gb']:.1f} GB swap used ({share:.0%})")

    for m in (data.get("ollama") or {}).get("models") or []:
        if m.get("split"):
            add(f"split:{m['name']}", "red", f"Model {m['name']} runs partly on the CPU",
                f"{m['cpu_gb']:.1f} of {m['size_gb']:.1f} GB in system RAM, {m['vram_gb']:.1f} GB on the GPU: "
                "slow, and it pushes the host into swap", cfg.ollama_unit)
    ollama = data.get("ollama") or {}
    if ollama.get("watched") and not ollama.get("reachable"):
        add("ollama", "red", "Ollama does not answer", ollama.get("error", ""), cfg.ollama_unit)

    comfy = data.get("comfyui") or {}
    unit = comfy.get("unit") or {}
    if unit.get("found") and unit.get("active") == "failed":
        add("comfyui", "red", "ComfyUI unit failed", f"result: {unit.get('result')}", cfg.comfy_unit)
    elif unit.get("found") and unit.get("active") == "active" and comfy.get("reachable") is False:
        add("comfyui", "amber", "ComfyUI running but not answering", "", cfg.comfy_unit)

    host_swap_full = bool(mem.get("swap_total_gb")) and \
        mem["swap_used_gb"] / mem["swap_total_gb"] >= cfg.throttle_swap
    for u in data.get("units") or []:
        t = throttled(u, cfg, host_swap_full)
        if t:
            add(f"throttled:{u['unit']}", t[0], f"{u['unit']} is held at its memory limit", t[1], u["unit"])
        kills = (u.get("pressure") or {}).get("oom_kills") or 0
        if u.get("found") and u.get("active") == "active" and kills > 0:
            add(f"oom:{u['unit']}", "amber", f"{u['unit']}: {kills} process(es) killed at MemoryMax since it started",
                "the unit is up; a model server was killed for using more memory than its limit "
                "(the request it served failed)", u["unit"])

    for u in data.get("units") or []:
        if u.get("found") and u.get("active") == "failed" and u["unit"] != cfg.comfy_unit:
            add(f"unit:{u['unit']}", "red", f"{u['unit']} failed", f"result: {u.get('result')}", u["unit"])

    wd = data.get("watchdog") or {}
    if wd.get("installed"):
        if wd.get("error") or wd.get("stale"):
            add("watchdog", "amber", "Network watchdog not reporting",
                wd.get("error") or f"last report {wd.get('age_s')}s ago", "tectum-netwatch.service")
        elif wd.get("state") == "failing":
            add("network", "red", f"Wired network failing ({wd.get('iface')})",
                f"{wd.get('failures')} failed checks; steps: {', '.join(wd.get('steps_this_incident') or []) or 'none yet'}",
                "tectum-netwatch.service")
        elif wd.get("state") == "degraded":
            add("network", "amber", "File server not answering", "the gateway answers", "tectum-netwatch.service")
        wired = wd.get("wired") or {}
        if wd.get("state") in ("ok", "degraded") and wired and not (wired.get("default_route") and wired.get("subnet_route")):
            add("wired-routes", "amber", f"{wd.get('iface')} carries no routes",
                "traffic leaves by another interface; see the ARP note in deploy/host/model-host/README.md",
                "NetworkManager.service")

    for nic in data.get("nics") or []:
        if nic.get("watched") and not nic.get("carrier"):
            add(f"nic:{nic['name']}", "red", f"{nic['name']}: no link", "", "NetworkManager.service")
    return out


# ── HTTP ─────────────────────────────────────────────────────────────────────────────

class Agent:
    def __init__(self, cfg: Config, collector: Collector) -> None:
        self.cfg = cfg
        self.collector = collector
        self._lock = threading.Lock()
        self._cache: tuple[float, dict[str, Any]] | None = None

    def status(self) -> dict[str, Any]:
        with self._lock:   # nvidia-smi and systemctl once per 3 s, however many readers
            if self._cache is None or time.monotonic() - self._cache[0] > 3.0:
                self._cache = (time.monotonic(), self.collector.status())
            return self._cache[1]

    def route(self, path: str, query: Mapping[str, list[str]], headers: Mapping[str, str]) -> tuple[int, Any]:
        if any(h in {k.lower() for k in headers} for h in CF_HEADERS):
            return 421, {"error": "this listener is for the LAN only"}
        if path == "/health":
            return 200, {"ok": True, "version": VERSION}
        if path == "/status":
            return 200, self.status()
        if path in ("/unit", "/journal"):
            unit = hostlib.unit_name((query.get("name") or query.get("unit") or [""])[0])
            if unit not in self.cfg.journal_units:
                return 404, {"error": f"{unit} is not offered", "offered": list(self.cfg.journal_units)}
            try:
                n = int((query.get("n") or ["50"])[0])
            except ValueError:
                return 422, {"error": "n must be a number"}
            run = self.collector.run
            lines = hostlib.journal_tail(unit, n, run)
            if path == "/journal":
                return 200, {"unit": unit, "lines": lines}
            return 200, {"unit": unit, "status": hostlib.unit_status(unit, run), "journal": lines,
                         "errors": hostlib.journal_tail(unit, 10, run, priority="err")}
        return 404, {"error": "no such path", "paths": ["/health", "/status", "/unit?name=", "/journal?unit=&n="]}


def make_handler(agent: Agent):
    class Handler(BaseHTTPRequestHandler):
        server_version = f"tectum-hostagent/{VERSION}"

        def do_GET(self) -> None:  # noqa: N802
            url = urlparse(self.path)
            try:
                status, body = agent.route(url.path, parse_qs(url.query), dict(self.headers))
            except Exception as exc:  # noqa: BLE001 - one bad read must not take the agent down
                status, body = 500, {"error": type(exc).__name__}
            raw = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, fmt: str, *args: Any) -> None:
            if not self.path.startswith("/health"):
                print(f"<7>hostagent: {self.address_string()} {fmt % args}", flush=True)

    return Handler


def main() -> int:
    try:
        cfg = Config(os.environ)
    except ConfigError as exc:
        print(f"<3>hostagent: configuration: {exc}", flush=True)
        return 2
    agent = Agent(cfg, Collector(cfg))
    server = ThreadingHTTPServer((cfg.bind, cfg.port), make_handler(agent))
    server.daemon_threads = True
    print(f"<6>hostagent: listening on {cfg.bind}:{cfg.port}", flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
