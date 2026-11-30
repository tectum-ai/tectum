"""The synology and homeassistant targets against scripted servers, and their settings."""

from urllib.parse import parse_qs

import httpx
import pytest

from tectum_gateway.connectors import HomeAssistantTarget, SynologyTarget, TargetError
from tectum_gateway.settings import parse

USER, PASSWORD, TOKEN = "reader", "nas-password-for-tests", "ha-token-for-tests"   # not credentials


async def no_sleep(_):
    return None


# -- synology -------------------------------------------------------------------------------


class Dsm:
    """A scripted DSM: sessions it can forget, File Station list/search/dir-size."""

    def __init__(self):
        self.sids, self.logins, self.logouts, self.requests = set(), 0, 0, []
        self.login_error = None
        self.search_polls = self.size_polls = 0
        self.stopped = []

    def __call__(self, request):
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        self.requests.append((request, form))
        if request.url.path == "/webapi/auth.cgi":
            if form["method"] == "logout":
                self.logouts += 1
                self.sids.discard(form.get("_sid"))
                return httpx.Response(200, json={"success": True})
            if form.get("session") != "FileStation":                 # DSM: only apps the account may use
                return httpx.Response(200, json={"success": False, "error": {"code": 402}})
            if self.login_error or (form["account"], form["passwd"]) != (USER, PASSWORD):
                return httpx.Response(200, json={"success": False, "error": {"code": self.login_error or 400}})
            self.logins += 1
            self.sids.add(f"sid{self.logins}")
            return httpx.Response(200, json={"success": True, "data": {"sid": f"sid{self.logins}"}})
        if form.get("_sid") not in self.sids:
            return httpx.Response(200, json={"success": False, "error": {"code": 119}})
        api, method = form["api"], form["method"]
        if api == "SYNO.FileStation.Info":
            return self.ok({"hostname": "nas", "is_manager": False, "uid": 1026, "items": ["noise"]})
        if method == "list_share":
            return self.ok({"total": 1, "shares": [{"name": "video", "path": "/video", "isdir": True,
                                                    "additional": {"real_path": "/volume1/video"}}]})
        if api == "SYNO.FileStation.List":
            if form["folder_path"] == "/nope":
                return httpx.Response(200, json={"success": False, "error": {"code": 408}})
            return self.ok({"total": 2, "files": [
                {"name": "a.mkv", "path": "/video/a.mkv", "isdir": False,
                 "additional": {"size": 123, "time": {"mtime": 1700000000}, "owner": "noise"}},
                {"name": "sub", "path": "/video/sub", "isdir": True}]})
        if api == "SYNO.FileStation.Search":
            if method == "start":
                return self.ok({"taskid": "t1"})
            if method == "stop":
                self.stopped.append(form["taskid"])
                return self.ok({})
            self.search_polls += 1
            return self.ok({"finished": self.search_polls >= 2, "total": 1,
                            "files": [{"name": "a.mkv", "path": "/video/a.mkv", "isdir": False}]})
        if api == "SYNO.FileStation.DirSize":
            if method == "start":
                return self.ok({"taskid": "d1"})
            self.size_polls += 1
            return self.ok({"finished": self.size_polls >= 3, "total_size": 999, "num_file": 4, "num_dir": 1})
        return httpx.Response(200, json={"success": False, "error": {"code": 102}})

    @staticmethod
    def ok(data):
        return httpx.Response(200, json={"success": True, "data": data})


def nas(dsm, **options):
    return SynologyTarget("nas", {"url": "https://nas.test:5001", **options}, USER, PASSWORD,
                          transport=httpx.MockTransport(dsm), sleep=no_sleep)


