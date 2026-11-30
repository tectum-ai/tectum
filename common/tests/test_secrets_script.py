"""`./tectum secrets`: the optional sealed copy (SOPS + age) and rotation.

sops and age are not needed to run these tests: stand-ins on PATH record how they were
called, so the tests can show that no secret value is ever put on a command line."""

import json
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "tectum"
HEX64 = re.compile(r"^[0-9a-f]{64}$")
# What ./tectum init generates by default (the same list its own tests check).
INIT_SECRETS = ["TECTUM_ROOT_KEY", "TECTUM_DB_PASSWORD", "TECTUM_GATEWAY_KEY"] + [
    f"TECTUM_SECRET_{m.upper()}" for m in re.search(
        r'^DEFAULT_MODULES="([^"]*)"', SCRIPT.read_text(), re.M).group(1).split()]
# Assembled here so that this file does not itself look like it holds a key.
FAKE_PRIVATE = "AGE-SECRET-" + "KEY-1" + "Q" * 58
FAKE_PUBLIC = "age1" + "p" * 58

FAKE_AGE_KEYGEN = f"""#!/bin/sh
echo "age-keygen $*" >> "$TOOL_LOG"
if [ "$1" = "-o" ]; then
    [ ! -e "$2" ] || exit 1
    printf '# public key: {FAKE_PUBLIC}\\n{FAKE_PRIVATE}\\n' > "$2"
    echo "Public key: {FAKE_PUBLIC}" >&2
elif [ "$1" = "-y" ]; then
    grep -q AGE-SECRET "$2" || exit 1
    echo "{FAKE_PUBLIC}"
fi
"""
# A stand-in for sops: "encrypts" by reversing each value, and needs the key file to undo it.
# Like the real one, it does not keep blank lines.
FAKE_SOPS = """#!/bin/sh
echo "sops $*" >> "$TOOL_LOG"
echo "SOPS_AGE_KEY_FILE=${SOPS_AGE_KEY_FILE:-}" >> "$TOOL_LOG"
mode=""; for a in "$@"; do case "$a" in --encrypt|--decrypt) mode=$a;; esac; file=$a; done
if [ "$mode" = "--encrypt" ]; then
    while IFS= read -r line; do
        case "$line" in
            "") ;;
            "#"*) printf '%s\\n' "$line" ;;
            *=*) printf '%s=ENC[AES256_GCM,data:%s,type:str]\\n' "${line%%=*}" "$(printf '%s' "${line#*=}" | rev)" ;;
        esac
    done < "$file"
    echo "sops_version=0.0.0-fake"
elif [ "$mode" = "--decrypt" ]; then
    [ -f "${SOPS_AGE_KEY_FILE:-/nonexistent}" ] || { echo "no key" >&2; exit 1; }
    while IFS= read -r line; do
        case "$line" in
            sops_*) ;;
            *=ENC*) v=${line#*data:}; v=${v%,type:str]}; printf '%s=%s\\n' "${line%%=*}" "$(printf '%s' "$v" | rev)" ;;
            *) printf '%s\\n' "$line" ;;
        esac
    done < "$file"
fi
"""


def no_blanks(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if line.strip())


def parse(path: Path) -> dict[str, str]:
    out = {}
    for line in path.read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, _, value = line.partition("=")
            out[key] = value
    return out


INIT_ROOT = ("TECTUM_ROOT_KEY", "TECTUM_DB_PASSWORD", "TECTUM_GATEWAY_KEY")


