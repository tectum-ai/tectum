"""A stranger's install, end to end, in a throwaway docker-in-docker container.

The container has docker and nothing else Tectum could lean on: no Python, no
ruamel.yaml, no dev venv. So `./tectum init` takes the path a bare host takes (it builds
its small setup image), and the stack is built from scratch.

1. `./tectum init --defaults`, then every profile up, every service healthy.
2. A fully custom install from scripted answers and --set flags, then up and healthy,
   with the answers visible where they should be.
3. The web wizard: `./tectum setup`, the form saved with the setup code, the stack up
   and healthy, /setup then 404, and a /settings save that keeps a hand-written comment.

`make test-e2e` (privileged docker; about ten minutes). The container is removed after.
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import time
import uuid
from pathlib import Path

import pytest

pytestmark = pytest.mark.e2e

REPO = Path(__file__).resolve().parents[2]
IMAGE = os.environ.get("TECTUM_E2E_DIND", "docker:27-dind")
TOKEN = re.compile(r"^[A-Za-z0-9_-]{43}$")
PORTS = {"core": 4700, "gateway": 4710, "reason": 4720, "fetch": 4730, "memory": 4740,
         "sense": 4750, "pulse": 4760}


def host(*cmd: str, timeout: int = 120, **kw) -> subprocess.CompletedProcess:
    return subprocess.run(list(cmd), capture_output=True, text=True, timeout=timeout, **kw)


@pytest.fixture(scope="module")
def box():
    if not shutil.which("docker") or host("docker", "info").returncode != 0:
        pytest.skip("needs docker")
    name = f"tectum-e2e-{uuid.uuid4().hex[:8]}"
    started = host("docker", "run", "-d", "--privileged", "--name", name, IMAGE, timeout=600)
    assert started.returncode == 0, started.stderr
    try:
        for _ in range(60):
            if host("docker", "exec", name, "docker", "info").returncode == 0:
                break
            time.sleep(2)
        else:
            pytest.fail("the docker daemon in the container did not start")
        # The checkout as a stranger would clone it: tracked and new files, nothing ignored.
        files = host("git", "ls-files", "-z", "-co", "--exclude-standard", cwd=REPO).stdout.split("\0")
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            for rel in filter(None, files):
                path = REPO / rel
                if path.is_file() and rel != ".site-terms":
                    tar.add(path, arcname=f"tectum/{rel}")
        for where in ("/root/a", "/root/b", "/root/c"):
            put = subprocess.run(["docker", "exec", "-i", name, "sh", "-c",
                                  f"mkdir -p {where} && tar -x -C {where}"],
                                 input=buf.getvalue(), capture_output=True, timeout=120)
            assert put.returncode == 0, put.stderr
        no_python = host("docker", "exec", name, "sh", "-c", "command -v python3 || echo none")
        assert no_python.stdout.strip() == "none"
        yield name
    finally:
        host("docker", "rm", "-f", "-v", name, timeout=300)


def sh(box: str, script: str, timeout: int = 900, stdin: str | None = None):
    return subprocess.run(["docker", "exec", "-i", box, "sh", "-c", script], input=stdin,
                          capture_output=True, text=True, timeout=timeout)


def env_of(box: str, where: str) -> dict[str, str]:
    text = sh(box, f"cat {where}/tectum/.env").stdout
    return dict(line.split("=", 1) for line in text.splitlines()
                if "=" in line and not line.startswith("#"))


def wait_healthy(box: str, where: str, project: str, services: list[str], minutes: int = 12):
    deadline = time.time() + minutes * 60
    last = ""
    while time.time() < deadline:
        ps = sh(box, f"cd {where}/tectum && docker compose -p {project} ps --format json", timeout=60)
        rows = [json.loads(l) for l in ps.stdout.splitlines() if l.strip().startswith("{")]
        state = {r["Service"]: r.get("Health") or r.get("State") for r in rows}
        last = json.dumps(state, sort_keys=True)
        if rows and all(s == "healthy" for s in state.values()) and set(services) <= set(state):
            return state
        time.sleep(10)
    logs = sh(box, f"cd {where}/tectum && docker compose -p {project} logs --tail=30", timeout=120)
    pytest.fail(f"not healthy after {minutes} min: {last}\n{logs.stdout[-4000:]}")


def health(box: str, port: int) -> dict:
    out = sh(box, f"wget -qO- http://127.0.0.1:{port}/health", timeout=30)
    assert out.returncode == 0, f"port {port}: {out.stderr}"
    return json.loads(out.stdout)


def test_defaults_install_is_healthy(box):
    init = sh(box, "cd /root/a/tectum && ./tectum init --defaults", timeout=600)
    assert init.returncode == 0, init.stdout + init.stderr
    assert "building the setup tool image" in init.stderr          # the bare-host path
    env = env_of(box, "/root/a")
    names = [k for k in env if k.startswith("TECTUM_SECRET_") or k in
             ("TECTUM_ROOT_KEY", "TECTUM_DB_PASSWORD", "TECTUM_GATEWAY_KEY")]
    assert len(names) == 10 and all(TOKEN.match(env[k]) for k in names)
    assert len({env[k] for k in names}) == 10
    assert not any(env[k] in init.stdout + init.stderr for k in names)   # none printed
    assert (env["TECTUM_LAN"], env["TECTUM_BIND"]) == ("keyed", "127.0.0.1")
    assert sh(box, "stat -L -c %a /root/a/tectum/.env").stdout.strip() == "600"
    check = sh(box, "cd /root/a/tectum && ./tectum config check")
    assert check.returncode == 0 and "config check: ok" in check.stdout

    # what a casual user types: the profiles come from COMPOSE_PROFILES in .env
    assert "docker compose up -d" in init.stdout
    up = sh(box, "cd /root/a/tectum && docker compose -p tectum up -d --build", timeout=1800)
    assert up.returncode == 0, up.stderr[-3000:]
    wait_healthy(box, "/root/a", "tectum", ["core", "db", "gateway", "fetch", "memory", "reason",
                                             "sense", "pulse", "searxng"])
    for name, port in PORTS.items():
        h = health(box, port)
        assert h["ok"] is True, (name, h)
        assert "config" not in h.get("degraded", []), (name, h)
    published = sh(box, "cd /root/a/tectum && docker compose -p tectum port gateway 4710").stdout
    assert published.strip().startswith("127.0.0.1:")                 # this host only
    down = sh(box, "cd /root/a/tectum && docker compose -p tectum down -v", timeout=600)
    assert down.returncode == 0, down.stderr


def test_a_fully_custom_scripted_install_is_healthy(box):
    answers = "\n".join([
        "e2e-lab", "Europe/Berlin", "gateway reason fetch memory pulse", "keyed",
        "ollama", "http://host.docker.internal:11434", "nomic-embed-text",
        "small-a, small-b", "small-b", "16", "8", "12", "6",
    ]) + "\n"
    init = sh(box, "cd /root/b/tectum && ./tectum init --set gateway.rate_limit_rpm=30 "
                   "--set reason.grounding=never", stdin=answers, timeout=600)
    assert init.returncode == 0, init.stdout + init.stderr
    get = lambda key: sh(box, f"cd /root/b/tectum && ./tectum config get '{key}'").stdout.strip()  # noqa: E731
    assert get("site.name") == "e2e-lab" and get("site.timezone") == "Europe/Berlin"
    assert get("models.contributors") == '["small-a", "small-b"]'
    assert get("models.gpu_card_gb") == "8" and get("gateway.rate_limit_rpm") == "30"
    assert get("reason.grounding") == "never"
    env = env_of(box, "/root/b")
    assert (env["TECTUM_LAN"], env["TECTUM_BIND"]) == ("keyed", "0.0.0.0")
    assert env["COMPOSE_PROFILES"] == "core,gateway,reason,fetch,memory,pulse"
    assert env["COMPOSE_FILE"] == "compose.yaml"     # no GPU toolkit in the box
    assert TOKEN.match(env["TECTUM_SECRET_SENSE"])         # not started, but compose needs it
    # every comment of the example is still in the file
    example = sh(box, "grep -c '#' /root/b/tectum/tectum.example.yaml").stdout.strip()
    written = sh(box, "grep -c '#' /root/b/tectum/config/tectum.yaml").stdout.strip()
    assert example == written
    check = sh(box, "cd /root/b/tectum && ./tectum config check")
    assert check.returncode == 0, check.stdout

    up = sh(box, "cd /root/b/tectum && docker compose -p custom up -d --build", timeout=1800)
    assert up.returncode == 0, up.stderr[-3000:]
    state = wait_healthy(box, "/root/b", "custom", ["core", "db", "gateway", "fetch", "memory", "reason", "pulse"])
    assert "sense" not in state and "searxng" not in state            # only the parts chosen
    for name in ("core", "gateway", "reason", "fetch", "memory", "pulse"):
        h = health(box, PORTS[name])
        assert h["ok"] is True and "config" not in h.get("degraded", []), (name, h)
    published = sh(box, "cd /root/b/tectum && docker compose -p custom port gateway 4710").stdout
    assert published.strip().startswith("0.0.0.0:")                   # reachable from the LAN
    # a placeholder secret stops core at boot, naming the variable and not the value
    sh(box, "cd /root/b/tectum && sed -i 's/^TECTUM_ROOT_KEY=.*/TECTUM_ROOT_KEY=changeme/' .env")
    sh(box, "cd /root/b/tectum && docker compose -p custom up -d core", timeout=300)
    time.sleep(15)
    logs = sh(box, "cd /root/b/tectum && docker compose -p custom logs core --tail=20").stdout
    assert "TECTUM_ROOT_KEY is a placeholder" in logs and "run ./tectum init" in logs
    assert "changeme" not in logs.replace("TECTUM_ROOT_KEY=changeme", "")
    sh(box, "cd /root/b/tectum && docker compose -p custom down -v", timeout=600)


def curl(box: str, args: str, timeout: int = 60) -> tuple[int, str]:
    """(HTTP status, body) of one request made inside the box."""
    out = sh(box, f"curl -s -o /tmp/body -w '%{{http_code}}' {args}; echo; cat /tmp/body", timeout=timeout)
    status, _, body = out.stdout.partition("\n")
    return int(status or 0), body


def test_the_setup_wizard_sets_up_a_fresh_install_and_locks(box):
    where = "/root/c/tectum"
    assert sh(box, "apk add --no-cache curl >/dev/null 2>&1 || command -v curl", timeout=300).returncode == 0
    assert sh(box, f"test ! -e {where}/.env && test ! -e {where}/config/tectum.yaml").returncode == 0
    # ./tectum setup runs in the foreground until the form is saved, then starts the stack.
    started = sh(box, f"cd {where} && (nohup ./tectum setup > /root/c/setup.log 2>&1 &)")
    assert started.returncode == 0, started.stderr
    code, deadline = None, time.time() + 20 * 60
    while time.time() < deadline and code is None:
        log = sh(box, "cat /root/c/setup.log").stdout
        found = re.search(r"setup code ([A-Z2-9]{4}-[A-Z2-9]{4}-[A-Z2-9]{4})", log)
        if found and sh(box, "curl -fs http://127.0.0.1:4710/health").returncode == 0:
            code = found.group(1)
            break
        time.sleep(5)
    assert code, sh(box, "tail -c 3000 /root/c/setup.log").stdout

    # This host gets the form without a code; anything that looks forwarded does not.
    status, body = curl(box, "http://127.0.0.1:4710/setup")
    assert status == 200 and 'name="site.name"' in body and 'value="my-tectum"' in body
    status, body = curl(box, "-H 'X-Forwarded-For: 192.0.2.10' http://127.0.0.1:4710/setup")
    assert status == 403 and "setup code" in body
    # A wrong code is refused; the right one, as a header, saves the form.
    status, _ = curl(box, "-H 'X-Forwarded-For: 192.0.2.10' -H 'X-Tectum-Setup-Code: AAAA-AAAA-AAAA' "
                          "--data 'site.name=x' http://127.0.0.1:4710/setup")
    assert status == 403
    form = "site.name=wizard-e2e&%40start=gateway+reason+fetch+memory+pulse&%40lan=none"
    status, body = curl(box, f"-H 'X-Forwarded-For: 192.0.2.10' -H 'X-Tectum-Setup-Code: {code}' "
                             f"--data '{form}' http://127.0.0.1:4710/setup")
    assert status == 200, body
    assert "Tectum is set up" in body and "saved to <code>.env</code>" in body

    env = env_of(box, "/root/c")
    names = [k for k in env if k.startswith("TECTUM_SECRET_") or k in
             ("TECTUM_ROOT_KEY", "TECTUM_DB_PASSWORD", "TECTUM_GATEWAY_KEY")]
    assert len(names) == 10 and all(TOKEN.match(env[k]) for k in names)
    assert env["COMPOSE_PROFILES"] == "core,gateway,reason,fetch,memory,pulse"
    assert sh(box, f"stat -L -c %a {where}/.env").stdout.strip() == "600"
    assert sh(box, f"readlink {where}/.env").stdout.strip() == "secrets/.env"
    assert sh(box, f"stat -c %a {where}/secrets").stdout.strip() == "700"
    check = sh(box, f"cd {where} && ./tectum config check")
    assert check.returncode == 0, check.stdout

    # ./tectum setup now starts the stack; it comes up healthy, and /setup is gone.
    state = wait_healthy(box, "/root/c", "tectum", ["core", "db", "gateway", "fetch", "memory",
                                                    "reason", "pulse"], minutes=25)
    assert "sense" not in state
    for name in ("core", "gateway", "reason", "fetch", "memory", "pulse"):
        h = health(box, PORTS[name])
        assert h["ok"] is True and "config" not in h.get("degraded", []), (name, h)
    for path in ("/setup", "/setup/unlock"):
        status, body = curl(box, f"http://127.0.0.1:4710{path}")
        assert status == 404 and json.loads(body) == {"detail": "Not Found"}
    log = sh(box, "cat /root/c/setup.log").stdout
    assert not any(env[k] in log for k in names)                       # no secret in the log

    # /settings: a comment written by hand survives a save from the page.
    sh(box, f"cd {where} && sed -i 's/^  name: wizard-e2e$/  name: wizard-e2e   # named by hand/' "
            "config/tectum.yaml && printf '# a note of my own\\n' >> config/tectum.yaml")
    assert sh(box, f"grep -c 'named by hand' {where}/config/tectum.yaml").stdout.strip() == "1"
    auth = (f"-H \"Authorization: Bearer $(grep '^TECTUM_GATEWAY_KEY=' {where}/.env | cut -d= -f2)\"")
    status, body = curl(box, f"{auth} --data 'site.name=renamed' http://127.0.0.1:4710/settings")
    assert status == 200 and "Saved" in body, body[-2000:]
    text = sh(box, f"cat {where}/config/tectum.yaml").stdout
    assert re.search(r"\n  name: renamed +# named by hand\n", text)
    assert text.endswith("# a note of my own\n")
    status, _ = curl(box, "--data 'site.name=x' http://127.0.0.1:4710/settings")
    assert status == 303                                                 # no key: to the login
    assert "renamed" in sh(box, f"cd {where} && ./tectum config get site.name").stdout
    sh(box, f"cd {where} && docker compose -p tectum down -v", timeout=600)
