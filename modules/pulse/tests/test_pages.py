"""Each page with data, and each page with its backing service down."""

import html
import re

import pytest

from tectum_pulse.testing import ARBITER_IDLE, BUSY, SCOPED_KEY

CSRF = re.compile(r'name="csrf" value="([^"]+)"')


def text_of(html: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))


# ── 1. status ─────────────────────────────────────────────────────────────────


async def test_status_lists_every_module_and_instance(admin):
    page = await admin.get("/status")
    body = text_of(page.text)
    assert "6 modules" in body and "5 up" in body and "2 degraded" in body and "1 down" in body
    for instance in ("core-1", "gw-1", "fetch-1", "fetch-w1", "mem-1", "reason-1", "reason-w1", "sense-1"):
        assert instance in page.text
    assert "embed" in body and "models" in body and "no model access" in body   # degraded reasons
    assert page.text.count("worker, no port") == 2 and "http://memory.test" in page.text
    assert page.text.count('rowspan="2"') == 2                                  # fetch and reason
    assert "0.1.0" in body and "4 s ago" in body


async def test_a_restarted_instance_is_replaced_not_down(admin):
    old = dict(next(s for s in admin.world.services if s["instance"] == "fetch-1"),
               instance="fetch-0", status="down", last_seen=1.0)
    old_worker = dict(next(s for s in admin.world.services if s["instance"] == "fetch-w1"),
                      instance="fetch-w0", status="down", last_seen=1.0)
    admin.world.services[:0] = [old, old_worker]
    page = await admin.get("/status?replaced=show")
    body = text_of(page.text)
    assert "1 down" in body and "2 replaced" in body               # sense is really down
    assert page.text.count('class="faded"') == 2 and page.text.count("badge replaced") == 2
    assert page.text.index("fetch-1") < page.text.index("fetch-0")  # live instances first


async def test_replaced_instances_are_hidden_until_asked_for(admin):
    page = await admin.get("/status")
    assert "replaced-toggle" not in page.text                      # nothing replaced, no toggle
    for n in range(3):
        admin.world.services.append(dict(next(s for s in admin.world.services if s["instance"] == "fetch-1"),
                                         instance=f"fetch-old{n}", status="down", last_seen=1.0))
    page = await admin.get("/status")
    body = text_of(page.text)
    assert "fetch-old" not in page.text and "badge replaced" not in page.text
    assert "fetch-1" in page.text and "sense-1" in page.text       # live and really-down ones stay
    assert "3 replaced" in body and "show replaced (3)" in body
    assert 'href="/status?replaced=show"' in page.text
    assert page.text.count('rowspan="2"') == 2                     # fetch's rowspan counts shown rows only
    shown = await admin.get("/status?replaced=show")
    assert shown.text.count("badge replaced") == 3 and "hide replaced (3)" in text_of(shown.text)
    assert 'href="/status"' in shown.text


async def test_status_lists_declared_non_http_endpoints(admin):
    page = await admin.get("/status")
    assert "No module declares an endpoint other than its HTTP port." in page.text
    sense = next(s for s in admin.world.services if s["name"] == "sense")
    sense["manifest"]["endpoints"] = [
        {"name": "syslog", "protocol": "udp", "port": 5140, "description": "<b>RFC 3164</b> and 5424"},
        {"name": "api", "protocol": "http", "port": 4750},          # HTTP: already in the table above
        {"name": "syslog-tls", "protocol": "tcp", "port": 6514, "published_port": 16514},
        42, {}]                                                       # nonsense is skipped
    sense["health"]["endpoints"] = [{"name": "not-read", "protocol": "udp", "port": 9}]  # manifest only
    page = await admin.get("/status")
    body = text_of(page.text)
    assert "Other endpoints" in body and "syslog" in body and "port 5140" in body and "udp" in body
    assert "port 6514 (published as 16514)" in body and "&lt;b&gt;RFC 3164&lt;/b&gt;" in page.text
    assert "not-read" not in body
    assert "port 4750" not in body and "does not probe them" in body


async def test_status_when_core_is_down_or_empty(admin):
    admin.world.down.add("core")
    page = await admin.get("/status")
    assert page.status_code == 200 and "registry is unavailable" in text_of(page.text)
    assert "core is unreachable" in page.text and "<table" not in page.text
    admin.world.down.clear()
    admin.world.services.clear()
    assert "No module has registered yet." in (await admin.get("/status")).text


