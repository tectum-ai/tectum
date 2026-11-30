"""First-run setup, shared by `./tectum init` (cli.py) and the gateway's /setup page.

Both ask the same questions (QUESTIONS), offer the same defaults (`defaults`), check
each answer the same way (`answer`), and write the same two files through siteconfig
(`write_config`, `write_env`). Whether there is anything to set up at all is
`state`: Tectum is configured when tectum.yaml exists and can be read, and every
secret compose needs is real.

Only the standard library and ruamel.yaml (through siteconfig) are imported, like the
rest of what the CLI runs.
"""

from __future__ import annotations

import datetime
import os
import shutil
import stat
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import siteconfig as sc

# What `docker compose up -d` starts, saved as COMPOSE_PROFILES in .env. `core` is always
# there; arbiter belongs on the model host, so it is a choice rather than a default.
DEFAULT_START = ("gateway", "reason", "fetch", "memory", "sense", "pulse", "search")
NOT_MODULES = ("search",)          # a profile with no module secret (the bundled SearXNG)
KNOWN_PARTS = ("gateway", "reason", "fetch", "memory", "sense", "pulse", "search", "arbiter")

LAN_CHOICES = {
    "none": ("keyed", "127.0.0.1"),   # this host only
    "keyed": ("keyed", "0.0.0.0"),    # the LAN, every call with a key
    "open": ("open", "0.0.0.0"),      # the LAN, no key (docs/LAN.md)
}

# Which host user the files belong to. The gateway runs as this user so that /settings
# can write tectum.yaml and .env and leave them owned by the person who owns the checkout.
OWNER_VARS = ("TECTUM_UID", "TECTUM_GID")


class Refused(Exception):
    """An answer or a change that is not valid; the message is for a person."""


@dataclass(frozen=True)
class Question:
    key: str                                   # a setting, or "@start" / "@lan"
    text: str
    also: tuple[str, ...] = ()                 # settings given the same answer
    as_list: bool = False


QUESTIONS = (
    Question("site.name", "A name for this install"),
    Question("site.timezone", "Time zone (IANA name, e.g. Europe/Berlin)"),
    Question("@start", "Parts to start with docker compose up (space separated; "
                       "add arbiter on the model host)"),
    Question("@lan", "Reachable from other machines? none = this host only, "
                     "keyed = the LAN with keys, open = the LAN without keys"),
    Question("models.endpoints[0].kind", "Model server kind (ollama | openai)"),
    Question("models.endpoints[0].url", "Model server URL"),
    Question("models.embed.model", "Embedding model", also=("memory.embed.model",)),
    Question("models.contributors", "Models that each answer, comma separated "
                                    "(empty = pick the smallest that fit, automatically)",
             as_list=True),
    Question("models.synthesis", "Model that writes the answer (empty = pick automatically)"),
    Question("models.gpu_total_gb", "GPU memory on the model host, in GB, all cards"),
    Question("models.gpu_card_gb", "GPU memory of its largest card, in GB"),
    Question("models.vram_budget_gb", "How much of it Tectum may use at once, in GB"),
    Question("models.max_model_gb", "Largest model Tectum may use, in GB"),
)
SETTING_QUESTIONS = tuple(q for q in QUESTIONS if not q.key.startswith("@"))


# ── reading answers ──────────────────────────────────────────────────────────────────

