"""tectum_common.firstrun and rotation: the pieces ./tectum init and /setup share."""

import os
import shutil
import subprocess
import stat
from pathlib import Path

import pytest

from tectum_common import firstrun as fr
from tectum_common import siteconfig as sc

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture
def root(tmp_path, monkeypatch):
    for name in ("tectum.example.yaml", ".env.example"):
        shutil.copy(REPO / name, tmp_path / name)
    monkeypatch.setenv("TECTUM_HOST_TZ", "UTC")
    monkeypatch.setenv("TECTUM_HOST_GPU", "none")
    return tmp_path


def test_state_names_what_is_missing_and_never_a_value(root):
    st = fr.state(root / "config/tectum.yaml", root / ".env")
    assert not st.configured and not st.config_exists
    assert st.reasons == ["tectum.yaml does not exist", ".env does not exist"]
    done, refused = fr.complete(root, {})
    assert refused == {} and done.config_written
    assert fr.state(root / "config/tectum.yaml", root / ".env").configured
    env = sc.EnvFile.read(root / ".env")
    value = env.get("TECTUM_ROOT_KEY")
    env.set("TECTUM_ROOT_KEY", "")
    env.write()
    st = fr.state(root / "config/tectum.yaml", root / ".env")
    assert st.reasons == ["TECTUM_ROOT_KEY is empty"] and value not in " ".join(st.reasons)


def test_complete_writes_nothing_when_one_answer_is_wrong(root):
    done, refused = fr.complete(root, {"models.gpu_card_gb": "big", "@start": "core2 Bad"})
    assert done is None and set(refused) == {"models.gpu_card_gb", "@start"}
    assert not (root / "config").exists() and not (root / ".env").exists()


def test_complete_records_the_owner_of_the_checkout(root):
    fr.complete(root, {})
    env = sc.EnvFile.read(root / ".env")
    st = root.stat()
    assert (env.get("TECTUM_UID"), env.get("TECTUM_GID")) == (str(st.st_uid), str(st.st_gid))


def test_change_settings_refuses_and_leaves_the_doc_as_it_was(root):
    doc = sc.load(root / "tectum.example.yaml")
    before = doc.dumps()
    with pytest.raises(fr.Refused, match="not a known setting"):
        fr.change_settings(doc, [("site.name", "ok"), ("gateway.rate_limit_rpn", 3)])
    with pytest.raises(fr.Refused, match="must be a number"):
        fr.change_settings(doc, [("site.name", "ok"), ("models.gpu_card_gb", "big")])
    assert doc.dumps() == before
    assert fr.change_settings(doc, [("site.name", "lab")]) == [("site.name", "my-tectum", "lab")]


def test_rotate_secret_replaces_one_value_and_keeps_the_previous_file(root):
    fr.complete(root, {})
    env = sc.EnvFile.read(root / ".env")
    before = {n: env.get(n) for n in env.names()}
    steps = sc.rotate_secret(env, "TECTUM_SECRET_REASON")
    assert steps[1].startswith("docker compose up -d reason reason-worker")
    after = sc.EnvFile.read(root / ".env")
    assert after.get("TECTUM_SECRET_REASON") != before["TECTUM_SECRET_REASON"]
    assert sc.secret_problem(after.get("TECTUM_SECRET_REASON")) is None
    assert all(after.get(n) == v for n, v in before.items() if n != "TECTUM_SECRET_REASON")
    prev = sc.EnvFile.read(root / ".env.prev")
    assert prev.get("TECTUM_SECRET_REASON") == before["TECTUM_SECRET_REASON"]
    assert stat.S_IMODE((root / ".env.prev").stat().st_mode) == 0o600
    with pytest.raises(sc.RotateRefused):
        sc.rotate_secret(after, "TECTUM_SECRET_NOPE")
    with pytest.raises(sc.RotateRefused):
        sc.rotate_secret(after, "COMPOSE_PROFILES")       # not a secret


def test_secrets_layout_moves_an_old_env_in_and_writes_keep_the_link(root):
    (root / ".env").write_text("TECTUM_ROOT_KEY=owner-value-long-enough-1   # mine\n")
    os.chmod(root / ".env", 0o644)
    done = sc.secrets_layout(root)
    assert done == ["secrets/: created (mode 700)", ".env: moved to secrets/.env"]
    assert (root / ".env").is_symlink() and os.readlink(root / ".env") == "secrets/.env"
    assert (root / ".env.gateway").is_symlink() and not (root / ".env.gateway").exists()
    assert stat.S_IMODE((root / "secrets").stat().st_mode) == 0o700
    assert stat.S_IMODE((root / "secrets/.env").stat().st_mode) == 0o600
    assert sc.secrets_layout(root) == []                         # idempotent
    env = sc.EnvFile.read(root / ".env")
    assert env.path == root / "secrets/.env"
    env.set("TECTUM_GATEWAY_KEY", sc.new_secret())
    env.write()
    assert (root / ".env").is_symlink()                          # written through, not replaced
    assert "# mine" in (root / "secrets/.env").read_text()


def test_the_shell_rotation_writes_through_the_link(root):
    sc.secrets_layout(root)
    env = sc.EnvFile.read(root / ".env")
    sc.fill_secrets(env, ["TECTUM_SECRET_FETCH"])
    env.write()
    before = (root / "secrets/.env").read_text()
    out = subprocess.run(["sh", str(REPO / "tectum"), "secrets", "rotate", "fetch",
                          "--env-file", str(root / ".env")], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert (root / ".env").is_symlink()
    assert (root / "secrets/.env").read_text() != before
    assert (root / "secrets/.env.prev").read_text() == before
    assert "secrets/.env.prev" in out.stdout


def test_host_gpu_is_taken_from_the_launcher_and_picks_the_compose_files():
    assert fr.host_gpu({"TECTUM_HOST_GPU": "nvidia"}) == "nvidia"
    assert fr.host_gpu({"TECTUM_HOST_GPU": "NONE"}) == "none"
    assert fr.compose_file_value("nvidia") == "compose.yaml:compose.gpu.yaml"
    assert fr.compose_file_value("nvidia-no-toolkit") == "compose.yaml"
    assert fr.compose_file_value("none") == "compose.yaml"
    assert fr.migration_start(["gateway", "reason"], "nvidia") == ["gateway", "reason", "arbiter"]
    assert fr.migration_start(["gateway", "arbiter"], "nvidia") == ["gateway", "arbiter"]
    assert fr.migration_start(["gateway"], "none") == ["gateway"]
