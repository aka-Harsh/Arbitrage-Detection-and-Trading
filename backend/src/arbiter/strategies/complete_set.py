"""Complete-set arbitrage: buy every outcome of an event for less than the payout."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from arbiter.core.enums import InstrumentKind, OpportunityStatus, Side, StrategyKind
from arbiter.core.models import BookUpdate, CostBreakdown, EventGroup, Instrument, Opportunity
from arbiter.core.numeric import ONE, ZERO
from arbiter.strategies.base import Strategy, StrategyContext
from arbiter.strategies.pricing import (
    NS_PER_S,
    PenaltyItem,
    VolatilityEstimator,
    complete_fill,
    confidence_score,
    floor_common,
    latency_penalty,
    make_leg,
    net_bps,
    param_decimal,
    param_int,
    passes_thresholds,
    reject,
    report_rate,
    size_ok,
    usable_book,
)

_BINARY = frozenset({"YES", "NO"})
_SECONDS_PER_YEAR = Decimal(365 * 24 * 3600)


@dataclass(frozen=True, slots=True)
class _Quote:
    """The cheapest usable ask for one canonical outcome."""

    outcome: str
    inst: Instrument
    book: BookUpdate
    rate: Decimal
    """Report currency per unit of the instrument's quote."""
    fee_rate: Decimal

    @property
    def price(self) -> Decimal:
        return self.book.asks[0][0]

    @property
    def unit_cost(self) -> Decimal:
        """Cost of one unit of payout including the proportional trading fee."""
        return self.price * (ONE + self.fee_rate)