# ── 2. calls ──────────────────────────────────────────────────────────────────


async def test_calls_summary_and_recent_table(admin):
    page = await admin.get("/calls")
    body = text_of(page.text)
    assert "180 calls" in body and "3 errors" in body and "1.7% error rate" in body
    assert "25 ms p50" in body and "700 ms p95" in body
    assert "fetch_sources" in body and "memory_recall" in body and "2.5%" in body
    assert page.text.count("<svg") == 4 and "timeout" in body                   # bars, error kind
    assert "&lt;b&gt;reader&lt;/b&gt;" in page.text and "<b>reader</b>" not in page.text
    assert 'href="/calls?window=1h&amp;group=target%2Ctool' in page.text and "before=cursor-2" in page.text
    summary = admin.world.asked("core.test", "/call-log/summary")[-1]
    assert dict(summary.url.params) == {"window_s": "3600", "group_by": "target,tool"}


async def test_calls_window_grouping_filters_and_paging(admin):
    page = await admin.get("/calls?window=24h&group=caller&target=fetch&ok=false&before=cursor-2")
    summary = admin.world.asked("core.test", "/call-log/summary")[-1]
    assert dict(summary.url.params) == {"window_s": "86400", "target": "fetch", "group_by": "caller"}
    recent = admin.world.asked("core.test", "/call-log")[-1]
    assert dict(recent.url.params) == {"window_s": "86400", "target": "fetch", "ok": "false",
                                       "limit": "50", "before": "cursor-2"}
    assert "<th>Caller</th>" in page.text and "<th>Tool</th>" not in page.text.split("Recent calls")[0]
    assert "Older calls" not in page.text                                        # last page
    odd = await admin.get("/calls?window=forever&group=;drop&ok=maybe")           # nonsense falls back
    assert odd.status_code == 200
    assert dict(admin.world.asked("core.test", "/call-log/summary")[-1].url.params)["window_s"] == "3600"


async def test_calls_when_core_is_down(admin):
    admin.world.down.add("core")
    page = await admin.get("/calls")
    assert page.status_code == 200
    assert "Call analytics are unavailable" in page.text and "The call log is unavailable" in page.text


# ── 3. reason ─────────────────────────────────────────────────────────────────


async def test_reason_run_list_and_drift(admin):
    page = await admin.get("/reason")
    body = text_of(page.text)
    assert "When did the bridge open?" in body and 'href="/reason/runs/3"' in page.text
    assert "0.71" in body and "queued" in body
    assert "<script>alert" not in page.text and "&lt;script&gt;alert(&#39;run&#39;)" in page.text
    assert page.text.count("<polyline") == 3 and page.text.count("<circle") == 6   # three models, two runs
    assert "0.3750" in body and "0.4400" in body and "odd" in body
    assert 'class="swatch series-2"' in page.text
    await admin.get("/reason?state=done&model=odd&topic=bridges&offset=50")
    assert dict(admin.world.asked("reason.test", "/runs")[-1].url.params) == {
        "limit": "50", "offset": "50", "state": "done"}
    assert dict(admin.world.asked("reason.test", "/drift")[-1].url.params) == {
        "model": "odd", "topic": "bridges", "limit": "400"}


async def test_run_view_shows_answers_claims_and_similarity(admin):
    page = await admin.get("/reason/runs/3")
    body = text_of(page.text)
    assert "3 of 4 answered" in body and "0.71 agreement" in body
    assert "2 contested" in body and "1 consensus" in body
    # Claim table: label, claim, who backed it, and a column per model.
    assert page.text.count('class="badge label contested"') == 2
    assert page.text.count('class="badge label consensus"') == 1
    assert "The bridge opened in 1937." in body and "contradicts claim #1" in body
    assert "2 of 3" in body and "1 of 3" in body and "3 of 3" in body
    assert page.text.count('class="mark yes"') == 6 and page.text.count('class="mark no"') == 3
    assert "each model's wording" in page.text and "It opened in 1932." in body
    assert page.text.index("contested") < page.text.index("It is a steel arch bridge.")
    # Similarity matrix and drift.
    assert '<td class="sim-9">0.97</td>' in page.text and '<td class="sim-5">0.58</td>' in page.text
    assert page.text.count('class="sim-self"') == 3 and "0.4400" in body
    # Answers side by side, including the one that failed; model text is escaped.
    assert page.text.count('<article class="answer') == 4 and "no answer within 240s" in body
    assert "&lt;b&gt;bold?&lt;/b&gt;" in page.text and "<b>bold?</b>" not in page.text
    assert "Contested: 1932 [m1, m2] or 1937 [odd]" in body and "by m1 from the claim table" in body
    assert "Batch 1 (17.5 GB, in parallel): m1, m2." in body and "1 note on this run" in body


