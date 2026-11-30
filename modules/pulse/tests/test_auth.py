"""Login, sessions and CSRF, through the real routes with a fake gateway behind them."""

import re

import pytest

from tectum_pulse.security import PRE_COOKIE, SESSION_COOKIE
from tectum_pulse.testing import MASTER_KEY, SCOPED_KEY

CSRF = re.compile(r'name="csrf" value="([^"]+)"')
PAGES = ["/status", "/calls", "/reason", "/reason/runs/3", "/memory", "/memory/7", "/queue", "/gpu",
         "/config", "/config/fetch"]


@pytest.mark.parametrize("path", PAGES)
async def test_every_page_needs_a_session(browser, path):
    resp = await browser.get(path)
    assert resp.status_code == 303 and resp.headers["location"].startswith("/login?next=")
    assert browser.world.requests == []                 # nothing was fetched for a stranger


async def test_public_surface_without_a_session(browser):
    assert (await browser.get("/")).headers["location"] == "/login"
    login = await browser.get("/login")
    assert login.status_code == 200 and 'type="password"' in login.text and "Log out" not in login.text
    assert "Status</a>" not in login.text                # no navigation before login
    assert (await browser.get("/static/pulse.css")).status_code == 200
    assert (await browser.get("/static/pulse.js")).headers["content-type"].startswith("text/javascript")
    assert (await browser.get("/health")).json()["ok"] is True
    for path in ("/memory/7/delete", "/logout"):
        resp = await browser.post(path, {"csrf": "x"})
        assert resp.status_code == 303 and resp.headers["location"].startswith("/login")
    assert browser.world.deleted == []


async def test_master_key_logs_in_as_admin_with_a_hardened_cookie(browser):
    resp = await browser.login(MASTER_KEY)
    assert resp.status_code == 303 and resp.headers["location"] == "/status"
    cookie = next(h for h in resp.headers.get_list("set-cookie") if h.startswith(SESSION_COOKIE))
    assert "HttpOnly" in cookie and "SameSite=strict" in cookie and "Path=/" in cookie
    assert "Max-Age=43200" in cookie and "Secure" not in cookie      # plain http in this test
    assert MASTER_KEY not in cookie
    page = await browser.get("/status")
    assert page.status_code == 200 and ">admin<" in page.text and "Log out" in page.text
    # The key went to the gateway and nowhere else.
    sent = [r for r in browser.world.requests if MASTER_KEY in r.headers.get("authorization", "")]
    assert [r.url.host for r in sent] == ["gateway.test"]
    assert (await browser.get("/login")).headers["location"] == "/status"   # already in


async def test_scoped_key_logs_in_read_only(browser):
    assert (await browser.login(SCOPED_KEY)).status_code == 303
    page = await browser.get("/memory/7")
    assert ">read-only<" in page.text and "Delete this entry" not in page.text
    assert "log in with the master key to delete" in page.text
    token = CSRF.search(page.text).group(1)
    resp = await browser.post("/memory/7/delete", {"csrf": token})   # a forged form, valid token
    assert resp.headers["location"] == "/memory/7?msg=read_only" and browser.world.deleted == []
    assert "read-only" in (await browser.get("/memory/7?msg=read_only")).text


async def test_bad_keys_and_a_gateway_that_is_down(browser):
    wrong = await browser.login("not-a-key")
    assert wrong.status_code == 401 and "That key was not accepted." in wrong.text
    assert SESSION_COOKIE not in browser.client.cookies
    empty = await browser.login("   ")
    assert empty.status_code == 400 and "Enter a key." in empty.text
    browser.world.down.add("gateway")
    down = await browser.login(MASTER_KEY)
    assert down.status_code == 401 and "gateway is unreachable" in down.text
    assert "keys cannot be checked right now" in down.text
    assert (await browser.get("/status")).status_code == 303          # still locked out
    browser.world.down.add("core")                                    # registry gone too: fallback URL
    assert (await browser.login(MASTER_KEY)).status_code == 401


