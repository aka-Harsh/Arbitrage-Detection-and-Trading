import asyncio

from arbiter.bus.bus import EventBus, consume
from arbiter.core.events import Topic
from tests.conftest import make_book


async def test_publish_delivers_to_topic_and_wildcard() -> None:
    bus = EventBus()
    sub = bus.subscribe(Topic.BOOK, "t")
    star = bus.subscribe("*", "rec")
    book = make_book()
    bus.publish(Topic.BOOK, book)
    assert await sub.get() == book
    assert await star.get() == ("book", book)
    assert bus.stats.published["book"] == 1


def test_bounded_queue_drops_oldest() -> None:
    bus = EventBus()
    sub = bus.subscribe("x", "slow", maxsize=2)
    for i in range(1, 6):
        bus.publish("x", i)
    assert sub.stats.dropped == 3
    assert [sub.get_nowait(), sub.get_nowait(), sub.get_nowait()] == [4, 5, None]


def test_conflation_keeps_latest_per_key() -> None:
    bus = EventBus()
    sub = bus.subscribe(Topic.BOOK, "detector", conflate=lambda b: b.key)
    bus.publish(Topic.BOOK, make_book(venue="a", ts=1))
    bus.publish(Topic.BOOK, make_book(venue="b", ts=2))
    bus.publish(Topic.BOOK, make_book(venue="a", ts=3))
    first, second = sub.get_nowait(), sub.get_nowait()
    assert (first.venue, first.recv_ts_ns) == ("a", 3)
    assert second.venue == "b"
    assert sub.stats.conflated == 1


async def test_consume_survives_handler_errors() -> None:
    bus = EventBus()
    sub = bus.subscribe("x", "h")
    seen: list[int] = []

    def handler(v: int) -> None:
        if v == 2:
            raise RuntimeError("boom")
        seen.append(v)

    task = asyncio.create_task(consume(sub, handler))
    for i in range(1, 4):
        bus.publish("x", i)
    await asyncio.sleep(0.01)
    task.cancel()
    assert seen == [1, 3]
