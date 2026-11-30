"""`./tectum init` and `./tectum config`: first-run setup and settings, through siteconfig.

    ./tectum init                  ask every first-run question, the default pre-filled
    ./tectum init --defaults       take every default, ask nothing
    ./tectum config check          is tectum.yaml valid, and is every secret in .env real?
    ./tectum config set KEY=VALUE  change settings; comments and everything else are kept
    ./tectum config get KEY

Pressing Enter at every question gives exactly what --defaults gives. When stdin is not
a terminal, answers are read from it one per line (an empty line or the end of input
takes the default), so an install can be scripted either way:

    printf 'lab\\nEurope/Berlin\\n' | ./tectum init
    ./tectum init --defaults --set site.name=lab --set models.endpoints[0].url=http://gpu.example:11434

Secrets go to .env (mode 600) and are never printed. A value that is already set is
never replaced; only empty values and placeholders are. An existing tectum.yaml is
never overwritten without --force, and then a backup is made first.
"""

from __future__ import annotations

import argparse
import json
import os
import stat
import sys
from pathlib import Path

from . import firstrun as fr
from . import siteconfig as sc

OK, FAILED, USAGE = 0, 1, 2

# The questions, defaults and checks are shared with the gateway's /setup page.
DEFAULT_START = fr.DEFAULT_START
NOT_MODULES = fr.NOT_MODULES
LAN_CHOICES = fr.LAN_CHOICES
QUESTIONS = fr.QUESTIONS
Question = fr.Question
Fail = fr.Refused          # a refusal with a message for the person at the keyboard
_shown = fr.shown
_host_timezone = fr.host_timezone
_check_modules = fr.check_modules
_try_set = fr.try_set


def say(text: str = "") -> None:
    print(text, flush=True)


# ── asking ───────────────────────────────────────────────────────────────────────────

class Asker:
    """defaults: never asks. tty: asks with the default pre-filled (or shown in brackets
    when line editing is not available). stream: reads one answer per line from stdin."""

    def __init__(self, mode: str):
        self.mode = mode
        self.readline = None
        if mode == "tty":
            try:
                import readline  # noqa: PLC0415 (only where a terminal is)
                self.readline = readline
            except ImportError:
                self.readline = None

    def ask(self, question: str, default: str) -> str:
        if self.mode == "defaults":
            return default
        if self.mode == "stream":
            say(f"{question} [{default}]")
            line = sys.stdin.readline()
            answer = line.rstrip("\n").strip() if line else ""
            return answer or default
        if self.readline is not None:
            self.readline.set_startup_hook(lambda: self.readline.insert_text(default))
            try:
                answer = input(f"{question}: ").strip()
            finally:
                self.readline.set_startup_hook(None)
            return answer
        answer = input(f"{question} [{default}]: ").strip()
        return answer or default


def ask_all(doc: sc.ConfigDoc, asker: Asker, start: list[str], lan: str) -> tuple[list[str], str]:
    """Ask every question, applying each answer to doc. Returns (parts to start, lan)."""
    for q in QUESTIONS:
        while True:
            default = fr.defaults(doc, start, lan)[q.key]
            text = asker.ask(q.text, default)
            if q.key == "@lan":
                text = text.lower()
            try:
                start, lan = fr.answer(doc, q, text, start, lan)
            except Fail as exc:
                if asker.mode != "tty":
                    raise Fail(f"{q.key}: {exc}" if not q.key.startswith("@") else str(exc)) from None
                say(f"  {exc}")
                continue
            break
    return start, lan


# ── init ─────────────────────────────────────────────────────────────────────────────

def _readable_by_core(path: Path, is_dir: bool) -> None:
    """Core reads config/ as another user (uid 10001): dir o+rx, file o+r. A mode that
    already lets it read is left as the owner chose."""
    if not path.exists():
        return
    mode = stat.S_IMODE(path.stat().st_mode)
    need = (stat.S_IROTH | stat.S_IXOTH) if is_dir else stat.S_IROTH
    if mode & need == need:
        return
    want = 0o755 if is_dir else 0o644
    try:
        os.chmod(path, want)
        say(f"{path}: mode {oct(mode)[2:]} -> {oct(want)[2:]} (core reads it as another user)")
    except OSError:
        say(f"tectum: {path} is mode {oct(mode)[2:]} and could not be changed: core cannot read it")


