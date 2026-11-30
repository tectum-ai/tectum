"""tectum-secret and vault-setup.sh against a fake `bw`: no vault, no network, no root.

The fake keeps its state in a JSON file, checks the credentials it is given through the
environment, and records every command line it was called with, so the tests can also
prove that no secret was ever passed as an argument.
"""

import json
import os
import shutil
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1]
TOOL = HERE / "bin" / "tectum-secret"
SETUP = HERE / "vault-setup.sh"

# Obviously fake test credentials: nothing here is a real secret.
CLIENT_ID = "user.00000000-test-client"
CLIENT_SECRET = "fake-client-secret-xyz"
PASSWORD = "fake master password with spaces"
SERVER = "https://vault.example"

FAKE_BW = textwrap.dedent(r'''
    #!/usr/bin/env python3
    import json, os, sys
    state_path = os.environ["FAKE_BW_STATE"]
    with open(state_path) as f:
        s = json.load(f)
    with open(s["argv_log"], "a") as f:
        f.write(json.dumps(sys.argv[1:]) + "\n")
    args = sys.argv[1:]

    def save():
        with open(state_path, "w") as f:
            json.dump(s, f)

    def unlocked():
        return s["status"] == "unlocked" and os.environ.get("BW_SESSION") == s["session"]

    def need_unlocked():
        if not unlocked():
            print("Vault is locked.", file=sys.stderr); sys.exit(1)

    cmd = args[0] if args else ""
    if cmd == "status":
        st = "unlocked" if unlocked() else ("unauthenticated" if s["status"] == "unauthenticated" else "locked")
        print(json.dumps({"serverUrl": s.get("server"), "status": st}))
    elif cmd == "config" and args[1:2] == ["server"]:
        if len(args) > 2:
            if s["status"] != "unauthenticated":
                print("Logout required before server config update.", file=sys.stderr); sys.exit(1)
            s["server"] = args[2]; save()
        print(s.get("server") or "")
    elif cmd == "login":
        if args[1:] != ["--apikey"]:
            print("only --apikey expected", file=sys.stderr); sys.exit(1)
        if s["status"] != "unauthenticated":
            print("You are already logged in.", file=sys.stderr); sys.exit(1)
        if (os.environ.get("BW_CLIENTID"), os.environ.get("BW_CLIENTSECRET")) != (s["client_id"], s["client_secret"]):
            print("client_id or client_secret is incorrect. Try again.", file=sys.stderr); sys.exit(1)
        s["status"] = "locked"; s["logins"] += 1; save()
        print("You are logged in!")
    elif cmd == "logout":
        s["status"] = "unauthenticated"; s["session"] = None; save()
    elif cmd == "unlock":
        env = args[args.index("--passwordenv") + 1]
        if s["status"] == "unauthenticated":
            print("You are not logged in.", file=sys.stderr); sys.exit(1)
        if os.environ.get(env) != s["password"]:
            print("Invalid master password.", file=sys.stderr); sys.exit(1)
        s["unlocks"] += 1
        s["session"] = "session-key-%d" % s["unlocks"]; s["status"] = "unlocked"; save()
        sys.stdout.write(s["session"])
    elif cmd == "lock":
        if s["status"] == "unlocked":
            s["status"] = "locked"
        s["session"] = None; save()
    elif cmd == "sync":
        need_unlocked(); s["syncs"] += 1; save(); print("Syncing complete.")
    elif cmd == "list":
        need_unlocked()
        what = args[1]
        opts = dict(zip(args[2::2], args[3::2]))
        if what == "organizations":
            print(json.dumps(s["orgs"]))
        elif what == "collections":
            cs = s["collections"]
            if "--organizationid" in opts:
                cs = [c for c in cs if c["organizationId"] == opts["--organizationid"]]
            print(json.dumps(cs))
        elif what == "items":
            items = s["items"]
            if "--organizationid" in opts:
                items = [i for i in items if i.get("organizationId") == opts["--organizationid"]]
            if "--collectionid" in opts:
                items = [i for i in items if opts["--collectionid"] in i.get("collectionIds", [])]
            print(json.dumps(items))
    elif cmd == "get" and args[1] == "totp":
        need_unlocked(); print("123456")
    else:
        print("unknown command", file=sys.stderr); sys.exit(1)
''').lstrip()


def login_item(name, password=None, username=None, fields=(), org="org-1", colls=("c-agent",)):
    return {"id": "id-" + name, "name": name, "type": 1, "organizationId": org,
            "collectionIds": list(colls), "notes": None,
            "login": {"username": username, "password": password,
                      "uris": [{"uri": "https://svc.example/login"}]},
            "fields": [{"name": n, "value": v, "type": 1} for n, v in fields]}


