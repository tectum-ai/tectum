"""`./tectum init`: settings and secrets for a first run, safe to run again, no value printed.

Most tests run the real `./tectum` wrapper (under every shell found), which hands `init`
to the Python CLI. A scratch install is a temporary directory holding the wrapper, the
example files and a link to the dev venv, so nothing here touches the checkout.
"""

import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "tectum"
EXPECTED = [
    "TECTUM_ROOT_KEY", "TECTUM_DB_PASSWORD", "TECTUM_GATEWAY_KEY",
    "TECTUM_SECRET_GATEWAY", "TECTUM_SECRET_REASON", "TECTUM_SECRET_FETCH",
    "TECTUM_SECRET_MEMORY", "TECTUM_SECRET_SENSE", "TECTUM_SECRET_ARBITER", "TECTUM_SECRET_PULSE",
]
TOKEN = re.compile(r"^[A-Za-z0-9_-]{43}$")      # secrets.token_urlsafe(32)
VENV = REPO / ".venv"

pytestmark = pytest.mark.skipif(not (VENV / "bin" / "python").exists(), reason="needs the dev venv")


def parse(path: Path) -> dict[str, str]:
    out = {}
    for line in path.read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, _, value = line.partition("=")
            out[key] = value
    return out


def base_env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("TECTUM_", "GIT_"))}
    env.update({"TECTUM_HOST_TZ": "UTC", "TECTUM_CLI": "venv", "TZ": "UTC",
                "TECTUM_HOST_GPU": "none"}, **extra)        # whatever this host has
    return env


def run(env_file: Path, *args: str, shell: str = "sh"):
    """The repository's wrapper with --env-file: a scratch secrets file, tectum.yaml untouched."""
    return subprocess.run(
        [*shell.split(), str(SCRIPT), "init", "--env-file", str(env_file), *args],
        capture_output=True, text=True, timeout=60, env=base_env(), stdin=subprocess.DEVNULL,
    )


def make_root(tmp_path: Path) -> Path:
    root = tmp_path / "install"
    root.mkdir(parents=True)
    for name in ("tectum", "tectum.example.yaml", ".env.example"):
        shutil.copy2(REPO / name, root / name)
    (root / ".venv").symlink_to(VENV)
    return root


def tectum(root: Path, *args: str, stdin: str | None = None, shell: str = "sh", umask: str = "",
           env: dict[str, str] | None = None):
    command = [*shell.split(), str(root / "tectum"), *args]
    if umask:
        command = ["sh", "-c", f"umask {umask}; exec sh ./tectum " + " ".join(args)]
    return subprocess.run(command, cwd=root, capture_output=True, text=True, timeout=60,
                          env=base_env(**(env or {})), input=stdin if stdin is not None else "",
                          )


SHELLS = [s for s in ("sh", "dash", "bash", "ash") if shutil.which(s)]
if shutil.which("busybox"):
    SHELLS.append("busybox ash")  # the shell on Synology, Alpine and most small boxes


# ── secrets ─────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("shell", SHELLS)
def test_fresh_file_gets_every_secret_and_nothing_is_printed(tmp_path, shell):
    env = tmp_path / ".env"
    result = run(env, shell=shell)
    assert result.returncode == 0, result.stderr
    values = parse(env)
    assert [k for k in EXPECTED if k not in values] == []
    assert all(TOKEN.match(values[k]) for k in EXPECTED)
    distinct = len({values[k] for k in EXPECTED})      # a count: a failure must not print values
    assert distinct == len(EXPECTED)                   # all different
    assert stat.S_IMODE(env.stat().st_mode) == 0o600
    printed = result.stdout + result.stderr
    assert not any(values[k] in printed for k in EXPECTED)
    assert "10 generated, 0 kept" in printed
    assert printed.count(str(env)) == 1                 # where the secrets are: said once
    assert list(tmp_path.iterdir()) == [env]           # no temp file left, no tectum.yaml made


@pytest.mark.parametrize("shell", SHELLS)
def test_rerun_keeps_everything_under_every_shell(tmp_path, shell):
    env = tmp_path / ".env"
    env.write_text("TECTUM_ROOT_KEY=owner-value-long-enough-1   # mine\nTECTUM_SECRET_FETCH=\n")
    assert run(env, shell=shell).returncode == 0
    first = env.read_bytes()
    again = run(env, "weather", shell=shell)
    assert again.returncode == 0 and "1 generated, 10 kept" in again.stdout
    assert env.read_bytes().startswith(first)
    assert parse(env)["TECTUM_ROOT_KEY"].startswith("owner-value-long-enough-1")
    assert run(env, "Bad-Name", shell=shell).returncode != 0


