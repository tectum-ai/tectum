"""The host agent and the host control socket, against fake commands and files."""

import json
import socket
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import hostagent  # noqa: E402
import hostctl  # noqa: E402

OLLAMA, COMFY = "http://models.test:11434", "http://images.test:8188"
GB = 1_000_000_000
MEMINFO = """MemTotal:       32000000 kB
MemAvailable:   20000000 kB
SwapTotal:       8000000 kB
SwapFree:        2000000 kB
"""


class FakeHost:
    def __init__(self):
        self.files = {"/proc/meminfo": MEMINFO, "/proc/loadavg": "2.0 1.5 1.0 1/900 1234\n",
                      "/proc/uptime": "4000.5 1000.0\n",
                      "/sys/class/net/eth0/carrier": "1\n", "/sys/class/net/eth0/speed": "2500\n",
                      "/sys/class/net/wl0/carrier": "1\n", "/sys/class/net/wl0/speed": "-1\n",
                      "/proc/77/cgroup": "0::/system.slice/comfyui.service\n",
                      "/proc/88/cgroup": "0::/system.slice/ollama.service\n"}
        self.units = {"ollama.service": "active", "comfyui.service": "active", "docker.service": "active",
                      "tectum-netwatch.service": "inactive", "earlyoom.service": "active",
                      "NetworkManager.service": "active"}
        self.ps = {"models": [{"name": "big:31b", "size": 21 * GB, "size_vram": 21 * GB}]}
        self.comfy = {"queue_running": [], "queue_pending": []}
        self.comfy_up = True
        self.ollama_up = True
        self.calls = []
        self.journal = [f"2026-01-01T00:00:{i:02d} host comfyui[77]: line {i}" for i in range(60)]
        self.unit_props = {}   # unit -> extra `systemctl show` lines, later lines win

    def run(self, args, timeout):
        self.calls.append(list(args))
        if args[:2] == ["ip", "-j"] and "addr" in args:
            return 0, json.dumps([
                {"ifname": "lo", "link_type": "loopback"},
                {"ifname": "eth0", "link_type": "ether", "operstate": "UP", "address": "00:00:5e:00:53:01",
                 "addr_info": [{"family": "inet", "local": "192.0.2.10", "prefixlen": 24}]},
                {"ifname": "wl0", "link_type": "ether", "operstate": "UP", "address": "00:00:5e:00:53:02",
                 "addr_info": [{"family": "inet", "local": "192.0.2.20", "prefixlen": 24}]},
                {"ifname": "veth9", "link_type": "ether", "operstate": "UP", "addr_info": []}])
        if args[:2] == ["ip", "-j"]:
            return 0, json.dumps([{"dst": "default", "dev": "wl0", "metric": 600},
                                  {"dst": "192.0.2.0/24", "dev": "wl0", "protocol": "kernel"}])
        if args[0] == "nvidia-smi" and "--query-gpu" in args[1]:
            return 0, "0, GPU-a, Fake Small, 12288, 3000\n1, GPU-b, Fake Large, 32607, 26000\n"
        if args[0] == "nvidia-smi":
            return 0, "GPU-b, 77, /opt/images/.venv/bin/python, 4000\nGPU-b, 88, /usr/lib/ollama/llama-server, 21000\n"
        if args[:2] == ["systemctl", "show"]:
            state = self.units.get(args[2], None)
            if state is None:
                return 0, "LoadState=not-found\n"
            return 0, (f"Id={args[2]}\nLoadState=loaded\nActiveState={state}\nSubState=running\n"
                       f"Result={'exit-code' if state == 'failed' else 'success'}\nNRestarts=2\n"
                       "ExecMainStartTimestamp=Sun 2026-01-01 10:00:00 UTC\nMemoryCurrent=6442450944\n"
                       "MemoryMax=19327352832\nMemoryHigh=infinity\nMainPID=77\nUnitFileState=enabled\n"
                       + self.unit_props.get(args[2], ""))
        if args[0] == "journalctl":
            n = int(args[args.index("-n") + 1])
            return 0, "\n".join(self.journal[-n:])
        if args[0] == "systemctl":
            return 0, ""
        return 127, "unknown"

    def get(self, url):
        if url.startswith(OLLAMA):
            if not self.ollama_up:
                raise OSError("refused")
            return self.ps
        if not self.comfy_up:
            raise OSError("refused")
        if url.endswith("/queue"):
            return self.comfy
        return {"devices": [{"name": "cuda:0", "torch_vram_total": 96_000_000}]}

    def read(self, path):
        if path in self.files:
            return self.files[path]
        raise FileNotFoundError(path)