async def test_reason_unavailable_in_every_way(admin):
    missing = await admin.get("/reason/runs/999")
    assert missing.status_code == 404 and "divergence report is unavailable" in missing.text
    admin.world.down.add("reason")
    page = await admin.get("/reason")
    assert page.status_code == 200 and "run list is unavailable" in text_of(page.text)
    assert "Drift history is unavailable" in page.text and "reason is unreachable" in page.text
    assert (await admin.get("/reason/runs/3")).status_code == 200
    admin.world.down.clear()
    admin.world.services[:] = [s for s in admin.world.services if s["name"] != "reason"]
    admin.app.state.backends._registry = None
    assert "reason is not registered with core" in (await admin.get("/reason")).text
    admin.world.down.add("core")
    admin.app.state.backends._registry = None
    assert "core is unreachable" in (await admin.get("/reason")).text


async def test_reason_picker_lists_every_model_with_only_the_defaults_selected(admin):
    page = await admin.get("/reason")
    html, body = page.text, text_of(page.text)
    boxes = re.findall(r'<input type="checkbox" name="model" value="([^"]*)"([^>]*)>', html)
    assert [name for name, _ in boxes] == ["m1", "m2", "big:70b", "&lt;b&gt;new&lt;/b&gt;:3b", "small:1b", "gone:7b"]
    checked = [name for name, rest in boxes if "checked" in rest]
    assert checked == ["m1", "m2"]                                   # only the configured ones
    # unselected rows are dimmed; the missing one is dimmed, disabled and says so
    rows = re.findall(r'<label class="pick( [a-z ]+)?"', html)
    assert rows.count("") == 2 and sum("off" in r for r in rows) == 4
    assert 'value="gone:7b" disabled' in html and "missing" in body
    assert "does not fit on one GPU" in body and "over the size cap" in body
    # a separate synthesis choice, defaulting to the configured model
    synth = re.search(r'<select name="synthesis_model"[^>]*>(.*?)</select>', html, re.S).group(1)
    assert re.search(r'<option value="m2" selected>', synth) and synth.count("selected") == 1
    assert "gone:7b" not in synth
    assert "Pick 1, 3 or 5" in body and "2 of 3 default contributors selected" in body
    assert "<b>new</b>" not in html


async def test_reason_ask_sends_the_chosen_models_and_synthesis(admin):
    token = await admin.token("/reason")
    resp = await admin.post("/reason/ask", {"csrf": token, "question": "Why is the sky blue?",
                                            "model": ["m1", "m2", "small:1b"], "synthesis_model": "m1"})
    assert resp.status_code == 303 and resp.headers["location"] == "/reason/runs/9?msg=asked"
    assert admin.world.asks == [{"question": "Why is the sky blue?", "models": ["m1", "m2", "small:1b"],
                                 "synthesis_model": "m1"}]
    asked = admin.world.asked("reason.test", "/ask")[-1]
    assert asked.method == "POST" and asked.headers["authorization"] == "Bearer token-for-reason"
    assert "Question queued." in (await admin.get("/reason/runs/3?msg=asked")).text


@pytest.mark.parametrize("models, said", [
    (["m1", "m2"], "Pick 1, 3 or 5 contributors; 2 were picked"),
    (["m1", "m2", "m1", "small:1b", "<b>new</b>:3b"], "Pick 1, 3 or 5 contributors; 4 were picked"),
    (["m1", "m2", "gone:7b"], "gone:7b is not on the model host"),
    (["m1", "m2", "invented"], "invented is not on the model host"),
])
async def test_reason_ask_refuses_a_bad_pick_and_keeps_what_was_typed(admin, models, said):
    token = await admin.token("/reason")
    resp = await admin.post("/reason/ask", {"csrf": token, "question": "Keep <me>",
                                            "model": models, "synthesis_model": "m1"})
    assert resp.status_code == 400 and said in text_of(resp.text)
    assert "Keep &lt;me&gt;" in resp.text and admin.world.asks == []
    picked = [n for n, rest in re.findall(r'<input type="checkbox" name="model" value="([^"]*)"([^>]*)>',
                                          resp.text) if "checked" in rest]
    assert set(picked) == {html.escape(n) for n in models if n not in ("gone:7b", "invented")}


