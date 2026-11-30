"""Resolve named model endpoints in a config section (contract section 4).

`tectum.yaml` defines endpoints once under models.endpoints. Wherever a served
section says `endpoint: <name>` or `endpoints: [<name>, ...]`, the name is
replaced by the endpoint's object, so no module repeats a URL.
"""

from __future__ import annotations

from typing import Any

from tectum_common.modelguard import client_profile


# Host-sharing rules from the models section that travel with every resolved endpoint,
# so a module that only reads its own section still gets them (tectum_common.modelguard).
POLICY_KEYS = ("max_model_gb", "keep_alive", "gpu_total_gb")


def mark_arbiter(models_section: Any, arbiter_section: Any) -> Any:
    """A copy of the models section in which the endpoint that ``arbiter.endpoint`` names
    carries ``arbiter: true``, unless its entry says otherwise. That endpoint is the one on
    the arbiter's own host: clients ask the arbiter for leases on it and on no other
    endpoint of the pool (tectum_common.modelpool). No arbiter endpoint named: unchanged."""
    if not isinstance(models_section, dict) or not isinstance(arbiter_section, dict):
        return models_section
    name = arbiter_section.get("endpoint")
    if not isinstance(name, str) or not isinstance(models_section.get("endpoints"), list):
        return models_section
    out = dict(models_section)
    out["endpoints"] = [
        {**e, "arbiter": True} if isinstance(e, dict) and e.get("name") == name and "arbiter" not in e
        else e
        for e in models_section["endpoints"]]
    return out


def endpoints_by_name(models_section: Any, client: str | None = None) -> dict[str, dict[str, Any]]:
    """{name: endpoint object}. Each object also carries the models section's
    `max_model_gb`, `keep_alive` and `gpu_total_gb`, unless the endpoint entry sets its
    own. `client` is whose section is being served: when it has a profile under
    `models.clients`, its own size cap (and `allow_large`) is what travels."""
    out: dict[str, dict[str, Any]] = {}
    if not isinstance(models_section, dict):
        return out
    policy = {k: models_section[k] for k in POLICY_KEYS if models_section.get(k) is not None}
    if client is not None:
        profile = client_profile(models_section, client)
        if profile.listed:
            policy["max_model_gb"] = profile.max_model_gb
            if profile.allow_large:
                policy["allow_large"] = True
    for item in models_section.get("endpoints") or []:
        if isinstance(item, dict) and isinstance(item.get("name"), str):
            out[item["name"]] = {**policy, **item}
    return out


def resolve_endpoints(
    value: Any, endpoints: dict[str, dict[str, Any]]
) -> tuple[Any, list[str]]:
    """Return (a resolved deep copy, sorted names that matched no endpoint)."""
    missing: set[str] = set()

    def lookup(name: str) -> Any:
        if name in endpoints:
            return dict(endpoints[name])
        missing.add(name)
        return name

    def walk(node: Any) -> Any:
        if isinstance(node, list):
            return [walk(item) for item in node]
        if not isinstance(node, dict):
            return node
        out: dict[str, Any] = {}
        for key, item in node.items():
            if key == "endpoint" and isinstance(item, str):
                out[key] = lookup(item)
            elif key == "endpoints" and isinstance(item, list):
                out[key] = [lookup(i) if isinstance(i, str) else walk(i) for i in item]
            else:
                out[key] = walk(item)
        return out

    return walk(value), sorted(missing)
