"""Guards for every test run: the tests may not change the checkout they run in.

Tests work in temporary directories. A test that changes a mode in the checkout, or
leaves a file there, fails the run here, at the end, naming what changed. (A test once
made config/ 0700 on every run, which stopped core from reading tectum.yaml.)
"""

import stat
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent
SKIP = {".git", ".venv", "__pycache__", ".pytest_cache", "node_modules"}


def _modes() -> dict[str, int]:
    """The mode of the checkout and of every directory and file in it (but .git, .venv, caches)."""
    import os

    out = {}
    for root, dirs, names in os.walk(REPO):
        dirs[:] = [d for d in dirs if d not in SKIP]
        here = Path(root)
        out[str(here.relative_to(REPO))] = stat.S_IMODE(here.stat().st_mode)
        for name in names:
            path = here / name
            if not path.is_symlink():
                out[str(path.relative_to(REPO))] = stat.S_IMODE(path.lstat().st_mode)
    return out


def _untracked() -> set[str]:
    try:
        out = subprocess.run(["git", "status", "--porcelain", "--untracked-files=all", "--ignored"],
                             cwd=REPO, capture_output=True, text=True, timeout=60, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        return set()
    return {line[3:] for line in out.splitlines()
            if line[:2] in ("??", "!!") and not SKIP.intersection(Path(line[3:]).parts)}


@pytest.fixture(scope="session", autouse=True)
def checkout_is_left_as_it_was():
    modes, files = _modes(), _untracked()
    yield
    after = _modes()
    changed = sorted(f"{p}: {oct(m)} -> {oct(after[p])}" for p, m in modes.items()
                     if p in after and after[p] != m)
    added = sorted(_untracked() - files)
    assert changed == [], f"a test changed modes in the checkout: {changed}"
    assert added == [], f"a test left files in the checkout: {added}"