def test_second_run_changes_nothing(tmp_path):
    env = tmp_path / ".env"
    run(env)
    before = env.read_bytes()
    result = run(env)
    assert result.returncode == 0 and env.read_bytes() == before
    assert "0 generated, 10 kept" in result.stdout


def test_existing_values_comments_and_other_lines_survive_and_placeholders_are_replaced(tmp_path):
    env = tmp_path / ".env"
    env.write_text(
        "# my notes\n"
        "TECTUM_ROOT_KEY=already-set-by-owner\n"
        "UNRELATED=keep me\n"
        "TECTUM_DB_PASSWORD=        # placeholder comment, no value\n"
        'TECTUM_SECRET_FETCH=""\n'
        "TECTUM_SECRET_MEMORY=has-a-real-value-0123   # with a comment\n"
        "TECTUM_GATEWAY_KEY=changeme\n"
    )
    result = run(env)
    assert result.returncode == 0, result.stderr
    text = env.read_text()
    values = parse(env)
    assert values["TECTUM_ROOT_KEY"] == "already-set-by-owner"
    assert "TECTUM_SECRET_MEMORY=has-a-real-value-0123   # with a comment\n" in text
    assert text.startswith("# my notes\n") and "UNRELATED=keep me\n" in text
    assert TOKEN.match(values["TECTUM_DB_PASSWORD"]) and TOKEN.match(values["TECTUM_SECRET_FETCH"])
    assert TOKEN.match(values["TECTUM_GATEWAY_KEY"])                     # the placeholder is gone
    printed = result.stdout + result.stderr
    assert "already-set-by-owner" not in printed and "changeme" not in printed
    assert "7 generated, 2 kept, 1 placeholder(s) replaced" in result.stdout


def test_a_placeholder_database_password_is_replaced_and_the_rotation_finish_is_named(tmp_path):
    env = tmp_path / ".env"
    env.write_text("TECTUM_DB_PASSWORD=password\n")
    result = run(env)
    assert result.returncode == 0 and TOKEN.match(parse(env)["TECTUM_DB_PASSWORD"])
    assert "./tectum secrets finish-db" in result.stdout


def test_extra_modules_and_name_validation(tmp_path):
    env = tmp_path / ".env"
    run(env)
    before = parse(env)
    result = run(env, "weather")
    assert result.returncode == 0
    after = parse(env)
    assert TOKEN.match(after["TECTUM_SECRET_WEATHER"])
    assert {k: after[k] for k in before} == before
    for bad in ("Bad", "has-hyphen", "core", "9lives"):
        failed = run(env, bad)
        assert failed.returncode != 0 and parse(env) == after


def test_seeds_from_env_example_so_comments_carry_over(tmp_path):
    root = make_root(tmp_path)
    result = tectum(root, "init", "--defaults")
    assert result.returncode == 0, result.stderr
    env = root / ".env"
    assert env.read_text().startswith("# Secrets only.")
    assert all(TOKEN.match(parse(env)[k]) for k in EXPECTED)


def test_env_example_holds_names_only():
    values = parse(REPO / ".env.example")
    assert set(EXPECTED) <= set(values)
    assert all(v.split("#")[0].strip() == "" for v in values.values())


# ── gateway scoped keys ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("shell", SHELLS)
def test_gateway_key_goes_into_env_gateway_without_being_printed(tmp_path, shell):
    env = tmp_path / ".env"
    result = run(env, "--gateway-key", "reader", "--gateway-key=ops", shell=shell)
    assert result.returncode == 0, result.stderr
    gateway = tmp_path / ".env.gateway"
    keys = parse(gateway)
    assert set(keys) == {"GATEWAY_KEY_READER", "GATEWAY_KEY_OPS"}
    assert all(TOKEN.match(v) for v in keys.values()) and len(set(keys.values())) == 2
    assert stat.S_IMODE(gateway.stat().st_mode) == 0o600
    printed = result.stdout + result.stderr
    assert not any(v in printed for v in [*keys.values(), *parse(env).values()])
    assert "- {label: reader, key_env: GATEWAY_KEY_READER, namespaces: [fetch]}" in printed
    assert "GATEWAY_KEY_READER" not in env.read_text()        # scoped keys stay out of .env
    assert not set(keys.values()) & set(parse(env).values())

    before = gateway.read_bytes()
    again = run(env, "--gateway-key", "reader", "--gateway-key", "third", shell=shell)
    assert again.returncode == 0 and gateway.read_bytes().startswith(before)   # never overwritten
    assert set(parse(gateway)) == {"GATEWAY_KEY_READER", "GATEWAY_KEY_OPS", "GATEWAY_KEY_THIRD"}
    assert sorted(p.name for p in tmp_path.iterdir()) == [".env", ".env.gateway"]


