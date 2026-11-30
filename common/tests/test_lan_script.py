"""./tectum lan: open and close the LAN listeners in .env (docs/LAN.md). Temp files only."""

import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "tectum"
SHELLS = [s for s in ("sh", "dash", "bash") if shutil.which(s)]
SECRET_LINE = "TECTUM_ROOT_KEY=" + "q" * 40      # a throwaway value: it must never be printed


def run(env_file, *args, shell="sh"):
    return subprocess.run([shell, str(SCRIPT), "lan", *args, "--env-file", str(env_file)],
                          capture_output=True, text=True, timeout=30)


def settings(env_file):
    return dict(line.split("=", 1) for line in env_file.read_text().splitlines()
                if line.startswith(("TECTUM_LAN", "TECTUM_BIND")))


@pytest.mark.parametrize("shell", SHELLS)
def test_open_then_keyed(tmp_path, shell):
    env = tmp_path / ".env"
    env.write_text(SECRET_LINE + "\n")
    opened = run(env, "open", "--bind", "192.0.2.5", "--host", "tectum-host.example", shell=shell)
    assert opened.returncode == 0, opened.stderr
    assert settings(env) == {"TECTUM_LAN": "open", "TECTUM_BIND": "192.0.2.5",
                             "TECTUM_LAN_HOST": "tectum-host.example"}
    assert SECRET_LINE in env.read_text().splitlines()           # the secret is untouched
    assert "q" * 40 not in opened.stdout + opened.stderr          # and never printed
    again = run(env, "open", "--bind", "192.0.2.6", shell=shell)  # replaces, never duplicates
    assert again.returncode == 0 and settings(env)["TECTUM_BIND"] == "192.0.2.6"
    assert env.read_text().count("TECTUM_LAN=") == 1
    keyed = run(env, "keyed", shell=shell)
    assert keyed.returncode == 0
    assert settings(env)["TECTUM_LAN"] == "keyed" and settings(env)["TECTUM_BIND"] == "127.0.0.1"
    assert stat_mode(env) == 0o600


def stat_mode(path):
    return path.stat().st_mode & 0o777


def test_open_without_bind_publishes_on_every_address(tmp_path):
    env = tmp_path / ".env"
    env.write_text(SECRET_LINE + "\n")
    assert run(env, "open", "--host", "tectum-host.example").returncode == 0
    assert settings(env) == {"TECTUM_LAN": "open", "TECTUM_BIND": "0.0.0.0",
                             "TECTUM_LAN_HOST": "tectum-host.example"}
    assert run(env, "open", "--bind", "0.0.0.0").returncode == 0      # saying so outright is fine too


@pytest.mark.parametrize("bad", ["127.0.0.1", "lan.example", "192.0.2.5;id"])
def test_open_refuses_an_address_the_lan_cannot_use(tmp_path, bad):
    env = tmp_path / ".env"
    env.write_text(SECRET_LINE + "\n")
    out = run(env, "open", "--bind", bad)
    assert out.returncode != 0
    assert env.read_text() == SECRET_LINE + "\n"


@pytest.mark.parametrize("bad", ["bad host", "-x", "a;b", ".lead"])
def test_open_refuses_a_host_that_is_not_a_dns_name(tmp_path, bad):
    env = tmp_path / ".env"
    env.write_text(SECRET_LINE + "\n")
    assert run(env, "open", "--bind", "192.0.2.5", "--host", bad).returncode != 0
    assert env.read_text() == SECRET_LINE + "\n"


def test_status_changes_nothing_and_a_missing_env_file_is_an_error(tmp_path):
    env = tmp_path / ".env"
    env.write_text(SECRET_LINE + "\nTECTUM_LAN=open\n")
    out = run(env, "status")
    assert out.returncode == 0 and "TECTUM_LAN=open" in out.stdout and "q" * 40 not in out.stdout
    assert env.read_text() == SECRET_LINE + "\nTECTUM_LAN=open\n"
    assert run(tmp_path / "missing.env", "status").returncode != 0