def shown(value: Any) -> str:
    """A setting as the questions show it (and as an answer gives it back)."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        return ", ".join(shown(v) if not isinstance(v, dict) else str(v.get("model", "")) for v in value)
    return str(value)


def host_timezone(fallback: str) -> str:
    tz = (os.environ.get("TECTUM_HOST_TZ") or os.environ.get("TZ") or "").strip().lstrip(":")
    if not tz:
        try:
            link = os.readlink("/etc/localtime")
            if "zoneinfo/" in link:
                tz = link.split("zoneinfo/", 1)[1]
        except OSError:
            tz = ""
    if not tz:
        try:
            tz = Path("/etc/timezone").read_text(encoding="utf-8").strip()
        except OSError:
            tz = ""
    ok = tz and all(part and all(c.isalnum() or c in "_+-" for c in part) for part in tz.split("/"))
    return tz if ok else fallback


def check_modules(names: list[str]) -> list[str]:
    out: list[str] = []
    for name in names:
        if name == "core":
            raise Refused("core is not a module name: it is always there")
        if not sc.MODULE_NAME.match(name):
            raise Refused(f"invalid module name: {name} (use [a-z][a-z0-9_]*, at most 32 characters)")
        if name not in out:
            out.append(name)
    return out


def try_set(doc: sc.ConfigDoc, keys: list[list[str | int]], value: Any) -> list[sc.Problem]:
    """Set value at every key; on a new error, undo and return the errors."""
    before = {str(p) for p in sc.errors(sc.validate(doc))}
    olds = [(k, sc.get_value(doc, k, None)) for k in keys]
    for k in keys:
        sc.set_value(doc, k, value)
    new = [p for p in sc.errors(sc.validate(doc)) if str(p) not in before]
    if new:
        for k, old in olds:
            sc.set_value(doc, k, old)
    return new


def defaults(doc: sc.ConfigDoc, start: list[str] | None = None, lan: str = "none") -> dict[str, str]:
    """What each question offers, as text: the value in doc (the example on a first
    run), the host's time zone, the default parts and network exposure."""
    out: dict[str, str] = {}
    for q in QUESTIONS:
        if q.key == "@start":
            out[q.key] = " ".join(start if start is not None else DEFAULT_START)
        elif q.key == "@lan":
            out[q.key] = lan
        else:
            value = shown(sc.get_value(doc, sc.split_key(q.key), None))
            if q.key == "site.timezone":
                value = host_timezone(value or "UTC")
            out[q.key] = value
    return out


def answer(doc: sc.ConfigDoc, q: Question, text: str, start: list[str], lan: str
           ) -> tuple[list[str], str]:
    """Apply one answer. Returns (parts to start, lan); raises Refused, saying why, for an
    answer that is not valid (doc is then as it was)."""
    if q.key == "@start":
        return check_modules([p for p in text.replace(",", " ").split() if p != "core"]), lan
    if q.key == "@lan":
        choice = text.strip().lower()
        if choice not in LAN_CHOICES:
            raise Refused(f"answer none, keyed or open, not {choice!r}")
        return start, choice
    parts = sc.split_key(q.key)
    if q.as_list:
        value: Any = [x.strip() for x in text.replace(",", " ").split() if x.strip()]
    else:
        value = sc.parse_value(text, parts)
    problems = try_set(doc, [parts, *(sc.split_key(k) for k in q.also)], value)
    if problems:
        raise Refused(problems[0].message)
    return start, lan


def answer_all(doc: sc.ConfigDoc, answers: dict[str, str], start: list[str] | None = None,
               lan: str = "none", questions: tuple[Question, ...] = QUESTIONS
               ) -> tuple[list[str], str, dict[str, str]]:
    """Apply every answer at once (a form). A missing answer takes the default; an
    invalid one is reported. Returns (parts to start, lan, {question key: why refused})."""
    start = list(start if start is not None else DEFAULT_START)
    offered = defaults(doc, start, lan)
    refused: dict[str, str] = {}
    for q in questions:
        text = answers.get(q.key)
        if text is None:
            text = offered[q.key]
        try:
            start, lan = answer(doc, q, text.strip(), start, lan)
        except (Refused, ValueError, KeyError) as exc:
            refused[q.key] = str(exc.args[0] if exc.args else exc)
    return start, lan, refused


# ── is there anything to set up? ─────────────────────────────────────────────────────

def required_secrets() -> list[str]:
    """The secrets compose needs before any service starts (it checks every service)."""
    return [*sc.ROOT_SECRETS, *(sc.module_secret_var(m) for m in sc.DEFAULT_MODULES)]


