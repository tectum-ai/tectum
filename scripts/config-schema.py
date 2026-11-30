#!/usr/bin/env python3
"""Build common/tectum_common/config.schema.json: the one schema for tectum.yaml.

Each section's schema comes from where that section is read: core's and the gateway's
manifests, and every module's own settings model (pydantic). Only `site` and `models`,
which no single module owns, are written out here. Run with the dev venv:

    .venv/bin/python scripts/config-schema.py           # write the file
    .venv/bin/python scripts/config-schema.py --check   # fail if it is out of date

`make test` runs the check, so a settings change that is not reflected here fails.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "common" / "tectum_common" / "config.schema.json"

GB = {"type": "number", "exclusiveMinimum": 0}

SITE = {
    "type": "object",
    "description": "This install.",
    "properties": {
        "name": {"type": "string", "minLength": 1, "maxLength": 64, "default": "my-tectum",
                 "description": "A name for this install, shown in pulse and in logs."},
        "timezone": {"type": "string", "minLength": 1, "default": "UTC",
                     "description": "IANA time zone, e.g. Europe/Berlin or UTC."},
    },
}

ENDPOINT = {
    "type": "object",
    "required": ["name", "url"],
    "properties": {
        "name": {"type": "string", "pattern": "^[A-Za-z0-9_.-]+$",
                 "description": "Referred to by `endpoint:` elsewhere in the file."},
        "kind": {"enum": ["ollama", "openai"], "default": "ollama",
                 "description": "ollama, or any OpenAI-compatible API."},
        "url": {"type": "string", "pattern": "^https?://",
                "description": "Base URL of the model server."},
        "api_key_env": {"type": "string", "pattern": "^[A-Z_][A-Z0-9_]*$",
                        "description": "Variable (in .env.models) holding the key, if one is needed."},
        "priority": {"type": "integer", "default": 0,
                     "description": "The model pool: a model runs on the highest-priority healthy "
                                    "endpoint that has it. Equal priorities keep this list's order."},
        "gpu_total_gb": {**GB, "description": "This endpoint's host: its VRAM, when it differs "
                                              "from models.gpu_total_gb."},
        "gpu_card_gb": {**GB, "description": "This endpoint's host: its largest card. A model "
                                             "is fitted against the cards of the endpoint it runs on."},
        "arbiter": {"type": "boolean",
                    "description": "The endpoint on the GPU arbiter's own host. Set by core from "
                                   "arbiter.endpoint; leases are asked for this endpoint only."},
        "max_model_gb": GB,
        "keep_alive": {"type": ["string", "integer"]},
        "allow_large": {"type": "boolean"},
    },
}

THINK = {"anyOf": [{"type": "boolean"}, {"enum": ["low", "medium", "high"]}]}

NAMED_MODEL = {"anyOf": [
    {"type": "string", "minLength": 1},
    {"type": "object", "required": ["model"], "properties": {
        "model": {"type": "string", "minLength": 1},
        "allow_large": {"type": "boolean"},
        "think": {**THINK, "description": "Ollama's think for this model, over models.think."},
    }},
]}

CLIENT = {
    "type": "object",
    "properties": {
        "max_model_gb": GB,
        "allow_large": {"type": "boolean"},
        "priority": {"enum": ["interactive", "normal", "background"]},
        "exclusive_allowed": {"type": "boolean"},
        "schedule": {"type": "array", "items": {"type": "object", "properties": {
            "cron": {"type": "string", "minLength": 1},
            "tz": {"type": "string"},
            "label": {"type": "string"},
        }}},
    },
}

MODELS = {
    "type": "object",
    "description": "The model servers, and how Tectum shares them.",
    "properties": {
        "gpu_total_gb": {**GB, "default": 24,
                         "description": "What the model host has for its model server, in GB."},
        "gpu_card_gb": {**GB, "default": 24,
                        "description": "Its largest single GPU card, in GB."},
        "vram_budget_gb": {**GB, "default": 24,
                           "description": "Tectum's share: the most one batch of models may need."},
        "max_model_gb": {**GB, "default": 16,
                         "description": "A model larger than this is refused unless allowed."},
        "max_contributors": {"type": "integer", "minimum": 1, "maximum": 8, "default": 5},
        "keep_alive": {"type": ["string", "integer"], "default": "2m",
                       "description": 'How long models stay loaded after use: "2m", or seconds.'},
        "think": {**THINK, "default": False,
                  "description": "Ollama's think, sent with every chat call (answers, claims, "
                                 "synthesis): false keeps a small reasoning model from spending "
                                 "its budget thinking. A model entry's own think overrides it."},
        "endpoints": {"type": "array", "items": ENDPOINT, "minItems": 1},
        "embed": {"type": "object", "properties": {
            "endpoint": {"type": "string"},
            "model": {"type": "string"},
            "allow_large": {"type": "boolean"},
            "prefixes": {"type": "object", "additionalProperties": {
                "type": "object", "properties": {"query": {"type": "string"},
                                                 "document": {"type": "string"}}}},
        }},
        "contributors": {"type": "array", "items": NAMED_MODEL, "default": [],
                         "description": "Models that each answer. Empty: picked automatically."},
        "synthesis": {"anyOf": [{"type": "string"}, NAMED_MODEL["anyOf"][1]], "default": "",
                      "description": "The model that writes the answer. Empty: picked automatically."},
        "clients": {"type": "object", "additionalProperties": CLIENT, "default": {}},
    },
}


def hoist(section: str, sch: dict[str, Any], defs: dict[str, Any]) -> dict[str, Any]:
    """Move a pydantic schema's $defs to the root under `<section>.<name>`."""
    local = sch.pop("$defs", {})
    text = json.dumps(sch)
    for name, body in local.items():
        defs[f"{section}.{name}"] = body
    for name in local:
        text = text.replace(f'"#/$defs/{name}"', f'"#/$defs/{section}.{name}"')
    out = json.loads(text)
    for name in local:
        body = json.dumps(defs[f"{section}.{name}"])
        for other in local:
            body = body.replace(f'"#/$defs/{other}"', f'"#/$defs/{section}.{other}"')
        defs[f"{section}.{name}"] = json.loads(body)
    out.pop("title", None)
    return out


