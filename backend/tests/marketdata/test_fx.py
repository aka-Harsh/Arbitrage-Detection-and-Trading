from __future__ import annotations

from decimal import Decimal

from arbiter.contracts import FxConverter
from arbiter.core.clock import NS_PER_MS, SimulatedClock
from arbiter.core.enums import AssetClass, InstrumentKind
from arbiter.core.models import BookUpdate, Instrument, InstrumentUpdate
from arbiter.marketdata.bookstore import BookStore
from arbiter.marketdata.fx import FxService
from tests.conftest import T0, make_book, make_instrument

D = Decimal


class _Rig:
    def __init__(self, assume_pegs: bool = True, threshold: str = "50") -> None:
        self.clock = SimulatedClock(T0)
        self.store = BookStore()
        self.fx = FxService(self.store, self.clock, depeg_threshold_bps=D(threshold), assume_pegs=assume_pegs)
        self.listed: dict[str, list[Instrument]] = {}

    def pair(
        self,
        base: str,
        quote: str,
        mid: str,
        venue: str = "alpha",
        spread: str = "0.0002",
        kind: InstrumentKind = InstrumentKind.SPOT,
        ts: int = T0,
        live: bool = True,
    ) -> None:
        symbol = f"{base}{quote}"
        asset_class = AssetClass.FX if kind is InstrumentKind.FX_PAIR else AssetClass.CRYPTO
        self.listed.setdefault(venue, []).append(
            make_instrument(venue=venue, symbol=symbol, base=base, quote=quote, kind=kind, asset_class=asset_class)
        )
        self.fx.on_instruments(InstrumentUpdate(venue=venue, instruments=tuple(self.listed[venue]), ts_ns=T0))
        if live:
            m, s = D(mid), D(spread)
            self.store.on_book(
                make_book(
                    venue=venue,
                    symbol=symbol,
                    bids=[(str(m - s / 2), "1000")],
                    asks=[(str(m + s / 2), "1000")],
                    ts=ts,
                )
            )


def test_protocol_and_identity() -> None:
    rig = _Rig()
    assert isinstance(rig.fx, FxConverter)
    assert rig.fx.rate("USD", "USD") == 1
    assert rig.fx.rate("xbt", "BTC") == 1
    assert rig.fx.convert(D("5"), "EUR", "EUR") == D("5")
    assert rig.fx.rate("EUR", "USD") is None


def test_direct_inverse_and_convert() -> None:
    rig = _Rig()
    rig.pair("EUR", "USD", "1.25", kind=InstrumentKind.FX_PAIR)
    assert rig.fx.rate("EUR", "USD") == D("1.25")
    assert rig.fx.rate("USD", "EUR") == D("0.8")
    assert rig.fx.convert(D("100"), "EUR", "USD") == D("125")


def test_median_across_venues() -> None:
    rig = _Rig()
    rig.pair("BTC", "USD", "100", venue="a")
    rig.pair("BTC", "USD", "101", venue="b")
    rig.pair("BTC", "USD", "200", venue="c")
    assert rig.fx.rate("BTC", "USD") == D("101")


def test_two_hop_through_usd() -> None:
    rig = _Rig()
    rig.pair("EUR", "USD", "1.25")
    rig.pair("GBP", "USD", "1.5")
    assert abs(rig.fx.rate("EUR", "GBP") - D("1.25") / D("1.5")) < D("1e-20")  # type: ignore[operator]
    rig.pair("USDT", "USD", "0.999")
    converted = rig.fx.convert(D("1000"), "USDT", "EUR")
    assert converted is not None
    assert abs(converted - D("1000") * D("0.999") / D("1.25")) < D("1e-20")


def test_stale_books_are_not_used() -> None:
    rig = _Rig()
    rig.pair("EUR", "USD", "1.25", ts=T0 - 10_000 * NS_PER_MS)
    assert rig.fx.rate("EUR", "USD") is None
    rig.pair("EUR", "USD", "1.25", live=False)
    assert rig.fx.convert(D("1"), "EUR", "USD") is None


