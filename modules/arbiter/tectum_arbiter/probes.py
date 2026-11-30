"""Read-only looks at the model host: GPU cards and processes (nvidia-smi), resident
models (Ollama /api/ps), and an image-generation queue (a ComfyUI-style GET /queue).

Each probe is optional. One that is absent or fails is reported under `degraded`
and the arbiter works with what is left. Nothing here changes the host; the three
things the arbiter may do to it (unload a model a lease loaded, stop and start the
image service) live in `HostControl` at the bottom, each behind explicit configuration.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import shlex
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Mapping

import httpx

log = logging.getLogger("tectum.arbiter.probes")

MIB_TO_GB = 1048576 / 1e9
_NANOS = re.compile(r"\.(\d{6})\d+")
GPU_QUERY = ["--query-gpu=index,uuid,name,memory.total,memory.used,utilization.gpu",
             "--format=csv,noheader,nounits"]
APP_QUERY = ["--query-compute-apps=gpu_uuid,pid,process_name,used_memory", "--format=csv,noheader,nounits"]

Runner = Callable[[list[str], float], Awaitable[tuple[int, str]]]


class ProbeError(Exception):
    pass


@dataclass(frozen=True)
class Card:
    index: int
    uuid: str
    name: str
    total_gb: float
    used_gb: float
    util_pct: float | None = None   # GPU utilization now; None when the card does not say


@dataclass(frozen=True)
class Proc:
    card: int | None
    pid: int
    name: str
    used_gb: float
    unit: str | None = None    # its systemd unit, when a host agent said so
    model_blob: str | None = None   # a model server process: the sha256 of the weights it loaded


@dataclass(frozen=True)
class Resident:
    name: str
    vram_gb: float
    expires_in_s: float | None   # None: the server did not say, or it stays
    size_gb: float | None = None  # its whole size; more than vram_gb when part sits in system RAM
    digest: str | None = None     # the server's id for this build of the model

    @property
    def cpu_gb(self) -> float:
        return round(max(0.0, (self.size_gb or self.vram_gb) - self.vram_gb), 2)

    def split(self, tolerance: float = 0.02) -> bool:
        """Loaded partly (or wholly) into system RAM because it did not fit on the cards."""
        return bool(self.size_gb) and self.vram_gb < self.size_gb * (1 - tolerance)


@dataclass(frozen=True)
class Comfy:
    """The image-generation service as far as it can be seen. `held_gb` is the VRAM it
    has reserved (None when it does not say)."""

    reachable: bool
    running: int = 0
    pending: int = 0
    held_gb: float | None = None
    stats_ok: bool = False          # GET /system_stats answered: the service is up, not just its port
    torch_gb: float | None = None   # what it says it holds
    process_gb: float | None = None  # what the cards say its process holds

    @property
    def busy(self) -> bool:
        return self.running > 0 or self.pending > 0


@dataclass
class Snapshot:
    at: float = 0.0
    cards: list[Card] | None = None          # None: no nvidia-smi
    procs: list[Proc] = field(default_factory=list)
    resident: list[Resident] | None = None   # None: the model server could not be read
    sizes: dict[str, float] = field(default_factory=dict)   # installed model -> file size, GB
    comfy: Comfy | None = None               # None: not configured
    # resident model -> {card index: GB of it there}, from the model server's processes;
    # a model missing here could not be placed (no process readings, or not matched)
    placement: dict[str, dict[int, float]] = field(default_factory=dict)
    degraded: list[str] = field(default_factory=list)


def _num(text: str) -> float:
    try:
        return float(text.strip())
    except ValueError:
        return 0.0   # "[N/A]" and friends


def _pct(text: str) -> float | None:
    """A utilization reading: "[N/A]", "[Not Supported]" and the like are unknown, never 0."""
    try:
        value = float(text.strip().rstrip("%").strip())
    except ValueError:
        return None
    return value if 0 <= value <= 100 else None


def parse_gpus(output: str) -> list[Card]:
    """`nvidia-smi --query-gpu=index,uuid,name,memory.total,memory.used,utilization.gpu
    --format=csv,noheader,nounits` (GPU_QUERY). A card name may itself hold commas."""
    cards = []
    for line in output.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 6 or not parts[0].isdigit():
            continue
        cards.append(Card(index=int(parts[0]), uuid=parts[1], name=", ".join(parts[2:-3]),
                          total_gb=round(_num(parts[-3]) * MIB_TO_GB, 2),
                          used_gb=round(_num(parts[-2]) * MIB_TO_GB, 2),
                          util_pct=_pct(parts[-1])))
    return cards


def parse_apps(output: str, cards: list[Card]) -> list[Proc]:
    """`nvidia-smi --query-compute-apps=gpu_uuid,pid,process_name,used_memory ...`"""
    by_uuid = {c.uuid: c.index for c in cards}
    procs = []
    for line in output.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 4 or not parts[1].isdigit():
            continue
        procs.append(Proc(card=by_uuid.get(parts[0]), pid=int(parts[1]),
                          name=", ".join(parts[2:-1]) or "?", used_gb=round(_num(parts[-1]) * MIB_TO_GB, 2)))
    return procs


_BLOB = re.compile(r"sha256[-:]([0-9a-f]{64})")
MODEL_SERVER_NAMES = ("llama-server", "ollama")


def blob_of(text: str | None) -> str | None:
    """The sha256 in a model file path (`.../blobs/sha256-<hex>`), else None."""
    m = _BLOB.search(text or "")
    return m.group(1) if m else None


def model_arg(argv: list[str]) -> str | None:
    """The weights a model server process loaded: the sha256 in its `--model`/`-m` argument."""
    for i, arg in enumerate(argv):
        if arg in ("--model", "-m") and i + 1 < len(argv):
            return blob_of(argv[i + 1])
        if arg.startswith("--model="):
            return blob_of(arg.split("=", 1)[1])
    return None


def parse_show_blobs(body: Any) -> set[str]:
    """Ollama `POST /api/show`: the blobs named by `FROM` lines of its modelfile (the
    weights, and a projector when there is one)."""
    text = body.get("modelfile") if isinstance(body, dict) else None
    if not isinstance(text, str):
        return set()
    return {b for line in text.splitlines() if line.strip().upper().startswith("FROM ")
            for b in [blob_of(line)] if b}


def is_model_server(p: Proc) -> bool:
    name, unit = p.name.lower(), (p.unit or "").lower()
    return any(n in name for n in MODEL_SERVER_NAMES) or unit.startswith("ollama")


def place_models(resident: list[Resident], procs: list[Proc],
                 blobs: Mapping[str, set[str]]) -> dict[str, dict[int, float]]:
    """Which card holds how much of each resident model. A model server process is tied
    to a model by the weights it loaded; without that, only the plain case (one model,
    one model server process) is placed. Processes that cannot be tied are left out."""
    by_pid: dict[int, dict[int, float]] = {}
    pid_blob: dict[int, str] = {}
    for p in procs:
        if p.card is None or not is_model_server(p):
            continue
        cards = by_pid.setdefault(p.pid, {})
        cards[p.card] = round(cards.get(p.card, 0.0) + p.used_gb, 2)
        if p.model_blob:
            pid_blob[p.pid] = p.model_blob
    out: dict[str, dict[int, float]] = {}
    for pid, cards in by_pid.items():
        blob = pid_blob.get(pid)
        names = [r.name for r in resident if blob and blob in blobs.get(r.name, set())]
        if len(names) == 1:
            out[names[0]] = cards
    if not out and len(by_pid) == 1:
        on_cards = [r for r in resident if r.vram_gb > 0]
        if len(on_cards) == 1:
            out[on_cards[0].name] = next(iter(by_pid.values()))
    return out


def parse_agent_procs(body: Any) -> list[Proc]:
    """GPU processes from a host agent's `GET /status` (`gpus.cards[].processes[]`)."""
    cards = ((body.get("gpus") or {}).get("cards") if isinstance(body, dict) else None) or []
    out = []
    for card in cards if isinstance(cards, list) else []:
        if not isinstance(card, dict):
            continue
        index = card.get("index") if isinstance(card.get("index"), int) else None
        for p in card.get("processes") or []:
            if isinstance(p, dict) and isinstance(p.get("pid"), int) and isinstance(p.get("used_gb"), (int, float)):
                out.append(Proc(card=index, pid=p["pid"], name=str(p.get("name") or "?"),
                                used_gb=round(float(p["used_gb"]), 2),
                                unit=p["unit"] if isinstance(p.get("unit"), str) else None,
                                model_blob=blob_of(p["model"]) if isinstance(p.get("model"), str) else None))
    return out