class Box:
    """A scratch directory with its own .env, a HOME of its own, and stand-in tools."""

    def __init__(self, tmp_path: Path, tools: bool = True):
        self.dir = tmp_path / "site"
        self.dir.mkdir()
        self.home = tmp_path / "home"
        self.home.mkdir()
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        self.log = tmp_path / "tools.log"
        self.log.write_text("")
        if tools:
            for name, body in (("age-keygen", FAKE_AGE_KEYGEN), ("sops", FAKE_SOPS)):
                (self.bin / name).write_text(body)
                (self.bin / name).chmod(0o755)
        self.env = self.dir / ".env"
        self.key = self.home / ".config" / "tectum" / "age.key"

    def run(self, *args: str, shell: str = "sh"):
        env = {"PATH": f"{self.bin}:/usr/bin:/bin", "HOME": str(self.home), "TOOL_LOG": str(self.log)}
        return subprocess.run([*shell.split(), str(SCRIPT), *args], capture_output=True, text=True,
                              timeout=30, env=env, cwd=self.dir)

    def init(self, *args: str):
        result = self.run("init", "--env-file", str(self.env), *args)
        assert result.returncode == 0, result.stderr
        return result

    def secrets(self, *args: str, shell: str = "sh"):
        return self.run("secrets", *args, shell=shell)

    def values(self) -> list[str]:
        files = [self.env, self.dir / ".env.gateway", self.dir / ".env.prev", self.dir / ".env.gateway.prev"]
        return [v for f in files if f.exists() for k, v in parse(f).items()
                if v and (k.startswith(("TECTUM_SECRET_", "GATEWAY_KEY_")) or k in INIT_ROOT)]


@pytest.fixture
def box(tmp_path):
    return Box(tmp_path)


SHELLS = [s for s in ("sh", "dash", "bash", "ash") if shutil.which(s)]
if shutil.which("busybox"):
    SHELLS.append("busybox ash")


def test_plain_env_keeps_working_when_sops_is_not_used(tmp_path):
    box = Box(tmp_path, tools=False)             # no sops, no age anywhere
    box.init()
    count = len(parse(box.env))                  # a count: a failure must not print values
    assert count == len(INIT_SECRETS) and not list(box.dir.glob("*.sops"))
    rotated = box.secrets("rotate", "fetch", "--env-file", str(box.env))
    assert rotated.returncode == 0               # rotation needs neither tool
    for command in (["init"], ["seal", "--env-file", str(box.env)]):
        result = box.secrets(*command)
        assert result.returncode == 1 and "not found" in result.stderr or "no age key" in result.stderr
    assert "a plain .env works without" in box.secrets("init").stderr


def test_secrets_init_makes_a_key_outside_the_repository_and_never_overwrites_it(box):
    result = box.secrets("init")
    assert result.returncode == 0, result.stderr
    assert box.key.exists() and stat.S_IMODE(box.key.stat().st_mode) == 0o600
    assert stat.S_IMODE(box.key.parent.stat().st_mode) == 0o700
    assert str(box.key) in result.stdout and FAKE_PUBLIC in result.stdout       # the public key is fine to show
    assert FAKE_PRIVATE not in result.stdout + result.stderr                    # the private one never
    assert "BACK THIS FILE UP" in result.stdout
    again = box.secrets("init")
    assert again.returncode == 1 and "never overwritten" in again.stderr
    assert FAKE_PRIVATE in box.key.read_text()
    # another place is honoured, by option or by variable
    elsewhere = box.home / "keys" / "other.key"
    assert box.secrets("init", "--key-file", str(elsewhere)).returncode == 0 and elsewhere.exists()
    # a directory that already exists is used as it is, never chmodded: it may be shared
    shared = box.home / "shared"
    shared.mkdir(mode=0o755)
    shared.chmod(0o755)
    assert box.secrets("init", "--key-file", str(shared / "k.key")).returncode == 0
    assert stat.S_IMODE(shared.stat().st_mode) == 0o755
    assert stat.S_IMODE((shared / "k.key").stat().st_mode) == 0o600