def test_gateway_key_label_is_validated(tmp_path):
    env = tmp_path / ".env"
    for bad in ("Bad", "has-hyphen", "9x", ""):
        assert run(env, "--gateway-key", bad).returncode != 0
    assert run(env, "--gateway-key").returncode != 0
    assert not (tmp_path / ".env.gateway").exists()


def test_generated_keys_are_accepted_by_the_services(tmp_path):
    from tectum_common.siteconfig import require_secret
    from tectum_gateway.settings import parse as parse_settings

    env = tmp_path / ".env"
    run(env, "--gateway-key", "reader")
    values = parse(env)
    assert all(require_secret(k, values) for k in EXPECTED)
    settings = parse_settings(
        {"keys": [{"label": "reader", "key_env": "GATEWAY_KEY_READER", "namespaces": ["fetch"]}]},
        parse(tmp_path / ".env.gateway"), values["TECTUM_GATEWAY_KEY"])
    assert [k.label for k in settings.keys] == ["reader"] and settings.problems == ()


# ── tectum.yaml: first run, defaults, answers, --force ──────────────────────────────

def test_enter_at_every_question_is_exactly_defaults(tmp_path):
    a, b = make_root(tmp_path / "a"), make_root(tmp_path / "b")
    defaults = tectum(a, "init", "--defaults")
    entered = tectum(b, "init", stdin="\n" * 40)         # not a terminal: answers from stdin
    assert defaults.returncode == 0 and entered.returncode == 0, entered.stderr
    assert (a / "config/tectum.yaml").read_text() == (b / "config/tectum.yaml").read_text()
    assert list(parse(a / ".env")) == list(parse(b / ".env"))      # the same names
    assert parse(a / ".env")["TECTUM_BIND"] == "127.0.0.1"         # this host only
    assert parse(a / ".env")["TECTUM_LAN"] == "keyed"
    assert parse(a / ".env")["COMPOSE_PROFILES"] == "core,gateway,reason,fetch,memory,sense,pulse,search"
    assert parse(a / ".env")["COMPOSE_FILE"] == "compose.yaml"               # no GPU here
    assert "docker compose up -d" in defaults.stdout
    assert "[" not in defaults.stdout.split("Secrets:")[0]      # --defaults asked nothing
    # Only the questions were asked: the example's text, comments and order are all there.
    example = (REPO / "tectum.example.yaml").read_text().splitlines()
    written = (a / "config/tectum.yaml").read_text().splitlines()
    assert len(written) == len(example)
    assert [i for i, (x, y) in enumerate(zip(example, written)) if x != y] == []


def test_a_fully_custom_install_from_answers(tmp_path):
    root = make_root(tmp_path)
    answers = "\n".join([
        "lab-desk",                     # site.name
        "Europe/Berlin",                # site.timezone
        "gateway reason fetch memory",  # parts to start
        "keyed",                        # LAN
        "openai",                       # model server kind
        "http://gpu.example:8000/v1",   # url
        "mxbai-embed-large",            # embedding model
        "qwen3:8b, gemma3:12b, phi4",   # contributors
        "gemma3:12b",                   # synthesis
        "48", "24", "40", "20",         # gpu total, card, budget, max model
    ]) + "\n"
    result = tectum(root, "init", stdin=answers)
    assert result.returncode == 0, result.stdout + result.stderr
    from tectum_common import siteconfig as sc

    doc = sc.load(root / "config/tectum.yaml")
    get = lambda k: sc.get_value(doc, k)   # noqa: E731
    assert get("site.name") == "lab-desk" and get("site.timezone") == "Europe/Berlin"
    assert get("models.endpoints[0].kind") == "openai"
    assert get("models.endpoints[0].url") == "http://gpu.example:8000/v1"
    assert get("models.embed.model") == get("memory.embed.model") == "mxbai-embed-large"
    assert list(get("models.contributors")) == ["qwen3:8b", "gemma3:12b", "phi4"]
    assert get("models.synthesis") == "gemma3:12b"
    assert (get("models.gpu_total_gb"), get("models.gpu_card_gb"),
            get("models.vram_budget_gb"), get("models.max_model_gb")) == (48, 24, 40, 20)
    assert sc.validate(doc) == []
    env = parse(root / ".env")
    # every shipped module has its secret (compose checks them all); only these start
    assert all(TOKEN.match(env[k]) for k in EXPECTED)
    assert env["COMPOSE_PROFILES"] == "core,gateway,reason,fetch,memory"
    assert (env["TECTUM_LAN"], env["TECTUM_BIND"]) == ("keyed", "0.0.0.0")
    # the comments on changed lines survive
    text = (root / "config/tectum.yaml").read_text()
    assert "gpu_total_gb: 48              # what the model host has" in text