async def test_synology_logs_in_on_first_use_and_every_tool_reads():
    dsm = Dsm()
    target = nas(dsm)
    tools = await target.list_tools()
    assert [t.name for t in tools] == ["get_info", "list_shares", "list_files", "search_files", "dir_size"]
    assert all(t.annotations == {"readOnlyHint": True} for t in tools)
    assert dsm.logins == 0 and target.describe() == {"kind": "synology", "url": "https://nas.test:5001",
                                                    "session": False, "tls": "system"}

    info = (await target.call("get_info", {}))["structuredContent"]
    assert info == {"hostname": "nas", "is_manager": False} and dsm.logins == 1
    shares = (await target.call("list_shares", {}))["structuredContent"]
    assert shares == {"total": 1, "shares": [{"name": "video", "path": "/video", "isdir": True,
                                              "real_path": "/volume1/video"}]}
    listing = (await target.call("list_files", {"path": "/video", "limit": 5000}))["structuredContent"]
    assert listing["files"][0] == {"name": "a.mkv", "path": "/video/a.mkv", "isdir": False,
                                   "size": 123, "mtime": 1700000000}
    assert dsm.requests[-1][1]["limit"] == "1000"                     # capped
    found = (await target.call("search_files", {"folder_path": "/video", "pattern": "a*"}))["structuredContent"]
    assert found["finished"] is True and found["files"][0]["name"] == "a.mkv" and dsm.stopped == ["t1"]
    size = (await target.call("dir_size", {"path": "/video"}))["structuredContent"]
    assert size == {"finished": True, "total_size": 999, "num_file": 4, "num_dir": 1}
    assert dsm.logins == 1                                             # one session for all of it
    await target.close()
    assert dsm.logouts == 1 and dsm.sids == set()


async def test_synology_credentials_and_session_never_appear_in_a_url():
    dsm = Dsm()
    target = nas(dsm)
    await target.call("list_files", {"path": "/video"})
    for request, _ in dsm.requests:
        assert request.method == "POST" and not request.url.query
        assert PASSWORD not in str(request.url) and "sid1" not in str(request.url)
    assert PASSWORD not in repr(target.describe())


async def test_synology_session_loss_is_repaired_once_and_errors_are_plain():
    dsm = Dsm()
    target = nas(dsm)
    await target.call("get_info", {})
    dsm.sids.clear()                                                   # DSM forgot us
    assert (await target.call("get_info", {}))["isError"] is False and dsm.logins == 2

    missing = await target.call("list_files", {"path": "/nope"})
    assert missing["isError"] is True and "no such file or directory (DSM error 408)" in missing["content"][0]["text"]
    for tool, args in (("list_files", {"path": "video"}), ("list_files", {}), ("dir_size", {"path": 7}),
                       ("search_files", {"folder_path": "/video", "pattern": ""}), ("delete", {"path": "/x"})):
        with pytest.raises(TargetError) as err:
            await target.call(tool, args)
        assert err.value.kind == "rejected"


async def test_synology_login_refusal_and_transport_faults():
    dsm = Dsm()
    dsm.login_error = 403
    with pytest.raises(TargetError) as err:
        await nas(dsm).call("get_info", {})
    assert err.value.kind == "upstream_auth" and "2-step" in err.value.message
    assert PASSWORD not in err.value.message and USER not in err.value.message

    def down(request):
        raise httpx.ConnectError("refused")

    with pytest.raises(TargetError) as err:
        await nas(down).call("get_info", {})
    assert err.value.kind == "unreachable"
    with pytest.raises(TargetError) as err:
        await nas(lambda r: httpx.Response(502)).call("get_info", {})
    assert err.value.kind == "upstream_error"


def test_synology_config_errors():
    for options, user, password in (({"url": "nas.test"}, USER, PASSWORD),
                                    ({"url": "https://nas.test"}, None, PASSWORD),
                                    ({"url": "https://nas.test"}, USER, None)):
        with pytest.raises(ValueError):
            SynologyTarget("nas", options, user, password)


# -- home assistant -------------------------------------------------------------------------

STATES = [
    {"entity_id": "light.kitchen", "state": "on", "last_changed": "t1",
     "attributes": {"friendly_name": "Kitchen light", "brightness": 200}},
    {"entity_id": "sensor.outside", "state": "4.5", "last_changed": "t2",
     "attributes": {"friendly_name": "Outside temperature", "unit_of_measurement": "°C"}},
    {"entity_id": "lock.front_door", "state": "locked", "last_changed": "t3", "attributes": {}},
    "junk",
]


class Hass:
    def __init__(self):
        self.requests, self.status = [], None

    def __call__(self, request):
        self.requests.append(request)
        if request.headers.get("authorization") != f"Bearer {TOKEN}":
            return httpx.Response(401)
        if self.status:
            return httpx.Response(self.status)
        path = request.url.path
        if path == "/api/states":
            return httpx.Response(200, json=STATES)
        if path.startswith("/api/states/"):
            found = [s for s in STATES if isinstance(s, dict) and s["entity_id"] == path.rsplit("/", 1)[1]]
            return httpx.Response(200, json=found[0]) if found else httpx.Response(404)
        if path.startswith("/api/services/") and request.method == "POST":
            return httpx.Response(200, json=[STATES[0]]) if path.endswith("/turn_on") else httpx.Response(400)
        return httpx.Response(404)