@pytest.fixture
def host():
    return FakeHost()


def agent_for(host, tmp_path, **env):
    status_file = tmp_path / "netwatch.json"
    base = {"HOSTAGENT_OLLAMA_URL": OLLAMA, "HOSTAGENT_COMFY_URL": COMFY, "NETWATCH_IFACE": "eth0",
            "NETWATCH_STATUS_FILE": str(status_file), **env}
    cfg = hostagent.Config(base)
    host.files[str(status_file)] = json.dumps({"at": 1000.0, "state": "ok", "iface": "eth0",
                                               "wired": {"default_route": True, "subnet_route": True}})
    coll = hostagent.Collector(cfg, runner=host.run, getter=host.get, read=host.read, clock=lambda: 1030.0,
                               exists=lambda p: p == "/sys/class/net/wl0/wireless")
    return hostagent.Agent(cfg, coll)


def test_status_reports_memory_swap_load_nics_gpus_models_and_comfyui(host, tmp_path):
    status = agent_for(host, tmp_path).status()
    assert status["memory"]["total_gb"] == 30.52 and status["memory"]["swap_used_gb"] == 5.72
    assert status["load"]["1m"] == 2.0
    nics = {n["name"]: n for n in status["nics"]}
    assert set(nics) == {"eth0", "wl0"}                                  # loopback and veth left out
    assert nics["eth0"]["watched"] and nics["eth0"]["speed_mbps"] == 2500 and not nics["eth0"]["default_route"]
    assert nics["wl0"]["wireless"] and nics["wl0"]["default_route"] and nics["wl0"]["speed_mbps"] is None
    large = status["gpus"]["cards"][1]
    assert large["name"] == "Fake Large" and large["used_gb"] == 27.26
    assert [(p["pid"], p["unit"]) for p in large["processes"]] == [(88, "ollama.service"), (77, "comfyui.service")]
    assert status["ollama"]["models"][0]["split"] is False
    assert status["comfyui"]["reachable"] and status["comfyui"]["healthy"] and status["comfyui"]["running"] == 0
    assert status["comfyui"]["unit"]["memory_max_gb"] == 18.0
    assert status["watchdog"]["state"] == "ok" and status["watchdog"]["stale"] is False


def test_a_model_partly_on_the_cpu_is_a_red_problem_pointing_at_ollama(host, tmp_path):
    host.ps = {"models": [{"name": "big:31b", "size": 21 * GB, "size_vram": int(8.4 * GB)}]}
    status = agent_for(host, tmp_path).status()
    model = status["ollama"]["models"][0]
    assert model["split"] and model["cpu_gb"] == 12.6 and model["gpu_share"] == 0.4
    red = [p for p in status["problems"] if p["id"] == "split:big:31b"]
    assert red and red[0]["severity"] == "red" and red[0]["unit"] == "ollama.service"
    # a whole model on the CPU (size_vram 0) is split too
    host.ps = {"models": [{"name": "cpu:7b", "size": 4 * GB, "size_vram": 0}]}
    agent = agent_for(host, tmp_path)
    assert agent.status()["ollama"]["models"][0]["split"] is True


