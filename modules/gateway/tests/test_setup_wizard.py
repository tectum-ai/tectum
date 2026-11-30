"""/setup and /settings: the lock, the setup code, localhost-only access, and the writes.

Every test works on a throwaway checkout in tmp_path (the example files copied in). No
socket is opened: requests go through httpx.ASGITransport with a chosen client address.
"""

import hmac
import re
import shutil
import stat
from pathlib import Path

import httpx
import pytest

from helpers_gateway import GATEWAY_KEY, MASTER, SCOPED
from tectum_common import cli
from tectum_common import firstrun as fr
from tectum_common import siteconfig as sc
from tectum_gateway import setupmode
from tectum_gateway.web import guard as guard_mod
from tectum_gateway.web.guard import CODE_HEADER, CODE_TTL_S, SetupGuard, docker_host_address

REPO = Path(__file__).resolve().parents[3]
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
LOCAL = ("127.0.0.1", 50123)
REMOTE = ("192.0.2.10", 50123)          # TEST-NET-1: never a real host


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def site(tmp_path, monkeypatch):
    root = tmp_path / "checkout"
    root.mkdir()
    for name in ("tectum.example.yaml", ".env.example"):
        shutil.copy(REPO / name, root / name)
    # what ./tectum setup prepares on the host before the wizard starts
    (root / "config").mkdir()
    sc.secrets_layout(root)
    monkeypatch.setenv("TECTUM_HOST_TZ", "Europe/Berlin")
    monkeypatch.setenv("TECTUM_HOST_GPU", "none")
    return root


def announced():
    seen = []
    return seen, (lambda code, ttl: seen.append(code))


def setup_client(site, client=LOCAL, guard=None, host="127.0.0.1:4710", done=None):
    app = setupmode.create_setup_app({"TECTUM_SITE_DIR": str(site)}, guard=guard,
                                     on_done=done)
    transport = httpx.ASGITransport(app=app, client=client)
    return httpx.AsyncClient(transport=transport, base_url=f"http://{host}"), app


def csrf_of(html: str) -> str:
    m = re.search(r'name="csrf" value="([0-9a-f]+)"', html)
    assert m, "no csrf token on the page"
    return m.group(1)


def env_values(path: Path) -> dict[str, str]:
    return {k: v for k, _, v in (l.partition("=") for l in path.read_text().splitlines())
            if k and not k.startswith("#") and v}


# ── the setup code ───────────────────────────────────────────────────────────────────

def test_code_is_single_use():
    seen, say = announced()
    g = SetupGuard(announce=say)
    code = g.issue()
    assert seen == [code] and re.fullmatch(r"[A-Z2-9]{4}-[A-Z2-9]{4}-[A-Z2-9]{4}", code)
    assert g.redeem(code) is not None
    assert g.redeem(code) is None                     # spent by its first success


def test_code_expires_after_30_minutes():
    clock = Clock()
    g = SetupGuard(clock=clock)
    code = g.issue()
    clock.t += CODE_TTL_S - 1
    assert g.code_live()
    clock.t += 2
    assert not g.code_live() and g.redeem(code) is None


def test_an_expired_code_is_replaced_in_the_log_and_the_old_one_stays_dead():
    clock = Clock()
    seen, say = announced()
    g = SetupGuard(clock=clock, announce=say)
    old = g.issue()
    clock.t += CODE_TTL_S + 1
    g.ensure_code()
    assert len(seen) == 2 and seen[1] != old
    assert g.redeem(old) is None and g.redeem(seen[1]) is not None


def test_code_accepts_lowercase_and_spacing_and_is_compared_in_constant_time(monkeypatch):
    g = SetupGuard()
    code = g.issue()
    calls = []
    real = hmac.compare_digest
    monkeypatch.setattr(guard_mod.hmac, "compare_digest", lambda a, b: calls.append(1) or real(a, b))
    assert g.redeem(code.lower().replace("-", " ")) is not None
    assert calls, "the code must be compared with hmac.compare_digest"


def test_wrong_codes_are_throttled_for_everyone():
    clock = Clock()
    g = SetupGuard(clock=clock)
    code = g.issue()
    for _ in range(guard_mod.FAILURES_PER_MINUTE):
        assert g.redeem("AAAA-AAAA-AAAA") is None
    assert g.redeem(code) is None                     # even the right one, for a minute
    clock.t += 61
    assert g.redeem(code) is not None