def home(hass, token=TOKEN, **options):
    return HomeAssistantTarget("home", {"url": "https://hass.test:8123", **options}, token,
                               httpx.AsyncClient(transport=httpx.MockTransport(hass)))


async def test_homeassistant_reads_and_has_no_service_tool_unless_domains_are_listed():
    hass = Hass()
    target = home(hass)
    assert [t.name for t in await target.list_tools()] == ["list_states", "get_state"]
    everything = (await target.call("list_states", {}))["structuredContent"]
    assert everything["total"] == 3 and everything["states"][0] == {
        "entity_id": "light.kitchen", "state": "on", "name": "Kitchen light", "last_changed": "t1"}
    assert [s["entity_id"] for s in (await target.call("list_states", {"domain": "sensor"}))["structuredContent"]["states"]] == ["sensor.outside"]
    assert (await target.call("list_states", {"search": "KITCHEN"}))["structuredContent"]["total"] == 1
    assert (await target.call("list_states", {"limit": 1}))["structuredContent"]["shown"] == 1
    one = (await target.call("get_state", {"entity_id": "light.kitchen"}))["structuredContent"]
    assert one["attributes"]["brightness"] == 200
    gone = await target.call("get_state", {"entity_id": "light.nope"})
    assert gone["isError"] is True and "no such entity" in gone["content"][0]["text"]
    for tool, args in (("get_state", {"entity_id": "../config"}), ("get_state", {}),
                       ("list_states", {"domain": "a/b"}), ("call_service", {"domain": "light", "service": "turn_on"})):
        with pytest.raises(TargetError) as err:
            await target.call(tool, args)
        assert err.value.kind == "rejected"
    assert all(r.method == "GET" for r in hass.requests)                 # nothing was changed


async def test_homeassistant_service_calls_stay_inside_the_allow_list():
    hass = Hass()
    target = home(hass, service_domains=["light"])
    tools = {t.name: t for t in await target.list_tools()}
    assert tools["call_service"].input_schema["properties"]["domain"]["enum"] == ["light"]
    assert tools["call_service"].annotations == {"readOnlyHint": False}
    done = (await target.call("call_service", {"domain": "light", "service": "turn_on",
                                               "entity_id": "light.kitchen", "data": {"brightness": 10}}))
    assert done["structuredContent"]["called"] == "light.turn_on"
    import json
    assert json.loads(hass.requests[-1].content) == {"brightness": 10, "entity_id": ["light.kitchen"]}
    sent = len(hass.requests)
    for args in ({"domain": "lock", "service": "unlock", "entity_id": "lock.front_door"},      # domain
                 {"domain": "light", "service": "turn_on", "entity_id": "lock.front_door"},   # entity's domain
                 {"domain": "light", "service": "turn_on", "data": {"entity_id": "lock.front_door"}},
                 {"domain": "light", "service": "turn_on", "data": {"area_id": "hall"}},
                 {"domain": "light", "service": "turn_on", "data": {"target": {"device_id": "x"}}},
                 {"domain": "light", "service": "turn/on"},
                 {"domain": "light", "service": "turn_on", "entity_id": ["light.kitchen", 5]},
                 {"domain": "light", "service": "turn_on", "data": "all"}):
        with pytest.raises(TargetError) as err:
            await target.call("call_service", args)
        assert err.value.kind == "rejected"
    assert len(hass.requests) == sent                                    # none of them reached Home Assistant
    refused = await target.call("call_service", {"domain": "light", "service": "toggle"})
    assert refused["isError"] is True


async def test_homeassistant_token_is_sent_only_as_a_header_and_never_shown():
    hass = Hass()
    target = home(hass, service_domains=["light"])
    await target.call("list_states", {})
    assert hass.requests[0].headers["authorization"] == f"Bearer {TOKEN}" and TOKEN not in str(hass.requests[0].url)
    assert TOKEN not in repr(target.describe()) and TOKEN not in repr(await target.list_tools())
    with pytest.raises(TargetError) as err:
        await home(hass, token="wrong-token").call("list_states", {})
    assert err.value.kind == "upstream_auth" and "wrong-token" not in err.value.message
    hass.status = 503
    with pytest.raises(TargetError) as err:
        await target.call("get_state", {"entity_id": "light.kitchen"})
    assert err.value.kind == "upstream_error"

    def down(request):
        raise httpx.ReadTimeout("slow")

    with pytest.raises(TargetError) as err:
        await home(down).call("list_states", {})
    assert err.value.kind == "timeout"