def test_failed_units_swap_and_watchdog_trouble_become_problems(host, tmp_path):
    host.units["comfyui.service"] = "failed"
    host.units["earlyoom.service"] = "failed"
    host.files["/proc/meminfo"] = MEMINFO.replace("SwapFree:        2000000", "SwapFree:         400000")
    agent = agent_for(host, tmp_path)
    host.files[agent.cfg.watchdog_file] = json.dumps({"at": 1000.0, "state": "failing", "iface": "eth0",
                                                      "failures": 4, "steps_this_incident": ["reapply"]})
    problems = {p["id"]: p for p in agent.status()["problems"]}
    assert problems["comfyui"]["severity"] == "red" and problems["comfyui"]["unit"] == "comfyui.service"
    assert problems["unit:earlyoom.service"]["severity"] == "red"
    assert problems["swap"]["severity"] == "red"                           # 95% used
    assert problems["network"]["severity"] == "red" and "reapply" in problems["network"]["detail"]


def test_a_stale_watchdog_and_routeless_wired_interface_are_amber(host, tmp_path):
    agent = agent_for(host, tmp_path)
    host.files[agent.cfg.watchdog_file] = json.dumps({"at": 1000.0, "state": "ok", "iface": "eth0",
                                                      "wired": {"default_route": False, "subnet_route": False}})
    problems = {p["id"]: p for p in agent.status()["problems"]}
    assert problems["wired-routes"]["severity"] == "amber"
    host.files[agent.cfg.watchdog_file] = json.dumps({"at": 500.0, "state": "ok"})
    agent._cache = None
    problems = {p["id"]: p for p in agent.status()["problems"]}
    assert problems["watchdog"]["severity"] == "amber"


def test_nothing_reachable_is_reported_not_raised(host, tmp_path):
    host.ollama_up = host.comfy_up = False
    host.run = lambda args, timeout: (127, "not found")
    status = agent_for(host, tmp_path).status()
    assert status["gpus"]["available"] is False and status["comfyui"]["reachable"] is False
    assert {p["id"] for p in status["problems"]} >= {"ollama"}


def test_unit_and_journal_endpoints_offer_only_listed_units(host, tmp_path):
    agent = agent_for(host, tmp_path)
    status, body = agent.route("/unit", {"name": ["comfyui"]}, {})
    assert status == 200 and body["status"]["restarts"] == 2 and len(body["journal"]) == 50
    status, body = agent.route("/journal", {"unit": ["ollama.service"], "n": ["5"]}, {})
    assert status == 200 and len(body["lines"]) == 5
    status, body = agent.route("/journal", {"unit": ["ssh"], "n": ["5"]}, {})
    assert status == 404
    status, _ = agent.route("/journal", {"unit": ["ollama"], "n": ["lots"]}, {})
    assert status == 422
    assert agent.route("/health", {}, {})[0] == 200


def test_tunnelled_requests_are_refused(host, tmp_path):
    agent = agent_for(host, tmp_path)
    assert agent.route("/status", {}, {"CF-Ray": "abc"})[0] == 421


def test_the_http_server_answers_json(host, tmp_path):
    agent = agent_for(host, tmp_path)
    server = hostagent.ThreadingHTTPServer(("127.0.0.1", 0), hostagent.make_handler(agent))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        import urllib.request
        with urllib.request.urlopen(f"http://127.0.0.1:{server.server_port}/health", timeout=5) as resp:
            assert json.loads(resp.read())["ok"] is True
    finally:
        server.shutdown()


# ── host control socket ──────────────────────────────────────────────────────────────

def controller(host, **env):
    cfg = hostctl.load_config({"HOSTCTL_UNIT": "comfyui", "HOSTCTL_COMFY_URL": COMFY,
                               "HOSTCTL_JOURNAL_UNITS": "ollama", **env})
    lines = []
    ctl = hostctl.Controller(cfg, runner=host.run,
                             queue=lambda url: hostagent.hostlib.comfy_queue(url, host.get), log=lines.append)
    return ctl, lines


def test_hostctl_needs_a_unit():
    with pytest.raises(hostctl.ConfigError, match="HOSTCTL_UNIT"):
        hostctl.load_config({})


