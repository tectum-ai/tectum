#!/usr/bin/env python3
"""Host control socket: the few things the arbiter (in a container) may ask the host to do.

Listens on a unix socket (systemd socket activation, group-restricted). One JSON object
per line in, one per line out. The whole vocabulary:

    {"action": "status"}                     the image service's unit state
    {"action": "stop"}                       stop it; refused while it has work queued
    {"action": "start"}                      start it (the caller checks it came up)
    {"action": "journal", "unit": U, "n": N} last N journal lines of an allowed unit

Nothing else is accepted. The unit and the allowed journal units come from the
environment (HOSTCTL_UNIT, HOSTCTL_JOURNAL_UNITS, HOSTCTL_COMFY_URL); there is no way
to name another unit to stop or start.
"""

from __future__ import annotations

import json
import os
import socket
import struct
import sys
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hostlib  # noqa: E402

MAX_REQUEST = 4096


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Config:
    unit: str
    comfy_url: str
    journal_units: tuple[str, ...]
    socket_path: str = "/run/tectum-hostctl/hostctl.sock"
    command_timeout_s: float = 60.0


def load_config(env: Mapping[str, str]) -> Config:
    unit = env.get("HOSTCTL_UNIT", "").strip()
    if not unit:
        raise ConfigError("HOSTCTL_UNIT is not set (see /etc/tectum/model-host.env)")
    if not hostlib.valid_unit(unit):
        raise ConfigError(f"HOSTCTL_UNIT is not a unit name: {unit!r}")
    units = tuple(u for u in (env.get("HOSTCTL_JOURNAL_UNITS", "") or unit).replace(",", " ").split()
                  if hostlib.valid_unit(u))
    comfy_url = env.get("HOSTCTL_COMFY_URL", "").strip() or env.get("COMFYUI_URL", "").strip()
    return Config(unit=hostlib.unit_name(unit), comfy_url=comfy_url,
                  journal_units=tuple(hostlib.unit_name(u) for u in units) + (hostlib.unit_name(unit),),
                  socket_path=env.get("HOSTCTL_SOCKET", "").strip() or Config.socket_path)


class Controller:
    def __init__(self, cfg: Config, runner: hostlib.Runner = hostlib.run,
                 queue: Callable[[str], Any] = hostlib.comfy_queue, log: Callable[[str], None] = print) -> None:
        self.cfg = cfg
        self.run = runner
        self.queue = queue
        self.log = log

    def handle(self, request: Any, peer: str = "?") -> dict[str, Any]:
        if not isinstance(request, dict) or not isinstance(request.get("action"), str):
            return {"ok": False, "error": "send one JSON object with an action"}
        action = request["action"]
        if action == "status":
            return {"ok": True, "status": hostlib.unit_status(self.cfg.unit, self.run)}
        if action == "journal":
            unit = hostlib.unit_name(str(request.get("unit") or self.cfg.unit))
            if unit not in self.cfg.journal_units:
                return {"ok": False, "error": f"journal of {unit} is not offered"}
            try:
                n = int(request.get("n") or 50)
            except (TypeError, ValueError):
                return {"ok": False, "error": "n must be a number"}
            return {"ok": True, "unit": unit, "lines": hostlib.journal_tail(unit, n, self.run)}
        if action == "stop":
            if self.cfg.comfy_url:
                q = self.queue(self.cfg.comfy_url)
                if q is not None and (q[0] or q[1]):
                    self.log(f"<5>hostctl: stop of {self.cfg.unit} refused for {peer}: "
                             f"{q[0]} running, {q[1]} waiting")
                    return {"ok": False, "error": f"busy: {q[0]} running, {q[1]} waiting", "busy": True}
            return self._systemctl("stop", peer)
        if action == "start":
            return self._systemctl("start", peer)
        return {"ok": False, "error": f"unknown action {action!r}"}

    def _systemctl(self, verb: str, peer: str) -> dict[str, Any]:
        self.log(f"<5>hostctl: {verb} {self.cfg.unit} (asked by {peer})")
        started = time.monotonic()
        code, out = self.run(["systemctl", verb, self.cfg.unit], self.cfg.command_timeout_s)
        took = round(time.monotonic() - started, 1)
        if code != 0:
            self.log(f"<3>hostctl: {verb} {self.cfg.unit} failed (exit {code}): {out[:200]}")
            return {"ok": False, "error": f"systemctl {verb} exited {code}: {out[:200]}", "took_s": took}
        return {"ok": True, "took_s": took, "status": hostlib.unit_status(self.cfg.unit, self.run)}


def peer_of(conn: socket.socket) -> str:
    try:
        pid, uid, gid = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                                            struct.calcsize("3i")))
        return f"uid={uid} pid={pid}"
    except OSError:
        return "?"


def serve_one(controller: Controller, conn: socket.socket) -> None:
    conn.settimeout(10.0)
    peer = peer_of(conn)
    buf = b""
    try:
        while b"\n" not in buf and len(buf) < MAX_REQUEST:
            chunk = conn.recv(1024)
            if not chunk:
                break
            buf += chunk
        try:
            request = json.loads(buf.split(b"\n", 1)[0] or b"null")
        except ValueError:
            request = None
        reply = controller.handle(request, peer)
        conn.settimeout(controller.cfg.command_timeout_s + 5)
        conn.sendall(json.dumps(reply).encode() + b"\n")
    except OSError as exc:
        controller.log(f"<4>hostctl: connection from {peer} dropped: {type(exc).__name__}")
    finally:
        conn.close()


def listening_socket(cfg: Config) -> socket.socket:
    """The socket systemd passed us (LISTEN_FDS), else bind our own (manual runs)."""
    if os.environ.get("LISTEN_PID") == str(os.getpid()) and os.environ.get("LISTEN_FDS") == "1":
        return socket.socket(fileno=3)
    if os.path.exists(cfg.socket_path):
        os.unlink(cfg.socket_path)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(cfg.socket_path)
    os.chmod(cfg.socket_path, 0o660)
    sock.listen(8)
    return sock


def main() -> int:
    try:
        cfg = load_config(os.environ)
    except ConfigError as exc:
        print(f"<3>hostctl: configuration: {exc}", flush=True)
        return 2
    controller = Controller(cfg, log=lambda line: print(line, flush=True))
    sock = listening_socket(cfg)
    print(f"<6>hostctl: serving {cfg.unit}; journal for {', '.join(cfg.journal_units)}", flush=True)
    while True:
        conn, _ = sock.accept()
        serve_one(controller, conn)


if __name__ == "__main__":
    sys.exit(main())
