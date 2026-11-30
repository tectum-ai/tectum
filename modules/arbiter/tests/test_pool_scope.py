"""With a pool of model servers, the arbiter manages the one on its own host only."""

from tectum_arbiter.config import ArbiterConfig
from tectum_arbiter.engine import Arbiter
from tectum_arbiter.testing import FakeHost, OLLAMA, make_arbiter

POOL = {"max_model_gb": 64, "gpu_total_gb": 24, "endpoints": [
    {"name": "local", "kind": "ollama", "url": OLLAMA, "arbiter": True},
    {"name": "spare", "kind": "ollama", "url": "http://spare.test:11434", "priority": 10}]}


async def test_the_arbiter_reads_its_own_model_server_and_no_other_in_the_pool():
    fake = FakeHost()
    seen = []
    handle = fake.handle

    def recording(request):
        seen.append(request.url.host)
        return handle(request)

    fake.handle = recording
    arb = make_arbiter(fake, models=POOL)
    await arb.tick()
    assert "models.test" in seen and "spare.test" not in seen


def test_without_cards_the_host_size_is_its_own_endpoints_not_the_pools_default():
    config = ArbiterConfig(endpoint={"name": "local", "kind": "ollama", "url": OLLAMA, "gpu_total_gb": 32})
    arb = Arbiter(lambda: config, None, models=lambda: POOL)
    assert arb.total_gb() == 32.0
    plain = ArbiterConfig(endpoint={"name": "local", "kind": "ollama", "url": OLLAMA})
    assert Arbiter(lambda: plain, None, models=lambda: POOL).total_gb() == 24.0