@dataclass
class State:
    configured: bool
    config_exists: bool
    reasons: list[str] = field(default_factory=list)   # never a secret value


def state(config_path: str | Path, env_path: str | Path) -> State:
    """Configured: tectum.yaml exists and parses, and every secret compose needs is real."""
    config_path, env_path = Path(config_path), Path(env_path)
    reasons: list[str] = []
    config_exists = config_path.is_file()
    if not config_exists:
        reasons.append(f"{config_path.name} does not exist")
    else:
        try:
            sc.load(config_path)
        except sc.ConfigError as exc:
            reasons.append(f"{config_path.name}: {exc}")
    try:
        env = sc.EnvFile.read(env_path)
    except (sc.ConfigError, OSError):
        env = None
    if env is None or not env.existed:
        reasons.append(f"{env_path.name} does not exist")
    else:
        for name in required_secrets():
            problem = sc.secret_problem(env.get(name))
            if problem:
                reasons.append(f"{name} {problem}")
    return State(not reasons, config_exists, reasons)


# ── writing ──────────────────────────────────────────────────────────────────────────

def write_config(doc: sc.ConfigDoc, config_path: Path, *, backup_existing: bool = False) -> Path | None:
    """Refuse an invalid doc; back up an existing file when asked; write. Returns the
    backup's path, if one was made."""
    problems = sc.errors(sc.validate(doc))
    if problems:
        raise Refused("the configuration would not be valid:\n  " + "\n  ".join(str(p) for p in problems))
    backup = None
    if backup_existing and config_path.exists():
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        backup = config_path.with_name(f"{config_path.name}.bak-{stamp}")
        shutil.copy2(config_path, backup)
    sc.write(doc, config_path)
    return backup


@dataclass
class EnvOutcome:
    generated: list[str]
    replaced: list[str]
    kept: list[str]
    lan_changed: bool
    profiles_changed: bool
    written: bool
    compose_added: dict[str, str] = field(default_factory=dict)   # name -> value; not secrets


# ── which compose files: compose.gpu.yaml when the docker host has an NVIDIA GPU ────

COMPOSE_FILE_BASE = "compose.yaml"
COMPOSE_FILE_GPU = "compose.gpu.yaml"
GPU_CHOICES = ("nvidia", "nvidia-no-toolkit", "none")
CONTAINER_TOOLKIT = ("nvidia-ctk", "nvidia-container-cli", "nvidia-container-runtime")


def host_gpu(environ: Mapping[str, str] | None = None) -> str:
    """"nvidia" when the docker host has an NVIDIA GPU and the NVIDIA container toolkit,
    "nvidia-no-toolkit" with the GPU alone, else "none". ./tectum detects this on the
    host and passes it as TECTUM_HOST_GPU, since the CLI may run in a container that
    cannot see the host's programs; run directly, the CLI looks for itself."""
    environ = os.environ if environ is None else environ
    given = (environ.get("TECTUM_HOST_GPU") or "").strip().lower()
    if given in GPU_CHOICES:
        return given
    gpus = Path("/proc/driver/nvidia/gpus")
    found = gpus.is_dir() and any(gpus.iterdir())
    if not found and shutil.which("nvidia-smi"):
        try:
            out = subprocess.run(["nvidia-smi", "-L"], capture_output=True, text=True, timeout=10)
            found = out.returncode == 0 and "GPU " in out.stdout
        except (OSError, subprocess.SubprocessError):
            found = False
    if not found:
        return "none"
    return "nvidia" if any(shutil.which(t) for t in CONTAINER_TOOLKIT) else "nvidia-no-toolkit"


def compose_file_value(gpu: str) -> str:
    files = [COMPOSE_FILE_BASE] + ([COMPOSE_FILE_GPU] if gpu == "nvidia" else [])
    return ":".join(files)


