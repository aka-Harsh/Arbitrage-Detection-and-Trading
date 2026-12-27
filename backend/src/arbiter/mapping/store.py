"""Persistent store of event mappings and the review queue.

``MappingStore`` implements :class:`arbiter.contracts.EventMapping` for the
strategies and offers ``list``, ``decide`` and ``upsert_proposals`` for the
API. Every group has a status (``pending``, ``approved`` or ``rejected``) and
an audit trail: who created it, when, with what confidence, and who decided.
Rejections are remembered permanently so the matcher never proposes the same
group again. State lives in ``<data_dir>/mappings.json`` and is written
atomically (temp file in the same folder, fsync, rename).
"""

from __future__ import annotations

import hashlib
import os
import tempfile
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import msgspec
import structlog

from arbiter.core.clock import Clock, LiveClock
from arbiter.core.models import EventGroup
from arbiter.mapping.events import EventListing

log = structlog.get_logger(__name__)

_List = list  # the ``list`` method below shadows the builtin inside the class body
STATUSES = ("pending", "approved", "rejected")
FORMAT_VERSION = 1


class LegDetail(msgspec.Struct, frozen=True, kw_only=True):
    """Per-venue facts shown side by side in the review queue."""

    venue: str
    event_key: str
    title: str
    outcomes: tuple[str, ...]
    close_ms: int | None = None
    rules: str = ""
    resolution_source: str = ""


class MappingEntry(msgspec.Struct, kw_only=True):
    """A group plus its audit trail."""

    id: str
    group: EventGroup
    created_ns: int
    created_by: str
    legs: tuple[LegDetail, ...] = ()
    decided_ns: int | None = None
    decided_by: str | None = None


class _FileModel(msgspec.Struct, kw_only=True):
    version: int = FORMAT_VERSION
    entries: list[MappingEntry] = msgspec.field(default_factory=list)
    rejected: list[list[str]] = msgspec.field(default_factory=list)
    """Event-key sets that were rejected, kept even if their entry is later replaced."""


def mapping_id(group: EventGroup) -> str:
    """Stable id derived from the venue event keys, for example ``map_3f2a9c1b7d40``."""
    digest = hashlib.sha256("|".join(sorted(link.event_key for link in group.links)).encode()).hexdigest()
    return f"map_{digest[:12]}"