async def test_login_needs_its_form_token_and_the_same_origin(browser):
    form = await browser.get("/login")
    token = CSRF.search(form.text).group(1)
    assert PRE_COOKIE in browser.client.cookies
    for data in ({"key": MASTER_KEY}, {"key": MASTER_KEY, "csrf": "forged"},
                 {"key": MASTER_KEY, "csrf": token + "x"}):
        resp = await browser.post("/login", data)
        assert resp.status_code == 400 and "expired" in resp.text
    cross = await browser.post("/login", {"key": MASTER_KEY, "csrf": token},
                               headers={"Origin": "http://evil.test"})
    assert cross.status_code == 400
    assert SESSION_COOKIE not in browser.client.cookies
    assert not browser.world.asked("gateway.test", "/status")          # the key was never sent on
    # A token from someone else's login form does not work with this browser's cookie.
    browser.client.cookies.delete(PRE_COOKIE)
    stolen = await browser.post("/login", {"key": MASTER_KEY, "csrf": token})
    assert stolen.status_code == 400
    assert (await browser.login(MASTER_KEY)).status_code == 303        # the honest path still works


async def test_login_is_throttled_per_client(make_browser):
    browser = await make_browser(TECTUM_PULSE__LOGIN_ATTEMPTS_PER_MINUTE="3")
    codes = [(await browser.login("guess-%d" % i)).status_code for i in range(5)]
    assert codes == [401, 401, 401, 429, 429]
    assert len(browser.world.asked("gateway.test", "/status")) == 3    # the rest never reached it
    assert "Too many attempts" in (await browser.login(MASTER_KEY)).text


@pytest.mark.parametrize("target,lands", [
    ("/calls?window=24h", "/calls?window=24h"), ("//evil.test/", "/status"),
    ("https://evil.test/", "/status"), ("/\\evil.test", "/status"), ("", "/status")])
async def test_redirect_after_login_stays_on_this_site(browser, target, lands):
    form = await browser.get("/login")
    resp = await browser.post("/login", {"csrf": CSRF.search(form.text).group(1),
                                         "key": MASTER_KEY, "next": target})
    assert resp.status_code == 303 and resp.headers["location"] == lands


async def test_logout_needs_the_token_and_really_ends_the_session(admin):
    cookie = admin.client.cookies[SESSION_COOKIE]
    assert (await admin.post("/logout", {})).headers["location"] == "/status?msg=bad_request"
    assert (await admin.post("/logout", {"csrf": "forged"})).headers["location"].endswith("bad_request")
    assert (await admin.get("/status")).status_code == 200             # still logged in
    out = await admin.post("/logout", {"csrf": await admin.token()})
    assert out.headers["location"] == "/login?msg=logged_out"
    assert (await admin.get("/status")).status_code == 303
    admin.client.cookies.set(SESSION_COOKIE, cookie)                   # replay the old cookie
    assert (await admin.get("/status")).status_code == 303             # revoked server-side


async def test_tampered_and_foreign_cookies_are_ignored(browser, make_browser):
    browser.client.cookies.set(SESSION_COOKIE, "eyJrIjoicyJ9.forged")
    assert (await browser.get("/status")).status_code == 303
    other = await make_browser(TECTUM_MODULE_SECRET="a-different-module-secret-" + "z" * 30)
    await other.login()
    browser.client.cookies.set(SESSION_COOKIE, other.client.cookies[SESSION_COOKIE])
    assert (await browser.get("/status")).status_code == 303           # signed with another secret


async def test_cookie_is_secure_when_asked_and_sessions_expire(make_browser):
    browser = await make_browser(TECTUM_PULSE__COOKIE_SECURE="always",
                                 TECTUM_PULSE__SESSION_HOURS="0.5")
    resp = await browser.login()
    cookie = next(h for h in resp.headers.get_list("set-cookie") if h.startswith(SESSION_COOKIE))
    assert "Secure" in cookie and "Max-Age=1800" in cookie


async def test_security_headers_on_every_page(admin):
    for path in ("/status", "/login", "/reason/runs/3", "/static/pulse.css"):
        resp = await admin.get(path)
        policy = resp.headers["content-security-policy"]
        assert "default-src 'none'" in policy and "script-src 'self'" in policy
        assert "unsafe-inline" not in policy and "frame-ancestors 'none'" in policy
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.headers["x-frame-options"] == "DENY" and resp.headers["referrer-policy"] == "no-referrer"
    assert (await admin.get("/status")).headers["cache-control"] == "no-store"
