"""Mutable level-2 order book used by connectors while syncing a venue feed.

Connectors own one ``L2Book`` per instrument, apply snapshots and deltas to it
and, once it is valid, publish an immutable ``BookUpdate`` built with
:meth:`L2Book.to_update`.
"""

from __future__ import annotations

from collections.abc import Iterable
from decimal import Decimal
from itertools import islice

from sortedcontainers import SortedDict

from arbiter.core.enums import Side
from arbiter.core.models import BookUpdate, PriceLevel
from arbiter.core.numeric import ZERO


class L2Book:
    __slots__ = ("asks", "bids", "exchange_ts_ns", "seq", "symbol", "venue")

    def __init__(self, venue: str, symbol: str) -> None:
        self.venue = venue
        self.symbol = symbol
        self.bids: SortedDict = SortedDict()
        self.asks: SortedDict = SortedDict()
        self.seq: int | None = None
        self.exchange_ts_ns: int | None = None

    # -- mutation -----------------------------------------------------------

    def clear(self) -> None:
        self.bids.clear()
        self.asks.clear()
        self.seq = None
        self.exchange_ts_ns = None

    def apply_snapshot(
        self,
        bids: Iterable[tuple[Decimal, Decimal]],
        asks: Iterable[tuple[Decimal, Decimal]],
        seq: int | None = None,
        exchange_ts_ns: int | None = None,
    ) -> None:
        """Replace the whole book. Zero-size levels are ignored."""
        self.bids.clear()
        self.asks.clear()
        for price, size in bids:
            if size > ZERO:
                self.bids[price] = size
        for price, size in asks:
            if size > ZERO:
                self.asks[price] = size
        self.seq = seq
        self.exchange_ts_ns = exchange_ts_ns

    def set_level(self, side: Side, price: Decimal, size: Decimal) -> None:
        """Set one level's size. A size of zero removes the level."""
        levels = self.bids if side is Side.BUY else self.asks
        if size <= ZERO:
            levels.pop(price, None)
        else:
            levels[price] = size

    def apply_deltas(
        self,
        bids: Iterable[tuple[Decimal, Decimal]],
        asks: Iterable[tuple[Decimal, Decimal]],
        seq: int | None = None,
        exchange_ts_ns: int | None = None,
    ) -> None:
        for price, size in bids:
            self.set_level(Side.BUY, price, size)
        for price, size in asks:
            self.set_level(Side.SELL, price, size)
        if seq is not None:
            self.seq = seq
        if exchange_ts_ns is not None:
            self.exchange_ts_ns = exchange_ts_ns

    def truncate(self, depth: int) -> None:
        """Drop levels beyond ``depth`` on each side to bound memory."""
        while len(self.bids) > depth:
            self.bids.popitem(0)
        while len(self.asks) > depth:
            self.asks.popitem(-1)

    # -- queries ------------------------------------------------------------

    def best_bid(self) -> PriceLevel | None:
        if not self.bids:
            return None
        price, size = self.bids.peekitem(-1)
        return price, size

    def best_ask(self) -> PriceLevel | None:
        if not self.asks:
            return None
        price, size = self.asks.peekitem(0)
        return price, size

    def top_bids(self, n: int) -> tuple[PriceLevel, ...]:
        return tuple(islice(reversed(self.bids.items()), n))

    def top_asks(self, n: int) -> tuple[PriceLevel, ...]:
        return tuple(islice(self.asks.items(), n))

    def is_crossed(self) -> bool:
        """True when the best bid is at or above the best ask, which means the book is corrupt."""
        bid, ask = self.best_bid(), self.best_ask()
        return bid is not None and ask is not None and bid[0] >= ask[0]

    def is_empty(self) -> bool:
        return not self.bids and not self.asks

    def to_update(self, depth: int, recv_ts_ns: int) -> BookUpdate:
        return BookUpdate(
            venue=self.venue,
            symbol=self.symbol,
            bids=self.top_bids(depth),
            asks=self.top_asks(depth),
            recv_ts_ns=recv_ts_ns,
            exchange_ts_ns=self.exchange_ts_ns,
            seq=self.seq,
        )