def migration_start(start: list[str], gpu: str) -> list[str]:
    """The parts for an install whose .env has no COMPOSE_PROFILES (made before init
    wrote it): the default parts, plus the arbiter on a GPU host, as it is the part that
    runs on the model host."""
    out = list(dict.fromkeys(start))
    if gpu.startswith("nvidia") and "arbiter" not in out:
        out.append("arbiter")
    return out


def write_env(env: sc.EnvFile, start: list[str], lan: str, *, extra_modules: list[str] = (),
              set_lan: bool, set_profiles: bool, owner: tuple[int, int] | None = None,
              fill_compose: bool = False, gpu: str = "none") -> EnvOutcome:
    """Every secret real (generated or placeholder replaced, real ones kept), the
    network exposure and the parts to start when asked, the owner when not yet recorded.
    With `fill_compose`, COMPOSE_PROFILES and COMPOSE_FILE are added when missing (never
    changed when set), so a plain `docker compose up -d` starts the whole stack.
    Writes .env (mode 600) only when something changed. No secret value is returned."""
    # Every shipped module gets its secret whether it is started or not: compose checks
    # every service's variables, even for profiles that are not started.
    modules = check_modules([*sc.DEFAULT_MODULES, *extra_modules,
                             *(p for p in start if p not in NOT_MODULES)])
    names = [*sc.ROOT_SECRETS, *(sc.module_secret_var(m) for m in modules)]
    for name in env.names():                       # modules added by hand earlier
        if name.startswith("TECTUM_SECRET_") and env.get(name) and name not in names:
            names.append(name)
    generated, replaced, kept = sc.fill_secrets(env, names)
    lan_changed = False
    if set_lan:
        want_lan, want_bind = LAN_CHOICES[lan]
        if env.get("TECTUM_LAN") != want_lan or env.get("TECTUM_BIND") != want_bind:
            env.set("TECTUM_LAN", want_lan)
            env.set("TECTUM_BIND", want_bind)
            lan_changed = True
    profiles_changed = False
    if set_profiles:
        want = ",".join(["core", *start])
        if env.get("COMPOSE_PROFILES") != want:
            env.set("COMPOSE_PROFILES", want)
            profiles_changed = True
    compose_added: dict[str, str] = {}
    if fill_compose:
        if not env.get("COMPOSE_PROFILES"):
            compose_added["COMPOSE_PROFILES"] = ",".join(["core", *migration_start(start, gpu)])
        if not env.get("COMPOSE_FILE"):
            compose_added["COMPOSE_FILE"] = compose_file_value(gpu)
        for name, value in compose_added.items():
            env.set(name, value)
    owner_changed = False
    if owner is not None:
        for name, value in zip(OWNER_VARS, owner):
            if not env.get(name):
                env.set(name, str(value))
                owner_changed = True
    loose = env.existed and stat.S_IMODE(env.path.stat().st_mode) != 0o600
    written = bool(generated or replaced or lan_changed or profiles_changed or owner_changed
                   or compose_added or loose or not env.existed)
    if written:
        env.write()
    return EnvOutcome(generated, replaced, kept, lan_changed, profiles_changed, written, compose_added)


def lan_name(env: sc.EnvFile) -> str:
    return {v: k for k, v in LAN_CHOICES.items()}.get(
        (env.get("TECTUM_LAN") or "keyed", env.get("TECTUM_BIND") or "127.0.0.1"), "custom")


def chown_like(like: Path, *paths: Path) -> None:
    """Give files written by root (the setup container, run without a user) to whoever
    owns `like` (the checkout). A no-op unless running as root."""
    if not hasattr(os, "geteuid") or os.geteuid() != 0:
        return
    st = like.stat()
    if st.st_uid == 0 and st.st_gid == 0:
        return
    for path in paths:
        if path.exists():
            os.chown(path, st.st_uid, st.st_gid)


# ── first run from a form (the gateway's /setup) ─────────────────────────────────────