def test_a_key_path_inside_the_repository_is_refused_before_anything_is_touched(tmp_path):
    """A sealed file beside its key is not sealed, so the repository is refused. The check
    used to come after `mkdir -p` and `chmod 700` of the key's directory: refusing
    <repo>/config/age.key left config/ at 0700 (core could no longer read tectum.yaml),
    and refusing ./age.key did the same to the repository itself. This runs against a
    copy of the script in a scratch repository, never against the real checkout."""
    repo = tmp_path / "repo"
    (repo / "config").mkdir(parents=True)
    shutil.copy(SCRIPT, repo / "tectum")
    (repo / "config" / "tectum.yaml").write_text("site: {name: test}\n")
    for path in (repo, repo / "config"):
        path.chmod(0o755)
    (repo / "config" / "tectum.yaml").chmod(0o644)
    box = Box(tmp_path)

    def snapshot():
        return sorted((str(p.relative_to(tmp_path)), stat.S_IMODE(p.lstat().st_mode))
                      for p in [repo, *repo.rglob("*")])

    def init(key):
        return subprocess.run(["sh", str(repo / "tectum"), "secrets", "init", "--key-file", key],
                              capture_output=True, text=True, timeout=30, cwd=repo,
                              env={"PATH": f"{box.bin}:/usr/bin:/bin", "HOME": str(box.home),
                                   "TOOL_LOG": str(box.log)})

    before = snapshot()
    (tmp_path / "into-repo").symlink_to(repo / "config")      # a way in from outside
    for key in ("config/age.key", "age.key", "./age.key", "new/dir/age.key", str(repo / "config" / "age.key"),
                str(repo / "x" / "y" / "age.key"), str(repo), str(tmp_path / "into-repo" / "age.key")):
        result = init(key)
        assert result.returncode == 1 and "may not be kept inside the repository" in result.stderr, key
        assert snapshot() == before, key            # no directory made, no mode changed
    # ".." is refused outright: it cannot be judged before the directories exist
    dotted = init(str(tmp_path / "nowhere" / ".." / "age.key"))
    assert dotted.returncode == 1 and "may not contain '..'" in dotted.stderr
    assert box.log.read_text() == ""               # age-keygen was never even run


@pytest.mark.parametrize("shell", SHELLS)
def test_seal_then_open_round_trips_and_no_value_reaches_a_command_line(box, shell):
    box.init("--gateway-key", "reader")
    box.secrets("init")
    before = {f.name: f.read_text() for f in (box.env, box.dir / ".env.gateway")}
    secrets = box.values()
    count = len(secrets)                         # a count: a failure must not print values
    assert count == len(INIT_SECRETS) + 1        # and the scoped key

    sealed = box.secrets("seal", "--env-file", str(box.env), shell=shell)
    assert sealed.returncode == 0, sealed.stderr
    for name in (".env.sops", ".env.gateway.sops"):
        text = (box.dir / name).read_text()
        assert "ENC[" in text and not any(v in text for v in secrets), name     # no plain value inside
        assert stat.S_IMODE((box.dir / name).stat().st_mode) == 0o644           # meant to be committed
    assert "may be committed" in sealed.stdout
    assert {f.name: f.read_text() for f in (box.env, box.dir / ".env.gateway")} == before   # plain files untouched

    box.env.unlink()
    (box.dir / ".env.gateway").unlink()
    opened = box.secrets("open", "--env-file", str(box.env), shell=shell)
    assert opened.returncode == 0, opened.stderr
    # every name, value and comment is back; sops does not keep blank lines
    assert {f.name: no_blanks(f.read_text()) for f in (box.env, box.dir / ".env.gateway")} == {
        name: no_blanks(text) for name, text in before.items()}
    assert parse(box.env) == {k: v for k, v in (line.split("=", 1) for line in before[".env"].splitlines()
                                                if "=" in line and not line.startswith("#"))}
    assert stat.S_IMODE(box.env.stat().st_mode) == 0o600
    assert stat.S_IMODE((box.dir / ".env.gateway").stat().st_mode) == 0o600

    printed = sealed.stdout + sealed.stderr + opened.stdout + opened.stderr
    calls = box.log.read_text()
    assert not any(v in printed for v in secrets)          # nothing printed
    assert not any(v in calls for v in secrets)            # nothing on a command line
    assert FAKE_PRIVATE not in calls + printed
    assert f"--age {FAKE_PUBLIC}" in calls                 # the recipient is the public key
    assert "--input-type dotenv --output-type dotenv" in calls
    assert f"SOPS_AGE_KEY_FILE={box.key}" in calls         # the key is named by path, for decrypting
    assert sorted(p.name for p in box.dir.iterdir()) == [".env", ".env.gateway", ".env.gateway.sops", ".env.sops"]