def cmd_init(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    env_path = Path(args.env_file) if args.env_file else root / sc.ENV_FILE
    config_path = Path(args.config_file) if args.config_file else root / sc.CONFIG_FILE
    example = root / sc.EXAMPLE_FILE

    if args.defaults:
        mode = "defaults"
    elif sys.stdin.isatty():
        mode = "tty"
    else:
        mode = "stream"
    asker = Asker(mode)

    extra = _check_modules(args.modules)
    start = list(DEFAULT_START)
    if args.env_file is None:
        for line in sc.secrets_layout(root):
            say(line)
    env = sc.EnvFile.read(env_path, seed=root / sc.ENV_EXAMPLE_FILE)
    # With --env-file alone (another stack's secrets, a CI run), tectum.yaml is left
    # alone, as before: it is managed with the default .env, or with --config-file.
    manage_config = args.config_file is not None or args.env_file is None
    if not manage_config and args.sets:
        raise Fail("--set changes tectum.yaml: give --config-file too when using --env-file")
    first_run = manage_config and not config_path.exists()
    lan = args.lan or "none"

    # ── tectum.yaml ──
    doc: sc.ConfigDoc | None = None
    backup: Path | None = None
    if manage_config and (first_run or args.force):
        if not example.is_file():
            raise Fail(f"{example} is missing: run this from a Tectum checkout")
        doc = sc.load(example)
        if mode == "tty":
            say("Press Enter to keep each default. Everything can be changed later with "
                "./tectum config set, or in the file.")
        start, lan = ask_all(doc, asker, start, lan)
        if args.lan:
            lan = args.lan
    elif manage_config and args.sets:
        doc = sc.load(config_path)
    if doc is not None:
        for item in args.sets:
            key, sep, raw = item.partition("=")
            if not sep:
                raise Fail(f"--set needs KEY=VALUE, not {item!r}")
            parts = sc.split_key(key)
            problems = _try_set(doc, [parts], sc.parse_value(raw, parts))
            if problems:
                raise Fail(f"--set {key}: {problems[0].message}")
        backup = fr.write_config(doc, config_path, backup_existing=config_path.exists() and args.force)
        if backup:
            say(f"{config_path}: rewritten; the previous file is kept as {backup.name}")
        elif first_run:
            say(f"{config_path}: created")
        else:
            say(f"{config_path}: updated ({len(args.sets)} setting(s))")
    elif manage_config:
        say(f"{config_path}: exists, kept. Change settings with ./tectum config set KEY=VALUE, "
            "or start over with ./tectum init --force (it backs the file up first).")
    if manage_config:
        _readable_by_core(config_path.parent, True)
        _readable_by_core(config_path, False)

    # ── .env ──
    set_lan = bool(args.lan) or (first_run and not env.get("TECTUM_LAN") and not env.get("TECTUM_BIND"))
    # COMPOSE_PROFILES and COMPOSE_FILE: added when missing (an install from before init
    # wrote them), never changed. Not with --env-file alone: that is another stack's file.
    gpu = fr.host_gpu() if manage_config else "none"
    out = fr.write_env(env, start, lan, extra_modules=extra, set_lan=set_lan,
                       set_profiles=first_run or (manage_config and args.force),
                       owner=(os.getuid(), os.getgid()) if manage_config and hasattr(os, "getuid") else None,
                       fill_compose=manage_config, gpu=gpu)
    generated, replaced, kept = out.generated, out.replaced, out.kept

    say(f"Secrets: {env_path} (mode 600): {len(generated)} generated, {len(kept)} kept"
        + (f", {len(replaced)} placeholder(s) replaced" if replaced else "")
        + ". No value is shown. Log in to pulse, and call the gateway, with "
          "TECTUM_GATEWAY_KEY from that file.")
    if "TECTUM_DB_PASSWORD" in replaced:
        say("  TECTUM_DB_PASSWORD was a placeholder and is now a real secret. If the database "
            "already ran with the old one, finish with ./tectum secrets finish-db.")
    for name, value in out.compose_added.items():
        say(f"{name}={value}: added to {env_path} (it was missing), so a plain "
            "docker compose up -d starts all of it. Edit the line to change it.")
    if gpu == "nvidia-no-toolkit" and "COMPOSE_FILE" in out.compose_added:
        say("  An NVIDIA GPU is present but the NVIDIA container toolkit is not, so "
            "compose.gpu.yaml was left out of COMPOSE_FILE (docs/INSTALL.md).")
    shown_lan = fr.lan_name(env)
    say(f"Network: {shown_lan} (TECTUM_LAN={env.get('TECTUM_LAN') or 'keyed'}, "
        f"TECTUM_BIND={env.get('TECTUM_BIND') or '127.0.0.1'}). Change it with ./tectum lan.")

    if args.gateway_keys:
        labels = _check_modules(list(args.gateway_keys))
        gw_env = sc.EnvFile.read(env_path.with_name(".env.gateway"))
        gen, rep, kep = sc.fill_secrets(gw_env, [f"GATEWAY_KEY_{lbl.upper()}" for lbl in labels])
        if gen or rep or not gw_env.existed:
            gw_env.write()
        say(f"Client keys: {gw_env.path} (mode 600): {len(gen) + len(rep)} generated, {len(kep)} kept.")
        say("Add under gateway.keys in tectum.yaml (choose the namespaces), then restart the gateway:")
        for lbl in labels:
            say(f"  - {{label: {lbl}, key_env: GATEWAY_KEY_{lbl.upper()}, namespaces: [fetch]}}")

    if env.existed and (generated or replaced) and not first_run:
        say("Restart core so it picks up new secrets:  docker compose --profile core up -d")
    if env.get("COMPOSE_PROFILES"):
        say(f"Starts: {env.get('COMPOSE_PROFILES').replace(',', ', ')} (COMPOSE_PROFILES in .env).")
    if first_run:
        say("Next: start it (the first start builds the images, a few minutes):")
        say("  docker compose up -d")
    return OK


# ── config ───────────────────────────────────────────────────────────────────────────

def _config_path(args: argparse.Namespace) -> Path:
    return Path(args.file) if args.file else Path(args.root).resolve() / sc.CONFIG_FILE


def cmd_check(args: argparse.Namespace) -> int:
    path = _config_path(args)
    failed = False
    try:
        doc = sc.load(path)
    except sc.ConfigError as exc:
        say(f"{path}: {exc}")
        doc = None
        failed = True
    if doc is not None:
        problems = sc.validate(doc)
        for p in problems:
            say(f"{path}: {p}")
        bad = sc.errors(problems)
        failed = failed or bool(bad)
        say(f"{path}: {len(bad)} error(s), {len(problems) - len(bad)} warning(s)")
    env_path = Path(args.env_file) if args.env_file else Path(args.root).resolve() / sc.ENV_FILE
    if env_path.exists():
        env = sc.EnvFile.read(env_path)
        names = [*sc.ROOT_SECRETS, *(n for n in env.names() if n.startswith("TECTUM_SECRET_") and env.get(n))]
        bad_secrets = 0
        for name in names:
            problem = sc.secret_problem(env.get(name))
            if problem:
                bad_secrets += 1
                say(f"{env_path}: error: {name} {problem}: run ./tectum init")
        mode = stat.S_IMODE(env_path.stat().st_mode)
        if mode & 0o077:
            say(f"{env_path}: warning: mode {oct(mode)[2:]}; secrets belong in a mode 600 file "
                f"(chmod 600 {env_path}, or run ./tectum init)")
        failed = failed or bad_secrets > 0
        say(f"{env_path}: {len(names)} secret(s) checked, {bad_secrets} unusable. No value is shown.")
    else:
        say(f"{env_path}: missing: run ./tectum init")
        failed = True
    say("config check: FAILED" if failed else "config check: ok")
    return FAILED if failed else OK


def cmd_set(args: argparse.Namespace) -> int:
    path = _config_path(args)
    doc = sc.load(path)
    changes = []
    for item in args.assignments:
        key, sep, raw = item.partition("=")
        if not sep:
            raise Fail(f"expected KEY=VALUE, not {item!r}")
        parts = sc.split_key(key)
        changes.append((parts, sc.parse_value(raw, parts)))
    done = fr.change_settings(doc, changes, force=args.force)
    sc.write(doc, path)
    for key, old, value in done:
        say(f"{key}: {_shown(old) if old is not None else '(not set)'} -> {_shown(value)}")
    say(f"{path}: written. Core picks the change up without a restart.")
    return OK


def cmd_get(args: argparse.Namespace) -> int:
    doc = sc.load(_config_path(args))
    try:
        value = sc.get_value(doc, args.key)
    except KeyError:
        raise Fail(f"{args.key} is not set in the file (the default applies)") from None
    if isinstance(value, (dict, list)):
        say(json.dumps(value, default=str))
    else:
        say(_shown(value))
    return OK


# ── entry point ──────────────────────────────────────────────────────────────────────

def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="./tectum", description="Tectum setup and settings.")
    ap.add_argument("--root", default=".", help=argparse.SUPPRESS)
    sub = ap.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init", help="first-run setup: settings and secrets",
                          description=__doc__.split("\n\n")[0])
    init.add_argument("--defaults", action="store_true", help="take every default; ask nothing")
    init.add_argument("--force", action="store_true",
                      help="start tectum.yaml over from the example (the old one is backed up). "
                           "Secrets that are set are never replaced")
    init.add_argument("--set", dest="sets", action="append", default=[], metavar="KEY=VALUE",
                      help="set a setting after the questions (repeatable)")
    init.add_argument("--lan", choices=sorted(LAN_CHOICES), help="network exposure (default: none)")
    init.add_argument("--env-file", help="secrets file (default: .env in the repository)")
    init.add_argument("--config-file", help="settings file (default: config/tectum.yaml)")
    init.add_argument("--gateway-key", dest="gateway_keys", action="append", default=[],
                      metavar="LABEL", help="also make a scoped client key in .env.gateway")
    init.add_argument("modules", nargs="*", help="extra modules to make secrets for")
    init.set_defaults(func=cmd_init)

    config = sub.add_parser("config", help="check or change settings")
    csub = config.add_subparsers(dest="action", required=True)
    check = csub.add_parser("check", help="validate tectum.yaml and the secrets in .env")
    check.add_argument("--file", help="settings file (default: config/tectum.yaml)")
    check.add_argument("--env-file", help="secrets file (default: .env)")
    check.set_defaults(func=cmd_check)
    setp = csub.add_parser("set", help="change settings: KEY=VALUE ...")
    setp.add_argument("assignments", nargs="+", metavar="KEY=VALUE")
    setp.add_argument("--file", help="settings file (default: config/tectum.yaml)")
    setp.add_argument("--force", action="store_true",
                      help="write even if the result has errors or names an unknown setting")
    setp.set_defaults(func=cmd_set)
    get = csub.add_parser("get", help="show one setting")
    get.add_argument("key")
    get.add_argument("--file", help="settings file (default: config/tectum.yaml)")
    get.set_defaults(func=cmd_get)
    return ap


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        return args.func(args)
    except Fail as exc:
        print(f"tectum: {exc}", file=sys.stderr)
        return FAILED
    except sc.ConfigError as exc:
        print(f"tectum: {exc}", file=sys.stderr)
        return FAILED
    except (ValueError, KeyError) as exc:
        print(f"tectum: {exc.args[0] if exc.args else exc}", file=sys.stderr)
        return FAILED
    except (KeyboardInterrupt, EOFError):
        print("\ntectum: stopped; nothing was written", file=sys.stderr)
        return FAILED


if __name__ == "__main__":
    sys.exit(main())