async def test_reason_ask_needs_a_question_a_synthesis_model_a_token_and_the_master_key(admin, make_browser):
    token = await admin.token("/reason")
    base = {"csrf": token, "question": "q?", "model": ["m1"], "synthesis_model": "m1"}
    assert "Ask a question" in text_of((await admin.post("/reason/ask", {**base, "question": " "})).text)
    assert "Pick the synthesis model" in text_of(
        (await admin.post("/reason/ask", {**base, "synthesis_model": "nope"})).text)
    bad = await admin.post("/reason/ask", {**base, "csrf": "forged"})
    assert bad.headers["location"] == "/reason?msg=bad_request"
    viewer = await make_browser()
    await viewer.login(SCOPED_KEY)
    page = await viewer.get("/reason")
    assert "read-only" in text_of(page.text) and 'action="/reason/ask"' not in page.text
    resp = await viewer.post("/reason/ask", {**base, "csrf": await viewer.token("/reason")})
    assert resp.headers["location"] == "/reason?msg=read_only"
    assert admin.world.asks == []


async def test_reason_picker_when_reason_cannot_list_models(admin):
    admin.world.picker = {"models": "nope"}
    page = await admin.get("/reason")
    assert page.status_code == 200 and "No models to choose from" in text_of(page.text)
    admin.world.down.add("reason")
    page = await admin.get("/reason")
    assert page.status_code == 200 and "model list is unavailable" in text_of(page.text)


# ── 4. memory ─────────────────────────────────────────────────────────────────


async def test_memory_browse_search_and_entry_with_provenance(admin):
    page = await admin.get("/memory")
    assert "How do heat pumps work?" in page.text and "1 entry" in text_of(page.text)
    await admin.get("/memory?q=heat+pump&intent=reference&expired=1&offset=50")
    assert dict(admin.world.asked("memory.test", "/memory")[-1].url.params) == {
        "q": "heat pump", "intent": "reference", "limit": "50", "offset": "50", "include_expired": "true"}
    listing = await admin.get("/memory?expired=1")
    assert "&lt;script&gt;alert(&#39;q&#39;)&lt;/script&gt;" in listing.text and "<script>alert" not in listing.text
    assert "expired" in listing.text and "waiting" in listing.text

    entry = await admin.get("/memory/7")
    body = text_of(entry.text)
    assert "They move heat." in body and "3 hits" in body and "embedded with nomic-embed-text" in body
    assert 'href="/reason/runs/3"' in entry.text and "from m1, m2" in body
    assert "fetch request 41, documents 1, 2" in body
    assert "Heat pump" in body and "abababababab" in body and "Not linked" not in body
    # A fetched URL is shown as text, never as a link, whatever it claims to be.
    assert "javascript:alert(1)" in entry.text and 'href="javascript' not in entry.text
    assert "&lt;i&gt;How&lt;/i&gt;" in entry.text
    hostile = await admin.get("/memory/8")
    assert "<img src=x" not in hostile.text and "&lt;img src=x onerror=alert(1)&gt;" in hostile.text
    assert "No fetched sources are linked" in hostile.text


