from decimal import Decimal

from arbiter.core.enums import OpportunityStatus, Side, StrategyKind
from arbiter.core.events import Topic, decode_event, encode_event, event_ts_ns, topic_for
from arbiter.core.models import CostBreakdown, Leg, Opportunity
from tests.conftest import T0, make_book


def test_book_roundtrip_preserves_decimals() -> None:
    book = make_book(bids=[("100.10", "0.5")], asks=[("100.20", "1.25")])
    decoded = decode_event(encode_event(book))
    assert decoded == book
    assert topic_for(decoded) is Topic.BOOK
    assert event_ts_ns(decoded) == T0
    assert b'"type":"book"' in encode_event(book)


def test_opportunity_roundtrip_and_costs() -> None:
    costs = CostBreakdown(gross=Decimal("10"), fees=Decimal("3"), latency_penalty=Decimal("1"))
    opp = Opportunity(
        id="opp_1",
        key="cross:BTC:a:b",
        strategy=StrategyKind.CROSS_VENUE,
        status=OpportunityStatus.DETECTED,
        legs=(
            Leg(
                venue="a",
                symbol="BTCUSDT",
                side=Side.BUY,
                qty=Decimal(1),
                price=Decimal(100),
                limit_price=Decimal(100),
                quote="USDT",
            ),
            Leg(
                venue="b",
                symbol="BTC-USD",
                side=Side.SELL,
                qty=Decimal(1),
                price=Decimal(110),
                limit_price=Decimal(110),
                quote="USD",
            ),
        ),
        ccy="USD",
        notional=Decimal(100),
        costs=costs,
        net_profit=costs.net,
        net_profit_bps=Decimal(600),
        confidence=0.9,
        detected_ns=T0,
        data_ts_ns=T0,
        meta={"pair": "BTC"},
    )
    assert costs.net == Decimal(6)
    assert opp.venues == ("a", "b")
    assert decode_event(encode_event(opp)) == opp
