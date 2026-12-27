"""Cross-venue event matching for prediction markets and sports.

The :class:`EventMatcher` looks at outcome events listed on different venues
and proposes :class:`~arbiter.core.models.EventGroup` objects. It is
deliberately conservative: a wrong match turns a "risk-free" trade into a
total loss, so anything doubtful is either dropped or proposed with warnings
for a human to review. The matcher never produces a group with status
``approved`` unless an explicit auto-approve confidence is configured, the
group's confidence reaches it and the group has no warnings.

Venue connectors describe an event through its outcome instruments:
``display_name`` holds the question or fixture title and ``tags`` carry
``closes:<ISO time>`` (or ``starts:``), ``rules:<text>``, ``source:<text>``
and ``league:<text>``. :func:`listings_from_instruments` turns instruments
into :class:`EventListing` objects.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from itertools import combinations

import structlog
from rapidfuzz import fuzz

from arbiter.core.clock import NS_PER_SECOND
from arbiter.core.models import EventGroup, EventLink, Instrument

log = structlog.get_logger(__name__)

YES_NO = frozenset({"YES", "NO"})
_STOPWORDS = frozenset(
    {"will", "the", "a", "an", "of", "to", "be", "is", "are", "does", "do", "did", "this", "that", "who", "what"}
)
_VS_WORDS = frozenset({"vs", "v", "versus"})
_TEAM_NOISE = frozenset({"fc", "afc", "cf", "sc", "ac", "club"})
_TEAM_ALIASES = {"utd": "united", "man": "manchester", "intl": "inter", "spurs": "tottenham"}
_MONTHS = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}
_DEADLINE = {"before": "before", "by": "by", "until": "by", "through": "by", "after": "after"}
_DIRECTION: dict[str, str] = {
    "above": "gt",
    "over": "gt",
    "exceed": "gt",
    "exceeds": "gt",
    "higher": "gt",
    "greater": "gt",
    "below": "lt",
    "under": "lt",
    "lower": "lt",
    "fewer": "lt",
    "less": "lt",
}
_DIRECTION_PHRASES = (
    ("at least", "gte"),
    ("or more", "gte"),
    ("or higher", "gte"),
    ("at most", "lte"),
    ("or less", "lte"),
    ("or lower", "lte"),
    ("more than", "gt"),
    ("less than", "lt"),
)
_NEGATION = frozenset({"not", "never", "wont", "fail", "fails", "without", "neither"})
_NUMBER_RE = re.compile(r"(?<![\w.])(\d{1,3}(?:,\d{3})+|\d+)(\.\d+)?\s?([kmb]\b)?", re.IGNORECASE)
_SUFFIX = {"k": Decimal(1_000), "m": Decimal(1_000_000), "b": Decimal(1_000_000_000)}


@dataclass(frozen=True, slots=True)
class EventListing:
    """One venue's listing of an event, with everything the matcher compares."""

    venue: str
    event_key: str
    title: str
    outcomes: tuple[str, ...]
    close_ns: int | None = None
    rules: str = ""
    resolution_source: str = ""
    league: str = ""


@dataclass(frozen=True, slots=True)
class MatcherConfig:
    """Tunable thresholds. Defaults are conservative."""

    min_confidence: float = 0.80
    """Proposals below this are dropped, not shown to a human."""
    auto_approve_confidence: float | None = None
    """When set, groups at or above it with no warnings are ``approved``. ``None`` means never."""
    close_warn_s: float = 3600.0
    """Close or start times further apart than this add a warning."""
    close_reject_s: float = 7 * 86400.0
    """Close or start times further apart than this are different events."""
    outcome_name_threshold: float = 85.0
    """Minimum fuzzy score (0-100) to pair two outcome names such as team names."""


@dataclass(slots=True)
class _Pair:
    score: float
    warnings: list[str] = field(default_factory=list)
    outcome_map_a: dict[str, str] = field(default_factory=dict)
    outcome_map_b: dict[str, str] = field(default_factory=dict)


def _ascii(text: str) -> str:
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")