def test_a_bad_answer_stops_a_scripted_install_before_anything_is_written(tmp_path):
    root = make_root(tmp_path)
    result = tectum(root, "init", stdin="lab\nUTC\n\nnone\nllama\n")
    assert result.returncode == 1
    assert "models.endpoints[0].kind" in result.stderr and "ollama | openai" in result.stderr
    assert not (root / "config" / "tectum.yaml").exists() and not (root / ".env").exists()


def test_set_flags_after_defaults_and_a_bad_one_writes_nothing(tmp_path):
    root = make_root(tmp_path)
    ok = tectum(root, "init", "--defaults", "--set", "site.name=lab",
                "--set", "models.gpu_card_gb=12", "--lan", "open")
    assert ok.returncode == 0, ok.stderr
    text = (root / "config/tectum.yaml").read_text()
    assert "  name: lab\n" in text and "gpu_card_gb: 12 " in text
    assert parse(root / ".env")["TECTUM_LAN"] == "open"

    other = make_root(tmp_path / "other")
    bad = tectum(other, "init", "--defaults", "--set", "models.gpu_card_gb=lots")
    assert bad.returncode == 1 and "must be a number" in bad.stderr
    assert not (other / "config/tectum.yaml").exists() and not (other / ".env").exists()


def test_an_existing_config_is_never_overwritten_without_force_and_is_backed_up(tmp_path):
    root = make_root(tmp_path)
    assert tectum(root, "init", "--defaults").returncode == 0
    config = root / "config" / "tectum.yaml"
    config.write_text("site: {name: mine}   # hand made\n")
    secrets_before = (root / ".env").read_bytes()

    kept = tectum(root, "init", "--defaults")
    assert kept.returncode == 0 and "exists, kept" in kept.stdout
    assert config.read_text() == "site: {name: mine}   # hand made\n"

    forced = tectum(root, "init", "--defaults", "--force")
    assert forced.returncode == 0, forced.stderr
    backups = sorted((root / "config").glob("tectum.yaml.bak-*"))
    assert len(backups) == 1 and backups[0].read_text() == "site: {name: mine}   # hand made\n"
    assert config.read_text() == (REPO / "tectum.example.yaml").read_text()   # time zone: UTC
    assert (root / ".env").read_bytes() == secrets_before        # --force never touches secrets
    assert "previous file is kept as" in forced.stdout


def test_config_is_readable_by_core_whatever_the_umask_and_is_repaired_if_not(tmp_path):
    """core reads config/ from inside its container as uid 10001. A config directory made
    under umask 077 would be 0700, and every module would run on its defaults."""
    root = make_root(tmp_path)
    config_dir, config = root / "config", root / "config" / "tectum.yaml"

    def mode(path):
        return stat.S_IMODE(path.stat().st_mode)

    first = tectum(root, "init", "--defaults", umask="077")
    assert first.returncode == 0, first.stderr
    assert mode(config_dir) == 0o755 and mode(config) == 0o644
    assert mode(root / ".env") == 0o600                     # the secrets stay private
    assert " -> " not in first.stdout                       # nothing needed repairing

    config_dir.chmod(0o700)
    config.chmod(0o600)
    repaired = tectum(root, "init", "--defaults", umask="077")
    assert repaired.returncode == 0, repaired.stderr
    assert mode(config_dir) == 0o755 and mode(config) == 0o644
    assert "config: mode 700 -> 755 (core reads it as another user)" in repaired.stdout
    assert "tectum.yaml: mode 600 -> 644" in repaired.stdout

    config_dir.chmod(0o775)
    config.chmod(0o664)
    quiet = tectum(root, "init", "--defaults")
    assert mode(config_dir) == 0o775 and mode(config) == 0o664 and " -> " not in quiet.stdout


# ── config check / set / get ────────────────────────────────────────────────────────