# ── localhost ────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("peer,headers,local", [
    ("127.0.0.1", {"host": "127.0.0.1:4710"}, True),
    ("::1", {"host": "[::1]:4710"}, True),
    ("127.0.0.1", {"host": "localhost:4710"}, True),
    ("192.0.2.10", {"host": "127.0.0.1:4710"}, False),                 # another machine
    ("127.0.0.1", {"host": "attacker.example:4710"}, False),           # DNS rebinding
    ("127.0.0.1", {"host": "127.0.0.1", "x-forwarded-for": "192.0.2.10"}, False),  # a proxy
    ("127.0.0.1", {"host": "127.0.0.1", "forwarded": "for=192.0.2.10"}, False),
    ("127.0.0.1", {}, False),                                          # no Host at all
    ("198.51.100.1", {"host": "127.0.0.1:4710"}, True),                  # the docker host, trusted
    ("198.51.100.5", {"host": "127.0.0.1:4710"}, False),                 # another container
])
def test_localhost_enforcement(peer, headers, local):
    g = SetupGuard(trusted=["198.51.100.1"])
    assert g.is_local(peer, headers) is local


def test_the_docker_host_is_trusted_only_while_the_port_is_on_loopback(tmp_path, monkeypatch):
    route = tmp_path / "route"
    route.write_text("Iface\tDestination\tGateway\tFlags\n"
                     "eth0\t00000000\t016433C6\t0003\n"
                     "eth0\t006433C6\t00000000\t0001\n")
    assert docker_host_address(route) == "198.51.100.1"
    monkeypatch.setattr(setupmode, "docker_host_address", lambda: "198.51.100.1")
    assert setupmode.trusted_peers({}) == ["198.51.100.1"]
    assert setupmode.trusted_peers({"TECTUM_SETUP_BIND": "127.0.0.1"}) == ["198.51.100.1"]
    assert setupmode.trusted_peers({"TECTUM_SETUP_BIND": "0.0.0.0"}) == []
    assert setupmode.trusted_peers({"TECTUM_SETUP_BIND": "192.0.2.1"}) == []


async def test_another_machine_gets_the_code_page_not_the_form(site):
    client, _ = setup_client(site, client=REMOTE)
    async with client:
        r = await client.get("/setup")
        assert r.status_code == 403 and "setup code" in r.text and 'name="site.name"' not in r.text
        r = await client.post("/setup", data={"site.name": "x"})
        assert r.status_code == 403
    assert not (site / "config/tectum.yaml").exists() and not (site / ".env").exists()


async def test_this_host_needs_no_code_but_a_rebinding_host_name_does(site):
    client, _ = setup_client(site, client=LOCAL, host="attacker.example:4710")
    async with client:
        assert (await client.get("/setup")).status_code == 403
    client, _ = setup_client(site, client=LOCAL)
    async with client:
        assert (await client.get("/setup")).status_code == 200


# ── the form: same questions, same defaults, same files ─────────────────────────────

async def test_every_init_question_is_on_the_form_with_its_default(site):
    client, _ = setup_client(site)
    async with client:
        r = await client.get("/setup")
    assert r.status_code == 200
    doc = sc.load(site / "tectum.example.yaml")
    offered = fr.defaults(doc)
    for q in fr.QUESTIONS:
        assert f'name="{q.key}"' in r.text, q.key
    assert 'value="my-tectum"' in r.text and 'value="Europe/Berlin"' in r.text
    assert f'value="{offered["@start"]}"' in r.text
    assert 'value="none" checked' in r.text
    assert "<script" not in r.text.lower() and "http://" not in r.text.split("</style>")[0]
    assert "script-src" not in r.headers["content-security-policy"]     # no script at all
    assert "default-src 'none'" in r.headers["content-security-policy"]


async def test_saving_the_defaults_writes_what_init_defaults_writes(site, tmp_path):
    done = []
    client, _ = setup_client(site, done=lambda: done.append(1))
    async with client:
        page = await client.get("/setup")
        r = await client.post("/setup", data={"csrf": csrf_of(page.text)})
    assert r.status_code == 200, r.text
    assert "saved to <code>.env</code>" in r.text and done == [1]
    # the CLI, on an identical checkout
    other = tmp_path / "cli"
    other.mkdir()
    for name in ("tectum.example.yaml", ".env.example"):
        shutil.copy(REPO / name, other / name)
    assert cli.main(["--root", str(other), "init", "--defaults"]) == 0
    assert (site / "config/tectum.yaml").read_text() == (other / "config/tectum.yaml").read_text()
    web, ours = env_values(site / ".env"), env_values(other / ".env")
    assert sorted(web) == sorted(ours)
    for name in fr.required_secrets():
        assert TOKEN.fullmatch(web[name]) and web[name] != ours[name]
        assert web[name] not in r.text                  # never sent to the browser
    assert stat.S_IMODE((site / ".env").stat().st_mode) == 0o600
    assert web["COMPOSE_PROFILES"] == ours["COMPOSE_PROFILES"]
    assert (web["TECTUM_LAN"], web["TECTUM_BIND"]) == ("keyed", "127.0.0.1")