@dataclass
class Completed:
    config_written: bool
    env: EnvOutcome
    start: list[str]
    lan: str


def setup_doc(root: Path, config_path: Path) -> tuple[sc.ConfigDoc, bool]:
    """The document the questions start from: the example on a first run (fresh), or
    the existing tectum.yaml, which is kept (as `./tectum init` keeps it)."""
    if config_path.is_file():
        return sc.load(config_path), False
    example = root / sc.EXAMPLE_FILE
    if not example.is_file():
        raise Refused(f"{example} is missing: this is not a Tectum checkout")
    return sc.load(example), True


def complete(root: Path, answers: dict[str, str], *, config_path: Path | None = None,
             env_path: Path | None = None) -> tuple[Completed | None, dict[str, str]]:
    """What `./tectum init` does with these answers, all or nothing. Returns
    (Completed, {}) or (None, {question: why refused}) with nothing written.

    A tectum.yaml that exists is kept, as by the CLI: only the parts to start, the
    network exposure and the secrets are written then."""
    config_path = config_path or root / sc.CONFIG_FILE
    env_path = env_path or root / sc.ENV_FILE
    doc, fresh = setup_doc(root, config_path)
    env = sc.EnvFile.read(env_path, seed=root / sc.ENV_EXAMPLE_FILE)
    start0 = [p for p in (env.get("COMPOSE_PROFILES") or "").split(",") if p and p != "core"] or None
    lan0 = lan_name(env) if env.get("TECTUM_LAN") or env.get("TECTUM_BIND") else "none"
    if lan0 == "custom":
        lan0 = "none"
    questions = QUESTIONS if fresh else tuple(q for q in QUESTIONS if q.key.startswith("@"))
    start, lan, refused = answer_all(doc, answers, start0, lan0, questions)
    if refused:
        return None, refused
    if fresh:
        try:
            write_config(doc, config_path)
        except Refused as exc:
            return None, {"": str(exc)}
    # The owner of the checkout, as the config directory shows it: in the setup container
    # only config/ and secrets/ are the checkout's own directories.
    like = config_path.parent if config_path.parent.is_dir() else root
    st = like.stat()
    outcome = write_env(env, start, lan, set_lan=True, set_profiles=True,
                        owner=(st.st_uid, st.st_gid), fill_compose=True, gpu=host_gpu())
    chown_like(like, config_path.parent, config_path, env.path)
    return Completed(fresh, outcome, start, lan), {}


# ── changing settings later (`./tectum config set`, the gateway's /settings) ─────────

def change_settings(doc: sc.ConfigDoc, changes: list[tuple[str | list[str | int], Any]], *,
                    force: bool = False) -> list[tuple[str, Any, Any]]:
    """Apply (key, value) changes to doc. Refused (doc then as it was): a key the schema
    does not know and the file does not have (a typo), or a change that adds an error;
    `force` allows both. Returns (key, old, new) for each change."""
    before_text = doc.dumps()
    before = {str(p) for p in sc.errors(sc.validate(doc))}
    done: list[tuple[str, Any, Any]] = []
    absent = object()
    for key, value in changes:
        parts = sc.split_key(key) if isinstance(key, str) else key
        if not force and not sc.schema_at(parts) and sc.get_value(doc, parts, absent) is absent:
            _restore(doc, before_text)
            raise Refused(f"{sc.key_text(parts)} is not a known setting (check the spelling, "
                          "or --force to add it anyway)")
        old = sc.set_value(doc, parts, value)
        done.append((sc.key_text(parts), old, value))
    new = [p for p in sc.errors(sc.validate(doc)) if str(p) not in before]
    if new and not force:
        _restore(doc, before_text)
        raise Refused("not changed: " + "; ".join(f"{p.path}: {p.message}" for p in new))
    return done


def _restore(doc: sc.ConfigDoc, text: str) -> None:
    doc.data = sc.parse(text, doc.path).data