def parse_agent_throttled(body: Any) -> list[str]:
    """Degraded names for units the host agent sees held at their MemoryHigh with no way
    out (`problems[]` id `throttled:<unit>`, severity red): `ollama.service` gives
    `ollama_throttled`. Such a unit hangs rather than fails, so nothing else reports it."""
    out = []
    for p in (body.get("problems") if isinstance(body, dict) else None) or []:
        if not isinstance(p, dict) or p.get("severity") != "red":
            continue
        pid = p.get("id")
        if isinstance(pid, str) and pid.startswith("throttled:"):
            stem = pid.split(":", 1)[1].split(".", 1)[0]
            if stem and stem.replace("-", "_").replace("@", "_").isidentifier():
                out.append(f"{stem.replace('-', '_').replace('@', '_')}_throttled")
    return sorted(set(out))


def parse_ps(body: Any, now: datetime | None = None) -> list[Resident]:
    """Ollama `GET /api/ps`."""
    now = now or datetime.now(timezone.utc)
    out = []
    for item in (body.get("models") if isinstance(body, dict) else None) or []:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            continue
        total = item.get("size") if isinstance(item.get("size"), (int, float)) \
            and not isinstance(item.get("size"), bool) else None
        size = item.get("size_vram")
        if not isinstance(size, (int, float)) or isinstance(size, bool) or size < 0:
            size = total or 0     # a server that does not say: assume it is all on the cards
        expires = None
        raw = item.get("expires_at")
        if isinstance(raw, str):
            try:
                # Ollama writes nanoseconds; fromisoformat takes at most microseconds.
                raw = _NANOS.sub(r".\1", raw)
                when = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                if when.tzinfo is None:
                    when = when.replace(tzinfo=timezone.utc)
                expires = max(0.0, (when - now).total_seconds())
                if expires > 10 * 365 * 86400:   # "never" is written as a far-off year
                    expires = None
            except ValueError:
                expires = None
        out.append(Resident(item["name"], round(size / 1e9, 2), expires,
                            round(total / 1e9, 2) if total else None,
                            item["digest"] if isinstance(item.get("digest"), str) else None))
    return out