def test_homeassistant_config_errors():
    client = httpx.AsyncClient(transport=httpx.MockTransport(Hass()))
    for options, token in (({"url": "hass.test"}, TOKEN), ({"url": "https://hass.test"}, None),
                           ({"url": "https://hass.test", "service_domains": "light"}, TOKEN),
                           ({"url": "https://hass.test", "service_domains": ["Light!"]}, TOKEN)):
        with pytest.raises(ValueError):
            HomeAssistantTarget("home", options, token, client)


# -- settings -------------------------------------------------------------------------------


def test_credentials_come_from_named_variables_and_static_headers_are_not_secrets():
    env = {"NAS_USER": USER, "NAS_PASSWORD": PASSWORD, "TECTUM_HA_TOKEN": TOKEN}
    s = parse({"external": [
        {"name": "nas", "kind": "synology", "url": "https://nas.test:5001",
         "username_env": "NAS_USER", "password_env": "NAS_PASSWORD"},
        {"name": "home", "kind": "homeassistant", "url": "https://hass.test:8123",
         "token_env": "TECTUM_HA_TOKEN", "service_domains": ["light"]},
        {"name": "peer", "url": "https://peer.test/mcp", "static_headers": {"Host": "peer.internal.test"}},
        {"name": "nouser", "kind": "synology", "url": "https://nas.test", "username_env": "NOT_SET",
         "password_env": "NAS_PASSWORD"},
        {"name": "notoken", "kind": "homeassistant", "url": "https://hass.test", "token_env": "NOT_SET"},
        {"name": "inline", "kind": "homeassistant", "url": "https://hass.test", "token": "pasted-token"},
        {"name": "inlineuser", "kind": "synology", "url": "https://nas.test", "username": "admin"},
        {"name": "sneaky", "url": "https://peer.test/mcp", "static_headers": {"Authorization": "Bearer pasted"}},
        {"name": "badhdr", "url": "https://peer.test/mcp", "static_headers": ["Host"]},
    ]}, env)
    by_name = {e.name: e for e in s.external}
    assert sorted(by_name) == ["home", "nas", "peer"]
    assert (by_name["nas"].username, by_name["nas"].password) == (USER, PASSWORD)
    assert by_name["home"].token == TOKEN and by_name["home"].options["service_domains"] == ["light"]
    assert by_name["peer"].options["static_headers"] == {"Host": "peer.internal.test"}
    assert not any(k.endswith("_env") for e in s.external for k in e.options)
    text = " ".join(s.problems) + repr(s)
    assert len(s.problems) == 6 and not any(v in text for v in (PASSWORD, TOKEN, "pasted"))
    assert "$NOT_SET is not set; target left off" in " ".join(s.problems)


def test_tool_filter():
    from tectum_gateway.connectors import ToolFilter

    assert not ToolFilter() and ToolFilter().offers("anything")
    only = ToolFilter(allow=["list_*", "get_state"])
    assert only and only.offers("list_sites") and only.offers("get_state") and not only.offers("restart")
    both = ToolFilter(allow=["*"], deny=["*restart*", "set_*"])
    assert both.offers("list_sites") and not both.offers("network_restart_device") and not both.offers("set_x")
    assert not ToolFilter(allow=[]).offers("anything")            # an empty allow list offers nothing
    assert ToolFilter(deny=["List_*"]).offers("list_sites")       # patterns are case-sensitive
    for bad in ("list_*", [1], [""]):
        with pytest.raises(ValueError):
            ToolFilter(allow=bad)



# -- TLS: pinning, ca_file, refusing plain http ---------------------------------------------

import asyncio
import datetime
import ipaddress
import ssl

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from tectum_gateway.connectors import tls


def make_cert(tmp_path, name, *, days=(-1, 30), san_ip="127.0.0.1"):
    """A self-signed certificate and key, written as PEM files. Returns (cert, key, der)."""
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.datetime.now(datetime.timezone.utc)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"{name}.test")])
    builder = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject)
               .public_key(key.public_key()).serial_number(x509.random_serial_number())
               .not_valid_before(now + datetime.timedelta(days=days[0]))
               .not_valid_after(now + datetime.timedelta(days=days[1])))
    if san_ip:
        builder = builder.add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(san_ip))]),
                                        critical=False)
    cert = builder.sign(key, hashes.SHA256())
    cert_path, key_path = tmp_path / f"{name}.crt", tmp_path / f"{name}.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    return cert_path, key_path, cert.public_bytes(serialization.Encoding.DER)