class CompleteSetStrategy(Strategy):
    """Back every outcome so exactly one leg pays, for less than the payout.

    Outcome contracts pay 1 unit of quote currency, so the book price is the
    cost of one unit of payout. Two sources of outcome sets are used:

    * Approved :class:`EventGroup` objects from ``ctx.events``: the group's
      ``outcomes`` is the exhaustive set. Groups with warnings, a status other
      than ``approved``, or confidence below ``min_match_confidence`` are skipped.
    * Instruments sharing an ``event_key`` (one aggregator, many bookmakers).
      With no declared outcome set the set is accepted as exhaustive only when
      it is exactly ``{YES, NO}`` or when every outcome seen is quoted by at
      least ``min_quotes_per_outcome`` instruments. An outcome absent from every
      source cannot be detected, so prefer approved groups for sports.

    Stakes are sized so every outcome pays the same amount (in the report
    currency). Worst-case profit assumes the leg with the highest settlement
    fee wins. Each outcome uses one instrument: its cheapest ask after fees.

    Params (``strategies.complete_set.params``): ``min_match_confidence``
    (0.9), ``min_quotes_per_outcome`` (2), ``min_annualised_pct`` (0, off;
    needs ``expiry_ns`` on every leg when set).
    """

    kind = StrategyKind.COMPLETE_SET
    name = "complete_set"

    def __init__(self, ctx: StrategyContext) -> None:
        super().__init__(ctx)
        cfg = ctx.config
        self._vol = VolatilityEstimator()
        self._min_conf = float(param_decimal(cfg, "min_match_confidence", "0.9"))
        self._min_quotes = param_int(cfg, "min_quotes_per_outcome", 2)
        self._min_ann = param_decimal(cfg, "min_annualised_pct", "0")

    def on_book(self, update: BookUpdate) -> list[Opportunity]:
        """Evaluate the event (and approved group) the updated outcome belongs to."""
        ctx = self.ctx
        if not ctx.config.enabled:
            return []
        mid = update.mid
        if mid is not None:
            self._vol.observe(update.key, update.recv_ts_ns, mid)
        inst = ctx.instruments.get(update.venue, update.symbol)
        if inst is None or inst.kind is not InstrumentKind.OUTCOME or inst.event_key is None:
            return []
        now = ctx.clock.now_ns()
        group = ctx.events.group_for(inst.event_key) if ctx.events is not None else None
        if group is not None:
            opp = self._evaluate_group(group, update, now)
        else:
            opp = self._evaluate_event(inst.event_key, update, now)
        return [opp] if opp is not None else []

    # -- candidate sets -----------------------------------------------------

    def _evaluate_group(self, group: EventGroup, update: BookUpdate, now: int) -> Opportunity | None:
        if group.status != "approved":
            reject(self.name, "group_not_approved", event_id=group.canonical_event)
            return None
        if group.confidence < self._min_conf:
            reject(self.name, "low_match_confidence", event_id=group.canonical_event)
            return None
        if group.warnings:
            reject(self.name, "group_has_warnings", event_id=group.canonical_event)
            return None
        outcomes = tuple(dict.fromkeys(group.outcomes))
        if len(outcomes) < 2 or len(outcomes) != len(group.outcomes):
            reject(self.name, "bad_outcome_set", event_id=group.canonical_event)
            return None
        wanted = set(outcomes)
        by_outcome: dict[str, list[Instrument]] = {o: [] for o in outcomes}
        for link in group.links:
            if not set(link.outcome_map.values()) <= wanted:
                reject(self.name, "link_outcomes_outside_group", event_id=group.canonical_event, venue=link.venue)
                return None
            for inst in self.ctx.instruments.by_event(link.event_key):
                if inst.venue != link.venue or inst.kind is not InstrumentKind.OUTCOME or inst.outcome_key is None:
                    continue
                canonical = link.outcome_map.get(inst.outcome_key)
                if canonical is not None:
                    by_outcome[canonical].append(inst)
        return self._evaluate_set(
            f"{self.kind.value}:group:{group.canonical_event}",
            group.canonical_event,
            outcomes,
            by_outcome,
            group.confidence,
            update,
            now,
        )

    def _evaluate_event(self, event_key: str, update: BookUpdate, now: int) -> Opportunity | None:
        by_outcome: dict[str, list[Instrument]] = {}
        for inst in self.ctx.instruments.by_event(event_key):
            if inst.kind is InstrumentKind.OUTCOME and inst.outcome_key is not None:
                by_outcome.setdefault(inst.outcome_key, []).append(inst)
        outcomes = tuple(sorted(by_outcome))
        if len(outcomes) < 2:
            return None
        binary = {o.upper() for o in outcomes} == _BINARY
        if not binary and min(len(v) for v in by_outcome.values()) < self._min_quotes:
            reject(self.name, "not_exhaustive", event_id=event_key, outcomes=",".join(outcomes))
            return None
        return self._evaluate_set(
            f"{self.kind.value}:event:{event_key}", event_key, outcomes, by_outcome, 1.0, update, now
        )

    # -- pricing ------------------------------------------------------------

    def _cheapest(
        self,
        outcome: str,
        candidates: Sequence[Instrument],
        update: BookUpdate,
        now: int,
    ) -> _Quote | None:
        ctx = self.ctx
        best: _Quote | None = None
        for inst in candidates:
            if not inst.active or (inst.expiry_ns is not None and inst.expiry_ns <= now):
                continue
            book = usable_book(
                ctx,
                inst.venue,
                inst.symbol,
                now,
                book=update if (inst.venue, inst.symbol) == (update.venue, update.symbol) else None,
                need_bids=False,
            )
            if book is None:
                continue
            rate = report_rate(ctx, inst.quote)
            if rate is None:
                continue
            quote = _Quote(outcome, inst, book, rate, ctx.fees.rate(inst))
            if best is None or quote.unit_cost < best.unit_cost:
                best = quote
        return best

    def _evaluate_set(
        self,
        key: str,
        label: str,
        outcomes: tuple[str, ...],
        by_outcome: dict[str, list[Instrument]],
        mapping_conf: float,
        update: BookUpdate,
        now: int,
    ) -> Opportunity | None:
        ctx = self.ctx
        cfg = ctx.config
        quotes: list[_Quote] = []
        for outcome in outcomes:
            quote = self._cheapest(outcome, by_outcome.get(outcome, ()), update, now)
            if quote is None:
                reject(self.name, "outcome_without_fresh_quote", event_id=label, outcome=outcome)
                return None
            quotes.append(quote)

        # Screen: the cheapest asks must sum below the payout net of the worst settlement fee.
        settle_rate = max(
            (ctx.fees.settlement_fee(q.inst, ONE, q.price) / ONE for q in quotes),
            default=ZERO,
        )
        if sum((q.unit_cost for q in quotes), ZERO) >= ONE - settle_rate:
            return None

        s_edge, s_cap, limited = self._size(quotes, settle_rate)
        s = min(s_edge, s_cap)
        if s <= ZERO:
            if limited:
                reject(self.name, "insufficient_balance", event_id=label)
            return None

        qtys = [floor_common(s / q.rate, q.inst.lot_size) for q in quotes]
        fills = [complete_fill(q.book.asks, qty) for q, qty in zip(quotes, qtys, strict=True)]
        if any(f is None or f.avg_price is None for f in fills):
            reject(self.name, "insufficient_depth", event_id=label)
            return None
        legs = []
        cost_r = ZERO
        fees_r = ZERO
        payouts: list[Decimal] = []
        net_payouts: list[Decimal] = []
        for q, qty, fill in zip(quotes, qtys, fills, strict=True):
            assert fill is not None
            assert fill.avg_price is not None
            if not size_ok(q.inst, qty, fill.avg_price):
                reject(self.name, "below_min_size", event_id=label, symbol=q.inst.key)
                return None
            fee = ctx.fees.trade_fee(q.inst, qty, fill.avg_price)
            settle = ctx.fees.settlement_fee(q.inst, qty, fill.notional)
            cost_r += fill.notional * q.rate
            fees_r += fee * q.rate
            payouts.append(qty * q.rate)
            net_payouts.append((qty - settle) * q.rate)
            legs.append(make_leg(q.inst, Side.BUY, qty, fill, q.fee_rate))
        payout = min(payouts)
        other = payout - min(net_payouts)  # worst-case settlement fee on the winning leg
        penalty = latency_penalty(
            ctx,
            self._vol,
            [
                PenaltyItem(q.inst.venue, q.inst.symbol, leg.qty * leg.price * q.rate, q.book)
                for q, leg in zip(quotes, legs, strict=True)
            ],
        )
        costs = CostBreakdown(gross=payout - cost_r, fees=fees_r, latency_penalty=penalty, other=other)
        net = costs.net
        notional = cost_r + fees_r
        bps = net_bps(net, notional)
        if not passes_thresholds(cfg, net, bps):
            reject(self.name, "below_threshold", event_id=label, net=str(net), bps=str(bps))
            return None

        meta = {
            "event": label,
            "outcomes": ",".join(outcomes),
            "leg_outcomes": ",".join(q.outcome for q in quotes),
            "guaranteed_payout": str(payout),
            "worst_case_settlement_fee": str(other),
        }
        expiries = [q.inst.expiry_ns for q in quotes]
        if all(e is not None for e in expiries):
            seconds = Decimal(max(e for e in expiries if e is not None) - now) / Decimal(NS_PER_S)
            if seconds > ZERO:
                annualised = net / notional * _SECONDS_PER_YEAR / seconds * Decimal(100)
                meta["annualised_pct"] = str(annualised.quantize(Decimal("0.01")))
                meta["days_to_resolution"] = str((seconds / Decimal(86400)).quantize(Decimal("0.01")))
                if annualised < self._min_ann:
                    reject(self.name, "below_min_annualised", event_id=label)
                    return None
        elif self._min_ann > ZERO:
            reject(self.name, "unknown_resolution_time", event_id=label)
            return None

        coverage = min(ONE, s_edge / s_cap) if s_cap > ZERO else ONE
        books = [q.book for q in quotes]
        return Opportunity(
            id="",
            key=key,
            strategy=self.kind,
            status=OpportunityStatus.DETECTED,
            legs=tuple(legs),
            ccy=ctx.report_ccy,
            notional=notional,
            costs=costs,
            net_profit=net,
            net_profit_bps=bps,
            confidence=confidence_score(ctx, books, coverage=coverage, mapping=mapping_conf),
            detected_ns=now,
            data_ts_ns=min(b.recv_ts_ns for b in books),
            updated_ns=now,
            meta=meta,
        )

    def _size(self, quotes: Sequence[_Quote], settle_rate: Decimal) -> tuple[Decimal, Decimal, bool]:
        """Payout size (report currency) at the profit optimum and under caps.

        Returns ``(s_edge, s_cap, balance_limited)``: ``s_edge`` is how much can
        be bought while the marginal set still costs less than its net payout
        (depth only); ``s_cap`` additionally applies ``max_notional`` and the
        quote balance on each venue.
        """
        ctx = self.ctx
        n = len(quotes)
        asks = [q.book.asks for q in quotes]
        idx = [0] * n
        rem = [asks[k][0][1] * quotes[k].rate for k in range(n)]  # remaining depth in payout units
        pools = [(q.inst.venue, q.inst.quote) for q in quotes]
        bal_left = {p: max(ctx.balances.available(*p), ZERO) for p in set(pools)}
        notional_left = ctx.config.max_notional
        s_edge = ZERO
        s_cap = ZERO
        capped = False
        limited = False
        net_unit = ONE - settle_rate
        while True:
            unit = [asks[k][idx[k]][0] * (ONE + quotes[k].fee_rate) for k in range(n)]
            total_unit = sum(unit, ZERO)
            if total_unit >= net_unit:
                break
            take = min(rem)
            s_edge += take
            if not capped:
                # Quote spent per unit of payout, pooled by (venue, quote) because legs share balances.
                spend: dict[tuple[str, str], Decimal] = {}
                for k in range(n):
                    spend[pools[k]] = spend.get(pools[k], ZERO) + unit[k] / quotes[k].rate
                by_notional = min(take, notional_left / total_unit)
                by_balance = min(bal_left[pool] / per_s for pool, per_s in spend.items())
                allowed = min(by_notional, by_balance)
                if allowed < take:
                    capped = True
                    limited = limited or by_balance < by_notional
                s_cap += allowed
                for pool, per_s in spend.items():
                    bal_left[pool] -= allowed * per_s
                notional_left -= allowed * total_unit
            exhausted = False
            for k in range(n):
                rem[k] -= take
                if rem[k] <= ZERO:
                    idx[k] += 1
                    if idx[k] >= len(asks[k]):
                        exhausted = True
                        break
                    rem[k] = asks[k][idx[k]][1] * quotes[k].rate
            if exhausted:
                break
        return s_edge, s_cap, limited