def normalise_title(title: str) -> str:
    """Lower-case, strip punctuation and filler words so titles compare on content."""
    cleaned = _ascii(title).lower().replace("'", "")
    cleaned = re.sub(r"(?<=\d),(?=\d{3})", "", cleaned)
    tokens = re.findall(r"[a-z0-9]+(?:\.\d+)?", cleaned)
    out = [_TEAM_ALIASES.get(t, t) for t in tokens if t not in _STOPWORDS and t not in _VS_WORDS]
    return " ".join(t for t in out if t not in _TEAM_NOISE)


def extract_numbers(title: str) -> set[str]:
    """Every number in a title in canonical form (``$100k`` and ``100,000`` both give ``100000``)."""
    found: set[str] = set()
    for m in _NUMBER_RE.finditer(_ascii(title)):
        text = m.group(1).replace(",", "") + (m.group(2) or "")
        try:
            value = Decimal(text)
        except InvalidOperation:  # pragma: no cover - the regex only yields digits
            continue
        suffix = (m.group(3) or "").lower()
        if suffix:
            value *= _SUFFIX[suffix]
        found.add(format(value.normalize(), "f"))
    return found


def _is_year(number: str) -> bool:
    return len(number) == 4 and number.isdigit() and 1990 <= int(number) <= 2100


def extract_months(title: str) -> set[int]:
    """Month numbers mentioned in a title (``Dec`` and ``December`` both give 12).

    "May" only counts when capitalised, because the lower-case word is a verb.
    """
    months = {_MONTHS[w] for w in re.findall(r"[a-z]+", _ascii(title).lower()) if w in _MONTHS}
    if re.search(r"\b(May|MAY)\b", title):
        months.add(5)
    return months


def _deadline_words(title: str) -> set[str]:
    return {_DEADLINE[w] for w in re.findall(r"[a-z]+", _ascii(title).lower()) if w in _DEADLINE}


def _direction_tags(title: str) -> set[str]:
    low = _ascii(title).lower()
    tags: set[str] = set()
    for phrase, tag in _DIRECTION_PHRASES:
        if phrase in low:
            tags.add(tag)
            low = low.replace(phrase, " ")
    for w in re.findall(r"[a-z]+", low):
        if w in _DIRECTION:
            tags.add(_DIRECTION[w])
    return tags


def _negations(title: str) -> set[str]:
    low = _ascii(title).lower().replace("'", "")
    return {w for w in re.findall(r"[a-z]+", low) if w in _NEGATION}


def _is_binary(outcomes: Iterable[str]) -> bool:
    return {o.strip().upper() for o in outcomes} == YES_NO


def title_similarity(a: str, b: str) -> float:
    """Similarity of two titles from 0 to 1, blending order-free and order-aware scores."""
    na, nb = normalise_title(a), normalise_title(b)
    if not na or not nb:
        return 0.0
    return float(0.6 * fuzz.token_sort_ratio(na, nb) + 0.4 * fuzz.token_set_ratio(na, nb)) / 100.0


def _canonical_draw(name: str) -> str:
    return "DRAW" if name.strip().lower() in {"draw", "tie", "x"} else name


