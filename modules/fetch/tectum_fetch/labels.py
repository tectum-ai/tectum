"""Bias labels: the short editorial label stored with each document from a domain.

``fetch.bias_labels`` picks one of three modes:

* ``default``: the table that ships with Tectum (``data/bias_labels.json``).
* ``none``: no labels anywhere; every document is ``unknown``.
* a path to a local JSON file, layered over the default table: its entries add to or
  replace the default ones and ``null`` removes one, so overriding one outlet does not
  mean copying the table. A relative path is read from the config directory mounted at
  ``/etc/tectum``. A file that is missing or invalid is rejected as a whole: the default
  table is used, the reason is logged and fetch reports ``bias_labels`` as degraded.

``fetch.lean_map`` (inline in tectum.yaml) is applied last, over either table; it is
ignored in ``none`` mode.

File format::

    {"labels": {"example.org": "center", "news.example.net": null}}

Other top-level keys (``about``) are ignored.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit

log = logging.getLogger("tectum.fetch.labels")

DEFAULT_TABLE = Path(__file__).resolve().parent / "data" / "bias_labels.json"
# Where compose mounts the config directory (the same one core reads tectum.yaml from).
CONFIG_DIR = Path("/etc/tectum")
MODES = ("default", "none")
MAX_LABEL = 40
MAX_FILE_BYTES = 1_000_000
UNKNOWN = "unknown"

_DOMAIN = re.compile(r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9-]{2,63}$")


class LabelFileError(ValueError):
    """A label file that cannot be used, with the reason in plain words."""


def valid_domain(value: str) -> bool:
    return bool(_DOMAIN.match(value))


def normalise_domain(value: str) -> str:
    return value.strip().lower().removeprefix("www.")


def check_setting(value: str) -> str:
    """Validate the fetch.bias_labels value itself (not the file it names)."""
    value = value.strip()
    if not value:
        raise ValueError("must be 'default', 'none' or a path to a JSON file")
    if value.lower() in MODES:
        return value.lower()
    if any(ch in value for ch in "\x00\r\n"):
        raise ValueError("path contains a control character")
    if not value.lower().endswith(".json"):
        raise ValueError(f"must be 'default', 'none' or a path to a .json file, not {value!r}")
    return value


def parse_table(raw: bytes | str, *, source: str, allow_null: bool) -> dict[str, str | None]:
    """Parse and check a label file. Raises LabelFileError naming the first problem."""
    try:
        doc = json.loads(raw)
    except (ValueError, UnicodeDecodeError) as exc:
        raise LabelFileError(f"{source}: not valid JSON ({exc})") from None
    if not isinstance(doc, dict) or not isinstance(doc.get("labels"), dict):
        raise LabelFileError(f'{source}: expected an object with a "labels" object, '
                             'e.g. {"labels": {"example.org": "center"}}')
    table: dict[str, str | None] = {}
    for key, label in doc["labels"].items():
        domain = normalise_domain(str(key))
        if not valid_domain(domain):
            raise LabelFileError(f"{source}: {key!r} is not a domain name")
        if label is None and allow_null:
            table[domain] = None
            continue
        if not isinstance(label, str) or not label.strip():
            what = "a non-empty string or null" if allow_null else "a non-empty string"
            raise LabelFileError(f"{source}: label for {key!r} must be {what}")
        if len(label.strip()) > MAX_LABEL or any(ord(c) < 32 for c in label):
            raise LabelFileError(f"{source}: label for {key!r} must be at most {MAX_LABEL} "
                                 "printable characters")
        table[domain] = label.strip()
    return table


def resolve_path(setting: str, config_dir: Path = CONFIG_DIR) -> Path:
    path = Path(os.path.expanduser(setting))
    return path if path.is_absolute() else config_dir / path


@dataclass(frozen=True)
class Resolved:
    labels: dict[str, str]
    mode: str          # default | none | file
    error: str | None  # why a local file was not used


class BiasLabels:
    """Resolves fetch.bias_labels to a table, re-reading a local file when it changes."""

    def __init__(self, *, default_table: Path = DEFAULT_TABLE,
                 config_dir: Path = CONFIG_DIR) -> None:
        self._default_path = default_table
        self._config_dir = config_dir
        self._default: dict[str, str] | None = None
        self._cache: tuple[Any, Resolved] | None = None
        self._lock = threading.Lock()
        self._logged: str | None = None
        self.error: str | None = None

    def default(self) -> dict[str, str]:
        if self._default is None:
            try:
                table = parse_table(self._default_path.read_bytes(),
                                    source="shipped bias label table", allow_null=False)
            except (OSError, LabelFileError) as exc:  # a packaging fault; never crash on it
                log.error("shipped bias label table unusable; no default labels",
                          extra={"reason": str(exc)[:300]})
                table = {}
            self._default = {k: v for k, v in table.items() if v is not None}
        return self._default

    def resolve(self, setting: str, inline: Mapping[str, str] | None = None) -> Resolved:
        setting = (setting or "default").strip()
        mode = setting.lower()
        if mode == "none":
            return self._settle(Resolved({}, "none", None))
        stamp: Any = (mode, tuple(sorted((inline or {}).items())))
        path: Path | None = None
        if mode != "default":
            path = resolve_path(setting, self._config_dir)
            try:
                st = path.stat()
                stamp = (*stamp, str(path), st.st_mtime_ns, st.st_size)
            except OSError:
                stamp = (*stamp, str(path), None)
        with self._lock:
            if self._cache is not None and self._cache[0] == stamp:
                return self._cache[1]
            resolved = self._build(path, inline)
            self._cache = (stamp, resolved)
        return self._settle(resolved)

    def _build(self, path: Path | None, inline: Mapping[str, str] | None) -> Resolved:
        table = dict(self.default())
        mode, error = "default", None
        if path is not None:
            try:
                overlay = self._read(path)
            except LabelFileError as exc:
                error = f"{exc}; using the default table"
            else:
                mode = "file"
                for domain, label in overlay.items():
                    if label is None:
                        table.pop(domain, None)
                    else:
                        table[domain] = label
        for domain, label in (inline or {}).items():
            domain = normalise_domain(str(domain))
            if domain and str(label).strip():
                table[domain] = str(label).strip()[:MAX_LABEL]
        return Resolved(table, mode, error)

    @staticmethod
    def _read(path: Path) -> dict[str, str | None]:
        try:
            if path.stat().st_size > MAX_FILE_BYTES:
                raise LabelFileError(f"{path}: larger than {MAX_FILE_BYTES} bytes")
            raw = path.read_bytes()
        except FileNotFoundError:
            raise LabelFileError(f"{path}: file not found (is the config directory mounted?)") from None
        except OSError as exc:
            raise LabelFileError(f"{path}: cannot read ({exc.strerror or exc})") from None
        return parse_table(raw, source=str(path), allow_null=True)

    def _settle(self, resolved: Resolved) -> Resolved:
        self.error = resolved.error
        if resolved.error and resolved.error != self._logged:
            log.error("bias label file rejected", extra={"reason": resolved.error[:300]})
        elif not resolved.error and self._logged:
            log.info("bias label file accepted")
        self._logged = resolved.error
        return resolved


def label_for(url: str, labels: Mapping[str, str]) -> str:
    """The label of the most specific domain that matches the URL's host."""
    host = normalise_domain(urlsplit(url).hostname or "")
    while host:
        label = labels.get(host)
        if label is not None:
            return label[:MAX_LABEL]
        _, dot, host = host.partition(".")
        if not dot:
            break
    return UNKNOWN


# One per process: the API and the worker each resolve their own.
BIAS_LABELS = BiasLabels()


def labels_for(cfg: Any) -> dict[str, str]:
    """The table in effect for this config (fetch.bias_labels + fetch.lean_map)."""
    return BIAS_LABELS.resolve(cfg.bias_labels, cfg.lean_map).labels


__all__ = ["BIAS_LABELS", "BiasLabels", "LabelFileError", "Resolved", "check_setting",
           "label_for", "labels_for", "parse_table", "valid_domain"]