def note_item(name, notes, org="org-1", colls=("c-agent",)):
    return {"id": "id-" + name, "name": name, "type": 2, "organizationId": org,
            "collectionIds": list(colls), "notes": notes, "fields": []}


ITEMS = [
    login_item("GITHUB_TOKEN", password="ghp-fake-token-1"),
    login_item("db", username="svc", password='p@ss "quoted" \\ back', fields=[("DB_URL", "postgres://x"), ("api-key", "nope")]),
    note_item("MOTD", "hello world"),
    login_item("other-org-thing", password="should-not-show", org="org-2", colls=("c-other",)),
    login_item("MULTI", password="line1\nline2"),
    login_item("weird name", password="pw"),
    login_item("in-ops", password="ops-pw", colls=("c-ops",)),
]


@pytest.fixture
def env(tmp_path):
    if not Path("/dev/shm").is_dir():
        pytest.skip("needs /dev/shm (tmpfs) for the session cache")
    for tool in ("jq", "flock", "timeout"):
        if not shutil.which(tool):
            pytest.skip(f"needs {tool}")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    bw = bindir / "bw"
    bw.write_text(FAKE_BW.replace("#!/usr/bin/env python3", "#!" + sys.executable, 1))
    bw.chmod(0o755)
    curl = bindir / "curl"
    curl.write_text('#!/bin/sh\n[ "${FAKE_VAULT_UP:-1}" = 1 ]\n')
    curl.chmod(0o755)

    state = tmp_path / "bw-state.json"
    state.write_text(json.dumps({
        "status": "unauthenticated", "session": None, "server": None,
        "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET, "password": PASSWORD,
        "logins": 0, "unlocks": 0, "syncs": 0, "argv_log": str(tmp_path / "argv.log"),
        "orgs": [{"id": "org-1", "name": "agents"}, {"id": "org-2", "name": "elsewhere"}],
        "collections": [{"id": "c-agent", "name": "agent", "organizationId": "org-1"},
                        {"id": "c-ops", "name": "ops", "organizationId": "org-1"},
                        {"id": "c-other", "name": "agent", "organizationId": "org-2"}],
        "items": ITEMS,
    }))
    vault_env = tmp_path / "vault.env"
    vault_env.write_text(
        f"BW_SERVER_URL={SERVER}\nBW_CLIENTID={CLIENT_ID}\nBW_CLIENTSECRET={CLIENT_SECRET}\n"
        f"BW_PASSWORD={PASSWORD}\nVAULT_ORG=agents\nVAULT_SESSION_TTL=300\n"
        f"BITWARDENCLI_APPDATA_DIR={tmp_path / 'bwdata'}\n")
    vault_env.chmod(0o600)
    run_dir = Path(os.path.realpath("/dev/shm")) / f"tectum-secret-test-{os.getpid()}-{tmp_path.name}"
    e = {
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "HOME": str(tmp_path / "home"),
        "FAKE_BW_STATE": str(state),
        "TECTUM_VAULT_ENV": str(vault_env),
        "TECTUM_SECRET_RUN": str(run_dir),
        "LC_ALL": "C",
    }
    yield {"env": e, "state": state, "vault_env": vault_env, "run": run_dir, "tmp": tmp_path}
    shutil.rmtree(run_dir, ignore_errors=True)


def run(ctx, *args, extra=None, stdin=None):
    e = dict(ctx["env"], **(extra or {}))
    return subprocess.run([str(TOOL), *args], env=e, capture_output=True, text=True,
                          input=stdin, timeout=60)


def state(ctx):
    return json.loads(ctx["state"].read_text())


def argv_log(ctx):
    p = Path(state(ctx)["argv_log"])
    return p.read_text() if p.exists() else ""


SECRETS = [CLIENT_SECRET, PASSWORD, "ghp-fake-token-1"]


def assert_no_secret_in_argv(ctx):
    log = argv_log(ctx)
    for s in SECRETS + [CLIENT_ID]:
        assert s not in log


# ── get ──────────────────────────────────────────────────────────────────────────────

def test_get_prints_only_the_password(env):
    r = run(env, "get", "GITHUB_TOKEN")
    assert r.returncode == 0, r.stderr
    assert r.stdout == "ghp-fake-token-1\n"
    s = state(env)
    assert (s["logins"], s["unlocks"], s["syncs"]) == (1, 1, 1)
    assert_no_secret_in_argv(env)
    for secret in SECRETS:
        assert secret not in r.stderr