def test_hostctl_stops_and_starts_only_its_own_unit(host):
    ctl, lines = controller(host)
    assert ctl.handle({"action": "stop"}, "uid=10001")["ok"] is True
    assert ctl.handle({"action": "start", "unit": "sshd"})["ok"] is True       # unit ignored
    acted = [c for c in host.calls if c[0] == "systemctl" and c[1] in ("stop", "start")]
    assert acted == [["systemctl", "stop", "comfyui.service"], ["systemctl", "start", "comfyui.service"]]
    assert any("stop comfyui.service (asked by uid=10001)" in l for l in lines)
    assert ctl.handle({"action": "restart"})["ok"] is False
    assert ctl.handle("stop")["ok"] is False


def test_hostctl_refuses_to_stop_while_the_image_service_has_work(host):
    ctl, _ = controller(host)
    host.comfy = {"queue_running": [[1]], "queue_pending": [[2], [3]]}
    reply = ctl.handle({"action": "stop"})
    assert reply == {"ok": False, "error": "busy: 1 running, 2 waiting", "busy": True}
    assert not any(c[:2] == ["systemctl", "stop"] for c in host.calls)
    host.comfy_up = False                    # not answering: nothing to protect
    assert ctl.handle({"action": "stop"})["ok"] is True


def test_hostctl_journal_is_limited_to_listed_units(host):
    ctl, _ = controller(host)
    reply = ctl.handle({"action": "journal", "n": 50})
    assert reply["ok"] and reply["unit"] == "comfyui.service" and len(reply["lines"]) == 50
    assert ctl.handle({"action": "journal", "unit": "ollama", "n": 3})["ok"]
    assert ctl.handle({"action": "journal", "unit": "sshd"})["ok"] is False


def test_hostctl_over_a_real_unix_socket(host, tmp_path):
    ctl, _ = controller(host, HOSTCTL_SOCKET=str(tmp_path / "ctl.sock"))
    sock = hostctl.listening_socket(ctl.cfg)

    def serve():
        conn, _ = sock.accept()
        hostctl.serve_one(ctl, conn)
    t = threading.Thread(target=serve, daemon=True)
    t.start()
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.connect(str(tmp_path / "ctl.sock"))
    client.sendall(b'{"action": "status"}\n')
    reply = json.loads(client.makefile().readline())
    assert reply["ok"] and reply["status"]["unit"] == "comfyui.service"
    t.join(5)
    sock.close()


# ── a unit held at its MemoryHigh (throttled into a hang, not killed) ────────────────

GIB = 1024 ** 3
OLLAMA_CG = "/sys/fs/cgroup/system.slice/ollama.service"


def at_high(host, *, current=15_027_204_096, swap=2_100_000_000, stall="0.00", high_events=9_824_656):
    host.unit_props["ollama.service"] = (
        f"MemoryCurrent={current}\nMemoryHigh={14 * GIB}\nMemoryMax={18 * GIB}\n"
        f"MemorySwapMax={2 * GIB}\nMemorySwapCurrent={swap}\nControlGroup=/system.slice/ollama.service\n")
    host.files[f"{OLLAMA_CG}/memory.pressure"] = (
        f"some avg10={stall} avg60={stall} avg300=28.29 total=1\n"
        f"full avg10={stall} avg60={stall} avg300=28.27 total=1\n")
    host.files[f"{OLLAMA_CG}/memory.events"] = f"low 0\nhigh {high_events}\nmax 0\noom 0\noom_kill 0\n"


def test_ollama_at_memory_high_with_its_swap_full_is_red(host, tmp_path):
    at_high(host)
    status = agent_for(host, tmp_path).status()
    p = {x["id"]: x for x in status["problems"]}["throttled:ollama.service"]
    assert p["severity"] == "red" and p["unit"] == "ollama.service"
    assert "(full)" in p["detail"] and "requests hang" in p["detail"]
    unit = next(u for u in status["units"] if u["unit"] == "ollama.service")
    assert unit["swap_gb"] == 1.96 and unit["cgroup"] == "/system.slice/ollama.service"
    assert unit["pressure"]["high_events"] == 9_824_656 and unit["pressure"]["full_avg60"] == 0.0


