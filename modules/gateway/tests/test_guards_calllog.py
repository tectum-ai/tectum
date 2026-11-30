import asyncio

import pytest

from tectum_gateway.calllog import CallLogBuffer
from tectum_gateway.guards import Breaker, CircuitOpen, RateLimited, TokenBucket


def test_bucket_is_per_caller_per_target_and_refills():
    now = [0.0]
    bucket = TokenBucket(rpm=3, clock=lambda: now[0])
    for _ in range(3):
        bucket.take("a", "fetch")
    with pytest.raises(RateLimited) as err:
        bucket.take("a", "fetch")
    assert 19 < err.value.retry_after_s <= 20
    bucket.take("a", "memory")
    bucket.take("b", "fetch")
    now[0] += 20                      # one token back
    bucket.take("a", "fetch")
    with pytest.raises(RateLimited):
        bucket.take("a", "fetch")
    now[0] += 3600                    # never above the cap
    for _ in range(3):
        bucket.take("a", "fetch")
    with pytest.raises(RateLimited):
        bucket.take("a", "fetch")


def test_bucket_memory_is_bounded():
    now = [0.0]
    bucket = TokenBucket(rpm=10, clock=lambda: now[0], max_buckets=100)
    for i in range(1000):
        now[0] += 1
        bucket.take(f"caller-{i}", "t")
    assert len(bucket._buckets) <= 101


def test_breaker_opens_half_opens_for_one_caller_and_closes():
    now = [0.0]
    b = Breaker(threshold=3, reset_s=30, clock=lambda: now[0])
    for _ in range(2):
        b.admit("t")
        b.report("t", False)
    b.admit("t")                      # two failures: still closed
    b.report("t", True)               # success resets the count
    for _ in range(3):
        b.admit("t")
        b.report("t", False)
    with pytest.raises(CircuitOpen) as err:
        b.admit("t")
    assert err.value.retry_after_s == 30 and "t" in b.state()
    b.admit("other")                  # per target
    now[0] += 30
    b.admit("t")                      # the single trial call
    with pytest.raises(CircuitOpen):
        b.admit("t")                  # everyone else still waits
    b.report("t", False)              # trial failed: open for another full period
    with pytest.raises(CircuitOpen):
        b.admit("t")
    now[0] += 30
    b.admit("t")
    b.report("t", True)
    b.admit("t")
    assert b.state() == {}
    for _ in range(3):
        b.report("gone", False)
    b.forget("gone")
    b.admit("gone")


def make_buffer(**kw):
    sent, state = [], {"fail": False}

    async def post(batch):
        if state["fail"]:
            raise ConnectionError("core down")
        sent.append(list(batch))

    return CallLogBuffer(post, **kw), sent, state


def record(buf, n, start=0):
    for i in range(start, start + n):
        buf.record(caller="c", target="t", tool=f"tool{i}", ok=True, latency_ms=1.9)


async def test_batches_in_order():
    buf, sent, _ = make_buffer(batch_size=3)
    record(buf, 7)
    while len(buf):
        assert await buf.flush_once()
    assert [len(b) for b in sent] == [3, 3, 1]
    assert [e["tool"] for b in sent for e in b] == [f"tool{i}" for i in range(7)]
    entry = sent[0][0]
    assert set(entry) == {"id", "at", "caller", "target", "tool", "ok", "latency_ms", "error_kind",
                          "bytes_in", "bytes_out"}
    assert entry["latency_ms"] == 1 and len({e["id"] for b in sent for e in b}) == 7


async def test_failed_batch_is_kept_in_order_and_resent_with_the_same_ids():
    buf, sent, state = make_buffer(batch_size=3)
    record(buf, 4)
    ids = [e["id"] for e in buf._buffer]
    state["fail"] = True
    assert await buf.flush_once() is False and buf.failures == 1
    assert [e["id"] for e in buf._buffer] == ids
    assert 0 < buf.next_delay() <= 60
    record(buf, 1, start=4)
    state["fail"] = False
    while len(buf):
        await buf.flush_once()
    assert [e["id"] for b in sent for e in b][:4] == ids and buf.failures == 0
    assert buf.stats()["sent"] == 5


async def test_buffer_is_bounded_and_counts_what_it_drops():
    buf, sent, state = make_buffer(batch_size=10, max_entries=50)
    state["fail"] = True
    for round_ in range(20):
        record(buf, 10, start=round_ * 10)
        await buf.flush_once()
        assert len(buf) <= 50
    assert buf.dropped == 150 and len(buf) == 50
    assert buf._buffer[0]["tool"] == "tool150"      # the oldest went first
    state["fail"] = False
    await buf.drain()
    assert len(buf) == 0 and sum(len(b) for b in sent) == 50
    for _ in range(100):
        assert buf.next_delay() <= 60


async def test_run_loop_survives_failures_and_cancels_cleanly():
    buf, sent, state = make_buffer(batch_size=2, flush_interval_s=0.01)
    state["fail"] = True
    record(buf, 3)
    task = asyncio.create_task(buf.run())
    await asyncio.sleep(0.05)
    assert not task.done() and buf.failures >= 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(buf) == 3
