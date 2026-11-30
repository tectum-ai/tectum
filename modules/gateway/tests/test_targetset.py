import pytest

from tectum_gateway.connectors import Target, TargetError, ToolSpec
from tectum_gateway.settings import ExternalSpec
from tectum_gateway.targetset import TargetSet


class Fake(Target):
    kind = "fake"

    def __init__(self, name, tools=("a",)):
        super().__init__(name)
        self.tool_names = list(tools)
        self.fail = None
        self.closed = False
        self.lists = 0

    async def list_tools(self):
        self.lists += 1
        if self.fail:
            raise self.fail
        return [ToolSpec(n, f"{n} of {self.name}") for n in self.tool_names]

    async def close(self):
        self.closed = True


def svc(name, status="up", url="http://x", tools=("a",), version="1", instance="i1"):
    return {"name": name, "instance": instance, "status": status, "url": url, "version": version,
            "manifest": {"tools": list(tools)}}


@pytest.fixture
def ts():
    made, changes, removed, now = {}, [], [], [0.0]

    def make_module(name, url):
        made[name] = Fake(name)
        return made[name]

    def make_external(spec):
        if spec.options.get("broken"):
            raise ValueError("bad options")
        made[spec.name] = Fake(spec.name, tools=("x",))
        return made[spec.name]

    s = TargetSet(make_module=make_module, make_external=make_external,
                  on_change=lambda: changes.append(1), on_remove=removed.append, clock=lambda: now[0])
    s.made, s.changes, s.removed, s.now = made, changes, removed, now
    return s


async def cycle(ts, services, max_age=60):
    await ts.sync_modules(services)
    await ts.refresh_tools(max_age)
    return ts.announce_if_changed()


async def test_modules_come_and_go(ts):
    assert await cycle(ts, [svc("fetch"), svc("memory", tools=("recall", "store"))]) is True
    assert [q for _, q, _ in ts.tools()] == ["fetch__a", "memory__a"]
    assert ts.find("fetch__a")[1] == "a" and ts.find("fetch__zzz") is None and ts.find("nope__a") is None
    assert ts.find("fetch") is None and ts.find("") is None
    assert await cycle(ts, [svc("fetch"), svc("memory", tools=("recall", "store"))]) is False
    old = ts.made["memory"]
    assert await cycle(ts, [svc("fetch")]) is True
    assert old.closed and ts.removed == ["memory"] and list(ts.entries) == ["fetch"]


async def test_liveness_rules(ts):
    await cycle(ts, [
        svc("up"), svc("degraded", status="degraded"), svc("down", status="down"),
        svc("unhealthy", status="unhealthy"), svc("portless", url=None), svc("toolless", tools=()),
        svc("core"), svc("gateway"), svc("Bad-Name"), {"name": 5}, {},
        svc("scaled", status="down", instance="i1"), svc("scaled", status="up", instance="i2"),
    ])
    assert sorted(ts.entries) == ["degraded", "scaled", "up"]


async def test_a_changed_manifest_rebuilds_the_target_and_relists(ts):
    await cycle(ts, [svc("fetch", version="1")])
    first = ts.made["fetch"]
    assert await cycle(ts, [svc("fetch", version="1")]) is False and ts.made["fetch"] is first
    await ts.sync_modules([svc("fetch", version="2", tools=("a", "b"))])
    assert first.closed and ts.made["fetch"] is not first
    ts.made["fetch"].tool_names = ["a", "b"]
    await ts.refresh_tools(60)
    assert ts.announce_if_changed() is True
    assert [q for _, q, _ in ts.tools()] == ["fetch__a", "fetch__b"]


async def test_tool_lists_refresh_on_a_timer_and_a_failed_listing_keeps_the_old_one(ts):
    await cycle(ts, [svc("fetch")])
    target = ts.made["fetch"]
    await ts.refresh_tools(60)
    assert target.lists == 1                       # still fresh
    ts.now[0] += 61
    target.fail = TargetError("unreachable", "down")
    await ts.refresh_tools(60)
    assert target.lists == 2 and [q for _, q, _ in ts.tools()] == ["fetch__a"]
    assert ts.entries["fetch"].error == "unreachable" and ts.announce_if_changed() is False
    target.fail = RuntimeError("bug")
    ts.now[0] += 61
    await ts.refresh_tools(60)                     # a target bug does not escape either
    target.fail, target.tool_names = None, ["a", "new", "new"]
    ts.now[0] += 61
    await ts.refresh_tools(60)
    assert [q for _, q, _ in ts.tools()] == ["fetch__a", "fetch__new"]     # duplicates dropped
    assert ts.announce_if_changed() is True and ts.entries["fetch"].error is None


async def test_a_module_that_cannot_be_listed_yet_is_retried_every_pass(ts):
    await ts.sync_modules([svc("fetch")])
    ts.made["fetch"].fail = TargetError("unreachable", "booting")
    await ts.refresh_tools(60)
    await ts.refresh_tools(60)
    assert ts.made["fetch"].lists == 2 and ts.tools() == []
    ts.made["fetch"].fail = None
    await ts.refresh_tools(60)
    assert len(ts.tools()) == 1


async def test_externals_and_name_clashes(ts):
    specs = (ExternalSpec("peer", "mcp", {"url": "u"}), ExternalSpec("fetch", "mcp", {"url": "u"}),
             ExternalSpec("broken", "rest", {"broken": True}))
    await ts.sync_externals(specs)
    await ts.refresh_tools(60)
    assert sorted(ts.entries) == ["fetch", "peer"] and "bad options" in ts.problems["broken"]
    external_fetch = ts.made["fetch"]

    await cycle(ts, [svc("fetch")])                # a real module claims the name
    assert external_fetch.closed and ts.entries["fetch"].source == "module"
    assert "module wins" in ts.problems["fetch"]

    await cycle(ts, [])                            # module gone: the external entry returns
    assert ts.entries["fetch"].source == "external" and "fetch" not in ts.problems

    peer = ts.made["peer"]
    await ts.sync_externals((ExternalSpec("peer", "mcp", {"url": "u"}),))
    assert ts.made["peer"] is peer and "broken" not in ts.problems and "fetch" not in ts.entries
    await ts.sync_externals((ExternalSpec("peer", "mcp", {"url": "changed"}),))
    assert peer.closed and ts.made["peer"] is not peer
    await ts.sync_externals(())
    assert ts.entries == {}
    await ts.close()
