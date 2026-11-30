"""Settings forms drawn from a module's ``config_schema`` (JSON Schema), and the YAML
snippet a filled-in form turns into. Nothing here writes tectum.yaml: the snippet is
for the owner to paste.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Mapping

import yaml

MAX_DEPTH = 4


@dataclass
class Field:
    path: str                 # dotted, e.g. "intent_model.timeout_s"
    label: str
    kind: str                 # bool | int | number | text | enum | list | json | group
    description: str = ""
    value: Any = None         # current effective value
    default: Any = None
    choices: list[str] = field(default_factory=list)
    minimum: float | None = None
    maximum: float | None = None
    children: list["Field"] = field(default_factory=list)
    in_file: bool = False     # set in tectum.yaml (as opposed to a default)

    @property
    def text(self) -> str:
        """The value as it goes into an input."""
        if self.kind == "list":
            return "\n".join(str(v) for v in (self.value or []))
        if self.kind == "json":
            return "" if self.value is None else json.dumps(self.value, indent=2, sort_keys=True)
        return "" if self.value is None else str(self.value)


def _resolve(schema: Any, root: Mapping[str, Any]) -> dict[str, Any]:
    """Follow $ref and unwrap "X or null"."""
    for _ in range(8):
        if not isinstance(schema, dict):
            return {}
        ref = schema.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/"):
            target: Any = root
            for part in ref[2:].split("/"):
                target = target.get(part, {}) if isinstance(target, dict) else {}
            schema = {**target, **{k: v for k, v in schema.items() if k != "$ref"}}
            continue
        options = schema.get("anyOf") or schema.get("oneOf")
        if isinstance(options, list):
            real = [o for o in options if isinstance(o, dict) and o.get("type") != "null"]
            if len(real) == 1:
                schema = {**real[0], **{k: v for k, v in schema.items() if k not in ("anyOf", "oneOf")}}
                continue
        return schema
    return {}


def _kind(schema: dict[str, Any], root: Mapping[str, Any]) -> str:
    if isinstance(schema.get("enum"), list) and all(isinstance(e, str) for e in schema["enum"]):
        return "enum"
    kind = schema.get("type")
    if kind == "boolean":
        return "bool"
    if kind == "integer":
        return "int"
    if kind == "number":
        return "number"
    if kind == "string":
        return "text"
    if kind == "array":
        items = _resolve(schema.get("items"), root)
        return "list" if items.get("type") in ("string", "integer", "number") else "json"
    if kind == "object" and isinstance(schema.get("properties"), dict) and schema["properties"]:
        return "group"
    return "json"


def build_fields(schema: Mapping[str, Any], current: Mapping[str, Any] | None,
                 *, _root: Mapping[str, Any] | None = None, _prefix: str = "",
                 _depth: int = 0) -> list[Field]:
    """One field per property of the schema, with the value in effect now."""
    root = _root if _root is not None else schema
    current = current if isinstance(current, Mapping) else {}
    fields: list[Field] = []
    for name, raw in (_resolve(schema, root).get("properties") or {}).items():
        prop = _resolve(raw, root)
        kind = _kind(prop, root)
        path = f"{_prefix}{name}"
        in_file = name in current
        item = Field(
            path=path, label=name, kind=kind, description=str(prop.get("description", "")),
            default=prop.get("default"), in_file=in_file,
            value=current[name] if in_file else prop.get("default"),
            choices=list(prop.get("enum") or []),
            minimum=prop.get("minimum", prop.get("exclusiveMinimum")),
            maximum=prop.get("maximum", prop.get("exclusiveMaximum")),
        )
        if kind == "group":
            if _depth >= MAX_DEPTH:
                item.kind = "json"
            else:
                item.children = build_fields(prop, current.get(name), _root=root,
                                             _prefix=f"{path}.", _depth=_depth + 1)
        fields.append(item)
    return fields


def _parse(item: Field, raw: str) -> Any:
    raw = raw.strip()
    if item.kind == "bool":
        return raw.lower() in ("1", "true", "on", "yes")
    if item.kind == "int":
        return int(raw)
    if item.kind == "number":
        value = float(raw)
        return int(value) if value.is_integer() and "." not in raw else value
    if item.kind == "enum":
        if raw not in item.choices:
            raise ValueError(f"must be one of {', '.join(item.choices)}")
        return raw
    if item.kind == "list":
        return [line.strip() for line in raw.splitlines() if line.strip()]
    if item.kind == "json":
        return json.loads(raw) if raw else None
    return raw


def read_form(fields: list[Field], submitted: Mapping[str, str]) -> tuple[dict[str, Any], list[str]]:
    """What the form asks to change: {dotted path: value} for every field whose submitted
    value differs from the one in effect, and a list of problems."""
    changes: dict[str, Any] = {}
    problems: list[str] = []
    for item in fields:
        if item.kind == "group":
            sub, errs = read_form(item.children, submitted)
            changes.update(sub)
            problems += errs
            continue
        key = f"f.{item.path}"
        if item.kind == "bool":
            if f"seen.{item.path}" not in submitted:
                continue  # the form did not include this field
            raw = submitted.get(key, "")
        elif key not in submitted:
            continue
        else:
            raw = submitted[key]
        if item.kind in ("int", "number") and raw.strip() == "":
            continue
        try:
            value = _parse(item, raw)
        except (ValueError, TypeError) as exc:
            problems.append(f"{item.path}: {str(exc)[:120] or 'not a valid value'}")
            continue
        if item.kind in ("int", "number"):
            if item.minimum is not None and value < item.minimum:
                problems.append(f"{item.path}: must be at least {item.minimum:g}")
                continue
            if item.maximum is not None and value > item.maximum:
                problems.append(f"{item.path}: must be at most {item.maximum:g}")
                continue
        if value != item.value and not (value in ("", None, []) and item.value in ("", None, [])):
            changes[item.path] = value
    return changes, problems


def _unresolve(node: Any) -> Any:
    """Core serves `endpoint: <name>` resolved to an object. In the file it is the name."""
    if isinstance(node, list):
        return [_unresolve(v) for v in node]
    if not isinstance(node, dict):
        return node
    out = {}
    for key, value in node.items():
        if key == "endpoint" and isinstance(value, dict) and isinstance(value.get("name"), str):
            out[key] = value["name"]
        elif key == "endpoints" and isinstance(value, list):
            out[key] = [v["name"] if isinstance(v, dict) and isinstance(v.get("name"), str)
                        else _unresolve(v) for v in value]
        else:
            out[key] = _unresolve(value)
    return out


def snippet(section: str, current: Mapping[str, Any] | None, changes: Mapping[str, Any]) -> str:
    """The section as it would read in tectum.yaml with the changes applied."""
    merged: dict[str, Any] = _unresolve(dict(current or {}))
    for path, value in changes.items():
        node = merged
        parts = path.split(".")
        for part in parts[:-1]:
            nxt = node.get(part)
            if not isinstance(nxt, dict):
                nxt = node[part] = {}
            node = nxt
        node[parts[-1]] = value
    return yaml.safe_dump({section: merged}, sort_keys=False, default_flow_style=False,
                          allow_unicode=True, width=100)


def as_yaml(section: str, value: Any) -> str:
    return yaml.safe_dump({section: _unresolve(value)}, sort_keys=False,
                          default_flow_style=False, allow_unicode=True, width=100)