async def test_memory_delete_needs_a_session_token_and_the_master_key(admin, make_browser):
    page = await admin.get("/memory/7")
    token = CSRF.search(page.text).group(1)
    assert 'data-confirm="Delete this memory entry?' in page.text
    for data in ({}, {"csrf": "forged"}):
        resp = await admin.post("/memory/7/delete", data)
        assert resp.headers["location"] == "/memory/7?msg=bad_request"
    cross = await admin.post("/memory/7/delete", {"csrf": token}, headers={"Origin": "http://evil.test"})
    assert cross.headers["location"] == "/memory/7?msg=bad_request"
    other = await make_browser()                       # another session's token is no use here
    await other.login(SCOPED_KEY)
    foreign = await other.token()
    assert (await admin.post("/memory/7/delete", {"csrf": foreign})).headers["location"].endswith("bad_request")
    assert admin.world.deleted == [] and 7 in admin.world.memory
    assert (await admin.get("/memory/7/delete")).status_code == 405       # never by GET

    done = await admin.post("/memory/7/delete", {"csrf": token})
    assert done.headers["location"] == "/memory?msg=deleted" and admin.world.deleted == [7]
    deleted = admin.world.asked("memory.test", "/memory/7")[-1]
    assert deleted.method == "DELETE" and deleted.headers["authorization"] == "Bearer token-for-memory"
    assert "Memory entry deleted." in (await admin.get("/memory?msg=deleted")).text
    gone = await admin.get("/memory/7")
    assert gone.status_code == 404 and "This entry is unavailable" in gone.text
    again = await admin.post("/memory/7/delete", {"csrf": token})
    assert again.headers["location"] == "/memory/7?msg=delete_failed"


async def test_memory_and_its_sources_when_services_are_down(admin):
    admin.world.down.add("fetch")
    entry = await admin.get("/memory/7")
    assert entry.status_code == 200 and "They move heat." in entry.text
    assert "source list is unavailable" in text_of(entry.text) and "fetch is unreachable" in entry.text
    admin.world.down.add("memory")
    page = await admin.get("/memory")
    assert page.status_code == 200 and "Memory is unavailable" in page.text
    token = await admin.token()
    resp = await admin.post("/memory/7/delete", {"csrf": token})
    assert resp.headers["location"] == "/memory/7?msg=delete_failed"


# ── 5. queue ──────────────────────────────────────────────────────────────────


async def test_queue_is_unavailable_until_core_has_the_api_then_fills_in(admin):
    page = await admin.get("/queue")
    assert page.status_code == 200 and "Job counts are unavailable" in page.text
    assert "core has no job-count API yet (GET /jobs/summary)" in page.text
    assert "Pulse does not go around core" in page.text and "<table" not in page.text
    admin.world.jobs_api = True
    page = await admin.get("/queue")
    body = text_of(page.text)
    assert "4 GPU jobs waiting." in body and "reason.run" in body and "fetch.source" in body
    assert 'class="callout"' in page.text and page.text.count("<tr") == 3
    admin.world.down.add("core")
    assert "core is unreachable" in (await admin.get("/queue")).text


# ── 6. gpu arbiter ────────────────────────────────────────────────────────────

BANNER = "Model host busy: Tectum Trade research in progress; back in about 3 min."
PAGES = ["/status", "/calls", "/reason", "/reason/runs/3", "/memory", "/memory/7", "/queue",
         "/gpu", "/config", "/config/fetch"]


@pytest.mark.parametrize("path", PAGES)
async def test_no_banner_and_no_arbiter_calls_until_one_is_registered(admin, path):
    page = await admin.get(path)
    assert page.status_code == 200 and 'class="host-busy"' not in page.text
    assert not [r for r in admin.world.requests if r.url.host == "arbiter.test"]


@pytest.mark.parametrize("path", PAGES)
async def test_busy_banner_is_on_every_page(admin, path):
    admin.world.add_arbiter()
    admin.app.state.backends._registry = None
    page = await admin.get(path)
    assert page.status_code == 200 and 'class="host-busy"' in page.text and BANNER in text_of(page.text)


async def test_banner_follows_the_arbiter_and_hides_when_it_is_idle_or_down(admin):
    world, backends = admin.world, admin.app.state.backends
    world.add_arbiter(ARBITER_IDLE)
    backends._registry = None
    assert 'class="host-busy"' not in (await admin.get("/status")).text
    # no message from the arbiter: the line is made from what holds the host
    world.arbiter_state = {"external": [{"name": "comfyui", "purpose": "<b>Image</b> generation", "eta_s": 50}]}
    backends._arbiter = None
    page = await admin.get("/calls")
    assert "Model host busy: &lt;b&gt;Image&lt;/b&gt; generation; back in about 1 min." in page.text
    world.down.add("arbiter")
    backends._arbiter = None
    page = await admin.get("/status")
    assert page.status_code == 200 and 'class="host-busy"' not in page.text
    # one fetch serves several pages; the login page never asks
    world.down.clear()
    backends._arbiter = None
    before = len(world.asked("arbiter.test", "/state"))
    await admin.get("/status"), await admin.get("/calls"), await admin.get("/queue")
    assert len(world.asked("arbiter.test", "/state")) == before + 1
    await admin.post("/logout", {"csrf": await admin.token()})
    assert 'class="host-busy"' not in (await admin.get("/login")).text


