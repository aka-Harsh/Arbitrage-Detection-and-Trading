"""Event matcher tests with realistic Polymarket, Kalshi and bookmaker titles."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from arbiter.core.clock import NS_PER_SECOND
from arbiter.core.enums import AssetClass, InstrumentKind
from arbiter.core.models import Instrument
from arbiter.mapping.events import (
    EventListing,
    EventMatcher,
    MatcherConfig,
    extract_months,
    extract_numbers,
    listings_from_instruments,
)

CLOSE = datetime(2026, 12, 31, 23, 59, tzinfo=UTC)


def ns(dt: datetime) -> int:
    return int(dt.timestamp()) * NS_PER_SECOND


def pred(
    venue: str,
    key: str,
    title: str,
    close: datetime | None = CLOSE,
    rules: str = "Resolves per official source.",
    source: str = "Federal Reserve",
) -> EventListing:
    return EventListing(
        venue=venue,
        event_key=key,
        title=title,
        outcomes=("YES", "NO"),
        close_ns=None if close is None else ns(close),
        rules=rules,
        resolution_source=source,
    )


def test_true_match_is_proposed_pending() -> None:
    a = pred("polymarket", "polymarket:0xabc", "Will the Fed cut rates in December 2026?")
    b = pred("kalshi", "kalshi:FED-26DEC", "Fed cuts rates in December 2026?")
    groups = EventMatcher().propose([a, b])
    assert len(groups) == 1
    g = groups[0]
    assert g.status == "pending"
    assert g.confidence >= 0.85
    assert {link.venue for link in g.links} == {"polymarket", "kalshi"}
    assert g.outcomes == ("YES", "NO")
    assert g.warnings == ()


def test_never_auto_approve_by_default_and_warnings_block_it() -> None:
    a = pred("polymarket", "p:1", "Will Bitcoin reach $100,000 by December 31, 2026?")
    b = pred("kalshi", "k:1", "Bitcoin reach $100k by December 31, 2026?")
    assert EventMatcher().propose([a, b])[0].status == "pending"
    auto = EventMatcher(MatcherConfig(auto_approve_confidence=0.8))
    assert auto.propose([a, b])[0].status == "approved"
    b_warn = pred("kalshi", "k:1", "Bitcoin reach $100k by December 31, 2026?", close=CLOSE + timedelta(hours=6))
    g = auto.propose([a, b_warn])[0]
    assert g.status == "pending"
    assert any("close times differ" in w for w in g.warnings)


def test_auto_approve_threshold_respected() -> None:
    a = pred("polymarket", "p:1", "Will Bitcoin reach $100,000 by December 31, 2026?")
    b = pred("kalshi", "k:1", "Bitcoin reach $100k by December 31, 2026?")
    assert EventMatcher(MatcherConfig(auto_approve_confidence=0.9999)).propose([a, b])[0].status == "pending"


def test_different_threshold_is_not_matched() -> None:
    a = pred("polymarket", "p:1", "Will Bitcoin reach $100,000 by December 31, 2026?")
    b = pred("kalshi", "k:1", "Will Bitcoin reach $120,000 by December 31, 2026?")
    assert EventMatcher().propose([a, b]) == []


def test_different_date_is_not_matched() -> None:
    a = pred("polymarket", "p:1", "Will the Fed cut rates in December 2026?")
    b = pred("kalshi", "k:1", "Will the Fed cut rates in November 2026?")
    assert EventMatcher().propose([a, b]) == []
    c = pred("kalshi", "k:2", "Will the Fed cut rates in December 2027?")
    assert EventMatcher().propose([a, c]) == []


def test_before_versus_after_and_missing_deadline_rejected() -> None:
    a = pred("polymarket", "p:1", "Will Trump be impeached before 2027?")
    assert EventMatcher().propose([a, pred("kalshi", "k:1", "Will Trump be impeached after 2027?")]) == []
    assert EventMatcher().propose([a, pred("kalshi", "k:2", "Will Trump be impeached in 2027?")]) == []


def test_before_vs_by_matches_with_warning() -> None:
    a = pred("polymarket", "p:1", "Will Trump be impeached before 2027?")
    b = pred("kalshi", "k:1", "Will Trump be impeached by 2027?")
    g = EventMatcher().propose([a, b])
    assert len(g) == 1
    assert any("deadlines" in w for w in g[0].warnings)


def test_direction_and_negation_guards() -> None:
    a = pred("polymarket", "p:1", "Will ETH be above $5,000 on June 30?")
    assert EventMatcher().propose([a, pred("kalshi", "k:1", "Will ETH be below $5,000 on June 30?")]) == []
    n = pred("polymarket", "p:2", "Will Biden win the 2028 election?")
    assert EventMatcher().propose([n, pred("kalshi", "k:2", "Will Biden not win the 2028 election?")]) == []


def test_close_time_far_apart_rejected_and_missing_warns() -> None:
    a = pred("polymarket", "p:1", "Will the Fed cut rates in December 2026?")
    far = pred("kalshi", "k:1", "Will the Fed cut rates in December 2026?", close=CLOSE + timedelta(days=30))
    assert EventMatcher().propose([a, far]) == []
    none = pred("kalshi", "k:2", "Will the Fed cut rates in December 2026?", close=None)
    g = EventMatcher().propose([a, none])[0]
    assert any("close time missing" in w for w in g.warnings)


def test_resolution_source_difference_warns() -> None:
    a = pred("polymarket", "p:1", "Will US CPI exceed 3.0% in March 2026?", source="BLS")
    b = pred("kalshi", "k:1", "Will US CPI exceed 3.0% in March 2026?", source="Cleveland Fed nowcast")
    g = EventMatcher().propose([a, b])[0]
    assert any("resolution sources differ" in w for w in g.warnings)
    assert g.status == "pending"


def test_missing_rules_warn() -> None:
    a = pred("polymarket", "p:1", "Will the Fed cut rates in December 2026?", rules="")
    b = pred("kalshi", "k:1", "Will the Fed cut rates in December 2026?")
    g = EventMatcher().propose([a, b])[0]
    assert any("rules not available for polymarket" in w for w in g.warnings)


def test_unrelated_and_same_venue_not_matched() -> None:
    a = pred("polymarket", "p:1", "Will the Fed cut rates in December 2026?")
    b = pred("kalshi", "k:1", "Will it rain in London on December 25, 2026?")
    assert EventMatcher().propose([a, b]) == []
    c = pred("polymarket", "p:2", "Will the Fed cut rates in December 2026?")
    assert EventMatcher().propose([a, c]) == []


def test_binary_vs_multi_outcome_incompatible() -> None:
    a = pred("polymarket", "p:1", "Who will win the 2026 World Cup, France?")
    b = EventListing(
        venue="kalshi",
        event_key="k:1",
        title="Who will win the 2026 World Cup, France?",
        outcomes=("France", "Brazil", "Other"),
        close_ns=ns(CLOSE),
    )
    assert EventMatcher().propose([a, b]) == []


def test_three_venues_form_one_group() -> None:
    a = pred("polymarket", "p:1", "Will the Fed cut rates in December 2026?")
    b = pred("kalshi", "k:1", "Fed cuts rates in December 2026?")
    c = pred("manifold", "m:1", "Will the Fed cut rates in December 2026?")
    groups = EventMatcher().propose([a, b, c])
    assert len(groups) == 1
    assert [link.venue for link in groups[0].links] == ["kalshi", "manifold", "polymarket"]


def test_rejected_sets_block_proposals() -> None:
    a = pred("polymarket", "p:1", "Will the Fed cut rates in December 2026?")
    b = pred("kalshi", "k:1", "Fed cuts rates in December 2026?")
    assert EventMatcher().propose([a, b], rejected=[frozenset({"p:1", "k:1"})]) == []


def sports(
    venue: str, key: str, title: str, outcomes: tuple[str, ...], start: datetime, league: str = "EPL"
) -> EventListing:
    return EventListing(venue=venue, event_key=key, title=title, outcomes=outcomes, close_ns=ns(start), league=league)


def test_sports_team_name_variants_match() -> None:
    kick = datetime(2026, 12, 12, 15, 0, tzinfo=UTC)
    a = sports(
        "theoddsapi.pinnacle", "tp:1", "Manchester United vs Arsenal", ("Manchester United", "Draw", "Arsenal"), kick
    )
    b = sports(
        "betfair",
        "bf:1",
        "Man Utd v Arsenal FC",
        ("Man Utd", "Draw", "Arsenal FC"),
        kick + timedelta(minutes=5),
        league="English Premier League",
    )
    groups = EventMatcher().propose([a, b])
    assert len(groups) == 1
    g = groups[0]
    assert set(g.outcomes) == {"Manchester United", "DRAW", "Arsenal FC"}
    betfair = next(link for link in g.links if link.venue == "betfair")
    assert betfair.outcome_map == {"Man Utd": "Manchester United", "Draw": "DRAW", "Arsenal FC": "Arsenal FC"}


def test_sports_different_teams_or_two_way_vs_three_way_not_matched() -> None:
    kick = datetime(2026, 12, 12, 15, 0, tzinfo=UTC)
    a = sports("v1", "a:1", "Arsenal vs Chelsea", ("Arsenal", "Draw", "Chelsea"), kick)
    b = sports("v2", "b:1", "Arsenal vs Liverpool", ("Arsenal", "Draw", "Liverpool"), kick)
    assert EventMatcher().propose([a, b]) == []
    c = sports("v2", "b:2", "Arsenal vs Chelsea", ("Arsenal", "Chelsea"), kick)
    assert EventMatcher().propose([a, c]) == []


def test_number_and_month_helpers() -> None:
    assert extract_numbers("BTC above $100,000?") == extract_numbers("BTC above 100k?") == {"100000"}
    assert extract_numbers("CPI 3.50% in 2026") == {"3.5", "2026"}
    assert extract_months("Dec 31") == extract_months("December") == {12}
    assert extract_months("it may rain") == set()
    assert extract_months("by May 1") == {5}


def test_listings_from_instruments() -> None:
    def inst(outcome: str) -> Instrument:
        return Instrument(
            venue="kalshi",
            symbol=f"K-{outcome}",
            kind=InstrumentKind.OUTCOME,
            asset_class=AssetClass.PREDICTION,
            base="OUTCOME",
            quote="USD",
            event_key="kalshi:E1",
            outcome_key=outcome,
            display_name="Will the Fed cut rates in December 2026?",
            tags=("closes:2026-12-31T23:59:00Z", "rules:Per FOMC statement", "source:Federal Reserve"),
        )

    listings = listings_from_instruments([inst("YES"), inst("NO")])
    assert len(listings) == 1
    assert listings[0].outcomes == ("YES", "NO")
    assert listings[0].close_ns == ns(CLOSE)
    assert listings[0].resolution_source == "Federal Reserve"
