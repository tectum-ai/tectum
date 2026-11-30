"""SSH target: allow-listed commands on one host.

    - name: nas
      kind: ssh
      host: nas.example
      user: operator
      key_file: /run/secrets/nas_key          # mounted into the container
      known_hosts: /run/secrets/known_hosts   # required; see below
      allowed_commands: ["docker ps( -a)?", "df -h", "uptime"]
      docker: true                            # adds docker_ps and docker_logs

Tools: `exec`, and with `docker: true` also `docker_ps` and `docker_logs`.

Safety rules, each of which is the default and has to be switched off by name:
- Nothing runs unless it matches a pattern in `allowed_commands`. A pattern must
  match the **whole** command, not just its start. No patterns, no commands.
- Shell metacharacters (`; & | \\` $ < > ( )` and newlines) are refused, so an
  allowed prefix cannot be extended into something else
  (`allow_shell_metacharacters: true` lifts this).
- The host key is checked against `known_hosts`. Without that file the target is
  not created (`insecure_skip_host_key_check: true` lifts this).
- A password comes from the variable named by `password_env`, never from the file.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from .base import BLOCKED, REJECTED, TIMEOUT, UNREACHABLE, Target, TargetError, ToolSpec, text_result

log = logging.getLogger("tectum.gateway.ssh")

SHELL_META = re.compile(r"[;&|`$<>()\n\r\\]")
CONTAINER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
MAX_OUTPUT_CHARS = 200_000

Runner = Callable[[str, str | None, float], Awaitable[tuple[int | None, str, str]]]


class SshTarget(Target):
    kind = "ssh"

    def __init__(self, name: str, options: dict[str, Any], password: str | None = None,
                 runner: Runner | None = None):
        super().__init__(name)
        self.host = str(options.get("host") or "")
        self.user = str(options.get("user") or "")
        if not self.host or not self.user:
            raise ValueError("an ssh target needs host and user")
        self.port = int(options.get("port") or 22)
        self.key_file = Path(str(options["key_file"])).expanduser() if options.get("key_file") else None
        self.known_hosts = str(Path(str(options["known_hosts"])).expanduser()) if options.get("known_hosts") else None
        self.skip_host_key = options.get("insecure_skip_host_key_check") is True
        if self.known_hosts is None and not self.skip_host_key and runner is None:
            raise ValueError("an ssh target needs known_hosts (or insecure_skip_host_key_check: true)")
        self.timeout_s = float(options.get("timeout_s") or 30)
        self.allow_meta = options.get("allow_shell_metacharacters") is True
        self.docker = options.get("docker") is True
        self.docker_bin = str(options.get("docker_bin") or "docker")
        self.docker_sudo = options.get("docker_sudo") is True
        self._password = password
        try:
            self._patterns = [re.compile(str(p)) for p in options.get("allowed_commands") or []]
        except re.error as exc:
            raise ValueError(f"allowed_commands holds a bad pattern: {exc}") from None
        self._runner = runner or self._run_over_ssh
        self._conn: Any = None
        self._lock = asyncio.Lock()

    def describe(self) -> dict[str, Any]:
        return {"kind": self.kind, "host": self.host, "user": self.user,
                "host_key_checked": not self.skip_host_key, "patterns": len(self._patterns)}

    # -- tools -------------------------------------------------------------------

    async def list_tools(self) -> list[ToolSpec]:
        tools = [ToolSpec(
            "exec",
            "Run a command on the configured host. Only commands on the target's allow-list run.",
            {"type": "object", "required": ["command"],
             "properties": {"command": {"type": "string", "description": "Command line"}}},
            {"readOnlyHint": False, "destructiveHint": True},
        )]
        if self.docker:
            tools.append(ToolSpec("docker_ps", "List running containers on the configured host.",
                                  annotations={"readOnlyHint": True}))
            tools.append(ToolSpec(
                "docker_logs", "Tail a container's logs on the configured host.",
                {"type": "object", "required": ["container"],
                 "properties": {"container": {"type": "string"},
                                "tail": {"type": "integer", "default": 50, "minimum": 1, "maximum": 5000}}},
                {"readOnlyHint": True},
            ))
        return tools

    def _docker(self, rest: str) -> str:
        return f"{'sudo ' if self.docker_sudo else ''}{self.docker_bin} {rest}"

    def check_allowed(self, command: str) -> None:
        if not self._patterns:
            raise TargetError(BLOCKED, "no allowed_commands are configured, so every command is blocked")
        if not self.allow_meta and SHELL_META.search(command):
            raise TargetError(BLOCKED, "shell metacharacters are not permitted on this target")
        if not any(p.fullmatch(command) for p in self._patterns):
            raise TargetError(BLOCKED, "command is not on this target's allow-list")

    async def call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        builtin = False
        if tool == "exec":
            command = str(arguments.get("command") or "").strip()
            if not command:
                raise TargetError(REJECTED, "missing argument: command")
        elif tool == "docker_ps" and self.docker:
            command, builtin = self._docker("ps --format 'table {{.Names}}\\t{{.Status}}\\t{{.Ports}}'"), True
        elif tool == "docker_logs" and self.docker:
            container = str(arguments.get("container") or "")
            if not CONTAINER_RE.fullmatch(container):
                raise TargetError(REJECTED, "container must be a plain container name")
            try:
                tail = max(1, min(5000, int(arguments.get("tail", 50))))
            except (TypeError, ValueError):
                raise TargetError(REJECTED, "tail must be an integer") from None
            command, builtin = self._docker(f"logs {container} --tail {tail}"), True
        else:
            raise TargetError(REJECTED, f"unknown tool: {tool}")
        if not builtin:  # the docker shortcuts are fixed strings built here from checked parts
            self.check_allowed(command)
        stdin = None
        if self._password and command.startswith("sudo ") and not command.startswith(("sudo -S", "sudo -n")):
            command, stdin = "sudo -S -p '' " + command[len("sudo "):], self._password + "\n"
        status, out, err = await self._runner(command, stdin, self.timeout_s)
        out = out[:MAX_OUTPUT_CHARS]
        if status not in (0, None):
            return text_result(f"[exit {status}]\n{out}{err.strip()[:2000]}", is_error=True)
        return text_result(out)

    # -- connection ----------------------------------------------------------------

    async def _connect(self) -> Any:
        import asyncssh

        kwargs: dict[str, Any] = {
            "host": self.host, "port": self.port, "username": self.user,
            "known_hosts": None if self.skip_host_key else self.known_hosts,
        }
        if self.key_file is not None:
            kwargs["client_keys"] = [str(self.key_file)]
        if self._password:
            kwargs["password"] = self._password
        return await asyncio.wait_for(asyncssh.connect(**kwargs), timeout=15)

    async def _run_over_ssh(self, command: str, stdin: str | None, timeout_s: float) -> tuple[int | None, str, str]:
        async def once() -> tuple[int | None, str, str]:
            async with self._lock:
                if self._conn is None or self._conn.is_closed():
                    self._conn = await self._connect()
                conn = self._conn
            result = await asyncio.wait_for(conn.run(command, input=stdin, check=False), timeout=timeout_s)
            return result.exit_status, str(result.stdout or ""), str(result.stderr or "")

        # One attempt. A command is never re-sent after a failure: it may have run.
        try:
            return await once()
        except asyncio.TimeoutError:
            self._conn = None
            raise TargetError(TIMEOUT, f"{self.name} did not answer in time") from None
        except Exception as exc:  # noqa: BLE001 - asyncssh raises many types; none may leak detail
            self._conn = None
            raise TargetError(UNREACHABLE, f"{self.name} is unreachable ({type(exc).__name__})") from None

    async def close(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            conn.close()