def test_at_memory_high_and_stalled_is_red_even_with_swap_to_spare(host, tmp_path):
    at_high(host, swap=2_629_632, stall="27.50")
    p = {x["id"]: x for x in agent_for(host, tmp_path).status()["problems"]}["throttled:ollama.service"]
    assert p["severity"] == "red" and "stalled 28% of the time" in p["detail"]


def test_at_memory_high_with_host_swap_full_is_red(host, tmp_path):
    at_high(host, swap=0)
    host.files["/proc/meminfo"] = MEMINFO.replace("SwapFree:        2000000", "SwapFree:          50000")
    p = {x["id"]: x for x in agent_for(host, tmp_path).status()["problems"]}["throttled:ollama.service"]
    assert p["severity"] == "red" and "host swap full" in p["detail"]


def test_at_memory_high_but_reclaim_keeping_up_is_amber(host, tmp_path):
    at_high(host, swap=0)
    p = {x["id"]: x for x in agent_for(host, tmp_path).status()["problems"]}["throttled:ollama.service"]
    assert p["severity"] == "amber" and "keeping up" in p["detail"]


def test_below_memory_high_or_with_no_high_is_not_a_problem(host, tmp_path):
    at_high(host, current=10 * GIB, stall="50.00")
    assert not [x for x in agent_for(host, tmp_path).status()["problems"] if x["id"].startswith("throttled:")]
    host.unit_props["ollama.service"] = "ControlGroup=/system.slice/ollama.service\n"   # MemoryHigh=infinity
    assert not [x for x in agent_for(host, tmp_path).status()["problems"] if x["id"].startswith("throttled:")]


def test_an_inactive_unit_is_never_throttled(host, tmp_path):
    at_high(host, stall="50.00")
    host.units["ollama.service"] = "inactive"
    assert not [x for x in agent_for(host, tmp_path).status()["problems"] if x["id"].startswith("throttled:")]


def test_memory_pressure_reads_only_under_the_cgroup_root(host, tmp_path):
    at_high(host)
    coll = agent_for(host, tmp_path).collector
    assert coll.memory_pressure("/system.slice/ollama.service")["high_events"] == 9_824_656
    assert coll.memory_pressure("/system.slice/../../etc") is None
    assert coll.memory_pressure("relative/path") is None
    assert coll.memory_pressure("/system.slice/absent.service") is None


def test_processes_killed_at_memory_max_while_the_unit_stays_up_are_amber(host, tmp_path):
    at_high(host, current=4 * GIB)
    host.files[f"{OLLAMA_CG}/memory.events"] = "low 0\nhigh 0\nmax 3\noom 2\noom_kill 2\n"
    status = agent_for(host, tmp_path).status()
    p = {x["id"]: x for x in status["problems"]}
    assert p["oom:ollama.service"]["severity"] == "amber" and "2 process(es)" in p["oom:ollama.service"]["title"]
    assert "throttled:ollama.service" not in p
    host.files[f"{OLLAMA_CG}/memory.events"] = "low 0\nhigh 0\nmax 0\noom 0\noom_kill 0\n"
    agent = agent_for(host, tmp_path)
    assert "oom:ollama.service" not in {x["id"] for x in agent.status()["problems"]}


def test_a_model_server_process_names_the_weights_it_loaded_and_nothing_else(host, tmp_path):
    blob = "d" * 64
    host.files["/proc/88/cmdline"] = "\0".join(
        ["/usr/lib/ollama/llama-server", "--model", f"/srv/models/blobs/sha256-{blob}", "--port", "4000"]) + "\0"
    host.files["/proc/77/cmdline"] = "/opt/images/.venv/bin/python\0--model\0/x/sha256-" + "e" * 64 + "\0"
    cards = agent_for(host, tmp_path).status()["gpus"]["cards"]
    procs = {p["pid"]: p for c in cards for p in c["processes"]}
    assert procs[88]["model"] == f"sha256-{blob}"          # the blob id, not the path
    assert "model" not in procs[77]                          # not a model server: not read
