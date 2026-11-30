"""./tectum picks a Python that can really run the CLI, and says so when it skips one.

A venv made before ruamel.yaml was a dependency, or for another checkout, used to be
picked and then crash with ModuleNotFoundError halfway through `init`. The launcher now
imports what the CLI needs (ruamel.yaml, tectum_common from this checkout) first.

Each test builds a scratch checkout (the wrapper and a copy of common/) and fake
interpreters: the base Python run with -S and the dev venv's site-packages on
PYTHONPATH, so ruamel.yaml is there but nothing else of the dev venv is.
"""

import os
import shutil
import subprocess
import sys
import sysconfig
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
BASE = getattr(sys, "_base_executable", sys.executable)
SITE = sysconfig.get_paths()["purelib"]                 # the dev venv's: ruamel.yaml is here


def checkout(tmp_path: Path) -> Path:
    root = tmp_path / "install"
    root.mkdir(parents=True)
    for name in ("tectum", "tectum.example.yaml", ".env.example"):
        shutil.copy2(REPO / name, root / name)
    shutil.copytree(REPO / "common" / "tectum_common", root / "common" / "tectum_common",
                    ignore=shutil.ignore_patterns("__pycache__"))
    return root


def fake_python(path: Path, *, ruamel: bool, extra_path: Path | None = None) -> Path:
    """An interpreter with ruamel.yaml (or without), and optionally a tectum_common."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tail = ":".join(str(p) for p in ([SITE] if ruamel else []) + ([extra_path] if extra_path else []))
    path.write_text("#!/bin/sh\n"
                    f'PYTHONPATH="${{PYTHONPATH:+$PYTHONPATH:}}{tail}" exec "{BASE}" -S "$@"\n')
    path.chmod(0o755)
    return path


def run(root: Path, bin_dir: Path, **env: str):
    base = {k: v for k, v in os.environ.items() if not k.startswith(("TECTUM_", "PYTHON", "VIRTUAL_ENV"))}
    base.update({"PATH": f"{bin_dir}:/usr/bin:/bin", "TECTUM_HOST_TZ": "UTC", "TECTUM_HOST_GPU": "none"}, **env)
    return subprocess.run(["sh", str(root / "tectum"), "config", "--help"], cwd=root, env=base,
                          capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)


def test_a_venv_without_ruamel_is_skipped_loudly_and_the_host_python_runs_it(tmp_path):
    root = checkout(tmp_path)
    fake_python(root / ".venv/bin/python", ruamel=False, extra_path=root / "common")   # the stale venv
    hostbin = tmp_path / "hostbin"
    fake_python(hostbin / "python3", ruamel=True)
    result = run(root, hostbin)
    assert result.returncode == 0, result.stderr
    assert "usage: ./tectum config" in result.stdout
    assert "cannot run the CLI (ModuleNotFoundError: No module named 'ruamel')" in result.stderr
    assert "make -C" in result.stderr and "venv" in result.stderr        # how to fix it
    assert "using the host python3 instead" in result.stderr
    assert "Traceback" not in result.stderr


def test_with_TECTUM_CLI_venv_a_stale_venv_is_an_error_that_says_why(tmp_path):
    root = checkout(tmp_path)
    fake_python(root / ".venv/bin/python", ruamel=False, extra_path=root / "common")
    result = run(root, tmp_path / "empty", TECTUM_CLI="venv")
    assert result.returncode != 0
    assert "No module named 'ruamel'" in result.stderr and "make -C" in result.stderr
    assert "Traceback" not in result.stderr


def test_a_venv_that_imports_another_checkouts_code_is_not_used(tmp_path):
    root = checkout(tmp_path)
    other = checkout(tmp_path / "elsewhere")
    fake_python(root / ".venv/bin/python", ruamel=True, extra_path=other / "common")
    result = run(root, tmp_path / "empty", TECTUM_CLI="venv")
    assert result.returncode != 0
    assert "not this checkout's" in result.stderr and str(other / "common") in result.stderr


def test_a_host_python_without_ruamel_is_refused_with_the_reason(tmp_path):
    root = checkout(tmp_path)
    hostbin = tmp_path / "hostbin"
    fake_python(hostbin / "python3", ruamel=False)
    result = run(root, hostbin, TECTUM_CLI="host")
    assert result.returncode != 0
    assert "No module named 'ruamel'" in result.stderr and "3.11+ with ruamel.yaml" in result.stderr


def test_a_healthy_venv_is_used_without_a_word(tmp_path):
    root = checkout(tmp_path)
    fake_python(root / ".venv/bin/python", ruamel=True, extra_path=root / "common")
    result = run(root, tmp_path / "empty")
    assert result.returncode == 0, result.stderr
    assert "usage: ./tectum config" in result.stdout and result.stderr == ""