def test_open_never_silently_replaces_a_plain_file_that_differs(box):
    box.init()
    box.secrets("init")
    assert box.secrets("seal", "--env-file", str(box.env)).returncode == 0
    # the same settings (the sealed copy has lost the blank lines, nothing else): fine
    assert "\n\n" in box.env.read_text() and "\n\n" not in (box.dir / ".env.sops").read_text()
    untouched = box.env.read_text()
    assert box.secrets("open", "--env-file", str(box.env)).returncode == 0
    assert not (box.dir / ".env.prev").exists()
    assert no_blanks(box.env.read_text()) == no_blanks(untouched)
    box.secrets("rotate", "memory", "--env-file", str(box.env))                # now .env is newer
    (box.dir / ".env.prev").unlink()
    newer = box.env.read_text()
    refused = box.secrets("open", "--env-file", str(box.env))
    assert refused.returncode == 1 and "differs from the sealed copy" in refused.stderr
    assert box.env.read_text() == newer and not list(box.dir.glob("*.tmp.*"))
    forced = box.secrets("open", "--env-file", str(box.env), "--force")
    assert forced.returncode == 0 and box.env.read_text() != newer
    assert (box.dir / ".env.prev").read_text() == newer                        # what was replaced is kept
    # the wrong key, or none: said plainly, and nothing is written
    box.env.unlink()
    missing = box.secrets("open", "--env-file", str(box.env), "--key-file", str(box.home / "nope.key"))
    assert missing.returncode == 1 and "no age key" in missing.stderr and not box.env.exists()
    assert box.secrets("open", "--env-file", str(box.dir / "other.env")).returncode == 1


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("target, var, file, restart", [
    (["fetch"], "TECTUM_SECRET_FETCH", ".env",
     ["1. docker compose up -d core", "2. docker compose up -d fetch fetch-worker"]),
    (["reason"], "TECTUM_SECRET_REASON", ".env",
     ["1. docker compose up -d core", "2. docker compose up -d reason reason-worker"]),
    (["memory"], "TECTUM_SECRET_MEMORY", ".env",
     ["1. docker compose up -d core", "2. docker compose up -d memory"]),
    (["module", "gateway"], "TECTUM_SECRET_GATEWAY", ".env",
     ["1. docker compose up -d core", "2. docker compose up -d gateway"]),
    (["root"], "TECTUM_ROOT_KEY", ".env", ["1. docker compose up -d core"]),
    (["gateway"], "TECTUM_GATEWAY_KEY", ".env", ["1. docker compose up -d gateway"]),
    (["gateway-key", "reader"], "GATEWAY_KEY_READER", ".env.gateway", ["1. docker compose up -d gateway"]),
])
def test_rotate_replaces_exactly_one_secret_and_says_what_to_restart_in_order(
        box, shell, target, var, file, restart):
    box.init("--gateway-key", "reader")
    before = {**parse(box.env), **parse(box.dir / ".env.gateway")}
    result = box.secrets("rotate", *target, "--env-file", str(box.env), shell=shell)
    assert result.returncode == 0, result.stderr
    after = {**parse(box.env), **parse(box.dir / ".env.gateway")}
    assert [k for k in before if before[k] != after[k]] == [var]               # that one, and only that one
    assert HEX64.match(after[var]) and set(after) == set(before)
    printed = result.stdout + result.stderr
    assert not any(v in printed for v in box.values())                         # neither old nor new value
    assert f"{var} replaced" in printed and "The value was not printed." in printed
    steps = [line.strip() for line in result.stdout.splitlines() if re.match(r"\s+\d\. ", line)]
    assert [s.split("  ")[0].strip() for s in steps] == restart                # which services, in which order
    assert len(steps) == len(restart)
    path = box.dir / file
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    prev = box.dir / (file + ".prev")
    assert parse(prev)[var] == before[var] and stat.S_IMODE(prev.stat().st_mode) == 0o600   # can be undone
    assert not list(box.dir.glob("*.tmp.*"))
    if var == "TECTUM_ROOT_KEY":
        assert "Nothing else needs a restart" in printed
    if var.endswith("GATEWAY_KEY") or var.startswith("GATEWAY_KEY_"):
        assert "401" in printed and "read it" in printed


