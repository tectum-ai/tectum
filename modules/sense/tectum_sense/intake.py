"""Intake: UDP syslog -> bounded queue -> fixed pool of workers -> sink.

Memory is bounded by construction. A datagram is truncated to
``max_datagram_bytes`` and put on a queue of at most ``queue_max`` entries. When
the queue is full the datagram is dropped and counted, never buffered elsewhere:
that is the deterministic load shedding. (Before any of that the kernel holds
datagrams in the socket's receive buffer, itself a fixed size; what overflows
there is dropped by the kernel and reported as ``kernel_dropped``.) ``workers`` tasks drain the queue in
batches of at most ``batch_size`` and hand each batch to the sink (the database).
If the sink fails, a worker keeps its one batch and retries with capped backoff
while the queue fills behind it and sheds. So at most
``queue_max + workers * batch_size`` events are ever held.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import socket
import time
from collections import Counter
from datetime import datetime, timezone
from typing import Awaitable, Callable, Sequence

from tectum_common.coreclient import backoff_delay

from .config import SenseConfig
from .parser import Event, parse_syslog
from .vendors import select

log = logging.getLogger("tectum.sense.intake")

Sink = Callable[[Sequence[Event]], Awaitable[None]]
_DRAIN_PER_WAKE = 2000


class IntakeStats:
    """Counters, all monotonic. received = stored + dropped + parse_errors + in flight."""

    def __init__(self) -> None:
        self.received = 0
        self.stored = 0
        self.parse_errors = 0
        self.dropped: Counter[str] = Counter()   # queue_full | source_not_allowed | empty
        self.sink_failures = 0
        self.by_kind: Counter[tuple[str, str]] = Counter()  # (subsystem, severity) stored
        self.last_drop_at = 0.0

    def drop(self, reason: str) -> None:
        self.dropped[reason] += 1
        self.last_drop_at = time.monotonic()

    def as_dict(self) -> dict[str, object]:
        return {"received": self.received, "stored": self.stored,
                "parse_errors": self.parse_errors, "dropped": dict(self.dropped),
                "sink_failures": self.sink_failures}


def kernel_drops(port: int) -> int | None:
    """Datagrams the kernel dropped for our socket because its buffer was full (Linux:
    the last column of /proc/net/udp). None when that cannot be read."""
    try:
        with open("/proc/net/udp", encoding="ascii") as handle:
            for line in handle.readlines()[1:]:
                fields = line.split()
                if len(fields) >= 13 and fields[1].rsplit(":", 1)[-1] == f"{port:04X}":
                    return int(fields[-1])
    except (OSError, ValueError):
        pass
    return None


class Intake:
    def __init__(self, config: Callable[[], SenseConfig], sink: Sink, *, workers: int = 4,
                 queue_max: int = 50_000, max_datagram_bytes: int = 8192,
                 rcvbuf_bytes: int = 4 * 1024 * 1024) -> None:
        self._config = config
        self._sink = sink
        self._workers = workers
        self._max_bytes = max_datagram_bytes
        self.queue: asyncio.Queue[tuple[bytes, str]] = asyncio.Queue(maxsize=queue_max)
        self.stats = IntakeStats()
        self._tasks: list[asyncio.Task[None]] = []
        self._sock: socket.socket | None = None
        self._rcvbuf = rcvbuf_bytes
        self._allowed_key: tuple[str, ...] | None = None
        self._allowed: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
        self._vendor_key: tuple[str, ...] | None = None
        self._vendors: list[Callable[[Event], None]] = []
        self.listening: tuple[str, int] | None = None

    # ── receive side: O(1), never blocks, never grows ────────────────────────

    def _source_allowed(self, host: str) -> bool:
        wanted = tuple(self._config().allowed_sources)
        if wanted != self._allowed_key:
            self._allowed_key, self._allowed = wanted, []
            for item in wanted:
                try:
                    self._allowed.append(ipaddress.ip_network(item, strict=False))
                except ValueError:
                    log.error("ignoring invalid allowed_sources entry", extra={"entry": str(item)[:60]})
        if not self._allowed:
            return not wanted  # nothing configured: open; only invalid entries: closed
        try:
            address = ipaddress.ip_address(host.split("%", 1)[0])
        except ValueError:
            return False
        mapped = getattr(address, "ipv4_mapped", None) or address
        return any(mapped in network for network in self._allowed)

    def offer(self, data: bytes, host: str, port: int = 0) -> bool:
        """Take one datagram. Returns False when it was shed."""
        stats = self.stats
        stats.received += 1
        if not self._source_allowed(host):
            stats.drop("source_not_allowed")
            return False
        if not data.strip():
            stats.drop("empty")
            return False
        try:
            self.queue.put_nowait((data[: self._max_bytes], f"{host}:{port}" if port else host))
        except asyncio.QueueFull:
            stats.drop("queue_full")
            return False
        return True

    # ── worker side ──────────────────────────────────────────────────────────

    def _parse(self, data: bytes, source: str, now: datetime) -> Event | None:
        cfg = self._config()
        wanted = tuple(cfg.vendor_parsers)
        if wanted != self._vendor_key:
            self._vendor_key = wanted
            self._vendors, unknown = select(list(wanted))
            if unknown:
                log.error("unknown vendor parsers ignored", extra={"names": unknown})
        try:
            event = parse_syslog(data, source, now, cfg.max_message_chars)
            for refine in self._vendors:
                refine(event)
            return event
        except Exception as exc:  # one bad datagram must never stop a worker
            self.stats.parse_errors += 1
            log.debug("parse error", extra={"reason": type(exc).__name__})
            return None

    async def _next_batch(self) -> list[tuple[bytes, str]]:
        cfg = self._config()
        batch = [await self.queue.get()]
        deadline = asyncio.get_running_loop().time() + cfg.batch_wait_ms / 1000
        while len(batch) < cfg.batch_size:
            try:
                batch.append(self.queue.get_nowait())
            except asyncio.QueueEmpty:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    break
                try:
                    batch.append(await asyncio.wait_for(self.queue.get(), remaining))
                except TimeoutError:
                    break
        return batch

    async def _worker(self) -> None:
        while True:
            raw = await self._next_batch()
            now = datetime.now(timezone.utc)
            events = [e for e in (self._parse(d, s, now) for d, s in raw) if e is not None]
            failures = 0
            while events:
                try:
                    await self._sink(events)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    # Keep this one batch and try again; the queue behind us sheds meanwhile.
                    failures += 1
                    self.stats.sink_failures += 1
                    if failures == 1:
                        log.warning("cannot store events; retrying",
                                    extra={"reason": type(exc).__name__, "held": len(events)})
                    await asyncio.sleep(backoff_delay(failures, base=0.5, cap=15.0))
                    continue
                self.stats.stored += len(events)
                for event in events:
                    self.stats.by_kind[(event.subsystem, event.severity)] += 1
                events = []

    # ── lifecycle ────────────────────────────────────────────────────────────

    def _on_readable(self) -> None:
        """The socket has datagrams. Take all that are there (up to a cap, so the workers
        get their turn): reading one per loop turn would leave the rest to overflow the
        kernel's buffer during a burst."""
        sock = self._sock
        if sock is None:
            return
        for _ in range(_DRAIN_PER_WAKE):
            try:
                data, addr = sock.recvfrom(self._max_bytes)  # longer datagrams are cut here
            except (BlockingIOError, InterruptedError):
                return
            except OSError as exc:
                log.debug("udp receive error", extra={"reason": type(exc).__name__})
                return
            self.offer(data, addr[0], addr[1])

    async def start(self, host: str | None = None, port: int = 0) -> None:
        self._tasks = [asyncio.create_task(self._worker(), name=f"sense-worker-{i}")
                       for i in range(self._workers)]
        if host is not None:
            family = socket.AF_INET6 if ":" in host else socket.AF_INET
            sock = socket.socket(family, socket.SOCK_DGRAM)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                with contextlib.suppress(OSError):
                    # A bigger kernel buffer absorbs bursts. The kernel grants at most
                    # net.core.rmem_max; what it granted is logged below.
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, self._rcvbuf)
                sock.bind((host, port))
                sock.setblocking(False)
            except OSError:
                sock.close()
                for task in self._tasks:
                    task.cancel()
                self._tasks = []
                raise
            self._sock = sock
            asyncio.get_running_loop().add_reader(sock, self._on_readable)
            bound = sock.getsockname()
            self.listening = (bound[0], bound[1])
            log.info("syslog intake listening", extra={
                "udp": f"{bound[0]}:{bound[1]}", "workers": self._workers,
                "queue_max": self.queue.maxsize,
                "rcvbuf_bytes": sock.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF)})

    def kernel_dropped(self) -> int | None:
        return kernel_drops(self.listening[1]) if self.listening and self._sock else None

    async def drain(self, timeout_s: float = 5.0) -> bool:
        """Wait until everything received so far is stored. For shutdown and tests."""
        deadline = asyncio.get_running_loop().time() + timeout_s
        while asyncio.get_running_loop().time() < deadline:
            done = (self.stats.stored + self.stats.parse_errors + sum(self.stats.dropped.values()))
            if self.queue.empty() and done >= self.stats.received:
                return True
            await asyncio.sleep(0.02)
        return False

    async def stop(self, drain_s: float = 3.0) -> None:
        if self._sock is not None:   # stop taking new datagrams first
            with contextlib.suppress(Exception):
                asyncio.get_running_loop().remove_reader(self._sock)
            self._sock.close()
            self._sock = None
        if self._tasks:
            await self.drain(drain_s)
            for task in self._tasks:
                task.cancel()
            await asyncio.gather(*self._tasks, return_exceptions=True)
            self._tasks = []

    def shedding(self, within_s: float = 60.0) -> bool:
        return self.stats.last_drop_at > 0 and time.monotonic() - self.stats.last_drop_at < within_s
