"""The size cap judges only the models a lease names, and judges reason's lineup as reason
does. Reproduces a run that was refused because its configured synthesis model (20 GB,
over a 16 GB cap but whole on one card) was held to the plain cap, and the refusal named
no model the client could leave out."""

import pytest

from tectum_arbiter.engine import LeaseError
from tectum_arbiter.testing import FakeHost, make_arbiter

# 16 GB cap; the owner's lineup names think:31b (20 GB) as the synthesis model.
LINEUP = {"max_model_gb": 16, "synthesis": "think:31b", "contributors": [],
          "clients": {"other": {"max_model_gb": 16}}}


def ask(models, gb, purpose="answering a question"):
    return {"purpose": purpose, "models": models, "vram_gb": gb}


@pytest.fixture
def fake():
    return FakeHost()        # cards of 12 and 32 GB; think:31b is 20 GB, deep:70b 40 GB


async def test_the_configured_synthesis_model_is_judged_as_reason_judges_it(fake):
    arb = make_arbiter(fake, models=LINEUP, comfy=False)
    status, reply = await arb.request("reason", ask(["think:31b", "small:9b"], 24))
    assert status == 200                               # 24 GB planned: whole on the 32 GB card
    await arb.release(reply["lease"]["id"], "reason")


async def test_the_lineup_exemption_is_reasons_alone(fake):
    arb = make_arbiter(fake, models=LINEUP, comfy=False)
    with pytest.raises(LeaseError) as other:            # another client: its own cap, no exemption
        await arb.request("other", ask(["think:31b"], 24))
    assert other.value.status == 403 and other.value.refused == ["think:31b"]
    assert other.value.message.startswith("client other: think:31b is 20 GB")


async def test_a_synthesis_model_too_big_for_any_card_is_refused_by_name(fake):
    arb = make_arbiter(fake, models={**LINEUP, "synthesis": "deep:70b"}, comfy=False)
    with pytest.raises(LeaseError) as refused:
        await arb.request("reason", ask(["small:9b", "deep:70b", "json:27b"], 30))
    # every model over the cap is named, so the client can ask again without them
    assert refused.value.refused == ["deep:70b", "json:27b"]
    assert "deep:70b is" in refused.value.message and "json:27b is" in refused.value.message


async def test_allow_large_on_a_lineup_entry_lifts_the_cap_for_reason(fake):
    section = {**LINEUP, "synthesis": "", "contributors": [{"model": "json:27b", "allow_large": True}]}
    arb = make_arbiter(fake, models=section, comfy=False)
    assert (await arb.request("reason", ask(["json:27b"], 21)))[0] == 200
    with pytest.raises(LeaseError):
        await arb.request("other", ask(["json:27b"], 21))


async def test_with_no_card_readings_the_stated_card_size_is_used(fake):
    fake.nvidia = False
    arb = make_arbiter(fake, models={**LINEUP, "gpu_card_gb": 16}, comfy=False, gpu_total_gb=44)
    with pytest.raises(LeaseError) as small_card:      # 24 GB planned does not fit a 16 GB card
        await arb.request("reason", ask(["think:31b"], 24))
    assert small_card.value.refused == ["think:31b"]


async def test_the_refusal_is_logged_with_the_models_it_names(fake, caplog):
    arb = make_arbiter(fake, models=LINEUP, comfy=False)
    with pytest.raises(LeaseError):
        await arb.request("other", ask(["think:31b"], 24))
    (record,) = [r for r in caplog.records if r.getMessage().startswith("lease refused")]
    assert record.client == "other" and record.refused == ["think:31b"]


async def test_the_api_reply_names_the_refused_models(fake):
    import httpx

    from tectum_common.arbiter import ArbiterClient, Refused

    class Runtime:
        def __init__(self, transport):
            self.http = httpx.AsyncClient(transport=transport)

    body = {"error": "client reason: think:31b is 20 GB, over models.max_model_gb (16)",
            "refused": ["think:31b"]}
    client = ArbiterClient(Runtime(httpx.MockTransport(lambda r: httpx.Response(403, json=body))))
    client._url, client._located_at = "http://arbiter.test", 1e18
    client._call = _direct(client)
    with pytest.raises(Refused) as refused:
        await client.acquire(purpose="p", models=["think:31b"], vram_gb=24)
    assert refused.value.models == ("think:31b",) and "think:31b is 20 GB" in str(refused.value)


def _direct(client):
    async def call(method, path, body=None):
        return await client._rt.http.request(method, client._url + path, json=body)
    return call
