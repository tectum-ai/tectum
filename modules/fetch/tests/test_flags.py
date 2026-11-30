"""fetch.bias_labels (default | none | local file over the default) and the optional
User-Agent contact (global, overridden per source type or per domain)."""

import json
import logging

import httpx
import pytest
from pydantic import ValidationError

from tectum_fetch.config import FetchConfig
from tectum_fetch.labels import DEFAULT_TABLE, BiasLabels, label_for, parse_table
from tectum_fetch.robots import product_token
from tectum_fetch.testing import make_config, make_fetcher

# Contact values below are reserved example names (RFC 2606), never real addresses.
CONTACT = {"name": "Example Ops", "email": "fetch-contact@example.org"}


# ── bias labels ──────────────────────────────────────────────────────────────

@pytest.fixture
def tables(tmp_path):
    default = tmp_path / "shipped.json"
    default.write_text(json.dumps({"about": "x", "labels": {
        "a.test": "center", "b.test": "left", "c.test": "right"}}))
    return BiasLabels(default_table=default, config_dir=tmp_path), tmp_path


def test_shipped_table_is_valid_and_ships_no_opinion():
    table = parse_table(DEFAULT_TABLE.read_bytes(), source="shipped", allow_null=False)
    assert table == {}
    assert FetchConfig().bias_labels == "default"


def test_default_mode_uses_the_shipped_table(tables):
    labels, _ = tables
    got = labels.resolve("default")
    assert (got.mode, got.error, got.labels["a.test"]) == ("default", None, "center")


def test_none_mode_has_no_labels_anywhere_even_inline(tables):
    labels, _ = tables
    got = labels.resolve("none", {"z.test": "inline"})
    assert got.labels == {} and got.mode == "none" and got.error is None
    assert label_for("https://a.test/x", got.labels) == "unknown"


def test_local_file_is_layered_over_the_default(tables):
    labels, tmp = tables
    (tmp / "mine.json").write_text(json.dumps({"labels": {
        "b.test": "centre-left", "c.test": None, "WWW.New.Test": "wire"}}))
    got = labels.resolve("mine.json")  # relative: read from the config directory
    assert got.mode == "file" and got.error is None
    assert got.labels == {"a.test": "center", "b.test": "centre-left", "new.test": "wire"}


def test_inline_lean_map_applies_last(tables):
    labels, tmp = tables
    (tmp / "mine.json").write_text(json.dumps({"labels": {"b.test": "file"}}))
    got = labels.resolve(str(tmp / "mine.json"), {"b.test": "inline"})
    assert got.labels["b.test"] == "inline"


@pytest.mark.parametrize("content, reason", [
    (None, "file not found"),
    ("{not json", "not valid JSON"),
    ('["a.test"]', 'expected an object with a "labels" object'),
    ('{"labels": {"not a domain": "x"}}', "is not a domain name"),
    ('{"labels": {"a.test": 3}}', "must be a non-empty string or null"),
    ('{"labels": {"a.test": "' + "x" * 41 + '"}}', "at most 40"),
])
def test_bad_local_file_is_reported_and_the_default_used(tables, caplog, content, reason):
    labels, tmp = tables
    path = tmp / "bad.json"
    if content is not None:
        path.write_text(content)
    with caplog.at_level(logging.ERROR, logger="tectum.fetch.labels"):
        got = labels.resolve(str(path))
    assert got.mode == "default" and got.labels["a.test"] == "center"
    assert reason in got.error and str(path) in got.error and "using the default table" in got.error
    assert labels.error == got.error
    assert any("bias label file rejected" in r.message for r in caplog.records)


def test_a_fixed_file_is_picked_up_without_a_restart(tables):
    labels, tmp = tables
    path = tmp / "mine.json"
    path.write_text("{broken")
    assert labels.resolve(str(path)).error
    path.write_text(json.dumps({"labels": {"a.test": "fixed"}}))
    got = labels.resolve(str(path))
    assert got.error is None and labels.error is None and got.labels["a.test"] == "fixed"


def test_most_specific_domain_wins():
    labels = {"example.test": "parent", "news.example.test": "child"}
    assert label_for("https://www.news.example.test/a", labels) == "child"
    assert label_for("https://blog.example.test/a", labels) == "parent"
    assert label_for("https://example.test.evil.test/", labels) == "unknown"


@pytest.mark.parametrize("value", ["", "  ", "labels.yaml", "sometimes", "/a\nb.json"])
def test_bias_labels_setting_is_validated(value):
    with pytest.raises(ValidationError, match="bias_labels"):
        FetchConfig.model_validate({"bias_labels": value})


