"""tectum.yaml and .env: the one place that reads, checks and writes them.

The CLI (`./tectum init`, `./tectum config ...`), core and the modules all use this
module, so a file edited by hand, by the CLI or by the gateway's web pages is read and
written the same way.

- **tectum.yaml** (no secrets) is checked against one schema, `config.schema.json`
  beside this file, generated from every module's own settings model
  (`scripts/config-schema.py`). Writing is round-trip (ruamel.yaml): comments, key
  order, quoting, indentation and keys the schema does not know all survive a change.
- **.env** (secrets only, mode 600) is read and written line by line: comments, order
  and lines that are not ours are kept, and a value that is set is never replaced.
- **Secrets** are generated per install with `secrets.token_urlsafe`. A service refuses
  to start on an empty or placeholder secret (`require_secret`), naming the variable
  and never the value.

Only the standard library and ruamel.yaml are imported, so the CLI runs from a bare
`python3` with ruamel.yaml, without the rest of Tectum installed.
"""

from __future__ import annotations

import io
import json
import os
import re
import secrets as _secrets
import stat
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from ruamel.yaml.error import YAMLError
from ruamel.yaml.util import load_yaml_guess_indent

from .settings import BadSetting, MissingSetting

CONFIG_FILE = Path("config") / "tectum.yaml"
EXAMPLE_FILE = Path("tectum.example.yaml")
ENV_FILE = Path(".env")
# The secrets themselves live in their own directory, so the gateway can be given that
# directory (and config/) read-write and nothing else of the checkout. `.env` and
# `.env.gateway` in the checkout are symlinks into it: compose reads them from there.
SECRETS_DIR = Path("secrets")
SECRET_FILES = (".env", ".env.gateway")
ENV_EXAMPLE_FILE = Path(".env.example")
MAX_CONFIG_BYTES = 1_000_000
SCHEMA_FILE = Path(__file__).with_name("config.schema.json")


# ── tectum.yaml: reading ─────────────────────────────────────────────────────────────

class ConfigError(Exception):
    """The file cannot be used at all: missing, unreadable, too large, not YAML, or not
    a mapping. `reason` is a short code; the message says what to do."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


def _yaml(indent: tuple[int, int, int] = (2, 4, 2)) -> YAML:
    y = YAML(typ="rt")
    y.preserve_quotes = True
    y.width = 4096
    y.indent(mapping=indent[0], sequence=indent[1], offset=indent[2])
    return y


@dataclass
class ConfigDoc:
    """A loaded tectum.yaml: the round-trip tree plus how it was indented."""

    data: CommentedMap
    path: Path | None = None
    indent: tuple[int, int, int] = (2, 4, 2)

    def plain(self) -> dict[str, Any]:
        """A deep copy as plain dicts and lists (what modules are served)."""
        return json.loads(json.dumps(self.data, default=str))

    def dumps(self) -> str:
        buf = io.StringIO()
        _yaml(self.indent).dump(self.data, buf)
        return buf.getvalue()


def _guess_indent(text: str) -> tuple[int, int, int]:
    """(mapping, sequence, offset) as the file already has them, so a write changes only
    what was changed. Mapping indent: the first nested key. Sequences: ruamel's guess."""
    mapping = 2
    lines = [l for l in text.splitlines() if l.strip() and not l.lstrip().startswith("#")]
    for prev, line in zip(lines, lines[1:]):
        if prev.rstrip().endswith(":") and not prev.startswith(" ") and line.startswith(" "):
            stripped = line.lstrip()
            if not stripped.startswith("- "):
                mapping = len(line) - len(stripped)
                break
    try:
        _, seq, offset = load_yaml_guess_indent(text)
    except YAMLError:
        seq, offset = None, None
    if not seq or offset is None or offset < 0:
        return (mapping, mapping, 0)
    return (mapping, seq, offset)