def build() -> dict[str, Any]:
    from tectum_arbiter.config import ArbiterConfig
    from tectum_core.app import MANIFEST as CORE
    from tectum_fetch.config import FetchConfig
    from tectum_gateway.settings import CONFIG_SCHEMA as GATEWAY
    from tectum_memory.config import MemoryConfig
    from tectum_pulse.config import PulseConfig
    from tectum_reason.config import ReasonConfig
    from tectum_sense.config import SenseConfig

    defs: dict[str, Any] = {}
    sections: dict[str, Any] = {
        "site": SITE,
        "core": CORE.config_schema,
        "models": MODELS,
    }
    for name, model in (("reason", ReasonConfig), ("fetch", FetchConfig),
                        ("memory", MemoryConfig), ("sense", SenseConfig),
                        ("pulse", PulseConfig), ("arbiter", ArbiterConfig)):
        sections[name] = hoist(name, model.model_json_schema(), defs)
    sections["gateway"] = GATEWAY
    return {
        "title": "tectum.yaml",
        "description": "Generated by scripts/config-schema.py from each section's own "
                       "settings. Do not edit by hand.",
        "type": "object",
        "properties": sections,
        "$defs": dict(sorted(defs.items())),
    }


def render() -> str:
    return json.dumps(build(), indent=1, sort_keys=False, ensure_ascii=False) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--check", action="store_true", help="fail if the file is out of date")
    args = ap.parse_args()
    text = render()
    if args.check:
        if not OUT.is_file() or OUT.read_text(encoding="utf-8") != text:
            print(f"{OUT.relative_to(REPO)} is out of date: run "
                  ".venv/bin/python scripts/config-schema.py", file=sys.stderr)
            return 1
        return 0
    OUT.write_text(text, encoding="utf-8")
    print(f"wrote {OUT.relative_to(REPO)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