def test_config_check_names_each_problem_and_never_a_secret(tmp_path):
    root = make_root(tmp_path)
    assert tectum(root, "init", "--defaults").returncode == 0
    good = tectum(root, "config", "check")
    assert good.returncode == 0 and "config check: ok" in good.stdout

    config = root / "config" / "tectum.yaml"
    config.write_text(config.read_text().replace("gpu_card_gb: 24 ", "gpu_card_gb: big")
                      .replace("rate_limit_rpm:", "rate_limit_rpn:"))
    env = root / ".env"
    env.write_text(env.read_text().replace(parse(env)["TECTUM_SECRET_FETCH"], "changeme"))
    env.chmod(0o644)
    bad = tectum(root, "config", "check")
    out = bad.stdout
    assert bad.returncode == 1 and "config check: FAILED" in out
    assert re.search(r"line \d+: models.gpu_card_gb: must be a number, not the text \"big\"", out)
    assert "gateway.rate_limit_rpn: is not a known setting" in out and "rate_limit_rpm" in out
    assert "TECTUM_SECRET_FETCH is a placeholder" in out and "changeme" not in out
    assert "mode 644" in out
    assert not any(v in out for v in parse(env).values() if len(v) > 20)


def test_config_set_keeps_a_hand_edited_file_except_the_one_line(tmp_path):
    root = make_root(tmp_path)
    config = root / "config" / "tectum.yaml"
    config.parent.mkdir()
    hand = (
        "# my own notes at the top\n"
        "site:\n"
        "    name: mine        # what pulse shows\n"
        "    timezone: UTC\n"
        "\n"
        "models:\n"
        "    endpoints:\n"
        "        -   name: local\n"
        "            url: http://host.docker.internal:11434   # the box under the desk\n"
        "    contributors: [a, b]\n"
        "my_own_section: {keep: true}   # not Tectum's\n"
    )
    config.write_text(hand)
    result = tectum(root, "config", "set", "site.name=lab", "models.endpoints[0].url=http://gpu.example:11434")
    assert result.returncode == 0, result.stderr
    after = config.read_text().splitlines()
    before = hand.splitlines()
    changed = [i for i, (x, y) in enumerate(zip(before, after)) if x != y]
    assert len(after) == len(before) and changed == [2, 8]
    # the comments stay, at the column they were at
    assert after[2].startswith("    name: lab ") and after[2].index("#") == before[2].index("#")
    assert after[8].startswith("            url: http://gpu.example:11434 ")
    assert after[8].endswith("# the box under the desk")
    assert "site.name: mine -> lab" in result.stdout
    got = tectum(root, "config", "get", "models.contributors")
    assert got.returncode == 0 and got.stdout.strip() == '["a", "b"]'


def test_config_set_refuses_what_would_be_invalid_or_unknown_and_writes_nothing(tmp_path):
    root = make_root(tmp_path)
    assert tectum(root, "init", "--defaults").returncode == 0
    config = root / "config" / "tectum.yaml"
    before = config.read_bytes()
    bad = tectum(root, "config", "set", "reason.grounding=sometimes")
    assert bad.returncode == 1 and "auto | always | never" in bad.stderr
    typo = tectum(root, "config", "set", "reason.grundings=auto")
    assert typo.returncode == 1 and "not a known setting" in typo.stderr
    assert config.read_bytes() == before
    forced = tectum(root, "config", "set", "--force", "my_section.anything=1")
    assert forced.returncode == 0 and "my_section:" in config.read_text()
    text = tectum(root, "config", "set", "site.name=007")       # text stays text, not 7
    assert text.returncode == 0, text.stderr
    from tectum_common import siteconfig as sc
    assert sc.get_value(sc.load(config), "site.name") == "007"


# ── the wrapper where no Python and no docker exist ─────────────────────────────────

@pytest.mark.container
def test_under_busybox_init_says_what_it_needs(tmp_path):
    """busybox ash with no python3 and no docker: init cannot run, and says what it
    needs; the sh-only commands still work. `make test-ash` (needs docker)."""
    image = os.environ.get("TECTUM_ASH_IMAGE", "busybox:stable")

    def in_container(*command: str):
        return subprocess.run(
            ["docker", "run", "--rm", "--network", "none",
             "--user", f"{os.getuid()}:{os.getgid()}",
             "-v", f"{SCRIPT}:/repo/tectum:ro", "-v", f"{tmp_path}:/work", "-w", "/work",
             image, *command],
            capture_output=True, text=True, timeout=180,
        )

    which = in_container("/bin/busybox", "ash", "-c", "busybox | head -n 1")
    assert which.returncode == 0 and "BusyBox" in which.stdout
    init = in_container("/bin/busybox", "ash", "/repo/tectum", "init", "--defaults")
    assert init.returncode == 1
    assert "need Python 3.11+ with ruamel.yaml, or docker" in init.stderr
    (tmp_path / ".env").write_text("TECTUM_LAN=keyed\n")
    lan = in_container("/bin/busybox", "ash", "/repo/tectum", "lan", "status", "--env-file", "/work/.env")
    assert lan.returncode == 0 and "TECTUM_LAN=keyed" in lan.stdout