def parse_tags(body: Any) -> dict[str, float]:
    out = {}
    for item in (body.get("models") if isinstance(body, dict) else None) or []:
        if isinstance(item, dict) and isinstance(item.get("name"), str) \
                and isinstance(item.get("size"), (int, float)) and item["size"] > 0:
            out[item["name"]] = round(item["size"] / 1e9, 2)
    return out


def parse_queue(body: Any) -> tuple[int, int]:
    """A ComfyUI-style `GET /queue`: (running, pending)."""
    if not isinstance(body, dict):
        raise ProbeError("queue reply is not an object")
    running, pending = body.get("queue_running"), body.get("queue_pending")
    if not isinstance(running, list) or not isinstance(pending, list):
        raise ProbeError("queue reply has no queue_running / queue_pending")
    return len(running), len(pending)


def parse_system_stats(body: Any) -> float | None:
    """VRAM the image service has reserved, from a ComfyUI-style `GET /system_stats`
    (`devices[].torch_vram_total`, bytes). None when the reply does not say."""
    devices = body.get("devices") if isinstance(body, dict) else None
    if not isinstance(devices, list):
        return None
    held = [d.get("torch_vram_total") for d in devices if isinstance(d, dict)]
    held = [h for h in held if isinstance(h, (int, float)) and not isinstance(h, bool)]
    return round(sum(held) / 1e9, 2) if held else None