def test_get_fields(env):
    assert run(env, "get", "db", "username").stdout == "svc\n"
    assert run(env, "get", "db", "DB_URL").stdout == "postgres://x\n"
    assert run(env, "get", "db", "uri").stdout == "https://svc.example/login\n"
    assert run(env, "get", "MOTD", "notes").stdout == "hello world\n"
    assert run(env, "get", "db", "totp").stdout == "123456\n"


def test_get_missing_item_or_field(env):
    r = run(env, "get", "NOPE")
    assert r.returncode == 4 and r.stdout == "" and "no item named" in r.stderr
    r = run(env, "get", "db", "nosuchfield")
    assert r.returncode == 4 and r.stdout == ""


def test_get_is_scoped_to_the_configured_organization(env):
    r = run(env, "get", "other-org-thing")
    assert r.returncode == 4 and "should-not-show" not in r.stdout


def test_get_matches_names_exactly(env):
    # "db" must not also match an item whose name only contains it
    r = run(env, "get", "d")
    assert r.returncode == 4


def test_session_is_cached_in_tmpfs_root_only_and_reused(env):
    run(env, "get", "GITHUB_TOKEN")
    run(env, "get", "GITHUB_TOKEN")
    s = state(env)
    assert s["unlocks"] == 1 and s["logins"] == 1
    sess = env["run"] / "session"
    assert stat.S_IMODE(sess.stat().st_mode) == 0o600
    assert stat.S_IMODE(env["run"].stat().st_mode) == 0o700
    assert sess.stat().st_uid == os.getuid()
    assert sess.read_text() == s["session"]


def test_expired_session_is_replaced(env):
    run(env, "get", "GITHUB_TOKEN")
    sess = env["run"] / "session"
    old = os.stat(sess).st_mtime - 301
    os.utime(sess, (old, old))
    assert run(env, "get", "GITHUB_TOKEN").returncode == 0
    s = state(env)
    assert s["unlocks"] == 2 and s["logins"] == 1   # still logged in; unlocked again
    assert sess.read_text() == s["session"]


def test_stale_cached_session_is_not_trusted(env):
    run(env, "get", "GITHUB_TOKEN")
    (env["run"] / "session").write_text("someone-elses-key")
    assert run(env, "get", "GITHUB_TOKEN").stdout == "ghp-fake-token-1\n"
    assert state(env)["unlocks"] == 2


def test_lock_forgets_the_session(env):
    run(env, "get", "GITHUB_TOKEN")
    r = run(env, "lock")
    assert r.returncode == 0
    assert not (env["run"] / "session").exists()
    run(env, "get", "GITHUB_TOKEN")
    assert state(env)["unlocks"] == 2


def test_unreachable_vault_is_a_clear_nonzero_exit(env):
    r = run(env, "get", "GITHUB_TOKEN", extra={"FAKE_VAULT_UP": "0"})
    assert r.returncode == 3
    assert r.stdout == ""
    assert "vault unreachable" in r.stderr and SERVER in r.stderr
    assert argv_log(env) == ""          # gave up before touching bw


def test_wrong_password_fails_without_printing_it(env):
    s = state(env); s["password"] = "different"; env["state"].write_text(json.dumps(s))
    r = run(env, "get", "GITHUB_TOKEN")
    assert r.returncode == 5 and "unlock failed" in r.stderr
    assert PASSWORD not in r.stderr and r.stdout == ""


def test_wrong_api_key_fails(env):
    s = state(env); s["client_secret"] = "different"; env["state"].write_text(json.dumps(s))
    r = run(env, "get", "GITHUB_TOKEN")
    assert r.returncode == 5 and "login" in r.stderr and CLIENT_SECRET not in r.stderr


def test_config_file_must_be_private(env):
    env["vault_env"].chmod(0o644)
    r = run(env, "get", "GITHUB_TOKEN")
    assert r.returncode == 1 and "mode 600" in r.stderr
    assert argv_log(env) == ""


def test_missing_config_names_the_setting(env):
    env["vault_env"].write_text(f"BW_SERVER_URL={SERVER}\n")
    env["vault_env"].chmod(0o600)
    r = run(env, "list")
    assert r.returncode == 1 and "BW_CLIENTID" in r.stderr


# ── list ─────────────────────────────────────────────────────────────────────────────

def test_list_prints_names_only(env):
    r = run(env, "list")
    assert r.returncode == 0, r.stderr
    assert r.stdout.splitlines() == sorted(["GITHUB_TOKEN", "MOTD", "MULTI", "db", "in-ops", "weird name"])
    for item in ITEMS:
        if item["type"] == 1:
            assert item["login"]["password"] not in r.stdout


# ── env ──────────────────────────────────────────────────────────────────────────────