def parse(text: str, path: Path | None = None) -> ConfigDoc:
    """Parse tectum.yaml text. Raises ConfigError for anything that is not a mapping."""
    if len(text.encode("utf-8", "replace")) > MAX_CONFIG_BYTES:
        raise ConfigError("too_large", f"it is larger than {MAX_CONFIG_BYTES} bytes")
    if not text.strip():
        return ConfigDoc(CommentedMap(), path)
    indent = _guess_indent(text)
    try:
        data = _yaml(indent).load(text)
    except YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        problem = getattr(exc, "problem", None) or str(exc).splitlines()[0]
        raise ConfigError("invalid_yaml", f"it is not valid YAML{where}: {problem}") from None
    if data is None:
        data = CommentedMap()
    if not isinstance(data, CommentedMap):
        raise ConfigError("not_a_mapping", "its top level must be a mapping of sections")
    return ConfigDoc(data, path, indent)


def load(path: str | Path) -> ConfigDoc:
    path = Path(path)
    try:
        if path.is_dir():
            raise ConfigError("is_a_directory", f"{path} is a directory, not a file")
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigError("missing", f"{path} does not exist: run ./tectum init") from None
    except PermissionError:
        raise ConfigError("permission_denied", f"{path} may not be read") from None
    except (OSError, UnicodeDecodeError):
        raise ConfigError("unreadable", f"{path} could not be read") from None
    return parse(text, path)


# ── tectum.yaml: checking ────────────────────────────────────────────────────────────

_SCHEMA_CACHE: dict[str, Any] = {}


def schema() -> dict[str, Any]:
    """The schema for the whole file (config.schema.json, generated)."""
    if "s" not in _SCHEMA_CACHE:
        _SCHEMA_CACHE["s"] = json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))
    return _SCHEMA_CACHE["s"]


@dataclass(frozen=True)
class Problem:
    path: str            # dotted, e.g. models.endpoints[0].url
    message: str         # what is wrong, never a secret (the file holds none)
    line: int | None = None    # 1-based, when known
    warning: bool = False      # unknown keys: kept and reported, not refused

    def __str__(self) -> str:
        where = f"line {self.line}: " if self.line else ""
        kind = "warning" if self.warning else "error"
        return f"{kind}: {where}{self.path or '(top level)'}: {self.message}"


def _join(path: str, key: Any) -> str:
    if isinstance(key, int):
        return f"{path}[{key}]"
    return f"{path}.{key}" if path else str(key)


def _line(container: Any, key: Any) -> int | None:
    try:
        if isinstance(container, CommentedMap):
            return container.lc.key(key)[0] + 1
        if isinstance(container, CommentedSeq):
            return container.lc.item(key)[0] + 1
    except (KeyError, IndexError, TypeError, AttributeError):
        pass
    return None


def _deref(node: dict[str, Any], root: dict[str, Any]) -> dict[str, Any]:
    seen = 0
    while isinstance(node, dict) and "$ref" in node and seen < 20:
        ref = node["$ref"]
        if not ref.startswith("#/"):
            return {}
        target: Any = root
        for part in ref[2:].split("/"):
            target = target.get(part, {}) if isinstance(target, dict) else {}
        extra = {k: v for k, v in node.items() if k != "$ref"}
        node = {**target, **extra}
        seen += 1
    return node


_TYPES = {
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "array": lambda v: isinstance(v, list),
    "object": lambda v: isinstance(v, dict),
    "null": lambda v: v is None,
}


def _describe(value: Any) -> str:
    if value is None:
        return "nothing (null)"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return f"the number {value}"
    if isinstance(value, str):
        shown = value if len(value) <= 40 else value[:37] + "..."
        return f'the text "{shown}"'
    if isinstance(value, list):
        return "a list"
    if isinstance(value, dict):
        return "a mapping"
    return type(value).__name__


def _type_names(types: list[str]) -> str:
    names = {"string": "text", "integer": "a whole number", "number": "a number",
             "boolean": "true or false", "array": "a list", "object": "a mapping",
             "null": "nothing"}
    words = [names.get(t, t) for t in types]
    return words[0] if len(words) == 1 else ", ".join(words[:-1]) + " or " + words[-1]