def test_rotate_refuses_what_it_cannot_do_and_changes_nothing(box):
    box.init()
    before = box.env.read_text()
    for args, said in (
        ([], "rotate what?"),
        (["core"], "core has no module secret"),
        (["module", "core"], "core has no module secret"),
        (["nosuch"], "nothing to rotate"),
        (["Bad-Name"], "invalid module name"),
        (["gateway-key"], "needs the key's label"),
        (["gateway-key", "reader"], "run ./tectum init first"),     # there is no .env.gateway
        (["root", "extra"], "takes no further argument"),
        (["fetch", "extra"], "too many arguments"),
        (["--loud", "fetch"], "unknown option"),
    ):
        result = box.secrets("rotate", *args, "--env-file", str(box.env))
        assert result.returncode == 1 and said in result.stderr, (args, result.stderr)
    assert box.env.read_text() == before and not (box.dir / ".env.prev").exists()
    assert box.secrets("rotate", "fetch", "--env-file", str(box.dir / "missing.env")).returncode == 1
    assert box.secrets("explode").returncode == 1
    assert "rotate" in box.secrets("--help").stdout and box.secrets().returncode == 0


def test_rotate_reminds_to_seal_again_when_a_sealed_copy_exists(box):
    box.init()
    box.secrets("init")
    box.secrets("seal", "--env-file", str(box.env))
    result = box.secrets("rotate", "sense", "--env-file", str(box.env))
    assert ".env.sops still holds the OLD value" in result.stdout and "./tectum secrets seal" in result.stdout
    old = parse(box.dir / ".env.prev")["TECTUM_SECRET_SENSE"]
    assert old[::-1] in (box.dir / ".env.sops").read_text()        # the stand-in's "encryption" of the old value
    box.secrets("seal", "--env-file", str(box.env))
    assert old[::-1] not in (box.dir / ".env.sops").read_text()


REAL = {tool: shutil.which(tool) for tool in ("sops", "age-keygen")}


@pytest.mark.skipif(not all(REAL.values()), reason="sops and age are not installed")
def test_the_real_sops_and_age_seal_and_open(tmp_path):
    """The same round trip with the real programs, wherever they are installed: the command
    lines the script uses are the ones sops and age accept, the sealed files hold no plain
    value, a second key cannot open them, and rotation's reminder to seal again is true."""
    box = Box(tmp_path, tools=False)
    for tool, path in REAL.items():
        (box.bin / tool).symlink_to(path)
    box.init("--gateway-key", "reader")
    assert box.secrets("init").returncode == 0
    assert box.key.read_text().count("AGE-SECRET-" + "KEY-1") == 1
    before = {f.name: f.read_text() for f in (box.env, box.dir / ".env.gateway")}
    secrets = box.values()
    count = len(secrets)                         # a count: a failure must not print values
    assert count == len(INIT_SECRETS) + 1        # and the scoped key

    sealed = box.secrets("seal", "--env-file", str(box.env))
    assert sealed.returncode == 0, sealed.stderr
    for name in (".env.sops", ".env.gateway.sops"):
        text = (box.dir / name).read_text()
        assert "ENC[AES256_GCM" in text and "sops_age__list_0__map_recipient" in text
        assert not any(v in text for v in secrets), name
        for line in text.splitlines():                       # every value is ciphertext
            if "=" in line and not line.startswith(("#", "sops_")):
                assert line.split("=", 1)[1].startswith("ENC["), line.split("=", 1)[0]

    box.env.unlink()
    (box.dir / ".env.gateway").unlink()
    opened = box.secrets("open", "--env-file", str(box.env))
    assert opened.returncode == 0, opened.stderr
    for f in (box.env, box.dir / ".env.gateway"):
        assert no_blanks(f.read_text()) == no_blanks(before[f.name])      # names, values, comments
        assert stat.S_IMODE(f.stat().st_mode) == 0o600
    assert box.secrets("open", "--env-file", str(box.env)).returncode == 0   # again: same settings, no fuss
    assert not any(v in sealed.stdout + sealed.stderr + opened.stdout + opened.stderr for v in secrets)

    # another key cannot open them, and nothing is written when it fails
    other = box.home / "other.key"
    assert box.secrets("init", "--key-file", str(other)).returncode == 0
    box.env.unlink()
    wrong = box.secrets("open", "--env-file", str(box.env), "--key-file", str(other))
    assert wrong.returncode == 1 and "could not decrypt" in wrong.stderr and not box.env.exists()
    assert not list(box.dir.glob("*.tmp.*"))

    # after a rotation the sealed copy is stale until it is sealed again
    assert box.secrets("open", "--env-file", str(box.env)).returncode == 0
    rotated = box.secrets("rotate", "fetch", "--env-file", str(box.env))
    assert ".env.sops still holds the OLD value" in rotated.stdout
    stale = box.secrets("open", "--env-file", str(box.env))
    assert stale.returncode == 1 and "differs from the sealed copy" in stale.stderr
    assert box.secrets("seal", "--env-file", str(box.env)).returncode == 0
    assert box.secrets("open", "--env-file", str(box.env)).returncode == 0