def read_cmdline(pid: int) -> list[str] | None:
    """A process's arguments, when this process can see it (not from inside a container)."""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            raw = f.read(65536)
    except OSError:
        return None
    return [a.decode("utf-8", "replace") for a in raw.split(b"\0") if a]


async def run_command(args: list[str], timeout_s: float) -> tuple[int, str]:
    """Run a program (no shell), with a hard timeout. Returns (exit code, stdout)."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    except (FileNotFoundError, PermissionError) as exc:
        raise ProbeError(f"{args[0]}: {type(exc).__name__}") from None
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise ProbeError(f"{args[0]}: no answer within {timeout_s:g}s") from None
    return proc.returncode or 0, out.decode("utf-8", "replace")


class Host:
    """The probes, and the few things the arbiter may do to the host."""

    def __init__(self, http: httpx.AsyncClient, *, ollama_url: str = "", comfy_url: str = "",
                 nvidia_smi: str = "nvidia-smi", timeout_s: float = 5.0,
                 runner: Runner = run_command, clock: Callable[[], float] = time.time,
                 comfy_match: str = "comfyui", control_socket: str = "", agent_url: str = "",
                 cmdline: Callable[[int], list[str] | None] = read_cmdline) -> None:
        self.http = http
        self.ollama_url = ollama_url.rstrip("/")
        self.comfy_url = comfy_url.rstrip("/")
        self.comfy_match = comfy_match.lower()
        self.control_socket = control_socket
        self.agent_url = agent_url.rstrip("/")
        self.nvidia_smi = nvidia_smi
        self.timeout_s = timeout_s
        self._run = runner
        self._clock = clock
        self._nvidia_missing_logged = False
        self._cmdline = cmdline
        self._blobs: dict[tuple[str, str | None], set[str]] = {}   # (model, digest) -> its blobs

    async def _get(self, url: str) -> Any:
        try:
            resp = await self.http.get(url, timeout=self.timeout_s)
            resp.raise_for_status()
            return resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise ProbeError(type(exc).__name__) from None

    async def snapshot(self) -> Snapshot:
        snap = Snapshot(at=self._clock())
        if self.nvidia_smi:
            try:
                code, out = await self._run([self.nvidia_smi, *GPU_QUERY], self.timeout_s)
                if code != 0:
                    raise ProbeError(f"nvidia-smi exit {code}")
                snap.cards = parse_gpus(out)
                code, out = await self._run([self.nvidia_smi, *APP_QUERY], self.timeout_s)
                snap.procs = parse_apps(out, snap.cards) if code == 0 else []
            except ProbeError as exc:
                snap.degraded.append("nvidia_smi")
                if not self._nvidia_missing_logged:
                    self._nvidia_missing_logged = True
                    log.warning("nvidia-smi unavailable; working without card readings",
                                extra={"reason": str(exc)})
        if self.agent_url:
            # nvidia-smi in a container sees no host processes; the host agent does.
            try:
                body = await self._get(f"{self.agent_url}/status")
                procs = parse_agent_procs(body)
                if procs or not snap.procs:
                    snap.procs = procs
                snap.degraded.extend(parse_agent_throttled(body))
            except ProbeError:
                snap.degraded.append("host_agent")
        if self.ollama_url:
            try:
                snap.resident = parse_ps(await self._get(f"{self.ollama_url}/api/ps"))
                snap.sizes = parse_tags(await self._get(f"{self.ollama_url}/api/tags"))
            except ProbeError:
                snap.degraded.append("ollama")
        else:
            snap.degraded.append("ollama")
        if self.comfy_url:
            try:
                running, pending = parse_queue(await self._get(f"{self.comfy_url}/queue"))
                torch, stats_ok = None, False
                try:
                    torch = parse_system_stats(await self._get(f"{self.comfy_url}/system_stats"))
                    stats_ok = True
                except ProbeError:
                    pass
                procs = [p for p in snap.procs if self.comfy_match
                         and (self.comfy_match in p.name.lower() or self.comfy_match in (p.unit or "").lower())]
                proc_gb = round(sum(p.used_gb for p in procs), 2) if procs else None
                # The card's figure wins: model caches kept by custom nodes live outside
                # torch's pool and the service does not count them.
                known = [g for g in (torch, proc_gb) if g is not None]
                snap.comfy = Comfy(True, running, pending, max(known) if known else None,
                                   stats_ok, torch, proc_gb)
            except ProbeError:
                snap.comfy = Comfy(False)   # stopped, or not answering: not an error by itself
        if snap.resident and snap.procs:
            snap.placement = await self._placement(snap)
        return snap

    async def _model_blobs(self, model: Resident) -> set[str]:
        key = (model.name, model.digest)
        if key not in self._blobs:
            try:
                resp = await self.http.post(f"{self.ollama_url}/api/show", timeout=self.timeout_s,
                                            json={"model": model.name})
                resp.raise_for_status()
                found = parse_show_blobs(resp.json())
            except (httpx.HTTPError, ValueError):
                return set()       # not cached: asked again next time
            if len(self._blobs) > 64:
                self._blobs.clear()
            self._blobs[key] = found
        return self._blobs[key]

    async def _placement(self, snap: Snapshot) -> dict[str, dict[int, float]]:
        procs = []
        for p in snap.procs:
            if p.model_blob is None and is_model_server(p):
                argv = self._cmdline(p.pid)
                # In a container the same pid can be another process: trust it only when
                # it is the program the card names.
                same = argv and argv[0].rsplit("/", 1)[-1] == p.name.split()[0].rsplit("/", 1)[-1]
                if same:
                    p = Proc(p.card, p.pid, p.name, p.used_gb, p.unit, model_arg(argv))
            procs.append(p)
        blobs = {}
        if any(p.model_blob for p in procs):
            blobs = {r.name: await self._model_blobs(r) for r in snap.resident or []}
        return place_models(snap.resident or [], procs, blobs)

    # -- the few things that change the host -------------------------------------------

    async def unload(self, model: str) -> bool:
        """Ask the model server to drop one model now (keep_alive 0). Only ever called for
        a model a lease loaded."""
        try:
            resp = await self.http.post(f"{self.ollama_url}/api/generate", timeout=self.timeout_s,
                                        json={"model": model, "keep_alive": 0})
            return resp.status_code < 400
        except httpx.HTTPError:
            return False

    async def free_image(self) -> tuple[bool, str]:
        """Ask the idle image service to drop its models and cached memory (ComfyUI
        `POST /free`). It keeps running and loads again on its next job."""
        try:
            resp = await self.http.post(f"{self.comfy_url}/free", timeout=self.timeout_s,
                                        json={"unload_models": True, "free_memory": True})
        except httpx.HTTPError as exc:
            return False, type(exc).__name__
        return resp.status_code < 400, "" if resp.status_code < 400 else f"HTTP {resp.status_code}"

    async def control(self, request: dict[str, Any], timeout_s: float) -> dict[str, Any]:
        """One request to the host control socket. Never raises: a failure is
        `{"ok": False, "error": ...}`."""
        if not self.control_socket:
            return {"ok": False, "error": "no control socket configured"}
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_unix_connection(self.control_socket), timeout=self.timeout_s)
        except (OSError, TimeoutError) as exc:
            return {"ok": False, "error": f"control socket: {type(exc).__name__}"}
        try:
            writer.write(json.dumps(request).encode() + b"\n")
            await writer.drain()
            line = await asyncio.wait_for(reader.readline(), timeout=timeout_s)
            reply = json.loads(line or b"null")
        except (OSError, TimeoutError, ValueError) as exc:
            return {"ok": False, "error": f"control socket: {type(exc).__name__}"}
        finally:
            writer.close()
        return reply if isinstance(reply, dict) else {"ok": False, "error": "control socket: bad reply"}

    async def command(self, command: str, timeout_s: float) -> tuple[bool, str]:
        """Run an owner-configured command (stop or start the image service). No shell."""
        try:
            args = shlex.split(command)
        except ValueError as exc:
            return False, f"cannot read the command: {exc}"
        if not args:
            return False, "no command configured"
        try:
            code, _ = await self._run(args, timeout_s)
        except ProbeError as exc:
            return False, str(exc)
        return code == 0, "" if code == 0 else f"exit code {code}"