def _check(value: Any, node: dict[str, Any], root: dict[str, Any], path: str,
           line: int | None, out: list[Problem]) -> None:
    node = _deref(node, root)
    if not node:
        return
    for key in ("anyOf", "oneOf"):
        if key in node:
            options = node[key]
            for option in options:
                trial: list[Problem] = []
                _check(value, option, root, path, line, trial)
                if not any(not p.warning for p in trial):
                    out.extend(trial)
                    return
            # None fits: report against the closest option (the first whose type fits).
            for option in options:
                opt = _deref(option, root)
                t = opt.get("type")
                types = t if isinstance(t, list) else [t] if t else []
                if types and any(_TYPES[x](value) for x in types if x in _TYPES):
                    _check(value, opt, root, path, line, out)
                    return
            wanted = []
            for option in options:
                opt = _deref(option, root)
                t = opt.get("type")
                wanted += (t if isinstance(t, list) else [t]) if t else []
                if "enum" in opt:
                    wanted += [json.dumps(e) for e in opt["enum"]]
            wanted = list(dict.fromkeys(w for w in wanted if w))
            out.append(Problem(path, f"must be {_type_names(wanted) if wanted else 'something else'}, "
                                     f"not {_describe(value)}", line))
            return
    if "allOf" in node:
        for option in node["allOf"]:
            _check(value, option, root, path, line, out)
    if "const" in node and value != node["const"]:
        out.append(Problem(path, f"must be {json.dumps(node['const'])}", line))
        return
    if "enum" in node and value not in node["enum"]:
        choices = " | ".join(json.dumps(e) if not isinstance(e, str) else e for e in node["enum"])
        out.append(Problem(path, f"must be one of: {choices}; not {_describe(value)}", line))
        return
    t = node.get("type")
    if t:
        types = t if isinstance(t, list) else [t]
        if not any(_TYPES.get(x, lambda v: True)(value) for x in types):
            out.append(Problem(path, f"must be {_type_names(types)}, not {_describe(value)}", line))
            return
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in node and value < node["minimum"]:
            out.append(Problem(path, f"must be at least {node['minimum']}, not {value}", line))
        if "exclusiveMinimum" in node and value <= node["exclusiveMinimum"]:
            out.append(Problem(path, f"must be more than {node['exclusiveMinimum']}, not {value}", line))
        if "maximum" in node and value > node["maximum"]:
            out.append(Problem(path, f"must be at most {node['maximum']}, not {value}", line))
        if "exclusiveMaximum" in node and value >= node["exclusiveMaximum"]:
            out.append(Problem(path, f"must be less than {node['exclusiveMaximum']}, not {value}", line))
    if isinstance(value, str):
        if "minLength" in node and len(value) < node["minLength"]:
            out.append(Problem(path, f"must be at least {node['minLength']} characters long", line))
        if "maxLength" in node and len(value) > node["maxLength"]:
            out.append(Problem(path, f"must be at most {node['maxLength']} characters long", line))
        if "pattern" in node and not re.search(node["pattern"], value):
            out.append(Problem(path, f"does not have the expected form ({node['pattern']})", line))
    if isinstance(value, list):
        if "minItems" in node and len(value) < node["minItems"]:
            out.append(Problem(path, f"needs at least {node['minItems']} items", line))
        if "maxItems" in node and len(value) > node["maxItems"]:
            out.append(Problem(path, f"may have at most {node['maxItems']} items", line))
        items = node.get("items")
        if isinstance(items, dict):
            for i, item in enumerate(value):
                _check(item, items, root, _join(path, i), _line(value, i) or line, out)
    if isinstance(value, dict):
        props: dict[str, Any] = node.get("properties") or {}
        extra = node.get("additionalProperties", True)
        for name in node.get("required") or []:
            if name not in value:
                out.append(Problem(path, f"needs `{name}`", line))
        for key, item in value.items():
            child_path, child_line = _join(path, key), _line(value, key) or line
            if key in props:
                _check(item, props[key], root, child_path, child_line, out)
            elif isinstance(extra, dict):
                _check(item, extra, root, child_path, child_line, out)
            elif props:
                hint = _closest(str(key), list(props))
                out.append(Problem(child_path, "is not a known setting; it is kept, and ignored"
                                   + (f" (did you mean `{hint}`?)" if hint else ""),
                                   child_line, warning=True))


def _closest(word: str, choices: list[str]) -> str | None:
    import difflib
    match = difflib.get_close_matches(word, choices, n=1, cutoff=0.75)
    return match[0] if match else None