async def test_answers_are_checked_like_the_cli_and_nothing_is_written_on_a_bad_one(site):
    client, _ = setup_client(site)
    async with client:
        page = await client.get("/setup")
        r = await client.post("/setup", data={"csrf": csrf_of(page.text), "site.name": "lab",
                                              "models.gpu_card_gb": "big", "@lan": "sideways"})
    assert r.status_code == 400
    assert "must be a number" in r.text and "answer none, keyed or open" in r.text
    assert 'value="lab"' in r.text                       # what was typed is kept on the form
    assert not (site / "config/tectum.yaml").exists() and not (site / ".env").exists()


async def test_custom_answers_land_where_the_cli_puts_them(site):
    client, _ = setup_client(site)
    async with client:
        page = await client.get("/setup")
        r = await client.post("/setup", data={
            "csrf": csrf_of(page.text), "site.name": "lab", "@start": "gateway reason pulse",
            "@lan": "keyed", "models.contributors": "small-a, small-b", "models.gpu_card_gb": "8",
            "models.embed.model": "other-embed"})
    assert r.status_code == 200, r.text
    doc = sc.load(site / "config/tectum.yaml")
    assert sc.get_value(doc, "site.name") == "lab" and sc.get_value(doc, "models.gpu_card_gb") == 8
    assert list(sc.get_value(doc, "models.contributors")) == ["small-a", "small-b"]
    assert sc.get_value(doc, "memory.embed.model") == "other-embed"
    env = env_values(site / ".env")
    assert env["COMPOSE_PROFILES"] == "core,gateway,reason,pulse"
    assert (env["TECTUM_LAN"], env["TECTUM_BIND"]) == ("keyed", "0.0.0.0")
    assert TOKEN.fullmatch(env["TECTUM_SECRET_SENSE"])  # not started; compose still needs it


async def test_a_post_without_the_csrf_token_or_from_another_origin_is_refused(site):
    client, _ = setup_client(site)
    async with client:
        page = await client.get("/setup")
        assert (await client.post("/setup", data={})).status_code == 403
        r = await client.post("/setup", data={"csrf": csrf_of(page.text)},
                              headers={"origin": "http://attacker.example"})
        assert r.status_code == 403
    assert not (site / ".env").exists()


# ── the lock ─────────────────────────────────────────────────────────────────────────

async def test_setup_locks_after_it_completes(site):
    client, _ = setup_client(site)
    async with client:
        page = await client.get("/setup")
        assert (await client.post("/setup", data={"csrf": csrf_of(page.text)})).status_code == 200
        for method, path in (("GET", "/setup"), ("POST", "/setup"), ("POST", "/setup/unlock"),
                             ("GET", "/setup/anything")):
            r = await client.request(method, path, data={"csrf": csrf_of(page.text)})
            assert r.status_code == 404 and r.json() == {"detail": "Not Found"}, (method, path)


async def test_setup_is_404_when_already_configured_and_open_while_a_secret_is_missing(site):
    assert cli.main(["--root", str(site), "init", "--defaults"]) == 0
    client, _ = setup_client(site)
    async with client:
        assert (await client.get("/setup")).status_code == 404
    env = site / ".env"
    env.write_text(env.read_text().replace(env_values(env)["TECTUM_SECRET_FETCH"], "changeme"))
    assert fr.state(site / "config/tectum.yaml", env).reasons == ["TECTUM_SECRET_FETCH is a placeholder, not a secret"]
    yaml_before = (site / "config/tectum.yaml").read_text()
    client, _ = setup_client(site)
    async with client:
        page = await client.get("/setup")
        assert page.status_code == 200 and "exists and is kept" in page.text
        assert 'name="site.name"' not in page.text      # tectum.yaml is kept, as by the CLI
        r = await client.post("/setup", data={"csrf": csrf_of(page.text)})
        assert r.status_code == 200
        assert (await client.get("/setup")).status_code == 404
    assert (site / "config/tectum.yaml").read_text() == yaml_before
    assert TOKEN.fullmatch(env_values(env)["TECTUM_SECRET_FETCH"])


async def test_setup_mode_exits_at_once_when_configured(site, capsys):
    assert cli.main(["--root", str(site), "init", "--defaults"]) == 0
    assert setupmode.main({"TECTUM_SITE_DIR": str(site)}) == 0
    assert "already configured" in capsys.readouterr().err