class TlsDsm:
    """The scripted DSM behind a real TLS listener on 127.0.0.1. Every response closes the
    connection, so each request makes a fresh handshake."""

    def __init__(self, cert, key):
        self.dsm = Dsm()
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.load_cert_chain(cert, key)
        self.handshakes = 0

    def present(self, cert, key):          # later handshakes show another certificate
        self.ctx.load_cert_chain(cert, key)

    async def __aenter__(self):
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", 0, ssl=self.ctx)
        self.port = self.server.sockets[0].getsockname()[1]
        self.url = f"https://127.0.0.1:{self.port}"
        return self

    async def __aexit__(self, *exc):
        self.server.close()
        await self.server.wait_closed()

    async def _serve(self, reader, writer):
        self.handshakes += 1
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            lines = head.decode().split("\r\n")
            method, path, _ = lines[0].split(" ", 2)
            headers = dict(line.split(": ", 1) for line in lines[1:] if ": " in line)
            body = await reader.readexactly(int(headers.get("Content-Length", headers.get("content-length", "0"))))
            reply = self.dsm(httpx.Request(method, f"https://nas.test{path}", content=body, headers=headers))
            data = reply.content
            writer.write(f"HTTP/1.1 {reply.status_code} OK\r\nContent-Type: application/json\r\n"
                         f"Content-Length: {len(data)}\r\nConnection: close\r\n\r\n".encode() + data)
            await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError, ssl.SSLError):
            pass
        finally:
            writer.close()


def tls_nas(url, **options):
    return SynologyTarget("nas", {"url": url, **options}, USER, PASSWORD)


async def test_pinned_certificate_carries_the_session(tmp_path):
    cert, key, der = make_cert(tmp_path, "nas", san_ip=None)      # names no address: system trust would fail
    async with TlsDsm(cert, key) as server:
        target = tls_nas(server.url, tls_fingerprint=tls.fingerprint_of(der))
        assert target.describe()["tls"] == "pinned"
        shares = (await target.call("list_shares", {}))["structuredContent"]
        assert shares["total"] == 1 and server.dsm.logins == 1
        assert "pinned_certificate_expired" not in target.describe()
        await target.close()


async def test_a_wrong_pin_sends_nothing(tmp_path):
    cert, key, der = make_cert(tmp_path, "nas")
    _, _, other = make_cert(tmp_path, "other")
    async with TlsDsm(cert, key) as server:
        target = tls_nas(server.url, tls_fingerprint=tls.fingerprint_of(other))
        with pytest.raises(TargetError) as err:
            await target.call("get_info", {})
        assert err.value.kind == "upstream_auth" and "does not match tls_fingerprint" in err.value.message
        assert tls.fingerprint_of(der) in err.value.message           # says what it saw, to compare
        assert server.dsm.requests == [] and PASSWORD not in err.value.message


async def test_a_certificate_swapped_after_pinning_fails_the_handshake(tmp_path):
    cert, key, der = make_cert(tmp_path, "nas")
    other_cert, other_key, _ = make_cert(tmp_path, "impostor")
    async with TlsDsm(cert, key) as server:
        target = tls_nas(server.url, tls_fingerprint=tls.fingerprint_of(der))
        await target.call("get_info", {})
        sent = len(server.dsm.requests)
        server.present(other_cert, other_key)                         # same address, another key
        with pytest.raises(TargetError) as err:
            await target.call("list_shares", {})
        assert err.value.kind == "upstream_auth" and "did not verify against the pin" in err.value.message
        assert len(server.dsm.requests) == sent                       # not one request reached it
        await target.close()


async def test_an_expired_pinned_certificate_is_still_trusted_and_reported(tmp_path):
    cert, key, der = make_cert(tmp_path, "nas", days=(-400, -10))
    async with TlsDsm(cert, key) as server:
        target = tls_nas(server.url, tls_fingerprint=tls.fingerprint_of(der).lower().replace("sha256:", ""))
        assert (await target.call("get_info", {}))["isError"] is False
        assert target.describe()["pinned_certificate_expired"] == tls.expired(der)
        await target.close()