def test_env_renders_an_environment_file(env):
    r = run(env, "env", "agent")
    assert r.returncode == 0, r.stderr
    assert r.stdout.splitlines() == [
        "DB_URL=postgres://x",
        "GITHUB_TOKEN=ghp-fake-token-1",
        "MOTD=\"hello world\"",
        'db="p@ss \\"quoted\\" \\\\ back"',
    ]
    # skipped ones are named on stderr, their values are not
    assert "MULTI" in r.stderr and "line1" not in r.stderr
    assert "weird name" in r.stderr and "api-key" in r.stderr
    assert "nope" not in r.stderr


def test_env_quotes_for_systemd(env):
    s = state(env)
    s["items"].append(login_item("TRICKY", password='a "b" \\c', colls=("c-ops",)))
    env["state"].write_text(json.dumps(s))
    r = run(env, "env", "ops")
    assert r.stdout.splitlines() == ['TRICKY="a \\"b\\" \\\\c"']
    assert "in-ops" in r.stderr


def test_env_out_file_is_private(env):
    out = env["tmp"] / "svc.env"
    r = run(env, "env", "agent", "--out", str(out))
    assert r.returncode == 0, r.stderr
    assert r.stdout == ""
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    assert "GITHUB_TOKEN=ghp-fake-token-1" in out.read_text()
    assert "4 key(s)" in r.stderr


def test_env_duplicate_keys_fail(env):
    s = state(env)
    s["items"].append(login_item("x", fields=[("GITHUB_TOKEN", "dupe")]))
    env["state"].write_text(json.dumps(s))
    r = run(env, "env", "agent")
    assert r.returncode == 1 and "GITHUB_TOKEN" in r.stderr and r.stdout == ""
    assert "dupe" not in r.stderr


def test_env_unknown_collection(env):
    r = run(env, "env", "nope")
    assert r.returncode == 4 and "no collection" in r.stderr


def test_env_ambiguous_collection_without_org(env):
    env["vault_env"].write_text(env["vault_env"].read_text().replace("VAULT_ORG=agents\n", ""))
    r = run(env, "env", "agent")
    assert r.returncode == 4 and "more than one" in r.stderr


# ── the earlier behaviour ────────────────────────────────────────────────────────────

def test_plain_name_still_saves_to_the_local_env_file(env):
    r = run(env, "MY_KEY", stdin="v4lue\n")
    assert r.returncode == 0, r.stderr
    f = Path(env["env"]["HOME"]) / ".config/tectum/secrets.env"
    assert f.read_text() == "MY_KEY=v4lue\n"
    assert stat.S_IMODE(f.stat().st_mode) == 0o600
    assert "v4lue" not in r.stdout and "saved MY_KEY (5 chars)" in r.stdout
    # replaces, keeps others
    run(env, "OTHER", stdin="o\n")
    run(env, "set", "MY_KEY", stdin="new\n")
    assert f.read_text() == "OTHER=o\nMY_KEY=new\n"


def test_empty_input_saves_nothing(env):
    r = run(env, "MY_KEY", stdin="\n")
    assert r.returncode == 1 and "nothing saved" in r.stdout


def test_usage(env):
    assert run(env).returncode == 2
    assert run(env, "get").returncode == 2
    assert run(env, "env", "a", "--bogus", "x").returncode == 2


# ── vault-setup.sh ───────────────────────────────────────────────────────────────────

def test_setup_writes_a_private_env_file_and_proves_it(env):
    tmp = env["tmp"]
    target = tmp / "etc" / "vault.env"
    answers = "\n".join([SERVER, "agents", CLIENT_ID, CLIENT_SECRET, PASSWORD, ""]) + "\n"
    e = dict(env["env"],
             VAULT_SETUP_TEST=str(tmp),           # skip root, package install and chown
             VAULT_SETUP_ENV=str(target),
             VAULT_SETUP_TOOL_DEST=str(tmp / "tectum-secret"),
             VAULT_SETUP_APPDATA=str(tmp / "bwdata"),
             TECTUM_VAULT_ENV=str(target))
    r = subprocess.run([str(SETUP)], env=e, input=answers,
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    body = target.read_text()
    assert f"BW_CLIENTSECRET={CLIENT_SECRET}\n" in body and f"BW_PASSWORD={PASSWORD}\n" in body
    out = r.stdout + r.stderr
    # the proof lists names, and nothing secret was echoed or passed as an argument
    assert "GITHUB_TOKEN" in out and "6 item(s)" in out
    for secret in SECRETS:
        assert secret not in out
    assert_no_secret_in_argv(env)
    assert state(env)["server"] == SERVER
    assert os.access(tmp / "tectum-secret", os.X_OK)