@pytest.mark.parametrize("shell", SHELLS)
def test_rotate_db_keeps_the_old_password_for_core_until_finish_db(box, shell):
    """Postgres takes its superuser password only when the volume is first made, so the
    old one is kept (for core only) until core has set the new one."""
    box.init()
    old = parse(box.env)["TECTUM_DB_PASSWORD"]
    others = {k: v for k, v in parse(box.env).items() if k != "TECTUM_DB_PASSWORD"}
    result = box.secrets("rotate", "db", "--env-file", str(box.env), shell=shell)
    assert result.returncode == 0, result.stderr
    after = parse(box.env)
    changed = after["TECTUM_DB_PASSWORD"] != old
    kept_old = after.get("TECTUM_DB_PASSWORD_PREVIOUS") == old
    assert changed and kept_old and HEX64.match(after["TECTUM_DB_PASSWORD"]) is not None
    assert {k: v for k, v in after.items() if k not in ("TECTUM_DB_PASSWORD", "TECTUM_DB_PASSWORD_PREVIOUS")} == others
    printed = result.stdout + result.stderr
    leaked = [v for v in (old, after["TECTUM_DB_PASSWORD"]) if v in printed]
    assert leaked == []
    assert "docker compose up -d --no-deps core" in printed and "./tectum secrets finish-db" in printed
    assert stat.S_IMODE(box.env.stat().st_mode) == 0o600 and not list(box.dir.glob("*.tmp.*"))
    # a second rotation before the first is finished would lose the only password that works
    again = box.secrets("rotate", "db", "--env-file", str(box.env), shell=shell)
    assert again.returncode == 1 and "not finished" in again.stderr
    assert parse(box.env)["TECTUM_DB_PASSWORD_PREVIOUS"] == old
    finished = box.secrets("finish-db", "--env-file", str(box.env), shell=shell)
    assert finished.returncode == 0 and "TECTUM_DB_PASSWORD_PREVIOUS removed" in finished.stdout
    final = parse(box.env)
    assert "TECTUM_DB_PASSWORD_PREVIOUS" not in final and final["TECTUM_DB_PASSWORD"] == after["TECTUM_DB_PASSWORD"]
    assert box.secrets("finish-db", "--env-file", str(box.env), shell=shell).returncode == 1
    assert box.secrets("rotate", "db", "--env-file", str(box.env), shell=shell).returncode == 0   # free again
    assert box.secrets("rotate", "db", "extra", "--env-file", str(box.env)).returncode == 1