async def test_the_running_gateway_serves_no_setup_once_configured(make_gateway, site):
    assert cli.main(["--root", str(site), "init", "--defaults"]) == 0
    for environ in ({"TECTUM_SITE_DIR": str(site)}, {}):
        app = make_gateway(environ=environ)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=LOCAL),
                                     base_url="http://127.0.0.1:4710") as c:
            assert (await c.get("/setup")).status_code == 404


# ── setup with the code, from another machine ────────────────────────────────────────

async def test_the_code_in_a_header_completes_setup_once(site):
    seen, say = announced()
    guard = SetupGuard(announce=say)
    client, _ = setup_client(site, client=REMOTE, guard=guard)
    async with client:
        assert (await client.get("/setup")).status_code == 403          # issues the code
        code = seen[-1]
        r = await client.post("/setup", data={"site.name": "remote"}, headers={CODE_HEADER: code})
        assert r.status_code == 200, r.text
    assert sc.get_value(sc.load(site / "config/tectum.yaml"), "site.name") == "remote"


async def test_the_code_in_the_form_opens_a_session_and_cannot_be_used_again(site):
    seen, say = announced()
    guard = SetupGuard(announce=say)
    client, _ = setup_client(site, client=REMOTE, guard=guard)
    async with client:
        await client.get("/setup")
        code = seen[-1]
        r = await client.post("/setup/unlock", data={"setup_code": code})
        assert r.status_code == 303 and "tectum_setup" in r.headers["set-cookie"]
        assert "httponly" in r.headers["set-cookie"].lower()
        assert "samesite=strict" in r.headers["set-cookie"].lower()
        page = await client.get("/setup")
        assert page.status_code == 200 and 'name="site.name"' in page.text
        # someone else with the same code gets nowhere: it is spent
        other, _ = setup_client(site, client=("192.0.2.11", 1), guard=guard)
        async with other:
            assert (await other.post("/setup/unlock", data={"setup_code": code})).status_code == 403
            assert (await other.post("/setup", data={"site.name": "x"},
                                     headers={CODE_HEADER: code})).status_code == 403
        r = await client.post("/setup", data={"csrf": csrf_of(page.text)})
        assert r.status_code == 200


async def test_an_expired_code_does_not_open_setup(site):
    clock = Clock()
    seen, say = announced()
    guard = SetupGuard(clock=clock, announce=say)
    client, _ = setup_client(site, client=REMOTE, guard=guard)
    async with client:
        await client.get("/setup")
        code = seen[-1]
        clock.t += CODE_TTL_S + 1
        r = await client.post("/setup", data={}, headers={CODE_HEADER: code})
        assert r.status_code == 403
    assert not (site / ".env").exists()


# ── /settings ────────────────────────────────────────────────────────────────────────

@pytest.fixture
async def settings(make_gateway, site):
    assert cli.main(["--root", str(site), "init", "--defaults"]) == 0
    app = make_gateway(environ={"TECTUM_SITE_DIR": str(site)})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=REMOTE),
                                 base_url="http://gateway.test:4710") as c:
        yield c, site


async def login(c):
    r = await c.post("/settings/login", data={"key": GATEWAY_KEY})
    assert r.status_code == 303
    page = await c.get("/settings")
    assert page.status_code == 200
    return page


async def test_settings_needs_the_master_key(settings):
    c, _ = settings
    r = await c.get("/settings")
    assert r.status_code == 200 and "Log in" in r.text and 'name="site.name"' not in r.text
    assert (await c.post("/settings/login", data={"key": "not the master key at all"})).status_code == 401
    assert (await c.get("/settings", headers=SCOPED)).status_code == 403     # a scoped key: no
    assert (await c.get("/settings", headers=MASTER)).status_code == 200
    assert (await c.post("/settings", data={"site.name": "x"})).status_code == 303   # to the login


async def test_a_hand_edited_comment_survives_a_settings_save(settings):
    c, site = settings
    path = site / "config/tectum.yaml"
    text = path.read_text()
    text = text.replace("  name: my-tectum\n", "  name: my-tectum   # named by hand, keep me\n")
    text = text.replace("core:\n", "# a note of my own, above core\ncore:\n")
    text += "\nmy_section:          # not a Tectum setting: kept as it is\n  anything: 1\n"
    path.write_text(text)
    page = await login(c)
    r = await c.post("/settings", data={"csrf": csrf_of(page.text),
                                        "base": re.search(r'name="base" value="(\w+)"', page.text).group(1),
                                        "site.name": "renamed", "models.gpu_card_gb": "12"})
    assert r.status_code == 200 and "Saved" in r.text, r.text
    after = path.read_text()
    assert re.search(r"\n  name: renamed +# named by hand, keep me\n", after)   # same comment column
    assert "# a note of my own, above core\ncore:\n" in after
    assert "my_section:          # not a Tectum setting: kept as it is\n  anything: 1\n" in after
    changed = [(a, b) for a, b in zip(text.splitlines(), after.splitlines()) if a != b]
    assert len(changed) == 2 and len(text.splitlines()) == len(after.splitlines())