def validate(doc: ConfigDoc | Mapping[str, Any]) -> list[Problem]:
    """Every problem in the file, errors and warnings, in file order."""
    data = doc.data if isinstance(doc, ConfigDoc) else doc
    root = schema()
    out: list[Problem] = []
    _check(data, root, root, "", None, out)
    return sorted(out, key=lambda p: (p.line or 0, p.path))


def errors(problems: list[Problem]) -> list[Problem]:
    return [p for p in problems if not p.warning]


# ── tectum.yaml: changing and writing ────────────────────────────────────────────────

_TOKEN = re.compile(r"([^.\[\]]+)|\[(\d+)\]")


def split_key(key: str) -> list[str | int]:
    """`models.endpoints[0].url` or `models.endpoints.0.url` -> ['models', 'endpoints', 0, 'url']."""
    key = key.strip()
    if not key or key.startswith(".") or key.endswith(".") or ".." in key:
        raise ValueError(f"not a setting name: {key!r} (use a dotted name like site.name)")
    parts: list[str | int] = []
    pos = 0
    for m in _TOKEN.finditer(key):
        if key[pos:m.start()] not in ("", "."):
            raise ValueError(f"not a setting name: {key!r}")
        name, index = m.group(1), m.group(2)
        if index is not None:
            parts.append(int(index))
        elif name.isdigit() and parts:
            parts.append(int(name))
        else:
            parts.append(name)
        pos = m.end()
    if pos != len(key) or not parts or isinstance(parts[0], int):
        raise ValueError(f"not a setting name: {key!r}")
    return parts


def key_text(parts: list[str | int]) -> str:
    out = ""
    for p in parts:
        out = _join(out, p)
    return out


def schema_at(parts: list[str | int]) -> dict[str, Any]:
    """The schema node for a setting, or {} when the schema does not know it."""
    root = schema()
    node: dict[str, Any] = root
    for part in parts:
        node = _deref(node, root)
        options = node.get("anyOf") or node.get("oneOf")
        if options:
            want = "array" if isinstance(part, int) else "object"
            for option in options:
                opt = _deref(option, root)
                if opt.get("type") == want or (want == "object" and "properties" in opt):
                    node = opt
                    break
        if isinstance(part, int):
            items = node.get("items")
            node = items if isinstance(items, dict) else {}
        else:
            props = node.get("properties") or {}
            if part in props:
                node = props[part]
            elif isinstance(node.get("additionalProperties"), dict):
                node = node["additionalProperties"]
            else:
                return {}
    return _deref(node, root)


def _wants_only_text(node: dict[str, Any]) -> bool:
    types: list[str] = []
    for option in [node, *(node.get("anyOf") or [])]:
        option = _deref(option, schema())
        t = option.get("type")
        types += t if isinstance(t, list) else [t] if t else []
    return bool(types) and set(types) <= {"string"}


def parse_value(raw: str, parts: list[str | int] | None = None) -> Any:
    """`key=value` text to a value, as YAML would read it: 5, 0.8, true, [a, b], {a: 1}.
    When the schema says the setting is text, the text is kept as written (`007` stays
    "007"). An empty value is an empty string."""
    text = raw.strip()
    if parts is not None and _wants_only_text(schema_at(parts)):
        if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
            return text[1:-1]
        return text
    if text == "":
        return ""
    try:
        value = YAML(typ="safe", pure=True).load(text)
    except YAMLError:
        return text
    if value is None and text not in ("null", "~", "Null", "NULL"):
        return text
    return value


def _to_rt(value: Any) -> Any:
    """Plain lists and dicts become round-trip nodes, written in flow style so a one-line
    `key=value` stays one line in the file."""
    if isinstance(value, dict):
        m = CommentedMap((k, _to_rt(v)) for k, v in value.items())
        m.fa.set_flow_style()
        return m
    if isinstance(value, list):
        s = CommentedSeq(_to_rt(v) for v in value)
        s.fa.set_flow_style()
        return s
    return value


_MISSING = object()


def get_value(doc: ConfigDoc, key: str | list[str | int], default: Any = _MISSING) -> Any:
    parts = split_key(key) if isinstance(key, str) else key
    node: Any = doc.data
    for part in parts:
        try:
            node = node[part]
        except (KeyError, IndexError, TypeError):
            if default is _MISSING:
                raise KeyError(key_text(parts)) from None
            return default
    return node