# ── an install from before init wrote COMPOSE_PROFILES / COMPOSE_FILE ──────────────

OLD_ENV = "TECTUM_ROOT_KEY=owner-value-long-enough-1\nTECTUM_LAN=keyed\nTECTUM_BIND=0.0.0.0\n"
ALL_PARTS = "core,gateway,reason,fetch,memory,sense,pulse,search"


def old_install(tmp_path: Path, env_text: str = OLD_ENV) -> Path:
    """tectum.yaml there, and a plain .env with no COMPOSE_* line, as before secrets/."""
    root = make_root(tmp_path)
    (root / "config").mkdir()
    shutil.copy2(REPO / "tectum.example.yaml", root / "config/tectum.yaml")
    (root / ".env").write_text(env_text)
    (root / ".env").chmod(0o600)
    return root


@pytest.mark.parametrize("gpu, parts, files", [
    ("none", ALL_PARTS, "compose.yaml"),
    ("nvidia", ALL_PARTS + ",arbiter", "compose.yaml:compose.gpu.yaml"),
    ("nvidia-no-toolkit", ALL_PARTS + ",arbiter", "compose.yaml"),
])
def test_init_on_an_old_install_adds_the_compose_lines_a_plain_up_needs(tmp_path, gpu, parts, files):
    root = old_install(tmp_path)
    result = tectum(root, "init", env={"TECTUM_HOST_GPU": gpu})
    assert result.returncode == 0, result.stdout + result.stderr
    assert (root / ".env").is_symlink() and (root / "secrets/.env").is_file()   # moved in
    env = parse(root / ".env")
    assert env["COMPOSE_PROFILES"] == parts and env["COMPOSE_FILE"] == files
    assert env["TECTUM_ROOT_KEY"] == "owner-value-long-enough-1"                 # kept
    assert (env["TECTUM_LAN"], env["TECTUM_BIND"]) == ("keyed", "0.0.0.0")
    assert f"COMPOSE_PROFILES={parts}: added" in result.stdout
    assert f"COMPOSE_FILE={files}: added" in result.stdout
    assert ("NVIDIA container toolkit is not" in result.stdout) == (gpu == "nvidia-no-toolkit")
    assert "owner-value-long-enough-1" not in result.stdout + result.stderr
    again = tectum(root, "init", env={"TECTUM_HOST_GPU": gpu})
    assert again.returncode == 0 and "added" not in again.stdout                 # once


def test_init_never_changes_compose_lines_that_are_set(tmp_path):
    root = old_install(tmp_path, OLD_ENV + "COMPOSE_PROFILES=core,gateway  # mine\n"
                                           "COMPOSE_FILE=compose.yaml:compose.hostctl.yaml\n")
    result = tectum(root, "init", env={"TECTUM_HOST_GPU": "nvidia"})
    assert result.returncode == 0, result.stderr
    text = (root / "secrets/.env").read_text()
    assert "COMPOSE_PROFILES=core,gateway  # mine\n" in text
    assert "COMPOSE_FILE=compose.yaml:compose.hostctl.yaml\n" in text
    assert ": added" not in result.stdout


def test_init_adds_only_the_missing_one(tmp_path):
    root = old_install(tmp_path, OLD_ENV + "COMPOSE_PROFILES=core,gateway,memory\n")
    assert tectum(root, "init", env={"TECTUM_HOST_GPU": "nvidia"}).returncode == 0
    env = parse(root / ".env")
    assert env["COMPOSE_PROFILES"] == "core,gateway,memory"
    assert env["COMPOSE_FILE"] == "compose.yaml:compose.gpu.yaml"


def test_init_with_env_file_alone_adds_no_compose_lines(tmp_path):
    env = tmp_path / ".env"
    assert run(env).returncode == 0
    assert not any(k.startswith("COMPOSE_") for k in parse(env))