class EventMatcher:
    """Proposes cross-venue :class:`EventGroup` objects from venue listings."""

    def __init__(self, config: MatcherConfig | None = None) -> None:
        self.config = config or MatcherConfig()

    # -- public -------------------------------------------------------------

    def propose(
        self,
        listings: Sequence[EventListing],
        rejected: Collection[frozenset[str]] = (),
    ) -> list[EventGroup]:
        """Group listings that describe the same event on different venues.

        ``rejected`` holds sets of event keys a human already rejected; no
        proposal containing all keys of any such set is returned. Each group has
        at most one listing per venue, ``confidence`` equal to its weakest
        pairwise score, and ``warnings`` for anything a reviewer should check.
        """
        unique: dict[str, EventListing] = {}
        for listing in listings:
            unique.setdefault(listing.event_key, listing)
        items = sorted(unique.values(), key=lambda x: (x.venue, x.event_key))

        scored: list[tuple[float, int, int]] = []
        pair_info: dict[tuple[int, int], _Pair] = {}
        for i, j in combinations(range(len(items)), 2):
            a, b = items[i], items[j]
            if a.venue == b.venue or _blocked(rejected, {a.event_key, b.event_key}):
                continue
            result = self._compare(a, b)
            if result is not None and result.score >= self.config.min_confidence:
                pair_info[(i, j)] = result
                scored.append((result.score, i, j))
        scored.sort(key=lambda p: (-p[0], p[1], p[2]))

        cluster_of: dict[int, int] = {}
        clusters: dict[int, list[int]] = {}
        for _score, i, j in scored:
            ci, cj = cluster_of.get(i), cluster_of.get(j)
            if ci is None and cj is None:
                cid = len(clusters)
                clusters[cid] = [i, j]
                cluster_of[i] = cluster_of[j] = cid
            elif ci is not None and cj is None:
                if self._can_join(clusters[ci], j, items, pair_info, rejected):
                    clusters[ci].append(j)
                    cluster_of[j] = ci
            elif cj is not None and ci is None and self._can_join(clusters[cj], i, items, pair_info, rejected):
                clusters[cj].append(i)
                cluster_of[i] = cj

        groups = [self._build_group(items, sorted(idx), pair_info) for idx in clusters.values()]
        return sorted(groups, key=lambda g: (-g.confidence, g.canonical_event))

    # -- internals ----------------------------------------------------------

    @staticmethod
    def _can_join(
        members: list[int],
        new: int,
        items: list[EventListing],
        pair_info: dict[tuple[int, int], _Pair],
        rejected: Collection[frozenset[str]],
    ) -> bool:
        if any(items[m].venue == items[new].venue for m in members):
            return False
        if any((min(m, new), max(m, new)) not in pair_info for m in members):
            return False
        return not _blocked(rejected, {items[m].event_key for m in members} | {items[new].event_key})

    def _compare(self, a: EventListing, b: EventListing) -> _Pair | None:
        """Score two listings, or return None when a hard guard says they differ."""
        cfg = self.config
        reason = self._hard_guard(a, b)
        if reason is not None:
            log.debug("match_rejected", a=a.event_key, b=b.event_key, reason=reason)
            return None
        maps = self._map_outcomes(a, b)
        if maps is None:
            log.debug("match_rejected", a=a.event_key, b=b.event_key, reason="outcomes incompatible")
            return None
        score = title_similarity(a.title, b.title)
        warnings: list[str] = []
        sports = not (_is_binary(a.outcomes) or _is_binary(b.outcomes))

        if a.close_ns is not None and b.close_ns is not None:
            diff = abs(a.close_ns - b.close_ns) / NS_PER_SECOND
            if diff > cfg.close_reject_s:
                return None
            if diff > cfg.close_warn_s:
                warnings.append(f"close times differ by {_fmt_duration(diff)}")
                score -= min(0.1, 0.02 + diff / cfg.close_reject_s * 0.08)
        else:
            missing = " and ".join(x.venue for x in (a, b) if x.close_ns is None)
            warnings.append(f"close time missing on {missing}")
            score -= 0.05

        if a.resolution_source and b.resolution_source:
            sa, sb = normalise_title(a.resolution_source), normalise_title(b.resolution_source)
            if fuzz.token_set_ratio(sa, sb) < 80:
                warnings.append(f"resolution sources differ: '{a.resolution_source}' vs '{b.resolution_source}'")
                score -= 0.05
        elif not sports:
            missing = " and ".join(x.venue for x in (a, b) if not x.resolution_source)
            warnings.append(f"resolution source missing on {missing}")
        if not sports:
            for x in (a, b):
                if not x.rules:
                    warnings.append(f"resolution rules not available for {x.venue}; compare manually")
            if a.rules and b.rules:
                ra, rb = normalise_title(a.rules), normalise_title(b.rules)
                if fuzz.token_set_ratio(ra, rb) < 60:
                    warnings.append("resolution rules differ materially")
                    score -= 0.05
        if a.league and b.league:
            la, lb = normalise_title(a.league), normalise_title(b.league)
            if fuzz.token_set_ratio(la, lb) < 80:
                warnings.append(f"league differs: '{a.league}' vs '{b.league}'")
        warnings.extend(self._soft_guard(a, b))
        return _Pair(score=max(0.0, min(1.0, score)), warnings=warnings, outcome_map_a=maps[0], outcome_map_b=maps[1])

    @staticmethod
    def _hard_guard(a: EventListing, b: EventListing) -> str | None:
        """A reason the titles describe different events, or None."""
        na, nb = extract_numbers(a.title), extract_numbers(b.title)
        if {n for n in na if not _is_year(n)} != {n for n in nb if not _is_year(n)}:
            return f"numbers differ: {sorted(na)} vs {sorted(nb)}"
        ya, yb = {n for n in na if _is_year(n)}, {n for n in nb if _is_year(n)}
        if ya and yb and ya != yb:
            return "years differ"
        ma, mb = extract_months(a.title), extract_months(b.title)
        if ma and mb and ma != mb:
            return "months differ"
        da, db = _deadline_words(a.title), _deadline_words(b.title)
        if da != db and (not da or not db or "after" in da or "after" in db):
            return f"deadline wording differs: {sorted(da)} vs {sorted(db)}"
        ta, tb = _direction_tags(a.title), _direction_tags(b.title)
        if ta and tb and ta != tb:
            return "comparison direction differs"
        if _negations(a.title) != _negations(b.title):
            return "negation differs"
        return None

    @staticmethod
    def _soft_guard(a: EventListing, b: EventListing) -> list[str]:
        """Differences too small to reject on but that a reviewer must see."""
        warnings: list[str] = []
        if _deadline_words(a.title) != _deadline_words(b.title):
            warnings.append("'before' and 'by' deadlines are worded differently; check inclusive end dates")
        if bool(extract_months(a.title)) != bool(extract_months(b.title)):
            warnings.append("only one title states a month; confirm the deadline")
        ya = any(_is_year(n) for n in extract_numbers(a.title))
        yb = any(_is_year(n) for n in extract_numbers(b.title))
        if ya != yb:
            warnings.append("only one title states a year; confirm the deadline")
        if bool(_direction_tags(a.title)) != bool(_direction_tags(b.title)):
            warnings.append("only one title states a comparison direction; confirm the threshold semantics")
        return warnings

    def _map_outcomes(self, a: EventListing, b: EventListing) -> tuple[dict[str, str], dict[str, str]] | None:
        """Map both venues' outcome names onto shared canonical names, or None if incompatible."""
        if len(a.outcomes) != len(b.outcomes) or len(a.outcomes) < 2:
            return None
        a_bin, b_bin = _is_binary(a.outcomes), _is_binary(b.outcomes)
        if a_bin != b_bin:
            return None
        if a_bin:
            return ({o: o.strip().upper() for o in a.outcomes}, {o: o.strip().upper() for o in b.outcomes})
        used: set[str] = set()
        map_a: dict[str, str] = {}
        map_b: dict[str, str] = {}
        for out_a in a.outcomes:
            canon_a = _canonical_draw(out_a)
            best: tuple[float, str] | None = None
            for out_b in b.outcomes:
                if out_b in used or (canon_a == "DRAW") != (_canonical_draw(out_b) == "DRAW"):
                    continue
                if canon_a == "DRAW":
                    score = 100.0
                else:
                    na, nb = normalise_title(out_a), normalise_title(out_b)
                    score = float(fuzz.token_sort_ratio(na, nb)) if na and nb else 0.0
                if best is None or score > best[0]:
                    best = (score, out_b)
            if best is None or best[0] < self.config.outcome_name_threshold:
                return None
            used.add(best[1])
            map_a[out_a] = canon_a
            map_b[best[1]] = canon_a
        return map_a, map_b

    def _build_group(
        self, items: list[EventListing], idx: list[int], pair_info: dict[tuple[int, int], _Pair]
    ) -> EventGroup:
        pairs = [pair_info[(i, j)] for i, j in combinations(idx, 2)]
        confidence = min(p.score for p in pairs)
        warnings: list[str] = []
        for p in pairs:
            for w in p.warnings:
                if w not in warnings:
                    warnings.append(w)
        # Canonical outcome names come from the first member (sorted by venue).
        anchor = idx[0]
        canon: dict[int, dict[str, str]] = {anchor: {}}
        for i in idx[1:]:
            p = pair_info[(anchor, i)]
            canon[anchor].update(p.outcome_map_a)
            canon[i] = p.outcome_map_b
        # Prefer the most descriptive spelling ("Manchester United" over "Man Utd") as canonical name.
        names: dict[str, list[str]] = {}
        for i in idx:
            for raw, name in canon[i].items():
                names.setdefault(canon[anchor].get(raw, name) if i == anchor else name, []).append(raw)
        rename = {c: max([c, *raws], key=len) for c, raws in names.items() if c != "DRAW"}
        canon = {i: {raw: rename.get(name, name) for raw, name in m.items()} for i, m in canon.items()}
        outcomes = tuple(dict.fromkeys(canon[anchor].values()))
        if any(set(canon[i].values()) != set(outcomes) for i in idx[1:]):
            warnings.append("outcome sets are not identical across all venues")
        links = tuple(
            EventLink(venue=items[i].venue, event_key=items[i].event_key, outcome_map=dict(canon[i])) for i in idx
        )
        title = max((items[i].title for i in idx), key=len)
        status = "pending"
        threshold = self.config.auto_approve_confidence
        if threshold is not None and confidence >= threshold and not warnings:
            status = "approved"
        return EventGroup(
            canonical_event=canonical_event_id(title),
            title=title,
            outcomes=outcomes,
            links=links,
            confidence=round(confidence, 4),
            status=status,
            warnings=tuple(warnings),
        )


