"""Home Assistant target: its REST API with a long-lived access token.

    gateway:
      external:
        - name: home
          kind: homeassistant
          url: http://homeassistant.example:8123
          token_env: TECTUM_HA_TOKEN              # the token lives in .env.gateway
          service_domains: [light, switch]        # empty or absent = no service calls at all

Tools: `list_states`, `get_state`, and `call_service` only when `service_domains` lists
at least one domain. A service call is allowed when the service's domain and the
domain of every entity it names are on that list; it cannot target devices, areas,
labels or floors, since those could reach entities of any domain.

The token is sent as a bearer header to this URL only. It is never logged and never
appears in a tool result or an error.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote

import httpx

from .base import AUTH, REJECTED, TIMEOUT, UNREACHABLE, UPSTREAM, Target, TargetError, ToolSpec, text_result

NAME = re.compile(r"^[a-z0-9_]{1,64}$")
ENTITY = re.compile(r"^[a-z0-9_]{1,64}\.[a-z0-9_]{1,255}$")
INDIRECT_TARGETS = ("entity_id", "device_id", "area_id", "label_id", "floor_id", "target")
MAX_STATES = 1000


def _brief(state: Any) -> dict[str, Any]:
    state = state if isinstance(state, dict) else {}
    attrs = state.get("attributes") if isinstance(state.get("attributes"), dict) else {}
    out = {"entity_id": state.get("entity_id"), "state": state.get("state"),
           "name": attrs.get("friendly_name"), "last_changed": state.get("last_changed")}
    if attrs.get("unit_of_measurement"):
        out["unit"] = attrs["unit_of_measurement"]
    return out


class HomeAssistantTarget(Target):
    kind = "homeassistant"

    def __init__(self, name: str, options: dict[str, Any], token: str | None, client: httpx.AsyncClient):
        super().__init__(name)
        base = str(options.get("url") or "").rstrip("/")
        if not base.startswith(("http://", "https://")):
            raise ValueError("url must be an http(s) URL")
        if not token:
            raise ValueError("token_env is required")
        domains = options.get("service_domains") or []
        if not isinstance(domains, list) or not all(isinstance(d, str) and NAME.match(d) for d in domains):
            raise ValueError("service_domains must be a list of domain names such as light")
        self.base = base
        self.timeout_s = float(options.get("timeout_s") or 15)
        self.service_domains = frozenset(domains)
        self._client = client
        self._auth = {"Authorization": f"Bearer {token}", "Accept": "application/json"}

    def describe(self) -> dict[str, Any]:
        return {"kind": self.kind, "url": self.base, "service_domains": sorted(self.service_domains)}

    async def list_tools(self) -> list[ToolSpec]:
        tools = [
            ToolSpec("list_states", "Entities and their current state. Narrow it with domain or search.", {
                "type": "object", "properties": {
                    "domain": {"type": "string", "description": "Only this domain, e.g. sensor or light"},
                    "search": {"type": "string", "description": "Part of an entity id or of its name"},
                    "limit": {"type": "integer", "default": 200, "maximum": MAX_STATES}}},
                {"readOnlyHint": True}),
            ToolSpec("get_state", "One entity's state with all its attributes.", {
                "type": "object", "required": ["entity_id"], "properties": {
                    "entity_id": {"type": "string", "description": "e.g. sensor.outside_temperature"}}},
                {"readOnlyHint": True}),
        ]
        if self.service_domains:
            allowed = ", ".join(sorted(self.service_domains))
            tools.append(ToolSpec(
                "call_service", f"Call a service. Allowed domains: {allowed}.", {
                    "type": "object", "required": ["domain", "service"], "properties": {
                        "domain": {"type": "string", "enum": sorted(self.service_domains)},
                        "service": {"type": "string", "description": "e.g. turn_on"},
                        "entity_id": {"description": "One entity id or a list of them",
                                      "anyOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}]},
                        "data": {"type": "object", "description": "Service data, without any target"}}},
                {"readOnlyHint": False}))
        return tools

    async def call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        arguments = arguments if isinstance(arguments, dict) else {}
        if tool == "list_states":
            return await self._list_states(arguments)
        if tool == "get_state":
            return await self._get_state(arguments)
        if tool == "call_service" and self.service_domains:
            return await self._call_service(arguments)
        raise TargetError(REJECTED, f"unknown tool: {tool}")

    # -- tools ---------------------------------------------------------------------

    async def _list_states(self, args: dict[str, Any]) -> dict[str, Any]:
        domain, search = args.get("domain"), args.get("search")
        if domain is not None and not (isinstance(domain, str) and NAME.match(domain)):
            raise TargetError(REJECTED, "domain must be a name such as sensor")
        if search is not None and not isinstance(search, str):
            raise TargetError(REJECTED, "search must be a string")
        limit = args.get("limit")
        limit = max(1, min(MAX_STATES, limit)) if isinstance(limit, int) and not isinstance(limit, bool) else 200
        resp = await self._send("GET", "/api/states")
        states = resp.json() if resp.status_code == 200 else None
        if not isinstance(states, list):
            raise TargetError(UPSTREAM, f"{self.name} sent an unexpected reply")
        rows = [_brief(s) for s in states if isinstance(s, dict) and isinstance(s.get("entity_id"), str)]
        if domain:
            rows = [r for r in rows if r["entity_id"].startswith(domain + ".")]
        if search:
            needle = search.lower()
            rows = [r for r in rows if needle in r["entity_id"].lower() or needle in str(r["name"] or "").lower()]
        rows.sort(key=lambda r: r["entity_id"])
        return text_result({"total": len(rows), "shown": min(len(rows), limit), "states": rows[:limit]})

    async def _get_state(self, args: dict[str, Any]) -> dict[str, Any]:
        entity = args.get("entity_id")
        if not isinstance(entity, str) or not ENTITY.match(entity):
            raise TargetError(REJECTED, "entity_id must look like domain.object_id")
        resp = await self._send("GET", f"/api/states/{quote(entity, safe='.')}")
        if resp.status_code == 404:
            return text_result(f"no such entity: {entity}", is_error=True)
        return self._result(resp)

    async def _call_service(self, args: dict[str, Any]) -> dict[str, Any]:
        domain, service = args.get("domain"), args.get("service")
        if not isinstance(domain, str) or domain not in self.service_domains:
            raise TargetError(REJECTED, "that domain is not on this target's service_domains list")
        if not isinstance(service, str) or not NAME.match(service):
            raise TargetError(REJECTED, "service must be a name such as turn_on")
        data = args.get("data") if args.get("data") is not None else {}
        if not isinstance(data, dict):
            raise TargetError(REJECTED, "data must be an object")
        if any(key in data for key in INDIRECT_TARGETS):
            raise TargetError(REJECTED, "name the entities in entity_id, not inside data; devices, "
                                        "areas, labels and floors cannot be targeted")
        entities = args.get("entity_id")
        entities = [entities] if isinstance(entities, str) else entities if entities is not None else []
        if not isinstance(entities, list) or not all(isinstance(e, str) and ENTITY.match(e) for e in entities):
            raise TargetError(REJECTED, "entity_id must be an entity id or a list of them")
        outside = sorted({e.split(".", 1)[0] for e in entities} - self.service_domains)
        if outside:
            raise TargetError(REJECTED, f"entities of a domain that is not allowed: {', '.join(outside)}")
        body = {**data, **({"entity_id": entities} if entities else {})}
        resp = await self._send("POST", f"/api/services/{domain}/{service}", json=body)
        if resp.status_code in (400, 404):
            return text_result(f"Home Assistant refused {domain}.{service} (HTTP {resp.status_code})",
                               is_error=True)
        changed = resp.json() if resp.content else []
        return text_result({"called": f"{domain}.{service}", "entities": entities,
                            "changed": [_brief(s) for s in changed] if isinstance(changed, list) else []})

    # -- transport -----------------------------------------------------------------

    async def _send(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            resp = await self._client.request(method, self.base + path, headers=self._auth,
                                              timeout=self.timeout_s, **kwargs)
        except httpx.TimeoutException:
            raise TargetError(TIMEOUT, f"{self.name} did not answer in time") from None
        except httpx.TransportError as exc:
            raise TargetError(UNREACHABLE, f"{self.name} is unreachable ({type(exc).__name__})") from None
        if resp.status_code in (401, 403):
            raise TargetError(AUTH, f"{self.name} refused the token (HTTP {resp.status_code})")
        if resp.status_code >= 500:
            raise TargetError(UPSTREAM, f"{self.name} answered HTTP {resp.status_code}")
        return resp

    def _result(self, resp: httpx.Response) -> dict[str, Any]:
        if resp.status_code >= 400:
            return text_result(f"Home Assistant answered HTTP {resp.status_code}", is_error=True)
        try:
            return text_result(resp.json())
        except ValueError:
            raise TargetError(UPSTREAM, f"{self.name} sent a reply that is not JSON") from None
