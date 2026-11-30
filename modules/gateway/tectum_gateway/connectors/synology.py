"""Synology DSM target: read-only File Station tools over the DSM Web API.

    gateway:
      external:
        - name: nas
          kind: synology
          url: https://nas.example:5001
          username_env: SYNOLOGY_NAS_USER          # both live in .env.gateway
          password_env: SYNOLOGY_NAS_PASSWORD
          tls_fingerprint: sha256:AB:CD:...        # or ca_file; see connectors/tls.py

Tools: `get_info`, `list_shares`, `list_files`, `search_files`, `dir_size`. Nothing
here writes, moves or deletes; give the account read-only rights all the same.

The target logs in on first use, not at start, so a NAS that is off does not hold
the gateway up. It keeps one session, logs in again when DSM says the session is
gone, and logs out when the gateway stops. Credentials and the session id travel in
POST bodies, never in a URL, so they cannot reach a request log, and only over a
verified https connection: plain http and verification off are refused unless the
entry says ``allow_insecure: true``.
"""

from __future__ import annotations

import asyncio
import logging
import ssl
from typing import Any, Awaitable, Callable

import httpx

from . import tls
from .base import AUTH, REJECTED, TIMEOUT, UNREACHABLE, UPSTREAM, Target, TargetError, ToolSpec, text_result

log = logging.getLogger("tectum.gateway.synology")

SESSION_GONE = frozenset({106, 107, 119})   # timed out, displaced by another login, sid not found
LOGIN_ERRORS = {
    400: "wrong account or password",
    401: "the account is disabled",
    402: "permission denied; the account must be allowed File Station, and session_name must be "
         "FileStation (the default) unless you know better",
    403: "a 2-step verification code is required; use an account without it",
    404: "the 2-step verification code was refused",
    406: "2-step verification is enforced for this account",
    407: "this address is blocked after too many failed logins",
}
API_ERRORS = {
    105: "the account lacks permission for this",
    400: "invalid parameter",
    407: "operation not permitted",
    408: "no such file or directory",
}
MAX_LIMIT = 1000
PATH = {"type": "string", "description": "Absolute path starting with a shared folder, e.g. /video/films"}


class _SessionGone(Exception):
    pass


def _path(value: Any, what: str = "path") -> str:
    if not isinstance(value, str) or not value.startswith("/") or "\x00" in value or len(value) > 4096:
        raise TargetError(REJECTED, f"{what} must be an absolute path such as /share/folder")
    return value


