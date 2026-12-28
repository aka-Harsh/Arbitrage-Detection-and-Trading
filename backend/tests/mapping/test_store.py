"""MappingStore persistence, decisions and rejection memory."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from arbiter.contracts import EventMapping
from arbiter.core.clock import SimulatedClock
from arbiter.core.models import EventGroup, EventLink
from arbiter.mapping.events import EventListing, EventMatcher
from arbiter.mapping.store import MappingStore, mapping_id

T0 = 1_750_000_000_000_000_000


def make_group(
    k1: str = "polymarket:1", k2: str = "kalshi:1", warnings: tuple[str, ...] = (), status: str = "pending"
) -> EventGroup:
    return EventGroup(
        canonical_event="evt:fed-cut",
        title="Fed cuts rates",
        outcomes=("YES", "NO"),
        links=(
            EventLink(venue="polymarket", event_key=k1, outcome_map={"YES": "YES", "NO": "NO"}),
            EventLink(venue="kalshi", event_key=k2, outcome_map={"YES": "YES", "NO": "NO"}),
        ),
        confidence=0.9,
        status=status,
        warnings=warnings,
    )


def store(tmp_path: Path) -> MappingStore:
    return MappingStore(tmp_path, SimulatedClock(T0))


def warnings_of(s: MappingStore, mid: str) -> tuple[str, ...]:
    entry = s.get(mid)
    assert entry is not None
    return entry.group.warnings


def test_implements_contract(tmp_path: Path) -> None:
    assert isinstance(store(tmp_path), EventMapping)


def test_warnings_force_pending(tmp_path: Path) -> None:
    s = store(tmp_path)
    s.upsert_proposals([make_group(status="approved", warnings=("x",))])
    assert [e.group.status for e in s.list()] == ["pending"]
    assert s.approved_groups() == []
    assert s.group_for("polymarket:1") is None


def test_approve_lookup_and_audit(tmp_path: Path) -> None:
    s = store(tmp_path)
    (entry,) = s.upsert_proposals([make_group()])
    assert entry.id == mapping_id(entry.group)
    assert entry.created_by == "matcher"
    decided = s.decide(entry.id, True, by="alice")
    assert decided.group.status == "approved"
    assert decided.decided_by == "alice"
    assert decided.decided_ns == T0
    assert s.group_for("kalshi:1") is not None
    assert len(s.approved_groups()) == 1
    assert s.list("approved")
    assert not s.list("pending")


def test_reject_is_remembered_and_blocks_reproposal(tmp_path: Path) -> None:
    s = store(tmp_path)
    (entry,) = s.upsert_proposals([make_group()])
    s.decide(entry.id, False)
    assert s.upsert_proposals([make_group()]) == []
    assert s.list("rejected")
    assert frozenset({"polymarket:1", "kalshi:1"}) in s.rejected_keys()
    reloaded = store(tmp_path)
    assert reloaded.upsert_proposals([make_group()]) == []
    assert frozenset({"polymarket:1", "kalshi:1"}) in reloaded.rejected_keys()


def test_matcher_honours_store_rejections(tmp_path: Path) -> None:
    a = EventListing(
        "polymarket", "polymarket:1", "Will the Fed cut rates in December 2026?", ("YES", "NO"), T0, "r", "Fed"
    )
    b = EventListing("kalshi", "kalshi:1", "Fed cuts rates in December 2026?", ("YES", "NO"), T0, "r", "Fed")
    s = store(tmp_path)
    groups = EventMatcher().propose([a, b], s.rejected_keys())
    (entry,) = s.upsert_proposals(groups, [a, b])
    s.decide(entry.id, False)
    assert EventMatcher().propose([a, b], s.rejected_keys()) == []


def test_decisions_survive_reproposal_and_pending_refreshes(tmp_path: Path) -> None:
    s = store(tmp_path)
    (entry,) = s.upsert_proposals([make_group()])
    s.upsert_proposals([make_group(warnings=("close times differ by 2.0h",))])
    assert warnings_of(s, entry.id) == ("close times differ by 2.0h",)
    s.decide(entry.id, True)
    assert s.upsert_proposals([make_group(warnings=("new",))]) == []
    assert warnings_of(s, entry.id) == ("close times differ by 2.0h",)


def test_persistence_roundtrip_and_atomic_file(tmp_path: Path) -> None:
    s = store(tmp_path)
    (entry,) = s.upsert_proposals([make_group()])
    s.decide(entry.id, True, by="bob")
    path = tmp_path / "mappings.json"
    assert path.exists()
    assert not list(tmp_path.glob("*.tmp"))
    json.loads(path.read_text())
    again = store(tmp_path)
    assert [g.canonical_event for g in again.approved_groups()] == ["evt:fed-cut"]
    reloaded = again.get(entry.id)
    assert reloaded is not None
    assert reloaded.decided_by == "bob"
    assert again.group_for("polymarket:1") is not None


def test_corrupt_file_is_set_aside_and_store_starts_empty(tmp_path: Path) -> None:
    (tmp_path / "mappings.json").write_text("{not json")
    s = store(tmp_path)
    assert s.list() == []
    assert (tmp_path / "mappings.json.corrupt").exists()
    s.upsert_proposals([make_group()])
    assert len(store(tmp_path).list()) == 1


def test_unknown_id_and_bad_status(tmp_path: Path) -> None:
    s = store(tmp_path)
    with pytest.raises(KeyError):
        s.decide("map_nope", True)
    with pytest.raises(ValueError):
        s.list("bogus")


def test_reapprove_rejected_lifts_block(tmp_path: Path) -> None:
    s = store(tmp_path)
    (entry,) = s.upsert_proposals([make_group()])
    s.decide(entry.id, False)
    s.decide(entry.id, True)
    assert s.rejected_keys() == frozenset()
    assert s.group_for("kalshi:1") is not None


def test_to_api_shape(tmp_path: Path) -> None:
    a = EventListing("polymarket", "polymarket:1", "Fed cuts?", ("YES", "NO"), T0, "Resolves YES if ...", "Fed")
    s = store(tmp_path)
    (entry,) = s.upsert_proposals([make_group()], [a])
    out = s.to_api(entry)
    assert out["id"] == entry.id
    assert out["status"] == "pending"
    assert out["confidence"] == 0.9
    leg = next(x for x in out["legs"] if x["venue"] == "polymarket")
    assert leg["rules"] == "Resolves YES if ..."
    assert leg["close_ms"] == T0 // 1_000_000
