from pathlib import Path

import pytest
from tectum_common import MissingSetting

from tectum_pulse import charts, forms
from tectum_pulse.config import load_env
from tectum_pulse.security import Sessions, Throttle, same_origin
from tectum_pulse.testing import FETCH_SCHEMA

PACKAGE = Path(forms.__file__).resolve().parent


def test_sessions_are_signed_expire_and_can_be_revoked():
    now = [1000.0]
    sessions = Sessions("module-secret-" + "x" * 30, clock=lambda: now[0])
    cookie, session = sessions.issue("admin", hours=1)
    assert sessions.read(cookie) == session and session.can_write
    assert "admin" not in cookie and "module-secret" not in cookie  # opaque enough, and no secret
    viewer_cookie, viewer = sessions.issue("viewer", hours=1)
    assert not viewer.can_write and viewer.sid != session.sid
    body, mac = cookie.split(".")
    for forged in (body + "." + mac[:-2] + "AA", viewer_cookie.split(".")[0] + "." + mac, "", "x.y",
                   "a" * 5000, None, cookie + "x"):
        assert sessions.read(forged) is None
    assert Sessions("another-secret-" + "y" * 30, clock=lambda: now[0]).read(cookie) is None
    now[0] += 3601
    assert sessions.read(cookie) is None                       # expired
    now[0] = 1000.0
    sessions.revoke(session)
    assert sessions.read(cookie) is None and sessions.read(viewer_cookie) == viewer


def test_csrf_tokens_are_bound_to_one_session():
    sessions = Sessions("module-secret-" + "x" * 30)
    token = sessions.csrf_token("sid-1")
    assert sessions.csrf_ok("sid-1", token)
    for binding, presented in (("sid-2", token), ("sid-1", ""), ("sid-1", None), (None, token),
                               ("sid-1", token + "x"), ("sid-1", "a" * 500)):
        assert not sessions.csrf_ok(binding, presented)
    pre_cookie, nonce = sessions.issue_pre()
    assert sessions.read_pre(pre_cookie) == nonce and sessions.read(pre_cookie) is None
    session_cookie, _ = sessions.issue("admin", 1)
    assert sessions.read_pre(session_cookie) is None           # one kind is never the other


def test_same_origin_and_throttle():
    assert same_origin(None, "pulse.test") and same_origin("http://pulse.test", "pulse.test")
    assert same_origin("https://PULSE.test:4760", "pulse.test:4760")
    for origin in ("http://evil.test", "null", "http://pulse.test.evil.test", "https://pulse.test:1"):
        assert not same_origin(origin, "pulse.test")
    now = [0.0]
    throttle = Throttle(clock=lambda: now[0], max_clients=3)
    assert [throttle.allow("a", 3) for _ in range(5)] == [True, True, True, False, False]
    assert throttle.allow("b", 3)
    now[0] = 61.0
    assert throttle.allow("a", 3)
    for client in "cdefg":
        throttle.allow(client, 3)
    assert len(throttle._hits) <= 3                             # bounded


def test_boot_needs_the_module_secret():
    with pytest.raises(MissingSetting, match="TECTUM_MODULE_SECRET"):
        load_env({})
    assert load_env({"TECTUM_MODULE_SECRET": "module-sec-s7" * 4}).port == 4760
    with pytest.raises(RuntimeError, match="session_hours"):
        load_env({"TECTUM_MODULE_SECRET": "module-sec-s7" * 4, "TECTUM_PULSE__SESSION_HOURS": "0"})


CURRENT = {"per_host_rps": 2, "rss_feeds": ["https://example.org/feed.xml"],
           "intent_model": {"endpoint": {"name": "local", "kind": "ollama", "url": "http://m:11434"},
                            "model": "small"}}


def test_fields_come_from_the_schema_with_the_values_in_effect():
    fields = {f.path: f for f in forms.build_fields(FETCH_SCHEMA, CURRENT)}
    assert [f.kind for f in fields.values()] == ["number", "int", "enum", "bool", "list", "text",
                                                 "json", "group", "group"]
    rps = fields["per_host_rps"]
    assert (rps.value, rps.default, rps.in_file, rps.maximum) == (2, 1.0, True, 50)
    assert "Requests per second" in rps.description
    assert (fields["workers"].value, fields["workers"].in_file) == (2, False)   # the default
    assert fields["on_injection"].choices == ["redact", "flag"]
    assert fields["rss_feeds"].text == "https://example.org/feed.xml"
    assert [c.path for c in fields["sources"].children] == ["sources.rss", "sources.web"]  # $ref
    model = {c.path: c for c in fields["intent_model"].children}                # "X or null"
    assert model["intent_model.model"].value == "small" and model["intent_model.timeout_s"].value == 6.0
    assert forms.build_fields({}, None) == [] and forms.build_fields({"properties": {}}, {}) == []