def canonical_event_id(title: str) -> str:
    """Readable id such as ``evt:fed-cuts-rates-december-2026`` from a title."""
    slug = "-".join(normalise_title(title).split())[:60].strip("-")
    return f"evt:{slug or 'event'}"


def _blocked(rejected: Collection[frozenset[str]], keys: set[str]) -> bool:
    return any(r <= keys for r in rejected)


def _fmt_duration(seconds: float) -> str:
    if seconds >= 86400:
        return f"{seconds / 86400:.1f}d"
    if seconds >= 3600:
        return f"{seconds / 3600:.1f}h"
    return f"{seconds / 60:.0f}m"


def _tag_value(tags: Iterable[str], prefix: str) -> str:
    for tag in tags:
        if tag.startswith(prefix):
            return tag[len(prefix) :]
    return ""


def _parse_time_ns(text: str) -> int | None:
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return int(dt.timestamp()) * NS_PER_SECOND


def listings_from_instruments(instruments: Iterable[Instrument]) -> list[EventListing]:
    """Build one :class:`EventListing` per ``(venue, event_key)`` from outcome instruments.

    Instruments without ``event_key``/``outcome_key`` or a title are skipped.
    """
    by_event: dict[tuple[str, str], list[Instrument]] = {}
    for inst in instruments:
        if inst.event_key and inst.outcome_key and inst.display_name and inst.active:
            by_event.setdefault((inst.venue, inst.event_key), []).append(inst)
    listings: list[EventListing] = []
    for (venue, event_key), insts in by_event.items():
        first = insts[0]
        tags = first.tags
        close = _parse_time_ns(_tag_value(tags, "closes:") or _tag_value(tags, "starts:"))
        listings.append(
            EventListing(
                venue=venue,
                event_key=event_key,
                title=first.display_name or "",
                outcomes=tuple(dict.fromkeys(i.outcome_key for i in insts if i.outcome_key)),
                close_ns=close,
                rules=_tag_value(tags, "rules:"),
                resolution_source=_tag_value(tags, "source:"),
                league=_tag_value(tags, "league:"),
            )
        )
    return listings
