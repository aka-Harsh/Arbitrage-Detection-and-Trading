"""Funding rate arbitrage: collect funding on a hedged spot-perp or perp-perp pair."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from arbiter.core.enums import InstrumentKind, OpportunityStatus, Side, StrategyKind
from arbiter.core.models import BookUpdate, CostBreakdown, FundingUpdate, Instrument, Opportunity
from arbiter.core.numeric import BPS, ONE, ZERO
from arbiter.marketdata.depth import walk_notional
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
    reject,
    report_rate,
    size_ok,
    usable_book,
)

_HOURS_PER_YEAR = Decimal(24 * 365)
_SIZE_FRACTIONS = tuple(Decimal(x) for x in ("1", "0.5", "0.25", "0.1"))


@dataclass(frozen=True, slots=True)
class _Side:
    """One leg candidate with its book and, for perpetuals, its funding state."""

    inst: Instrument
    book: BookUpdate
    funding: FundingUpdate | None


class FundingStrategy(Strategy):
    """Hold a delta-neutral pair and collect the funding spread.

    Pairs considered: spot long + perpetual short when the perpetual funding is
    positive (longs pay shorts), and perpetual long + perpetual short on two
    venues when the short side's funding exceeds the long side's. Rates are
    normalised to an hourly rate so 1, 4 and 8 hour intervals compare fairly.

    Params (``strategies.funding.params``):

    * ``min_annualised_pct`` (default 10): annualised net return needed.
    * ``hold_hours`` (default 24): assumed holding period.
    * ``margin_fraction`` (default 0.2): capital locked per unit perp notional.
    * ``fx_cost_bps`` (default 2): conversion cost per leg-pair side when quotes differ.
    * ``max_funding_age_s`` (default 900): ignore older funding data.
    * ``ttl_s`` (default 120): how long an opportunity stays valid unconfirmed.

    Costs: round-trip taker fees on both legs, round-trip spread and slippage
    (exit assumed symmetric to entry), and funding paid on a long perpetual.
    The basis is assumed unchanged between entry and exit. The funding rate used
    for each side is the more conservative of the current and predicted rate.
    """

    kind = StrategyKind.FUNDING
    name = "funding"

    def __init__(self, ctx: StrategyContext) -> None:
        super().__init__(ctx)
        cfg = ctx.config
        self._vol = VolatilityEstimator()
        self._min_ann = param_decimal(cfg, "min_annualised_pct", "10")
        self._hold_h = param_decimal(cfg, "hold_hours", "24")
        self._margin = param_decimal(cfg, "margin_fraction", "0.2")
        self._fx_cost_bps = param_decimal(cfg, "fx_cost_bps", "2")
        self._max_age_ns = int(param_decimal(cfg, "max_funding_age_s", "900") * NS_PER_S)
        self._ttl_ns = param_int(cfg, "ttl_s", 120) * NS_PER_S
        self._funding: dict[str, FundingUpdate] = {}

    # -- events -------------------------------------------------------------

    def on_funding(self, update: FundingUpdate) -> list[Opportunity]:
        """Store the new funding state and evaluate every pair using that perpetual."""
        if not self.ctx.config.enabled:
            return []
        self._funding[f"{update.venue}:{update.symbol}"] = update
        inst = self.ctx.instruments.get(update.venue, update.symbol)
        if inst is None:
            return []
        return self._evaluate_perp(inst)

    def on_book(self, update: BookUpdate) -> list[Opportunity]:
        """Refresh pairs touching this book so a lasting opportunity stays confirmed."""
        ctx = self.ctx
        if not ctx.config.enabled:
            return []
        mid = update.mid
        if mid is not None:
            self._vol.observe(update.key, update.recv_ts_ns, mid)
        inst = ctx.instruments.get(update.venue, update.symbol)
        if inst is None:
            return []
        if inst.kind is InstrumentKind.PERPETUAL:
            return self._evaluate_perp(inst) if inst.key in self._funding else []
        if inst.kind is InstrumentKind.SPOT:
            found: list[Opportunity] = []
            for perp in ctx.instruments.by_base(inst.base, InstrumentKind.PERPETUAL):
                if perp.key in self._funding:
                    found.extend(self._evaluate_perp(perp))
            return found
        return []

    # -- evaluation ---------------------------------------------------------

    def _hourly_rate(self, f: FundingUpdate, *, collecting: bool) -> Decimal | None:
        """Hourly funding rate, conservative against the predicted rate. ``None`` if unusable."""
        if f.interval_s <= 0:
            return None
        rates = [f.rate] if f.predicted_rate is None else [f.rate, f.predicted_rate]
        chosen = min(rates) if collecting else max(rates)
        return chosen * Decimal(3600) / Decimal(f.interval_s)

    def _evaluate_perp(self, perp: Instrument) -> list[Opportunity]:
        ctx = self.ctx
        now = ctx.clock.now_ns()
        fund = self._funding.get(perp.key)
        if fund is None or not perp.active or perp.is_inverse or perp.contract_size != ONE:
            return []
        if now - fund.recv_ts_ns > self._max_age_ns:
            reject(self.name, "stale_funding", key=perp.key)
            return []
        perp_book = usable_book(ctx, perp.venue, perp.symbol, now)
        if perp_book is None:
            reject(self.name, "stale_or_invalid_book", key=perp.key)
            return []
        me = _Side(perp, perp_book, fund)
        found: list[Opportunity] = []

        for spot in ctx.instruments.by_base(perp.base, InstrumentKind.SPOT):
            if not spot.active or spot.contract_size != ONE:
                continue
            spot_book = usable_book(ctx, spot.venue, spot.symbol, now)
            if spot_book is None:
                continue
            opp = self._evaluate_pair(_Side(spot, spot_book, None), me, now)
            if opp is not None:
                found.append(opp)

        for other in ctx.instruments.by_base(perp.base, InstrumentKind.PERPETUAL):
            if other.key == perp.key or other.key not in self._funding:
                continue
            if not other.active or other.is_inverse or other.contract_size != ONE:
                continue
            other_fund = self._funding[other.key]
            if now - other_fund.recv_ts_ns > self._max_age_ns:
                continue
            other_book = usable_book(ctx, other.venue, other.symbol, now)
            if other_book is None:
                continue
            them = _Side(other, other_book, other_fund)
            # Short the higher funding rate, long the lower.
            mine = self._hourly_rate(fund, collecting=True)
            theirs = self._hourly_rate(other_fund, collecting=True)
            if mine is None or theirs is None or mine == theirs:
                continue
            long_side, short_side = (them, me) if mine > theirs else (me, them)
            opp = self._evaluate_pair(long_side, short_side, now)
            if opp is not None:
                found.append(opp)
        return found

    def _evaluate_pair(self, long: _Side, short: _Side, now: int) -> Opportunity | None:
        """Price a hedge: buy ``long``, sell ``short`` (a perpetual) and hold for ``hold_hours``."""
        ctx = self.ctx
        cfg = ctx.config
        assert short.funding is not None
        r_long = report_rate(ctx, long.inst.quote)
        r_short = report_rate(ctx, short.inst.quote)
        if r_long is None or r_short is None:
            reject(self.name, "no_fx_rate", long=long.inst.key, short=short.inst.key)
            return None
        rate_short = self._hourly_rate(short.funding, collecting=True)
        if rate_short is None:
            return None
        if long.funding is None:
            rate_long = ZERO
            long_is_perp = False
        else:
            long_is_perp = True
            hr = self._hourly_rate(long.funding, collecting=False)
            if hr is None:
                return None
            rate_long = hr
        spread_h = rate_short - rate_long
        if spread_h <= ZERO:
            return None
        # Quick annualised screen before sizing: funding alone must beat the hurdle.
        if spread_h * _HOURS_PER_YEAR * Decimal(100) < self._min_ann:
            reject(self.name, "below_min_annualised", pair=f"{long.inst.key}>{short.inst.key}")
            return None

        long_i, short_i = long.inst, short.inst
        ask0, bid0 = long.book.asks[0][0], short.book.bids[0][0]
        per_unit = ask0 * r_long * (self._margin if long_is_perp else ONE)
        per_unit += bid0 * r_short * self._margin
        if per_unit <= ZERO:
            return None
        qty_cap = cfg.max_notional / per_unit
        # Depth and balance caps.
        bal_long = max(ctx.balances.available(long_i.venue, long_i.quote), ZERO)
        bal_short = max(ctx.balances.available(short_i.venue, short_i.quote), ZERO)
        fee_long = ctx.fees.rate(long_i)
        if long_is_perp:
            long_cap = walk_notional(long.book.asks, bal_long / self._margin).filled_qty
        else:
            long_cap = walk_notional(long.book.asks, bal_long / (ONE + fee_long)).filled_qty
        short_cap = walk_notional(short.book.bids, bal_short / self._margin).filled_qty
        qty_max = min(qty_cap, long_cap, short_cap)
        if qty_max < qty_cap:
            reject(self.name, "balance_or_depth_limited", long=long_i.key, short=short_i.key)

        best: Opportunity | None = None
        for frac in _SIZE_FRACTIONS:
            qty = floor_common(qty_max * frac, long_i.lot_size, short_i.lot_size)
            opp = self._price(long, short, qty, r_long, r_short, rate_long, rate_short, now, long_is_perp)
            if opp is not None and (best is None or opp.net_profit > best.net_profit):
                best = opp
        return best

    def _price(
        self,
        long: _Side,
        short: _Side,
        qty: Decimal,
        r_long: Decimal,
        r_short: Decimal,
        rate_long_h: Decimal,
        rate_short_h: Decimal,
        now: int,
        long_is_perp: bool,
    ) -> Opportunity | None:
        ctx = self.ctx
        cfg = ctx.config
        long_i, short_i = long.inst, short.inst
        lf = complete_fill(long.book.asks, qty)
        sf = complete_fill(short.book.bids, qty)
        if lf is None or sf is None or lf.avg_price is None or sf.avg_price is None:
            return None
        if not size_ok(long_i, qty, lf.avg_price) or not size_ok(short_i, qty, sf.avg_price):
            return None
        mid_l, mid_s = long.book.mid, short.book.mid
        if mid_l is None or mid_s is None:
            return None

        fee_in = (
            ctx.fees.trade_fee(long_i, qty, lf.avg_price) * r_long
            + ctx.fees.trade_fee(short_i, qty, sf.avg_price) * r_short
        )
        fee_out = ctx.fees.trade_fee(long_i, qty, mid_l) * r_long + ctx.fees.trade_fee(short_i, qty, mid_s) * r_short
        slip_in = (lf.notional - qty * mid_l) * r_long + (qty * mid_s - sf.notional) * r_short
        slip = max(slip_in, ZERO) * 2
        long_notional = qty * mid_l * r_long
        short_notional = qty * mid_s * r_short
        income = short_notional * rate_short_h * self._hold_h
        paid = long_notional * rate_long_h * self._hold_h if long_is_perp else ZERO
        conversion = ZERO
        if long_i.quote != short_i.quote:
            conversion = (long_notional + short_notional) * self._fx_cost_bps / BPS * 2
        locked = short_notional * self._margin
        locked += long_notional * self._margin if long_is_perp else lf.notional * r_long
        penalty = latency_penalty(
            ctx,
            self._vol,
            [
                PenaltyItem(long_i.venue, long_i.symbol, long_notional, long.book),
                PenaltyItem(short_i.venue, short_i.symbol, short_notional, short.book),
            ],
        )
        costs = CostBreakdown(
            gross=income,
            fees=fee_in + fee_out,
            conversion=conversion,
            latency_penalty=penalty,
            funding=paid,
            other=slip,
        )
        net = costs.net
        if locked <= ZERO:
            return None
        bps = net_bps(net, locked)
        annualised = net / locked * _HOURS_PER_YEAR / self._hold_h * Decimal(100)
        if net <= ZERO or net < cfg.min_net_profit or bps < cfg.min_net_bps or annualised < self._min_ann:
            reject(self.name, "below_threshold", long=long_i.key, short=short_i.key, net=str(net))
            return None

        books = [long.book, short.book]
        fund_ts = short.funding.recv_ts_ns if short.funding else now
        if long.funding is not None:
            fund_ts = min(fund_ts, long.funding.recv_ts_ns)
        data_ts = min(min(b.recv_ts_ns for b in books), fund_ts)
        mode = "perp_perp" if long_is_perp else "spot_perp"
        return Opportunity(
            id="",
            key=f"{self.kind.value}:{mode}:{long_i.key}>{short_i.key}",
            strategy=self.kind,
            status=OpportunityStatus.DETECTED,
            legs=(
                make_leg(long_i, Side.BUY, qty, lf, ctx.fees.rate(long_i)),
                make_leg(short_i, Side.SELL, qty, sf, ctx.fees.rate(short_i)),
            ),
            ccy=ctx.report_ccy,
            notional=locked,
            costs=costs,
            net_profit=net,
            net_profit_bps=bps,
            confidence=confidence_score(ctx, books),
            detected_ns=now,
            data_ts_ns=data_ts,
            updated_ns=now,
            expires_ns=now + self._ttl_ns,
            meta={
                "mode": mode,
                "expected_funding": str(income - paid),
                "hold_hours": str(self._hold_h),
                "annualised_pct": str(annualised.quantize(Decimal("0.01"))),
                "funding_rate_hourly_short": str(rate_short_h),
                "funding_rate_hourly_long": str(rate_long_h),
                "margin_fraction": str(self._margin),
            },
        )
