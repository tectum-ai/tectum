"""Test support. A fake model host: mocked nvidia-smi output, Ollama
/api/ps and /api/tags, and a ComfyUI-style /queue and /system_stats."""

import json

import httpx

from .config import ArbiterConfig
from .engine import Arbiter
from .probes import Host, ProbeError

OLLAMA = "http://models.test:11434"
AGENT = "http://host-agent.test:4780"
COMFY = "http://images.test:8188"
GIB = 1024  # MiB


class FakeHost:
    """Two cards (12 GiB and 32 GiB). Tests set what is resident, what the image service
    is doing, and what else runs; and read back what the arbiter did."""

    def __init__(self):
        self.clock = 1000.0
        self.cards = [("GPU-aaa", "Fake RTX Small", 12 * GIB), ("GPU-bbb", "Fake RTX Large", 32 * GIB)]
        self.resident = {}            # model -> GB
        self.on_gpu = {}              # model -> GB of it on the cards, when less than all (split)
        self.expires = {}             # model -> seconds until it leaves
        self.installed = {"small:9b": 6.0, "mid:12b": 8.0, "think:31b": 20.0, "json:27b": 17.0,
                          "deep:70b": 42.0, "embed": 0.3}
        self.extra = []               # (card uuid, pid, name, MiB): other GPU processes
        self.nvidia = True
        self.util = {}                # card uuid -> utilization.gpu as nvidia-smi prints it (default "0")
        self.ollama_up = True
        self.comfy_up = True
        self.comfy_running = 0
        self.comfy_pending = 0
        self.comfy_held = 0.0         # GB
        self.comfy_after_free = None  # GB it still holds after POST /free; None = /free changes nothing
        self.frees = 0
        self.free_lag_reads = 0       # /system_stats reads after /free before the drop shows
        self._free_pending = None     # (GB it will hold, reads left)
        self.comfy_starts_healthy = True   # after "svc start", /system_stats answers
        self.commands = []            # every command the arbiter ran
        self.fail_commands = set()    # first words of commands that exit 1
        self.unloads = []
        self.agent_procs = None       # [(card index, pid, name, MiB, unit[, model path])]: a host agent's view
        self.agent_problems = []      # the host agent's `problems[]`
        self.model_procs = None       # [(card uuid, pid, name, MiB)]: the model server's processes as the
                                      # cards list them (and count them in used); None: one process, large card
        self.cmdlines = {}            # pid -> argv, as /proc/<pid>/cmdline would give it
        self.show = {}                # model -> modelfile text for /api/show
        self.busy_models = set()      # models serving a request: an unload is accepted, not done
        self.container_view = False   # nvidia-smi as a container sees it: cards, but no processes
        self.requests = []

    # -- nvidia-smi ---------------------------------------------------------------------
    def used_mib(self):
        used = {uuid: 300 for uuid, _, _ in self.cards}   # a desktop's worth
        if self.model_procs is None:
            models_mib = sum(self.on_gpu.get(n, gb) for n, gb in self.resident.items()) * 1e9 / 1048576
            used["GPU-bbb"] += models_mib
        else:
            for uuid, _, _, mib in self.model_procs:
                used[uuid] += mib
        used["GPU-bbb"] += self.comfy_held * 1e9 / 1048576
        for uuid, _, _, mib in self.extra:
            used[uuid] += mib
        return used

    async def run(self, args, timeout_s):
        self.commands.append(list(args))
        if args[0] == "nvidia-smi":
            if not self.nvidia:
                raise ProbeError("nvidia-smi: FileNotFoundError")
            used = self.used_mib()
            if any(a.startswith("--query-gpu") for a in args):
                return 0, "".join(f"{i}, {uuid}, {name}, {total}, {round(used[uuid])}, "
                                  f"{self.util.get(uuid, 0)}\n"
                                  for i, (uuid, name, total) in enumerate(self.cards))
            if self.container_view:
                return 0, ""
            if self.model_procs is not None:
                lines = [f"{uuid}, {pid}, {name}, {mib}\n" for uuid, pid, name, mib in self.model_procs]
            else:
                lines = [f"GPU-bbb, 4242, /usr/bin/ollama, {round(sum(self.resident.values()) * 1e9 / 1048576)}\n"] \
                    if self.resident else []
            lines += [f"{uuid}, {pid}, {name}, {mib}\n" for uuid, pid, name, mib in self.extra]
            return 0, "".join(lines)
        if args[0] in self.fail_commands:
            return 1, ""
        if args[:2] == ["svc", "stop"]:
            self.comfy_up, self.comfy_held = False, 0.0
        if args[:2] == ["svc", "start"]:
            self.comfy_up = True
            self.comfy_stats_ok = self.comfy_starts_healthy
        return 0, ""

    # -- HTTP: the model server and the image service -----------------------------------
    def handle(self, request: httpx.Request) -> httpx.Response:
        url, path = str(request.url), request.url.path
        self.requests.append((request.method, path))
        if url.startswith(OLLAMA):
            if not self.ollama_up:
                raise httpx.ConnectError("model server is off")
            if path == "/api/ps":
                from datetime import datetime, timedelta, timezone
                now = datetime.now(timezone.utc)
                return httpx.Response(200, json={"models": [
                    {"name": n, "size": int(gb * 1e9), "size_vram": int(self.on_gpu.get(n, gb) * 1e9),
                     **({"expires_at": (now + timedelta(seconds=self.expires[n])).isoformat()}
                        if n in self.expires else {})}
                    for n, gb in self.resident.items()]})
            if path == "/api/tags":
                return httpx.Response(200, json={"models": [
                    {"name": n, "size": int(gb * 1e9)} for n, gb in self.installed.items()]})
            if path == "/api/show":
                name = json.loads(request.content)["model"]
                if name not in self.show:
                    return httpx.Response(404, json={"error": "not found"})
                return httpx.Response(200, json={"modelfile": self.show[name]})
            if path == "/api/generate":
                body = json.loads(request.content)
                assert body["keep_alive"] == 0, "the arbiter only ever asks for an unload"
                self.unloads.append(body["model"])
                if body["model"] in self.busy_models:   # serving a request: it stays until done
                    return httpx.Response(200, json={"done": True})
                self.resident.pop(body["model"], None)
                self.on_gpu.pop(body["model"], None)
                if self.model_procs is not None and not self.resident:
                    self.model_procs = []
                return httpx.Response(200, json={"done": True})
        if url.startswith(AGENT) and path == "/status":
            procs = self.agent_procs or []
            return httpx.Response(200, json={"gpus": {"cards": [
                {"index": i, "processes": [{"pid": t[1], "name": t[2], "used_gb": round(t[3] * 1048576 / 1e9, 2),
                                            "unit": t[4], **({"model": t[5]} if len(t) > 5 else {})}
                                           for t in procs if t[0] == i]}
                for i in range(len(self.cards))]}, "problems": self.agent_problems})
        if url.startswith(COMFY):
            if not self.comfy_up:
                raise httpx.ConnectError("image service is stopped")
            if path == "/queue":
                return httpx.Response(200, json={"queue_running": [[i] for i in range(self.comfy_running)],
                                                 "queue_pending": [[i] for i in range(self.comfy_pending)]})
            if path == "/free" and request.method == "POST":
                body = json.loads(request.content)
                assert body == {"unload_models": True, "free_memory": True}
                self.frees += 1
                if self.comfy_after_free is not None:
                    if self.free_lag_reads:
                        self._free_pending = (self.comfy_after_free, self.free_lag_reads)
                    else:
                        self.comfy_held = self.comfy_after_free
                return httpx.Response(200)
            if path == "/system_stats":
                if not getattr(self, "comfy_stats_ok", True):
                    return httpx.Response(500)
                if self._free_pending is not None:
                    target, left = self._free_pending
                    if left <= 0:
                        self.comfy_held, self._free_pending = target, None
                    else:
                        self._free_pending = (target, left - 1)
                return httpx.Response(200, json={"devices": [
                    {"name": "cuda:0", "vram_total": 32 * 2**30, "torch_vram_total": int(self.comfy_held * 1e9)}]})
        return httpx.Response(404)

    @property
    def transport(self):
        return httpx.MockTransport(self.handle)

    def loads(self, lease_reply, gb_each=None):
        """What a client does after `granted`: its models become resident."""
        for model in lease_reply["lease"]["models"]:
            self.resident[model] = gb_each or self.installed.get(model, 5.0)


