"""Пул ключей: один ключ — один запрос, очередь FIFO, оценка ожидания."""

from __future__ import annotations

import asyncio

import pytest

from bot.keypool import KeyPool, KeyPoolError


def test_empty_pool_raises() -> None:
    pool = KeyPool([])
    assert pool.size == 0
    with pytest.raises(KeyPoolError):
        asyncio.run(pool.acquire())


def test_duplicates_are_dropped() -> None:
    pool = KeyPool(["a", " a ", "b", ""])
    assert pool.size == 2


def test_one_key_one_request_at_a_time() -> None:
    async def scenario() -> None:
        pool = KeyPool(["k1"])
        lease = await pool.acquire()
        assert lease.key == "k1"
        assert pool.free == 0

        waiting = asyncio.create_task(pool.acquire())
        await asyncio.sleep(0)
        assert pool.queued == 1
        assert not waiting.done()

        pool.release(lease, duration=2.0)
        second = await asyncio.wait_for(waiting, timeout=1)
        assert second.key == "k1"
        assert pool.busy == 1
        pool.release(second, duration=2.0)
        assert pool.free == 1

    asyncio.run(scenario())


def test_queue_is_fifo() -> None:
    async def scenario() -> None:
        pool = KeyPool(["k1"])
        first = await pool.acquire()

        order: list[int] = []

        async def waiter(number: int) -> None:
            lease = await pool.acquire()
            order.append(number)
            pool.release(lease, duration=1.0)

        tasks = [asyncio.create_task(waiter(n)) for n in range(3)]
        await asyncio.sleep(0)
        assert pool.queued == 3

        pool.release(first, duration=1.0)
        for _ in range(50):
            await asyncio.sleep(0.01)
            if len(order) == 3:
                break
        assert order == [0, 1, 2]
        await asyncio.gather(*tasks)

    asyncio.run(scenario())


def test_two_keys_serve_two_requests() -> None:
    async def scenario() -> None:
        pool = KeyPool(["k1", "k2"])
        first = await pool.acquire()
        second = await pool.acquire()
        assert {first.key, second.key} == {"k1", "k2"}
        assert pool.free == 0
        pool.release(first)
        pool.release(second)
        assert pool.free == 2

    asyncio.run(scenario())


def test_eta_grows_with_queue_and_keys() -> None:
    pool = KeyPool(["k1", "k2"], avg_seconds=10.0)
    assert pool.eta_seconds(1) == 10.0
    assert pool.eta_seconds(3) == 20.0
    single = KeyPool(["k1"], avg_seconds=10.0)
    assert single.eta_seconds(2) == 20.0


def test_cancelled_waiter_leaves_queue() -> None:
    async def scenario() -> None:
        pool = KeyPool(["k1"])
        lease = await pool.acquire()
        task = asyncio.create_task(pool.acquire())
        await asyncio.sleep(0)
        assert pool.queued == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert pool.queued == 0
        pool.release(lease)
        assert pool.free == 1

    asyncio.run(scenario())


def test_average_duration_updates() -> None:
    async def scenario() -> None:
        pool = KeyPool(["k1"], avg_seconds=10.0)
        lease = await pool.acquire()
        pool.release(lease, duration=30.0)
        assert 10.0 < pool.avg_seconds < 30.0

    asyncio.run(scenario())

def test_bad_key_is_removed_and_next_is_used() -> None:
    async def scenario() -> None:
        pool = KeyPool(["k1", "k2"])
        lease = await pool.acquire()
        assert pool.mark_bad(lease.key, "401") is True
        pool.release(lease)  # ключ уже выведен, повторно в пул не вернётся
        assert pool.size == 1
        assert pool.bad_keys == ["k1"]
        second = await pool.acquire()
        assert second.key == "k2"
        pool.release(second)
        assert pool.free == 1
        assert pool.mark_bad("нет такого") is False

    asyncio.run(scenario())