async def test_settings_refuses_to_overwrite_a_file_changed_since_the_form_loaded(settings):
    c, site = settings
    page = await login(c)
    base = re.search(r'name="base" value="(\w+)"', page.text).group(1)
    path = site / "config/tectum.yaml"
    path.write_text(path.read_text() + "# edited meanwhile\n")
    r = await c.post("/settings", data={"csrf": csrf_of(page.text), "base": base, "site.name": "x"})
    assert r.status_code == 409 and path.read_text().endswith("# edited meanwhile\n")
    assert sc.get_value(sc.load(path), "site.name") == "my-tectum"


async def test_settings_uses_the_cli_checks(settings):
    c, site = settings
    page = await login(c)
    before = (site / "config/tectum.yaml").read_text()
    r = await c.post("/settings", data={"csrf": csrf_of(page.text), "models.gpu_card_gb": "big"})
    assert r.status_code == 400 and "must be a number" in r.text
    r = await c.post("/settings", data={"csrf": csrf_of(page.text), "other_key": "gateway.rate_limit_rpn",
                                        "other_value": "3"})
    assert r.status_code == 400 and "not a known setting" in r.text
    assert (site / "config/tectum.yaml").read_text() == before
    r = await c.post("/settings", data={"csrf": csrf_of(page.text), "other_key": "reason.grounding",
                                        "other_value": "never"})
    assert r.status_code == 200
    assert sc.get_value(sc.load(site / "config/tectum.yaml"), "reason.grounding") == "never"
    assert (await c.post("/settings", data={"site.name": "x"}, headers={"cookie": ""})).status_code == 303


async def test_settings_without_csrf_is_refused(settings):
    c, _ = settings
    await login(c)
    assert (await c.post("/settings", data={"site.name": "x"})).status_code == 403


async def test_a_secret_can_be_rotated_but_never_seen(settings):
    c, site = settings
    page = await login(c)
    before = env_values(site / ".env")
    for name in fr.required_secrets():
        assert before[name] not in page.text
    r = await c.post("/settings/rotate", data={"csrf": csrf_of(page.text), "name": "TECTUM_SECRET_FETCH"})
    assert r.status_code == 200 and "a new value was saved" in r.text
    assert "docker compose up -d fetch fetch-worker" in r.text
    after = env_values(site / ".env")
    assert after["TECTUM_SECRET_FETCH"] != before["TECTUM_SECRET_FETCH"]
    assert TOKEN.fullmatch(after["TECTUM_SECRET_FETCH"])
    assert after["TECTUM_SECRET_FETCH"] not in r.text and before["TECTUM_SECRET_FETCH"] not in r.text
    assert {k: v for k, v in after.items() if k != "TECTUM_SECRET_FETCH"} == \
           {k: v for k, v in before.items() if k != "TECTUM_SECRET_FETCH"}
    assert stat.S_IMODE((site / ".env").stat().st_mode) == 0o600
    assert stat.S_IMODE((site / "secrets/.env.prev").stat().st_mode) == 0o600
    assert (site / ".env").is_symlink()                    # the link is left alone
    r = await c.post("/settings/rotate", data={"csrf": csrf_of(page.text), "name": "TECTUM_DB_PASSWORD"})
    assert r.status_code == 200 and "finish-db" in r.text
    assert env_values(site / ".env")["TECTUM_DB_PASSWORD_PREVIOUS"] == before["TECTUM_DB_PASSWORD"]
    r = await c.post("/settings/rotate", data={"csrf": csrf_of(page.text), "name": "TECTUM_DB_PASSWORD"})
    assert r.status_code == 400 and "not finished" in r.text
    r = await c.post("/settings/rotate", data={"csrf": csrf_of(page.text), "name": "PATH"})
    assert r.status_code == 400


async def test_settings_is_not_on_the_edge_listener(make_gateway, site):
    assert cli.main(["--root", str(site), "init", "--defaults"]) == 0
    app = make_gateway(environ={"TECTUM_SITE_DIR": str(site)})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app.state.edge_app),
                                 base_url="http://edge.test") as c:
        assert (await c.get("/settings", headers=MASTER)).status_code in (401, 404)
        assert (await c.get("/setup")).status_code in (401, 404)