async def test_gpu_page_cards_holders_and_queue(admin):
    page = await admin.get("/gpu")
    assert page.status_code == 200 and "The GPU arbiter is unavailable" in page.text
    assert "arbiter is not registered with core" in page.text and "http-equiv" not in page.text.split("</head>")[1]
    admin.world.add_arbiter()
    admin.app.state.backends._registry = None
    page = await admin.get("/gpu")
    body = text_of(page.text)
    assert '<meta http-equiv="refresh" content="10">' in page.text
    assert "RTX 4090" in body and "22.4 of 24.0 GB VRAM in use (93.2%)" in body
    assert "6.0 of 12.0 GB VRAM in use (50.0%)" in body and "No model resident." in body
    assert "qwen2.5:32b" in body and "19.3 GB" in body and "nomic-embed-text" in body
    assert "vram-high" in page.text and page.text.count('class="bar"') == 2
    assert "tectum-trade" in body and "Tectum Trade research in progress" in body and "about 3 min" in body
    assert "comfyui" in body and "An image-generation job is running" in body and "external" in body
    first, second = body.index("Embedding 12 entries"), body.index("Quorum run:")
    assert first < second and "#1" in body and "#2" in body and "about 7 min" in body   # by position
    assert "&lt;i&gt;RTX 3060&lt;/i&gt;" in page.text and "&lt;b&gt;bridges&lt;/b&gt;" in page.text
    admin.world.arbiter_state = ARBITER_IDLE
    body = text_of((await admin.get("/gpu")).text)
    assert "Nothing holds the model host. It is free." in body and "Nobody is waiting." in body
    admin.world.down.add("arbiter")
    page = await admin.get("/gpu")
    assert page.status_code == 200 and "arbiter is unreachable" in page.text


async def test_gpu_page_only_reads(admin):
    assert (await admin.post("/gpu", {"csrf": await admin.token()})).status_code == 405


@pytest.mark.parametrize("status", [200, 202, 409, 423, 429, 503])
async def test_a_busy_answer_is_queued_never_an_error(admin, status):
    admin.world.busy, admin.world.busy_status = BUSY, status
    for path, what in (("/reason/runs/4", "divergence report is unavailable"),
                       ("/reason", "run list is unavailable")):
        page = await admin.get(path)
        body = text_of(page.text)
        assert page.status_code == 200
        assert "Queued, #2 in line, about 3 min." in body
        assert "Tectum Trade research in progress (held by tectum-trade)" in body
        assert what not in body and "HTTP" not in body and 'class="waiting"' in page.text
    assert "Model drift over time" in body          # the rest of the page is still there


async def test_a_queued_run_in_the_list_shows_its_place_in_line(admin):
    admin.world.run_busy = True
    body = text_of((await admin.get("/reason")).text)
    assert "queued #2 in line, about 3 min" in body and "Tectum Trade research in progress" in body
    # a busy body with only some of its fields still reads as queued
    admin.world.busy = {"busy": True, "message": "Waiting for the model host."}
    body = text_of((await admin.get("/reason/runs/3")).text)
    assert "Queued." in body and "Waiting for the model host." in body and "unavailable" not in body


# ── 7. config ─────────────────────────────────────────────────────────────────


async def test_config_is_a_read_only_view_with_forms_from_the_schema(admin):
    page = await admin.get("/config")
    assert "per_host_rps: 2" in page.text and "name: my-tectum" in page.text
    assert "endpoint: local" in page.text and "models.test:11434" not in page.text  # as the file has it
    assert 'href="/config/fetch"' in page.text and 'href="/config/site"' not in page.text
    assert "Nothing here writes the file" in page.text

    form = await admin.get("/config/fetch")
    assert form.text.count('class="field"') == 11 and "<fieldset>" in form.text
    assert 'name="f.per_host_rps" value="2"' in form.text and 'max="50"' in form.text
    assert '<option value="redact" selected>' in form.text and "Requests per second allowed" in form.text
    assert 'name="f.obey_robots" value="true" checked' in form.text
    assert 'method="get"' in form.text and "csrf" not in form.text.split("<main>")[1].split("</main>")[0]
    assert "Snippet" not in form.text