def make_arbiter(fake, *, comfy=True, models=None, state_file=None, gpu_quiet_for=3600.0, **cfg):
    """``gpu_quiet_for``: the cards have read 0% for this long before the first look (an
    idle host, the case most tests are about). None: the arbiter starts watching now."""
    comfyui = cfg.pop("comfyui", {})
    if comfy:
        comfyui = {"url": COMFY, **comfyui}
    config = ArbiterConfig(endpoint={"name": "local", "kind": "ollama", "url": OLLAMA},
                           comfyui=comfyui, **cfg)
    http = httpx.AsyncClient(transport=fake.transport)
    host = Host(http, ollama_url=OLLAMA, comfy_url=COMFY if comfy else "", runner=fake.run,
                clock=lambda: fake.clock, comfy_match=config.comfyui.process_match,
                control_socket=config.comfyui.control_socket, agent_url=config.host_agent_url,
                cmdline=lambda pid: fake.cmdlines.get(pid))
    # Roomy unless a test brings its own models section: the size cap has its own tests.
    section = models if models is not None else {"max_model_gb": 64}
    async def sleep(seconds):          # waiting moves the fake clock, not the real one
        fake.sleeps.append(seconds)
        fake.clock += seconds

    fake.sleeps = []
    arbiter = Arbiter(lambda: config, host, models=lambda: section, clock=lambda: fake.clock,
                      state_file=state_file, sleep=sleep)
    if gpu_quiet_for is not None:
        arbiter.gpu_quiet_since = {i: fake.clock - gpu_quiet_for for i in range(len(fake.cards))}
    return arbiter


# Not a credential: a fixed fake for tests.
MODULE_SECRET = "itest-arbiter-secret-" + "a" * 40


def test_token(sub: str = "reason", aud: str = "arbiter", secret: str = MODULE_SECRET,
               ttl_s: int = 60) -> str:
    """A token as core issues it: signed with a key derived from the audience's secret."""
    from tectum_common import tokens

    return tokens.issue(tokens.derive_signing_key(secret), sub, aud, ttl_s=ttl_s)[0]