def test_bias_labels_setting_accepts_the_three_modes():
    assert FetchConfig.model_validate({"bias_labels": "None"}).bias_labels == "none"
    assert FetchConfig.model_validate({"bias_labels": "/etc/tectum/x.json"}).bias_labels == "/etc/tectum/x.json"


# ── User-Agent contact ───────────────────────────────────────────────────────

def test_no_contact_by_default():
    cfg = FetchConfig()
    assert not cfg.contact.is_set() and cfg.contact_overrides == {}
    assert cfg.user_agent_for("sec.gov", "web") == cfg.user_agent


def test_global_contact_and_overrides_by_domain_then_source():
    cfg = FetchConfig.model_validate({
        "user_agent": "TectumFetch/0.2",
        "contact": {"name": "Example Ops", "url": "https://example.org/contact"},
        "contact_overrides": {
            "SEC.gov": CONTACT,
            "wiki": {"name": "Wiki Ops", "email": "wiki@example.org"},
            "quiet.test": {},
        },
    })
    assert cfg.user_agent_for("www.sec.gov", "web") == \
        "TectumFetch/0.2 (Example Ops; fetch-contact@example.org)"
    assert cfg.user_agent_for("efts.sec.gov", "rss").endswith("fetch-contact@example.org)")
    assert cfg.user_agent_for("en.wikipedia.test", "wiki") == "TectumFetch/0.2 (Wiki Ops; wiki@example.org)"
    assert cfg.user_agent_for("other.test", "web") == \
        "TectumFetch/0.2 (Example Ops; https://example.org/contact)"
    assert cfg.user_agent_for("quiet.test", "web") == "TectumFetch/0.2"  # empty override: none
    assert product_token(cfg.user_agent_for("www.sec.gov")) == "TectumFetch"


@pytest.mark.parametrize("contact, message", [
    ({"name": "Only Name"}, "email or url as well as a name"),
    ({"email": "a@example.org"}, "needs a name"),
    ({"name": "X", "email": "not-an-email"}, "not an email address"),
    ({"name": "X", "url": "ftp://example.org"}, "http:// or https://"),
    ({"name": "X (y)", "email": "a@example.org"}, "none of"),
    ({"name": "X\r\nInjected: 1", "email": "a@example.org"}, "printable"),
    ({"name": "X", "email": "a@example.org", "phone": "1"}, "Extra inputs"),
])
def test_contact_is_validated(contact, message):
    with pytest.raises(ValidationError, match=message):
        FetchConfig.model_validate({"contact": contact})
    with pytest.raises(ValidationError, match=message):
        FetchConfig.model_validate({"contact_overrides": {"sec.gov": contact}})


def test_override_keys_must_be_a_source_type_or_a_domain():
    with pytest.raises(ValidationError, match="neither a source type"):
        FetchConfig.model_validate({"contact_overrides": {"https://filings.test/x": CONTACT}})
    with pytest.raises(ValidationError, match="neither a source type"):
        FetchConfig.model_validate({"contact_overrides": {"edgar": CONTACT}})


def test_user_agent_rejects_header_injection():
    with pytest.raises(ValidationError, match="user_agent"):
        FetchConfig.model_validate({"user_agent": "Tectum/1\r\nX-Evil: 1"})


async def test_requests_carry_the_contact_for_their_host_and_source():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "start.test":
            return httpx.Response(302, headers={"location": "https://www.filings.test/doc"})
        seen[request.url.host] = request.headers["user-agent"]
        return httpx.Response(200, text="ok")

    cfg = make_config(TECTUM_FETCH__CONTACT_OVERRIDES=json.dumps({"filings.test": CONTACT}))
    fetcher = make_fetcher(cfg, handler)
    await fetcher.get("https://plain.test/", source="web")
    await fetcher.get("https://start.test/", source="web")  # redirect: the new host's contact
    await fetcher.aclose()
    assert seen["plain.test"] == "TectumFetch/0.1"
    assert seen["www.filings.test"] == "TectumFetch/0.1 (Example Ops; fetch-contact@example.org)"


# ── health ───────────────────────────────────────────────────────────────────

def test_worker_heartbeat_reports_a_bad_label_file(tmp_path):
    from tectum_fetch.worker import Worker

    bad = tmp_path / "labels.json"
    bad.write_text("{broken")
    cfg = make_config(TECTUM_FETCH__BIAS_LABELS=str(bad))
    worker = Worker(None, cfg, make_fetcher(cfg, lambda r: httpx.Response(200)), worker_id="w1")
    worker.db_ok = True
    body = worker.health()
    assert body["ok"] is True and body["degraded"] == ["bias_labels"]
    assert "not valid JSON" in body["problems"]["bias_labels"]
    bad.write_text('{"labels": {}}')
    assert worker.health()["degraded"] == [] and "problems" not in worker.health()