async def test_config_form_produces_a_snippet_and_writes_nothing(admin):
    before = len(admin.world.requests)
    page = await admin.get("/config/fetch", params={
        "make": "1", "f.per_host_rps": "0.5", "f.workers": "6", "f.on_injection": "flag",
        "seen.obey_robots": "1", "f.rss_feeds": "https://example.org/feed.xml\nhttps://example.net/rss",
        "f.user_agent": "TectumFetch/0.2", "f.lean_map": "{}", "f.intent_model.model": "small",
        "f.intent_model.timeout_s": "6.0", "seen.sources.rss": "1", "f.sources.rss": "true",
        "seen.sources.web": "1", "f.sources.web": "true"})
    snippet = re.search(r'<pre class="yaml" id="snippet-text">(.*?)</pre>', page.text, re.S).group(1)
    assert snippet.startswith("fetch:\n") and "per_host_rps: 0.5" in snippet and "workers: 6" in snippet
    assert "on_injection: flag" in snippet and "obey_robots: false" in snippet
    assert "- https://example.net/rss" in snippet and "endpoint: local" in snippet
    assert "user_agent" not in snippet                      # untouched defaults are left out
    assert "5 settings changed" in text_of(page.text) and "Nothing has been written." in page.text
    assert 'data-copy="snippet-text"' in page.text
    assert 'name="f.per_host_rps" value="2"' in page.text  # the form still shows what is in effect
    assert all(r.method == "GET" or r.url.path == "/token" for r in admin.world.requests[before:])

    bad = await admin.get("/config/fetch", params={"make": "1", "f.per_host_rps": "999",
                                                   "f.on_injection": "explode"})
    assert "Not produced" in bad.text and "must be at most 50" in bad.text and "snippet-text" not in bad.text
    same = await admin.get("/config/fetch", params={"make": "1"})
    assert "Nothing was changed" in same.text


async def test_config_sections_without_a_form_and_core_down(admin):
    site = await admin.get("/config/site")
    assert "No module that is running publishes a settings form" in site.text and "my-tectum" in site.text
    absent = await admin.get("/config/reason")
    assert absent.status_code == 200 and "No module that is running" in absent.text
    admin.world.down.add("core")
    admin.app.state.backends._registry = None
    page = await admin.get("/config")
    assert page.status_code == 200 and "The configuration is unavailable" in page.text
    assert (await admin.get("/config/fetch")).status_code == 200


@pytest.mark.parametrize("path", PAGES)
async def test_every_page_renders_when_everything_behind_it_is_down(admin, path):
    admin.world.add_arbiter()
    admin.world.down.update({"core", "gateway", "reason", "memory", "fetch", "arbiter"})
    admin.app.state.backends._registry = None
    page = await admin.get(path)
    assert page.status_code == 200 and "unavailable" in page.text
    assert "Traceback" not in page.text and "Log out" in page.text      # the shell is intact
    assert 'aria-current="page"' in page.text


GARBAGE = [[1, 2], "text", {}, {"services": "x", "groups": 5, "total": None, "entries": [3], "runs": 7,
                                "history": [{"model": None}, 4], "answers": {"a": 1}, "claims": "no",
                                "similarities": [{"model_a": "m"}], "counts": [{"count": "many"}],
                                "sections": [9, "fetch"], "config": [1], "provenance": "p",
                                "documents": 3, "summary": [1], "busy": "yes", "message": 7,
                                "cards": [{"vram_used_mb": "lots", "models": [None, {}]}, 3],
                                "holders": "x", "queue": [{"position": "first", "eta_s": True}],
                                "external": [{}]}]


@pytest.mark.parametrize("garbage", GARBAGE, ids=["list", "string", "empty", "wrong-types"])
@pytest.mark.parametrize("path", PAGES)
async def test_no_reply_shape_can_break_a_page(admin, path, garbage):
    admin.world.add_arbiter()
    admin.world.garbage = garbage
    admin.app.state.backends._registry = None
    page = await admin.get(path)
    assert page.status_code in (200, 502), page.status_code
    assert "Traceback" not in page.text and "Log out" in page.text
    assert 'aria-current="page"' in page.text
