"""scripts/public-export.sh: what it leaves out, and what makes it refuse an export.

Most tests build a small git repository holding a copy of the script. The last one
exports this repository's own HEAD (read-only) into a temporary directory, so a commit
that would make the real export fail is caught here.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "public-export.sh"
ALLOWED = SCRIPT.parents[1] / "tests" / "public-export-allowed-addresses.txt"
TERM = "zz-not-a-real-site-zz"

pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("git") is None or shutil.which("tar") is None,
    reason="needs bash, git and tar",
)


def clean_env() -> dict[str, str]:
    """The environment without GIT_* variables. Under a git hook or `git rebase --exec`,
    GIT_DIR points at the real repository, and every git call here would then write to
    it instead of the throwaway one."""
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def make_repo(root: Path, files: dict[str, str]) -> Path:
    repo = root / "repo"
    (repo / "scripts").mkdir(parents=True)
    shutil.copy2(SCRIPT, repo / "scripts" / "public-export.sh")
    (repo / "tests").mkdir()
    shutil.copy2(ALLOWED, repo / "tests" / ALLOWED.name)
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.org"]
    env = clean_env()
    subprocess.run(git[:3] + ["init", "-q"], check=True, env=env)
    subprocess.run(git + ["add", "-A", "-f"], check=True, env=env)
    subprocess.run(git + ["commit", "-q", "-m", "x"], check=True, env=env)
    return repo


def export(repo: Path, target: Path, *args: str, terms: str | None = TERM):
    env = {k: v for k, v in clean_env().items() if k != "TECTUM_SITE_TERMS"}
    env["PATH"] = os.pathsep.join(p for p in env.get("PATH", "").split(os.pathsep)
                                  if not (Path(p) / "gitleaks").exists())  # keep it offline and fast
    if terms is not None:
        env["TECTUM_SITE_TERMS"] = terms
    return subprocess.run(["bash", str(repo / "scripts" / "public-export.sh"), *args, str(target)],
                          capture_output=True, text=True, env=env, timeout=60)


CLEAN = {
    "README.md": "# demo\nSee docs/INSTALL.md.\n",
    "docs/INSTALL.md": "install\n",
    "docs/CUTOVER.md": "the site's plan\n",
    ".reports/audit.md": "internal\n",
    "app/tests/test_net.py": 'BLOCKED = ["10.0.0.5", "192.168.1.1"]\n',
}


def test_a_clean_tree_exports_without_the_excluded_files(tmp_path):
    repo = make_repo(tmp_path, CLEAN)
    out = tmp_path / "out"
    r = export(repo, out)
    assert r.returncode == 0, r.stdout + r.stderr
    assert (out / "README.md").is_file()
    assert (out / "app" / "tests" / "test_net.py").is_file()   # allowed vectors in a fixture
    assert not (out / "docs" / "CUTOVER.md").exists()
    assert not (out / ".reports").exists()


def test_a_private_address_outside_the_tests_fails_and_empties_the_target(tmp_path):
    repo = make_repo(tmp_path, {**CLEAN, "app/settings.py": 'HOST = "10.0.0.5"\n'})
    out = tmp_path / "out"
    r = export(repo, out)
    assert r.returncode == 1
    assert "app/settings.py:1: private address 10.0.0.5" in r.stdout
    assert not out.exists()


def test_an_unlisted_address_fails_even_in_a_test_fixture(tmp_path):
    addr = "192.168." + "7.7"          # built here so this file holds no such literal
    repo = make_repo(tmp_path, {**CLEAN, "app/tests/test_x.py": f'A = "{addr}."\n'})
    r = export(repo, tmp_path / "out")
    assert r.returncode == 1
    assert f"private address {addr}" in r.stdout


def test_a_site_term_fails_and_is_never_printed(tmp_path):
    repo = make_repo(tmp_path, {**CLEAN, "docs/notes.md": f"ok\nhost {TERM.upper()} here\n",
                                f"docs/{TERM}.md": "x\n"})
    r = export(repo, tmp_path / "out")
    assert r.returncode == 1
    assert "docs/notes.md:2: site term #1" in r.stdout
    assert "site term #1 in the file name" in r.stdout
    assert TERM not in (r.stdout + r.stderr).lower()


def test_a_link_to_an_excluded_doc_fails(tmp_path):
    repo = make_repo(tmp_path, {**CLEAN, "docs/LAN.md": "see docs/CUTOVER.md step 4\n"})
    r = export(repo, tmp_path / "out")
    assert r.returncode == 1
    assert "docs/LAN.md:1: refers to docs/CUTOVER.md" in r.stdout


def test_no_site_terms_refuses_before_exporting(tmp_path):
    repo = make_repo(tmp_path, CLEAN)
    out = tmp_path / "out"
    r = export(repo, out, terms=None)
    assert r.returncode == 2
    assert "no site terms" in r.stderr
    assert not out.exists()


def test_a_non_empty_target_is_refused_and_left_alone(tmp_path):
    repo = make_repo(tmp_path, CLEAN)
    out = tmp_path / "out"
    out.mkdir()
    (out / "keep.txt").write_text("mine")
    r = export(repo, out)
    assert r.returncode == 2
    assert (out / "keep.txt").read_text() == "mine"


def test_terms_file_is_read_and_comments_skipped(tmp_path):
    repo = make_repo(tmp_path, {**CLEAN, "README.md": f"# demo {TERM}\n"})
    terms = tmp_path / "terms"
    terms.write_text(f"# a comment\n\n  {TERM}  \n")
    r = export(repo, tmp_path / "out", "--terms", str(terms), terms=None)
    assert r.returncode == 1
    assert "README.md:1: site term #1" in r.stdout


def test_this_repository_exports_clean(tmp_path):
    repo = SCRIPT.parents[1]
    if subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "-q", "HEAD"],
                      capture_output=True, env=clean_env()).returncode != 0:
        pytest.skip("not a git checkout with a HEAD")
    out = tmp_path / "out"
    # TERM is written in this file, so it cannot be the term here: build one that is in no
    # file. The repository's own .site-terms, when there is one, is checked as well.
    r = export(repo, out, terms="-".join(["zz", "absent", "everywhere", "zz"]))
    assert r.returncode == 0, r.stdout + r.stderr
    assert (out / "LICENSE").is_file()
    assert not (out / "docs" / "CUTOVER.md").exists()
    assert not (out / ".reports").exists()