def test_form_to_snippet_keeps_the_section_and_applies_only_changes():
    fields = forms.build_fields(FETCH_SCHEMA, CURRENT)
    untouched = {"f.per_host_rps": "2", "f.workers": "2", "f.on_injection": "redact",
                 "seen.obey_robots": "1", "f.obey_robots": "true",
                 "f.rss_feeds": "https://example.org/feed.xml", "f.user_agent": "TectumFetch/0.2",
                 "f.lean_map": "{}", "seen.sources.rss": "1", "f.sources.rss": "true",
                 "seen.sources.web": "1", "f.sources.web": "true",
                 "f.intent_model.model": "small", "f.intent_model.timeout_s": "6.0"}
    assert forms.read_form(fields, untouched) == ({}, [])
    changes, problems = forms.read_form(fields, {
        **untouched, "f.per_host_rps": "0.5", "f.workers": "6", "f.on_injection": "flag",
        "seen.obey_robots": "1", "f.obey_robots": "",            # unchecked box
        "f.rss_feeds": "https://example.org/feed.xml\n\n https://example.net/rss ",
        "f.lean_map": '{"example.org": "center"}', "f.intent_model.timeout_s": "9"})
    del changes["obey_robots"]
    assert problems == [] and changes == {
        "per_host_rps": 0.5, "workers": 6, "on_injection": "flag",
        "rss_feeds": ["https://example.org/feed.xml", "https://example.net/rss"],
        "lean_map": {"example.org": "center"}, "intent_model.timeout_s": 9}
    text = forms.snippet("fetch", CURRENT, {**changes, "obey_robots": False})
    import yaml
    parsed = yaml.safe_load(text)["fetch"]
    assert parsed["per_host_rps"] == 0.5 and parsed["workers"] == 6 and parsed["obey_robots"] is False
    assert parsed["rss_feeds"][1] == "https://example.net/rss"
    # What was in the file stays, and the endpoint goes back to being a name, as the file has it.
    assert parsed["intent_model"] == {"endpoint": "local", "model": "small", "timeout_s": 9}
    assert "user_agent" not in parsed                              # an untouched default is not added
    assert forms.as_yaml("fetch", CURRENT).count("endpoint: local") == 1


def test_bad_form_values_are_reported_not_emitted():
    fields = forms.build_fields(FETCH_SCHEMA, CURRENT)
    changes, problems = forms.read_form(fields, {
        "f.per_host_rps": "fast", "f.workers": "-3", "f.on_injection": "explode",
        "f.lean_map": "{not json", "f.intent_model.timeout_s": "", "f.user_agent": "Mine/1"})
    assert changes == {"user_agent": "Mine/1"}
    assert sorted(p.split(":")[0] for p in problems) == ["lean_map", "on_injection", "per_host_rps", "workers"]
    over = forms.read_form(fields, {"f.per_host_rps": "51"})[1]
    assert over == ["per_host_rps: must be at most 50"]
    assert forms.read_form(fields, {}) == ({}, [])                 # an empty query changes nothing


def test_charts_escape_and_stay_in_bounds():
    assert charts.sim_class(None) == "sim-none" and charts.sim_class(1.0) == "sim-9"
    assert charts.sim_class(0.0) == "sim-0" and charts.sim_class(0.97) == "sim-9" and charts.sim_class(-3) == "sim-0"
    assert 'width="60.0"' in charts.bar(5, 10) and 'width="0.0"' in charts.bar(5, 0)
    assert 'width="120.0"' in charts.bar(50, 10)
    assert charts.drift_chart([]) == ""
    history = [{"run_id": 1, "model": "<script>x</script>", "drift": 0.2, "created_at": "a"},
               {"run_id": 2, "model": "<script>x</script>", "drift": 0.4, "created_at": "b"},
               {"run_id": 2, "model": "m2", "drift": None, "created_at": "b"}]
    svg = str(charts.drift_chart(history))
    assert svg.startswith("<svg") and "<script>" not in svg and "&lt;script&gt;" in svg
    assert svg.count("<circle") == 2 and svg.count("<polyline") == 1
    assert "<svg" in str(charts.drift_chart(history[:1]))          # a single point still draws


def test_nothing_is_loaded_from_outside():
    """Air-gapped LAN: no CDN, no web fonts, no remote script, no inline script or style."""
    for path in [*(PACKAGE / "templates").glob("*.html"), *(PACKAGE / "static").iterdir()]:
        text = path.read_text()
        for needle in ("http://", "https://", "//cdn", "@import", "url(", "fonts.g"):
            assert needle not in text, f"{path.name} contains {needle}"
        if path.suffix == ".html":
            assert "<style" not in text and " style=" not in text and "onclick=" not in text
            assert "|safe" not in text                              # backend text is never trusted
            for tag in text.split("<script")[1:]:
                assert tag.lstrip().startswith('src="/static/'), f"inline script in {path.name}"