async def test_ca_file_verifies_chain_and_address(tmp_path):
    cert, key, der = make_cert(tmp_path, "nas")                    # names 127.0.0.1
    async with TlsDsm(cert, key) as server:
        target = tls_nas(server.url, ca_file=str(cert))
        assert target.describe()["tls"] == "ca_file"
        assert (await target.call("get_info", {}))["isError"] is False
        await target.close()
    wrong_cert, wrong_key, _ = make_cert(tmp_path, "noaddr", san_ip="10.9.9.9")
    async with TlsDsm(wrong_cert, wrong_key) as server:
        target = tls_nas(server.url, ca_file=str(wrong_cert))          # trusted CA, wrong address
        with pytest.raises(TargetError) as err:
            await target.call("get_info", {})
        assert err.value.kind == "upstream_auth" and server.dsm.requests == []
    async with TlsDsm(cert, key) as server:                            # system trust: not a known CA
        with pytest.raises(TargetError) as err:
            await tls_nas(server.url).call("get_info", {})
        assert err.value.kind == "upstream_auth" and server.dsm.requests == []


def test_plain_http_and_verification_off_need_allow_insecure():
    for options in ({"url": "http://nas.test:5000"}, {"url": "https://nas.test:5001", "verify_tls": False},
                    {"url": "https://nas.test", "tls_fingerprint": "sha1:AB"},
                    {"url": "https://nas.test", "tls_fingerprint": "AB:CD"},
                    {"url": "https://nas.test", "tls_fingerprint": "ab" * 32, "ca_file": "/x.pem"}):
        with pytest.raises(ValueError):
            SynologyTarget("nas", options, USER, PASSWORD)
    assert SynologyTarget("nas", {"url": "http://nas.test:5000", "allow_insecure": True},
                          USER, PASSWORD).describe()["tls"] == "plain-http"
    assert SynologyTarget("nas", {"url": "https://nas.test", "verify_tls": False, "allow_insecure": True},
                          USER, PASSWORD).describe()["tls"] == "off"


def test_settings_refuse_a_credential_over_http_unless_told():
    env = {"T": TOKEN, "U": USER, "P": PASSWORD, "K": "key"}
    s = parse({"external": [
        {"name": "home", "kind": "homeassistant", "url": "http://hass.test:8123", "token_env": "T"},
        {"name": "homeok", "kind": "homeassistant", "url": "http://hass.test:8123", "token_env": "T",
         "allow_insecure": True},
        {"name": "nas", "kind": "synology", "url": "http://nas.test:5000", "username_env": "U", "password_env": "P"},
        {"name": "peer", "url": "http://peer.test/mcp", "headers_env": {"X-Key": "K"}},
        {"name": "spec", "kind": "openapi", "spec_url": "http://api.test/openapi.json", "headers_env": {"X-Key": "K"}},
        {"name": "open", "url": "http://open.test/mcp"},                     # no credential: http is fine
        {"name": "noverify", "kind": "synology", "url": "https://nas.test", "username_env": "U",
         "password_env": "P", "verify_tls": False},
        {"name": "badpin", "kind": "synology", "url": "https://nas.test", "username_env": "U",
         "password_env": "P", "tls_fingerprint": "not-hex"},
        {"name": "pinned", "kind": "synology", "url": "https://nas.test", "username_env": "U",
         "password_env": "P", "tls_fingerprint": "sha256:" + ":".join(["AB"] * 32)},
    ]}, env)
    assert sorted(e.name for e in s.external) == ["homeok", "open", "pinned"]
    text = " | ".join(s.problems)
    assert text.count("over plain http") == 4 and "allow_insecure" in text
    assert "verify_tls: false needs allow_insecure" in text and "tls_fingerprint must be" in text
    assert not any(v in text for v in (TOKEN, PASSWORD))


def test_fingerprint_forms_and_the_command(tmp_path, capsys):
    _, _, der = make_cert(tmp_path, "nas")
    canonical = tls.fingerprint_of(der)
    assert canonical.startswith("sha256:") and len(canonical) == 7 + 95
    hex_only = canonical[7:].replace(":", "").lower()
    for form in (canonical, canonical.lower(), canonical[7:], hex_only, " " + hex_only.upper() + " "):
        assert tls.normalise_fingerprint(form) == hex_only
    for bad in (None, 7, "", "sha1:" + hex_only, hex_only[:-2], "zz" * 32):
        with pytest.raises(ValueError):
            tls.normalise_fingerprint(bad)
    assert tls.main(["x", "http://nas.test"]) == 2


async def test_fingerprint_command_reads_a_live_certificate(tmp_path, capsys):
    cert, key, der = make_cert(tmp_path, "nas")
    async with TlsDsm(cert, key) as server:
        presented = await tls.peer_certificate("127.0.0.1", server.port, 5)
    assert presented == der and server.dsm.requests == []          # the probe sends no request