def _limit(value: Any, default: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return max(1, min(MAX_LIMIT, value))


def _entry(item: Any) -> dict[str, Any]:
    """One file or folder, without the parts of DSM's reply nobody asked for."""
    item = item if isinstance(item, dict) else {}
    extra = item.get("additional") if isinstance(item.get("additional"), dict) else {}
    out: dict[str, Any] = {"name": item.get("name"), "path": item.get("path"), "isdir": bool(item.get("isdir"))}
    if isinstance(extra.get("size"), (int, float)):
        out["size"] = extra["size"]
    if isinstance(extra.get("time"), dict) and extra["time"].get("mtime") is not None:
        out["mtime"] = extra["time"]["mtime"]
    if extra.get("real_path"):
        out["real_path"] = extra["real_path"]
    return out


class SynologyTarget(Target):
    kind = "synology"

    def __init__(self, name: str, options: dict[str, Any], username: str | None, password: str | None,
                 *, transport: httpx.AsyncBaseTransport | None = None,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep):
        super().__init__(name)
        base = str(options.get("url") or "").rstrip("/")
        if not base.startswith(("http://", "https://")):
            raise ValueError("url must be an http(s) URL")
        if not username or not password:
            raise ValueError("username_env and password_env are both required")
        self.base = base
        self.timeout_s = float(options.get("timeout_s") or 15)
        # DSM checks the session name against the apps the account may use: an account
        # allowed File Station only must log in to the session "FileStation" (anything
        # else is refused with error 402). File Station is all this target uses.
        self.session_name = str(options.get("session_name") or "FileStation")[:64]
        self._username, self._password = username, password
        insecure = options.get("allow_insecure") is True
        if base.startswith("http://") and not insecure:
            raise ValueError("refusing to send the NAS password over plain http: use the https port "
                             "(5001 by default) with tls_fingerprint or ca_file, or set allow_insecure: true")
        if options.get("verify_tls") is False and not insecure:
            raise ValueError("verify_tls: false needs allow_insecure: true; pin the certificate with "
                             "tls_fingerprint instead")
        if options.get("tls_fingerprint") and options.get("ca_file"):
            raise ValueError("give tls_fingerprint or ca_file, not both")
        self._pin = tls.normalise_fingerprint(options["tls_fingerprint"]) if options.get("tls_fingerprint") else None
        self._ca_file = str(options["ca_file"]) if options.get("ca_file") else None
        self._insecure_tls = options.get("verify_tls") is False
        self.tls_mode = ("plain-http" if base.startswith("http://") else "pinned" if self._pin
                         else "ca_file" if self._ca_file else "off" if self._insecure_tls else "system")
        self.pinned_expired: str | None = None   # the pinned certificate's end date, once seen, if past
        self._transport = transport
        self._sleep = sleep
        self._client: httpx.AsyncClient | None = None
        self._sid: str | None = None
        self._login_lock = asyncio.Lock()

    def describe(self) -> dict[str, Any]:
        out = {"kind": self.kind, "url": self.base, "session": self._sid is not None, "tls": self.tls_mode}
        if self.pinned_expired:
            out["pinned_certificate_expired"] = self.pinned_expired
        return out

    # -- tools ---------------------------------------------------------------------

    async def list_tools(self) -> list[ToolSpec]:
        ro = {"readOnlyHint": True}
        return [
            ToolSpec("get_info", "The NAS's host name and what File Station supports.", annotations=ro),
            ToolSpec("list_shares", "The shared folders this account can see.", annotations=ro),
            ToolSpec("list_files", "Files and folders directly inside a folder.", {
                "type": "object", "required": ["path"], "properties": {
                    "path": PATH, "limit": {"type": "integer", "default": 100, "maximum": MAX_LIMIT},
                    "offset": {"type": "integer", "default": 0, "minimum": 0}}}, ro),
            ToolSpec("search_files", "Find files by name under a folder, searching its subfolders.", {
                "type": "object", "required": ["folder_path", "pattern"], "properties": {
                    "folder_path": PATH,
                    "pattern": {"type": "string", "description": "Part of a file name; * and ? are wildcards"},
                    "limit": {"type": "integer", "default": 50, "maximum": MAX_LIMIT}}}, ro),
            ToolSpec("dir_size", "Total size, file count and folder count of a folder, recursively.", {
                "type": "object", "required": ["path"], "properties": {"path": PATH}}, ro),
        ]

    async def call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        handler = {"get_info": self._info, "list_shares": self._shares, "list_files": self._list,
                   "search_files": self._search, "dir_size": self._dir_size}.get(tool)
        if handler is None:
            raise TargetError(REJECTED, f"unknown tool: {tool}")
        arguments = arguments if isinstance(arguments, dict) else {}
        try:
            return text_result(await handler(arguments))
        except _SessionGone:      # once: log in again and repeat
            self._sid = None
            try:
                return text_result(await handler(arguments))
            except _SessionGone:
                raise TargetError(UPSTREAM, f"{self.name} keeps dropping the session") from None
        except _ApiError as exc:
            return text_result(exc.message, is_error=True)

    async def _info(self, _: dict[str, Any]) -> dict[str, Any]:
        data = await self._api("SYNO.FileStation.Info", "get")
        return {k: data.get(k) for k in ("hostname", "is_manager", "support_sharing", "support_virtual_protocol")
                if k in data}

    async def _shares(self, _: dict[str, Any]) -> dict[str, Any]:
        data = await self._api("SYNO.FileStation.List", "list_share", additional='["real_path","size"]')
        shares = data.get("shares") if isinstance(data.get("shares"), list) else []
        return {"total": data.get("total", len(shares)), "shares": [_entry(s) for s in shares]}

    async def _list(self, args: dict[str, Any]) -> dict[str, Any]:
        offset = args.get("offset") if isinstance(args.get("offset"), int) and args.get("offset") >= 0 else 0
        data = await self._api("SYNO.FileStation.List", "list", folder_path=_path(args.get("path")),
                               limit=_limit(args.get("limit"), 100), offset=offset,
                               additional='["size","time"]')
        files = data.get("files") if isinstance(data.get("files"), list) else []
        return {"total": data.get("total", len(files)), "offset": offset, "files": [_entry(f) for f in files]}

    async def _search(self, args: dict[str, Any]) -> dict[str, Any]:
        pattern = args.get("pattern")
        if not isinstance(pattern, str) or not pattern.strip() or len(pattern) > 255:
            raise TargetError(REJECTED, "pattern must be a non-empty string")
        started = await self._api("SYNO.FileStation.Search", "start",
                                  folder_path=_path(args.get("folder_path"), "folder_path"),
                                  pattern=pattern, recursive="true")
        task = started.get("taskid")
        if not task:
            raise TargetError(UPSTREAM, f"{self.name} did not start the search")
        try:
            page: dict[str, Any] = {}
            for _ in range(20):
                await self._sleep(1.0)
                page = await self._api("SYNO.FileStation.Search", "list", taskid=task,
                                       limit=_limit(args.get("limit"), 50), additional='["size","time"]')
                if page.get("finished"):
                    break
            files = page.get("files") if isinstance(page.get("files"), list) else []
            return {"finished": bool(page.get("finished")), "total": page.get("total", len(files)),
                    "files": [_entry(f) for f in files]}
        finally:
            try:
                await self._api("SYNO.FileStation.Search", "stop", taskid=task)
            except Exception:  # noqa: BLE001 - tidying up on the NAS is best effort
                pass

    async def _dir_size(self, args: dict[str, Any]) -> dict[str, Any]:
        started = await self._api("SYNO.FileStation.DirSize", "start", path=_path(args.get("path")))
        task = started.get("taskid")
        if not task:
            raise TargetError(UPSTREAM, f"{self.name} did not start the size count")
        status: dict[str, Any] = {}
        try:
            for _ in range(40):
                await self._sleep(1.0)
                status = await self._api("SYNO.FileStation.DirSize", "status", taskid=task)
                if status.get("finished"):
                    break
        finally:
            if not status.get("finished"):
                try:
                    await self._api("SYNO.FileStation.DirSize", "stop", taskid=task)
                except Exception:  # noqa: BLE001
                    pass
        return {"finished": bool(status.get("finished")), "total_size": status.get("total_size"),
                "num_file": status.get("num_file"), "num_dir": status.get("num_dir")}

    # -- session -------------------------------------------------------------------

    async def _verify(self) -> ssl.SSLContext | bool:
        """How the client that carries the password checks the NAS. For a pin, the NAS's
        certificate is read first and must match before anything is sent."""
        if self._pin is None:
            if self._ca_file:
                try:
                    return tls.ca_context(self._ca_file)
                except (OSError, ssl.SSLError) as exc:
                    raise TargetError(REJECTED, f"{self.name}: ca_file cannot be used ({type(exc).__name__})") from None
            return not self._insecure_tls
        host, port = tls.host_port(self.base)
        try:
            der = await tls.peer_certificate(host, port, self.timeout_s)
        except (OSError, TimeoutError, ssl.SSLError) as exc:
            raise TargetError(UNREACHABLE, f"{self.name} is unreachable ({type(exc).__name__})") from None
        presented = tls.fingerprint_of(der)
        if tls.normalise_fingerprint(presented) != self._pin:
            log.error("certificate does not match the pin", extra={"target": self.name, "presented": presented})
            raise TargetError(AUTH, f"{self.name} presented a certificate that does not match tls_fingerprint "
                                    f"(it presented {presented}). Nothing was sent. If the NAS's certificate "
                                    f"was renewed, check the new one and update the pin.")
        self.pinned_expired = tls.expired(der)
        if self.pinned_expired:
            log.warning("pinned certificate has expired; still trusted because it is pinned",
                        extra={"target": self.name, "expired": self.pinned_expired})
        return tls.pinned_context(der)

    async def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            verify = await self._verify() if self._transport is None else True
            self._client = httpx.AsyncClient(timeout=self.timeout_s, verify=verify,
                                             transport=self._transport, trust_env=False)
        return self._client

    async def _post(self, path: str, form: dict[str, Any]) -> dict[str, Any]:
        try:
            resp = await (await self._http()).post(f"{self.base}{path}", data=form)
        except httpx.ConnectError as exc:
            if isinstance(exc.__cause__, ssl.SSLCertVerificationError) or "CERTIFICATE_VERIFY_FAILED" in str(exc):
                raise TargetError(AUTH, f"{self.name}'s certificate did not verify"
                                        f"{' against the pin' if self._pin else ''}; nothing was sent") from None
            raise TargetError(UNREACHABLE, f"{self.name} is unreachable ({type(exc).__name__})") from None
        except httpx.TimeoutException:
            raise TargetError(TIMEOUT, f"{self.name} did not answer in time") from None
        except httpx.TransportError as exc:
            raise TargetError(UNREACHABLE, f"{self.name} is unreachable ({type(exc).__name__})") from None
        if resp.status_code >= 400:
            raise TargetError(UPSTREAM, f"{self.name} answered HTTP {resp.status_code}")
        try:
            body = resp.json()
        except ValueError:
            raise TargetError(UPSTREAM, f"{self.name} sent a reply that is not JSON") from None
        if not isinstance(body, dict):
            raise TargetError(UPSTREAM, f"{self.name} sent an unexpected reply")
        return body

    async def _login(self) -> str:
        async with self._login_lock:
            if self._sid:
                return self._sid
            body = await self._post("/webapi/auth.cgi", {
                "api": "SYNO.API.Auth", "version": 3, "method": "login", "format": "sid",
                "account": self._username, "passwd": self._password, "session": self.session_name})
            sid = (body.get("data") or {}).get("sid") if isinstance(body.get("data"), dict) else None
            if not body.get("success") or not isinstance(sid, str) or not sid:
                code = (body.get("error") or {}).get("code") if isinstance(body.get("error"), dict) else None
                raise TargetError(AUTH, f"{self.name} refused the login: "
                                        f"{LOGIN_ERRORS.get(code, f'DSM error {code}')}")
            self._sid = sid
            log.info("session opened", extra={"target": self.name})
            return sid

    async def _api(self, api: str, method: str, **params: Any) -> dict[str, Any]:
        sid = self._sid or await self._login()
        body = await self._post("/webapi/entry.cgi", {"api": api, "version": 2, "method": method,
                                                      **params, "_sid": sid})
        if body.get("success"):
            return body["data"] if isinstance(body.get("data"), dict) else {}
        code = (body.get("error") or {}).get("code") if isinstance(body.get("error"), dict) else None
        if code in SESSION_GONE:
            raise _SessionGone()
        raise _ApiError(f"{self.name}: {API_ERRORS.get(code, 'the request failed')} (DSM error {code})")

    async def close(self) -> None:
        if self._client is None:
            return
        if self._sid:
            try:
                await self._client.post(f"{self.base}/webapi/auth.cgi", data={
                    "api": "SYNO.API.Auth", "version": 1, "method": "logout",
                    "session": self.session_name, "_sid": self._sid}, timeout=3)
            except Exception:  # noqa: BLE001 - the session expires on its own
                pass
            self._sid = None
        await self._client.aclose()
        self._client = None


class _ApiError(Exception):
    def __init__(self, message: str):
        super().__init__(message)
        self.message = message
