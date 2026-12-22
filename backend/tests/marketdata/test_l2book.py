from decimal import Decimal as Dec

from arbiter.core.enums import Side
from arbiter.marketdata.depth import qty_within_limit, walk, walk_notional
from arbiter.marketdata.l2book import L2Book


def test_snapshot_and_deltas() -> None:
    book = L2Book("v", "S")
    book.apply_snapshot(
        [(Dec(99), Dec(1)), (Dec(100), Dec(2)), (Dec(98), Dec(0))],
        [(Dec(101), Dec(1)), (Dec(102), Dec(3))],
        seq=1,
    )
    assert book.best_bid() == (Dec(100), Dec(2))
    assert book.best_ask() == (Dec(101), Dec(1))
    assert len(book.bids) == 2
    book.apply_deltas([(Dec(100), Dec(0))], [(Dec("100.5"), Dec(4))], seq=2)
    assert book.best_bid() == (Dec(99), Dec(1))
    assert book.best_ask() == (Dec("100.5"), Dec(4))
    assert book.seq == 2
    update = book.to_update(depth=1, recv_ts_ns=5)
    assert update.bids == ((Dec(99), Dec(1)),)
    assert update.asks == ((Dec("100.5"), Dec(4)),)


def test_crossed_detection_and_truncate() -> None:
    book = L2Book("v", "S")
    book.apply_snapshot([(Dec(i), Dec(1)) for i in range(90, 100)], [(Dec(i), Dec(1)) for i in range(101, 111)])
    book.truncate(3)
    assert [p for p, _ in book.top_bids(10)] == [Dec(99), Dec(98), Dec(97)]
    assert [p for p, _ in book.top_asks(10)] == [Dec(101), Dec(102), Dec(103)]
    assert not book.is_crossed()
    book.set_level(Side.BUY, Dec(102), Dec(1))
    assert book.is_crossed()


def test_depth_walk() -> None:
    asks = ((Dec(100), Dec(1)), (Dec(101), Dec(2)), (Dec(105), Dec(10)))
    fill = walk(asks, Dec(2))
    assert fill.filled_qty == Dec(2)
    assert fill.avg_price == Dec("100.5")
    assert fill.worst_price == Dec(101)
    assert fill.levels_used == 2
    partial = walk(asks, Dec(20))
    assert not partial.is_complete(Dec(20))
    assert partial.filled_qty == Dec(13)
    spent = walk_notional(asks, Dec(201))
    assert spent.filled_qty == Dec(2)
    assert qty_within_limit(asks, Dec(101), buying=True) == Dec(3)