def set_value(doc: ConfigDoc, key: str | list[str | int], value: Any) -> Any:
    """Set one setting, creating the sections on its way. Returns the old value (or
    None). Comments on the key and everything else in the file are kept."""
    parts = split_key(key) if isinstance(key, str) else key
    node: Any = doc.data
    for i, part in enumerate(parts[:-1]):
        nxt_is_index = isinstance(parts[i + 1], int)
        if isinstance(part, int):
            if not isinstance(node, list) or part > len(node):
                raise KeyError(f"{key_text(parts[:i + 1])}: no such list item")
            if part == len(node):
                node.append(CommentedSeq() if nxt_is_index else CommentedMap())
            node = node[part]
            continue
        if not isinstance(node, dict):
            raise KeyError(f"{key_text(parts[:i])} is not a section")
        child = node.get(part)
        if child is None or not isinstance(child, (dict, list)):
            child = CommentedSeq() if nxt_is_index else CommentedMap()
            node[part] = child
        node = child
    last = parts[-1]
    if isinstance(last, int):
        if not isinstance(node, list) or last > len(node):
            raise KeyError(f"{key_text(parts)}: no such list item")
        old = node[last] if last < len(node) else None
        if last == len(node):
            node.append(_to_rt(value))
        else:
            node[last] = _to_rt(value)
        return old
    if not isinstance(node, dict):
        raise KeyError(f"{key_text(parts[:-1])} is not a section")
    old = node.get(last)
    node[last] = _to_rt(value)
    return old