class MappingStore:
    """Holds event groups, their review status and the rejection memory."""

    def __init__(self, data_dir: Path | str, clock: Clock | None = None) -> None:
        self.path = Path(data_dir) / "mappings.json"
        self.clock: Clock = clock or LiveClock()
        self._entries: dict[str, MappingEntry] = {}
        self._rejected: set[frozenset[str]] = set()
        self._by_event: dict[str, EventGroup] = {}
        self._load()

    # -- contracts.EventMapping --------------------------------------------

    def approved_groups(self) -> list[EventGroup]:
        """Every approved group."""
        return [e.group for e in self._entries.values() if e.group.status == "approved"]

    def group_for(self, event_key: str) -> EventGroup | None:
        """The approved group containing this venue event, if any."""
        return self._by_event.get(event_key)

    # -- API ----------------------------------------------------------------

    def list(self, status: str | None = None) -> list[MappingEntry]:
        """Entries, newest first, optionally filtered by status."""
        if status is not None and status not in STATUSES:
            raise ValueError(f"unknown status '{status}'")
        entries = [e for e in self._entries.values() if status is None or e.group.status == status]
        return sorted(entries, key=lambda e: (-e.created_ns, e.id))

    def get(self, mapping_id_: str) -> MappingEntry | None:
        """One entry by id."""
        return self._entries.get(mapping_id_)

    def decide(self, mapping_id_: str, approve: bool, by: str = "user") -> MappingEntry:
        """Approve or reject a mapping. Raises ``KeyError`` for an unknown id.

        Rejecting records the event keys so the matcher never proposes them
        again. Approving a previously rejected group lifts that block.
        """
        entry = self._entries.get(mapping_id_)
        if entry is None:
            raise KeyError(mapping_id_)
        keys = _keys(entry.group)
        status = "approved" if approve else "rejected"
        entry.group = msgspec.structs.replace(entry.group, status=status)
        entry.decided_ns = self.clock.now_ns()
        entry.decided_by = by
        if approve:
            self._rejected.discard(keys)
        else:
            self._rejected.add(keys)
        self._reindex()
        self._save()
        log.info("mapping_decided", id=mapping_id_, status=status, by=by)
        return entry

    def upsert_proposals(
        self,
        groups: Iterable[EventGroup],
        listings: Iterable[EventListing] = (),
        created_by: str = "matcher",
    ) -> _List[MappingEntry]:
        """Add new proposals to the review queue and return the entries that changed.

        Rejected groups (or groups containing a rejected set) are dropped.
        Existing approved groups are never altered by a re-proposal. Existing
        pending groups are refreshed with the new score and warnings. A group
        proposed as ``approved`` is only honoured when it carries no warnings.
        ``listings`` optionally supplies titles, close times and rules for the
        side-by-side review view.
        """
        by_key = {x.event_key: x for x in listings}
        changed: _List[MappingEntry] = []
        for group in groups:
            keys = _keys(group)
            if any(r <= keys for r in self._rejected):
                log.info("proposal_skipped_rejected", canonical_event=group.canonical_event)
                continue
            mid = mapping_id(group)
            legs = tuple(_leg_detail(by_key[k]) for k in sorted(keys) if k in by_key)
            existing = self._entries.get(mid)
            if existing is not None:
                if existing.group.status != "pending":
                    continue
                existing.group = msgspec.structs.replace(group, status="pending")
                existing.legs = legs or existing.legs
                changed.append(existing)
                continue
            status = group.status if group.status in STATUSES and not group.warnings else "pending"
            if status == "rejected":
                status = "pending"
            entry = MappingEntry(
                id=mid,
                group=msgspec.structs.replace(group, status=status),
                created_ns=self.clock.now_ns(),
                created_by=created_by,
                legs=legs,
            )
            if status == "approved":
                entry.decided_ns = entry.created_ns
                entry.decided_by = created_by
            self._entries[mid] = entry
            changed.append(entry)
        if changed:
            self._reindex()
            self._save()
        return changed

    def rejected_keys(self) -> frozenset[frozenset[str]]:
        """Event-key sets the matcher must not propose again (pass to ``EventMatcher.propose``)."""
        return frozenset(self._rejected)

    def to_api(self, entry: MappingEntry) -> dict[str, Any]:
        """The JSON shape of ``GET /api/mappings`` for one entry."""
        group = entry.group
        details = {leg.event_key: leg for leg in entry.legs}
        legs: list[dict[str, Any]] = []
        for link in group.links:
            d = details.get(link.event_key)
            legs.append(
                {
                    "venue": link.venue,
                    "event_key": link.event_key,
                    "title": d.title if d else group.title,
                    "outcomes": list(d.outcomes) if d else list(link.outcome_map),
                    "close_ms": d.close_ms if d else None,
                    "rules": d.rules if d else "",
                    "outcome_map": dict(link.outcome_map),
                }
            )
        return {
            "id": entry.id,
            "canonical_event": group.canonical_event,
            "title": group.title,
            "status": group.status,
            "confidence": group.confidence,
            "legs": legs,
            "warnings": list(group.warnings),
            "created_ms": entry.created_ns // 1_000_000,
            "created_by": entry.created_by,
            "decided_ms": None if entry.decided_ns is None else entry.decided_ns // 1_000_000,
            "decided_by": entry.decided_by,
        }

    # -- persistence --------------------------------------------------------

    def _reindex(self) -> None:
        index: dict[str, EventGroup] = {}
        for entry in self._entries.values():
            group = entry.group
            if group.status != "approved":
                continue
            for link in group.links:
                current = index.get(link.event_key)
                if current is None or group.confidence > current.confidence:
                    index[link.event_key] = group
        self._by_event = index

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = msgspec.json.decode(self.path.read_bytes(), type=_FileModel)
        except (msgspec.DecodeError, msgspec.ValidationError, OSError) as exc:
            backup = self.path.with_suffix(".json.corrupt")
            log.error("mappings_file_unreadable", path=str(self.path), error=str(exc), backup=str(backup))
            try:
                os.replace(self.path, backup)
            except OSError:
                log.exception("mappings_backup_failed")
            return
        self._entries = {e.id: e for e in data.entries}
        self._rejected = {frozenset(r) for r in data.rejected}
        for entry in self._entries.values():
            if entry.group.status == "rejected":
                self._rejected.add(_keys(entry.group))
        self._reindex()

    def _save(self) -> None:
        payload = _FileModel(
            entries=list(self._entries.values()),
            rejected=sorted(sorted(r) for r in self._rejected),
        )
        raw = msgspec.json.format(msgspec.json.encode(payload), indent=2)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix="mappings.", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(raw)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise


def _keys(group: EventGroup) -> frozenset[str]:
    return frozenset(link.event_key for link in group.links)


def _leg_detail(listing: EventListing) -> LegDetail:
    return LegDetail(
        venue=listing.venue,
        event_key=listing.event_key,
        title=listing.title,
        outcomes=listing.outcomes,
        close_ms=None if listing.close_ns is None else listing.close_ns // 1_000_000,
        rules=listing.rules,
        resolution_source=listing.resolution_source,
    )