def test_one_sided_or_crossed_books_ignored() -> None:
    rig = _Rig()
    rig.pair("EUR", "USD", "1.25", live=False)
    rig.store.on_book(make_book(symbol="EURUSD", bids=[("1.3", "1")], asks=[("1.2", "1")]))
    assert rig.fx.rate("EUR", "USD") is None
    rig.store.on_book(BookUpdate(venue="alpha", symbol="EURUSD", bids=((D("1.2"), D("1")),), asks=(), recv_ts_ns=T0))
    assert rig.fx.rate("EUR", "USD") is None


def test_fx_service_ignores_non_currency_pairs_and_other_kinds() -> None:
    rig = _Rig()
    rig.pair("BTC", "ETH", "20")
    rig.pair("BTC", "USD", "50000", kind=InstrumentKind.PERPETUAL)
    assert rig.fx.rate("BTC", "ETH") is None
    assert rig.fx.rate("BTC", "USD") is None


def test_peg_fallback_with_confidence_flag() -> None:
    rig = _Rig()
    assert rig.fx.rate("USDT", "USD") == 1
    info = rig.fx.rate_info("USDT", "USD")
    assert info is not None
    assert info.assumed_peg
    live_info = _Rig()
    live_info.pair("USDT", "USD", "0.998")
    result = live_info.fx.rate_info("USDT", "USD")
    assert result is not None
    assert not result.assumed_peg
    assert result.rate == D("0.998")
    # stablecoin to stablecoin with no live data: both assumed at USD
    both = rig.fx.rate_info("USDT", "USDC")
    assert both is not None
    assert both.assumed_peg
    assert both.rate == 1


def test_peg_fallback_disabled() -> None:
    rig = _Rig(assume_pegs=False)
    assert rig.fx.rate("USDT", "USD") is None
    assert rig.fx.convert(D("10"), "USDC", "USD") is None


def test_peg_fallback_does_not_cover_fiat_gaps() -> None:
    rig = _Rig()
    assert rig.fx.rate("EUR", "USD") is None
    # EURC pegs to EUR, not USD: needs a live EUR/USD leg
    assert rig.fx.rate("EURC", "USD") is None
    rig.pair("EUR", "USD", "1.1")
    info = rig.fx.rate_info("EURC", "USD")
    assert info is not None
    assert info.assumed_peg
    assert info.rate == D("1.1")


def test_live_path_preferred_over_peg() -> None:
    rig = _Rig()
    rig.pair("USDC", "USD", "1.0004")
    rig.pair("USDT", "USDC", "0.9990")
    info = rig.fx.rate_info("USDT", "USD")
    assert info is not None
    assert not info.assumed_peg
    assert info.rate == D("0.9990") * D("1.0004")


def test_is_depegged() -> None:
    rig = _Rig(threshold="50")
    assert not rig.fx.is_depegged("USDT")  # no live data: unknown, not flagged
    rig.pair("USDT", "USD", "0.9960")  # 40 bps
    assert not rig.fx.is_depegged("USDT")
    rig.pair("USDT", "USD", "0.9940", venue="other")  # median of 0.9960 and 0.9940 = 0.995 -> 50 bps, not beyond
    assert not rig.fx.is_depegged("USDT")
    rig.pair("USDC", "USD", "0.9900")
    assert rig.fx.is_depegged("USDC")
    assert rig.fx.peg_deviation_bps("USDC") == D("-100")
    assert not rig.fx.is_depegged("USD")
    assert not rig.fx.is_depegged("BTC")
    assert rig.fx.peg_deviation_bps("BTC") is None


def test_is_depegged_above_peg_and_stale() -> None:
    rig = _Rig()
    rig.pair("USDT", "USD", "1.0100")
    assert rig.fx.is_depegged("USDT")
    rig.clock.advance_to(T0 + 60_000 * NS_PER_MS)
    assert not rig.fx.is_depegged("USDT")  # data stale, so unknown


def test_eur_stablecoin_depeg_uses_eur_peg() -> None:
    rig = _Rig()
    rig.pair("EURC", "EUR", "0.98")
    assert rig.fx.is_depegged("EURC")