def write(doc: ConfigDoc, path: str | Path | None = None) -> Path:
    """Write atomically (a temp file renamed into place). The file ends up readable by
    core, which runs as another user: 0644 unless it already let others read it, and a
    new config directory is 0755."""
    target = Path(path or doc.path or CONFIG_FILE)
    parent = target.parent
    if not parent.exists():
        parent.mkdir(parents=True)
        os.chmod(parent, 0o755)
    try:
        mode = stat.S_IMODE(target.stat().st_mode)
        if not mode & stat.S_IROTH:
            mode = 0o644
    except FileNotFoundError:
        mode = 0o644
    text = doc.dumps()
    fd, tmp = tempfile.mkstemp(prefix=f".{target.name}.", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
    doc.path = target
    return target


# ── secrets ──────────────────────────────────────────────────────────────────────────

ROOT_SECRETS = ("TECTUM_ROOT_KEY", "TECTUM_DB_PASSWORD", "TECTUM_GATEWAY_KEY")
DEFAULT_MODULES = ("gateway", "reason", "fetch", "memory", "sense", "arbiter", "pulse")
MIN_SECRET_CHARS = 16
SECRET_BYTES = 32          # token_urlsafe(32): 43 characters, 256 bits
MODULE_NAME = re.compile(r"^[a-z][a-z0-9_]{0,31}$")

_PLACEHOLDERS = {
    "changeme", "change-me", "change_me", "changethis", "password", "passw0rd", "secret",
    "placeholder", "example", "default", "test", "testing", "todo", "fixme", "none", "null",
    "replaceme", "replace-me", "replace_me", "xxx", "yyy", "abc", "letmein", "admin",
}


def module_secret_var(module: str) -> str:
    return f"TECTUM_SECRET_{module.upper()}"


def new_secret() -> str:
    """A strong secret for one install: 32 random bytes, URL-safe base64 (43 characters)."""
    return _secrets.token_urlsafe(SECRET_BYTES)


def secret_problem(value: str | None) -> str | None:
    """Why a value cannot be a secret, or None. The message never contains the value."""
    v = (value or "").strip()
    if not v:
        return "is empty"
    low = v.lower()
    words = re.sub(r"[^a-z0-9]+", "", low)
    if (low in _PLACEHOLDERS or words in _PLACEHOLDERS
            or low.startswith(("change", "replace", "your-", "your_", "yoursecret", "<", "${", "%"))
            or (v[0] == "<" and v[-1] == ">") or len(set(v)) <= 2):
        return "is a placeholder, not a secret"
    if len(v) < MIN_SECRET_CHARS:
        return f"is shorter than {MIN_SECRET_CHARS} characters"
    return None


def require_secret(name: str, environ: Mapping[str, str] | None = None) -> str:
    """A secret from the environment, or a refusal to start that names the variable."""
    env = os.environ if environ is None else environ
    value = (env.get(name) or "").strip()
    if not value:
        raise MissingSetting(name, hint="run ./tectum init, which generates every secret")
    problem = secret_problem(value)
    if problem:
        raise BadSetting(name, f"{problem}: run ./tectum init, which generates a strong one "
                               "(it replaces placeholders and keeps real values)")
    return value


# ── .env ─────────────────────────────────────────────────────────────────────────────

_ENV_LINE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")


def _env_value(raw: str) -> str:
    v = raw.strip()
    if v.startswith("#"):
        return ""
    v = re.sub(r"\s+#.*$", "", v).strip()
    if v in ('""', "''"):
        return ""
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        v = v[1:-1]
    return v


def real_file(path: Path) -> Path:
    """Where a write must go: the target of a symlink (so a write replaces the file in
    secrets/ and leaves the link alone), else the path itself."""
    seen = 0
    while path.is_symlink() and seen < 8:
        target = Path(os.readlink(path))
        path = target if target.is_absolute() else path.parent / target
        seen += 1
    return path


def secrets_layout(root: str | Path) -> list[str]:
    """Make sure the checkout keeps its secrets in secrets/ (mode 700) with `.env` and
    `.env.gateway` as symlinks into it. A regular file found at either place (an install
    from before this layout) is moved in, unchanged. Returns what was done, for the
    person running it; never a value."""
    root = Path(root)
    sdir = root / SECRETS_DIR
    done: list[str] = []
    if not sdir.exists():
        sdir.mkdir(mode=0o700)
        done.append(f"{SECRETS_DIR}/: created (mode 700)")
    elif not sdir.is_dir():
        raise ConfigError("not_a_directory", f"{sdir} exists and is not a directory")
    if stat.S_IMODE(sdir.stat().st_mode) != 0o700:
        os.chmod(sdir, 0o700)
    for name in SECRET_FILES:
        link, inside = root / name, sdir / name
        want = str(SECRETS_DIR / name)
        if link.is_symlink():
            if os.readlink(link) == want:
                continue
            raise ConfigError("unexpected_link", f"{link} is a link to {os.readlink(link)}, not to "
                                                 f"{want}; move that file to {want} and remove the link")
        if link.exists():
            if inside.exists():
                raise ConfigError("both_exist", f"both {link} and {inside} exist; keep one")
            os.replace(link, inside)
            os.chmod(inside, 0o600)
            done.append(f"{name}: moved to {want}")
        os.symlink(want, link)
    return done


@dataclass
class EnvFile:
    """A .env file, kept line for line. Only values this code sets are touched."""

    path: Path
    lines: list[str] = field(default_factory=list)
    existed: bool = False

    @classmethod
    def read(cls, path: str | Path, seed: str | Path | None = None) -> "EnvFile":
        path = real_file(Path(path))
        if path.is_dir():
            raise ConfigError("is_a_directory", f"{path} is a directory")
        if path.exists():
            return cls(path, path.read_text(encoding="utf-8").splitlines(), True)
        lines = Path(seed).read_text(encoding="utf-8").splitlines() if seed and Path(seed).is_file() else []
        return cls(path, lines, False)

    def _index(self, name: str) -> int | None:
        for i, line in enumerate(self.lines):
            m = _ENV_LINE.match(line)
            if m and m.group(1) == name:
                return i
        return None

    def get(self, name: str) -> str:
        i = self._index(name)
        return "" if i is None else _env_value(_ENV_LINE.match(self.lines[i]).group(2))

    def names(self) -> list[str]:
        return [m.group(1) for m in (_ENV_LINE.match(l) for l in self.lines) if m]

    def set(self, name: str, value: str) -> None:
        if "\n" in value or "\r" in value:
            raise ValueError(f"{name}: a value must be one line")
        i = self._index(name)
        if i is None:
            self.lines.append(f"{name}={value}")
        else:
            self.lines[i] = f"{name}={value}"

    def backup(self) -> Path | None:
        """Copy the file as it is on disk to <file>.prev (mode 600), as rotation does."""
        if not self.path.is_file():
            return None
        prev = self.path.with_name(self.path.name + ".prev")   # beside the real file
        fd, tmp = tempfile.mkstemp(prefix=f".{prev.name}.", dir=self.path.parent)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(self.path.read_bytes())
            os.chmod(tmp, 0o600)
            os.replace(tmp, prev)
        except BaseException:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
            raise
        return prev

    def write(self) -> None:
        """Atomically, mode 600, whatever the umask."""
        parent = self.path.parent if str(self.path.parent) else Path(".")
        fd, tmp = tempfile.mkstemp(prefix=f".{self.path.name}.", dir=parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write("\n".join(self.lines) + "\n")
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
            raise
        self.existed = True


def fill_secrets(env: EnvFile, names: list[str]) -> tuple[list[str], list[str], list[str]]:
    """Make sure every name has a real secret. Returns (generated, replaced, kept) names:
    `replaced` were placeholders or too short. A real value is never changed."""
    generated, replaced, kept = [], [], []
    for name in names:
        current = env.get(name)
        if not current:
            env.set(name, new_secret())
            generated.append(name)
        elif secret_problem(current):
            env.set(name, new_secret())
            replaced.append(name)
        else:
            kept.append(name)
    return generated, replaced, kept


# ── rotation (the same steps as ./tectum secrets rotate) ─────────────────────────────

class RotateRefused(Exception):
    """A rotation that may not happen now; the message says why (never a value)."""


def _services_of(module: str) -> str:
    return {"fetch": "fetch fetch-worker", "reason": "reason reason-worker"}.get(module, module)


def rotation_steps(name: str) -> list[str]:
    """What to restart, in order, after `name` got a new value."""
    if name == "TECTUM_ROOT_KEY":
        return ["docker compose up -d core",
                "Nothing else needs a restart: modules ask core for new tokens by themselves."]
    if name == "TECTUM_GATEWAY_KEY":
        return ["docker compose up -d gateway",
                "Give the new key (read it from .env yourself) to every client that used the "
                "master key; until then they get 401. Log in here again with it."]
    if name == "TECTUM_DB_PASSWORD":
        return ["docker compose up -d --no-deps core   (core logs in with the previous "
                "password once and sets the new one)",
                "Check core's /health shows no \"db\" under degraded, then: ./tectum secrets finish-db",
                "docker compose up -d --no-deps core"]
    if name.startswith("GATEWAY_KEY_"):
        return ["docker compose up -d gateway",
                "Give the new key (read it from .env.gateway yourself) to the client that uses it."]
    if name.startswith("TECTUM_SECRET_"):
        module = name[len("TECTUM_SECRET_"):].lower()
        return ["docker compose up -d core   (learns the new secret)",
                f"docker compose up -d {_services_of(module)}   (straight after core)"]
    return []


def rotatable(env: "EnvFile", gateway_env: "EnvFile | None" = None) -> list[str]:
    """The names a rotation may replace: every secret that has a value."""
    names = [n for n in ROOT_SECRETS if env.get(n)]
    names += [n for n in env.names() if n.startswith("TECTUM_SECRET_") and env.get(n)]
    if gateway_env is not None:
        names += [n for n in gateway_env.names() if n.startswith("GATEWAY_KEY_") and gateway_env.get(n)]
    return list(dict.fromkeys(names))


def rotate_secret(env: "EnvFile", name: str) -> list[str]:
    """Give `name` a new random value in env and write it, the previous file kept as
    <file>.prev (mode 600). Returns the restart steps. Only a secret that already has a
    value is rotated; the database password keeps its old value as
    TECTUM_DB_PASSWORD_PREVIOUS until ./tectum secrets finish-db."""
    ours = name in ROOT_SECRETS or name.startswith(("TECTUM_SECRET_", "GATEWAY_KEY_"))
    if not ours or not env.get(name):
        raise RotateRefused(f"{name} has no value in {env.path.name}, so there is nothing to rotate")
    if name == "TECTUM_DB_PASSWORD":
        if env.get("TECTUM_DB_PASSWORD_PREVIOUS"):
            raise RotateRefused("a database password rotation is not finished: restart core, check "
                                "its /health, then ./tectum secrets finish-db")
        env.set("TECTUM_DB_PASSWORD_PREVIOUS", env.get(name))
    env.set(name, new_secret())
    env.backup()
    env.write()
    return rotation_steps(name)
