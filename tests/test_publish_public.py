"""scripts/publish-public.sh: one fresh commit, scanned, pushed only with a dedicated key.

Every test runs offline. Sources are throwaway git repositories, the GitHub id is given
with --author-id (so the vault and the network are never touched), HOME points at a
temporary directory, and "remotes" are local bare repositories.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "publish-public.sh"
TERM = "zz-not-a-real-site-zz"
ID = "4242"

pytestmark = pytest.mark.skipif(
    any(shutil.which(t) is None for t in ("bash", "git", "tar", "gitleaks", "ssh-keygen")),
    reason="needs bash, git, tar, gitleaks and ssh-keygen",
)


def clean_env(home: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("GIT_", "TECTUM_", "PUBLISH_", "GITHUB_"))}
    env["HOME"] = str(home)
    env["TMPDIR"] = str(home)
    env["PUBLISH_ID_CACHE"] = str(home / "id-cache")   # never the real cache
    return env


def git(repo: Path, *args: str, env: dict[str, str]) -> str:
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.org",
                           *args], check=True, capture_output=True, text=True, env=env).stdout.strip()


@pytest.fixture
def home(tmp_path: Path) -> Path:
    h = tmp_path / "home"
    (h / ".ssh").mkdir(parents=True)
    return h


def make_source(home: Path, files: dict[str, str], date: str = "2026-01-02T03:04:05+00:00") -> Path:
    """A private-looking Loom checkout: two commits of history, a .reports dir."""
    src = home / "src"
    src.mkdir()
    env = clean_env(home) | {"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}
    git(src, "init", "-q", "-b", "main", env=env)
    (src / "README.md").write_text("private history commit\n")
    git(src, "add", "-A", env=env)
    git(src, "commit", "-q", "-m", "private: first", env=env)
    for rel, text in {".reports/audit.md": "internal\n", "README.md": "Loom\n", **files}.items():
        p = src / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    git(src, "add", "-A", "-f", env=env)
    git(src, "commit", "-q", "-m", "private: second", env=env)
    return src


def terms_file(home: Path) -> Path:
    """The tests' own terms, so the repository's real .site-terms is never read."""
    f = home / "terms"
    if not f.exists():
        f.write_text(f"# test terms\n{TERM}\n")
    return f


def run(home: Path, src: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", str(SCRIPT), "--repo", "tectum-loom", "--source", str(src),
                           "--ref", "main", "--author-id", ID, "--terms", str(terms_file(home)), *args],
                          capture_output=True, text=True, env=clean_env(home), timeout=120)


def field(out: str, name: str) -> str:
    return next(line.split(None, 1)[1] for line in out.splitlines() if line.startswith(name + " "))


def keygen(path: Path) -> Path:
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "test", "-f", str(path)], check=True)
    return path


CLEAN = {"src/loom/app.py": "print('hello')\n", "LICENSE": "MIT\n"}


def test_dry_run_is_default_and_builds_one_clean_commit(home):
    src = make_source(home, CLEAN)
    r = run(home, src, "--keep")
    assert r.returncode == 0, r.stderr
    assert "DRY RUN" in r.stdout
    commit, kept = field(r.stdout, "commit"), Path(field(r.stdout, "kept"))
    assert field(r.stdout, "files") == "3"          # README, LICENSE, app.py: .reports left out
    assert not (kept / ".reports").exists()
    log = git(kept, "log", "--format=%H|%P|%an|%ae|%cn|%ce|%cI|%s", env=clean_env(home)).splitlines()
    assert len(log) == 1, "exactly one commit, no private history"
    h, parents, an, ae, cn, ce, cdate, subject = log[0].split("|")
    assert h == commit and parents == ""
    assert an == cn == "tectum-ai"
    assert ae == ce == f"{ID}+tectum-ai@users.noreply.github.com"
    assert cdate.startswith("2026-01-02T03:04:05")    # the source commit's date
    assert subject == "Initial public release"


def test_hash_is_reproducible(home):
    src = make_source(home, CLEAN)
    a, b = run(home, src), run(home, src)
    assert a.returncode == b.returncode == 0, a.stderr + b.stderr
    assert field(a.stdout, "commit") == field(b.stdout, "commit")


def test_temp_dir_removed_without_keep(home):
    src = make_source(home, CLEAN)
    assert run(home, src).returncode == 0
    assert not list(home.glob("publish-tectum-loom.*"))


def test_site_term_in_content_fails_without_printing_it(home):
    src = make_source(home, {**CLEAN, "docs/x.md": f"runs at {TERM}.example\n"})
    r = run(home, src)
    assert r.returncode == 1
    assert "docs/x.md: site term #1\n" in r.stderr
    assert TERM not in r.stdout + r.stderr


def test_site_term_in_file_name_fails(home):
    src = make_source(home, {**CLEAN, f"notes-{TERM}.txt": "x\n"})
    r = run(home, src)
    assert r.returncode == 1 and "notes-<site term #1>.txt: site term #1 in the file name" in r.stderr
    assert TERM not in r.stdout + r.stderr


def test_private_address_fails(home):
    src = make_source(home, {**CLEAN, "src/loom/cfg.py": "HOST = '10.0.0.9'\n"})
    r = run(home, src)
    assert r.returncode == 1 and "private address 10.0.0.9" in r.stderr


def test_listed_test_vectors_allowed_only_in_fixtures(home):
    allowed = {"tests/public-export-allowed-addresses.txt": "10.0.0.5  # a test vector\n"}
    ok = make_source(home, {**CLEAN, **allowed, "src/loom/testing.py": "PEER = '10.0.0.5'\n",
                            "tests/test_x.py": "A = '10.0.0.5'\n"})
    assert run(home, ok).returncode == 0
    shutil.rmtree(home / "src")
    bad = make_source(home, {**CLEAN, **allowed, "src/loom/client.py": "PEER = '10.0.0.5'\n"})
    r = run(home, bad)
    assert r.returncode == 1 and "src/loom/client.py: private address 10.0.0.5" in r.stderr


WORKFLOWS = {".github/workflows/ci.yml": "name: ci\n", ".github/workflows/images.yml": "name: images\n"}


def test_workflows_ship(home):
    src = make_source(home, {**CLEAN, **WORKFLOWS})
    r = run(home, src, "--keep")
    assert r.returncode == 0, r.stderr
    kept = Path(field(r.stdout, "kept"))
    assert all((kept / wf).is_file() for wf in WORKFLOWS)


def test_dropped_workflow_fails(home):
    # git archive honours export-ignore: an export rule that drops a workflow must fail.
    src = make_source(home, {**CLEAN, **WORKFLOWS,
                             ".gitattributes": ".github/workflows/images.yml export-ignore\n"})
    r = run(home, src)
    assert r.returncode == 1 and "left out .github/workflows/images.yml" in r.stderr


def test_forbidden_path_fails(home):
    src = make_source(home, {**CLEAN, "loom.yaml": "gateway: {}\n"})
    r = run(home, src)
    assert r.returncode == 1 and "loom.yaml: this path must never be published" in r.stderr


def test_gitleaks_finding_fails(home):
    key = "AKIA" + "QX7YZ3K2L5MBN4P6"   # matches gitleaks' AWS rule: [A-Z2-7]{16}
    src = make_source(home, {**CLEAN, "src/loom/k.py": f"aws_access_key_id = '{key}'\n"})
    r = run(home, src)
    assert r.returncode == 1 and "gitleaks:" in r.stderr
    assert key not in r.stdout + r.stderr


def test_no_site_terms_refuses(home):
    src = make_source(home, CLEAN)
    env = clean_env(home)
    (home / "empty").write_text("# a terms file with no terms in it\n\n")
    r = subprocess.run(["bash", str(SCRIPT), "--repo", "tectum-loom", "--source", str(src), "--ref", "main",
                        "--author-id", ID, "--terms", str(home / "empty")], capture_output=True, text=True,
                       env=env, timeout=60)
    assert r.returncode == 2 and "no site terms" in r.stderr


def test_bad_repo_name_refused(home):
    r = subprocess.run(["bash", str(SCRIPT), "--repo", "other"], capture_output=True, text=True,
                       env=clean_env(home), timeout=30)
    assert r.returncode == 2 and "tectum or tectum-loom" in r.stderr


# ── pushing ──────────────────────────────────────────────────────────────────────

def bare(home: Path, name: str = "public.git") -> Path:
    b = home / name
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(b)], check=True, env=clean_env(home))
    return b


def test_push_needs_a_key(home):
    src = make_source(home, CLEAN)
    r = run(home, src, "--push", "--remote", str(bare(home)))
    assert r.returncode == 2 and "needs --key" in r.stderr


def test_push_refuses_the_accounts_default_key(home):
    src = make_source(home, CLEAN)
    default = keygen(home / ".ssh" / "id_ed25519")
    r = run(home, src, "--push", "--key", str(default), "--remote", str(bare(home)))
    assert r.returncode == 2 and "same key as a default key" in r.stderr
    # a copy of the default key under another name is the same key, so also refused
    copy = home / "copy_key"
    shutil.copy2(default, copy)
    r = run(home, src, "--push", "--key", str(copy), "--remote", str(bare(home, "b2.git")))
    assert r.returncode == 2 and "same key as a default key" in r.stderr


def test_push_refuses_listed_fingerprints(home):
    src = make_source(home, CLEAN)
    k = keygen(home / "deploy")
    fp = subprocess.run(["ssh-keygen", "-lf", str(k)], capture_output=True, text=True).stdout.split()[1]
    env = clean_env(home) | {"PUBLISH_FORBIDDEN_KEYS": fp}
    r = subprocess.run(["bash", str(SCRIPT), "--repo", "tectum-loom", "--source", str(src), "--ref", "main",
                        "--author-id", ID, "--terms", str(terms_file(home)), "--push", "--key", str(k), "--remote", str(bare(home))],
                       capture_output=True, text=True, env=env, timeout=60)
    assert r.returncode == 2


def test_first_push_then_update_then_refusals(home):
    src = make_source(home, CLEAN)
    keygen(home / ".ssh" / "id_ed25519")             # exists, but is not used
    deploy = keygen(home / "deploy_key")
    remote = bare(home)

    dry = run(home, src)
    first = run(home, src, "--push", "--key", str(deploy), "--remote", str(remote))
    assert first.returncode == 0, first.stderr
    pushed = git(remote, "rev-parse", "main", env=clean_env(home))
    assert pushed == field(dry.stdout, "commit"), "the dry-run hash is the published hash"
    assert git(remote, "rev-list", "--count", "main", env=clean_env(home)) == "1"

    again = run(home, src, "--push", "--key", str(deploy), "--remote", str(remote))
    assert again.returncode == 1 and "needs --update" in again.stderr

    same = run(home, src, "--push", "--update", "--message", "Release v0.0.1",
               "--key", str(deploy), "--remote", str(remote))
    assert same.returncode == 1 and "nothing to release" in same.stderr

    (src / "src" / "loom" / "new.py").write_text("x = 1\n")
    env = clean_env(home) | {"GIT_AUTHOR_DATE": "2026-02-01T00:00:00+00:00",
                             "GIT_COMMITTER_DATE": "2026-02-01T00:00:00+00:00"}
    git(src, "add", "-A", env=env)
    git(src, "commit", "-q", "-m", "private: third, with a private message", env=env)
    upd = run(home, src, "--push", "--update", "--message", "Release v0.1.0",
              "--key", str(deploy), "--remote", str(remote))
    assert upd.returncode == 0, upd.stderr
    log = git(remote, "log", "--format=%s|%ae", "main", env=clean_env(home)).splitlines()
    assert log == [f"Release v0.1.0|{ID}+tectum-ai@users.noreply.github.com",
                   f"Initial public release|{ID}+tectum-ai@users.noreply.github.com"]
    assert "private" not in git(remote, "log", "--format=%B", "main", env=clean_env(home))


def test_update_needs_a_release_message(home):
    src = make_source(home, CLEAN)
    r = run(home, src, "--update", "--key", str(keygen(home / "k")), "--remote", str(bare(home)))
    assert r.returncode == 2 and "--update needs --message" in r.stderr
