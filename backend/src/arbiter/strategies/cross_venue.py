"""Cross-venue arbitrage: buy on one venue, sell the same asset on another."""

from __future__ import annotations

from decimal import Decimal

from arbiter.core.enums import InstrumentKind, OpportunityStatus, Side, StrategyKind
from arbiter.core.models import BookUpdate, CostBreakdown, Instrument, Opportunity
from arbiter.core.numeric import BPS, ONE, ZERO
from arbiter.marketdata.depth import walk_notional
from arbiter.strategies.base import Strategy, StrategyContext
from arbiter.strategies.pricing import (
    PenaltyItem,
    VolatilityEstimator,
    complete_fill,
    confidence_score,
    floor_common,
    latency_penalty,
    make_leg,
    net_bps,
    param_decimal,
    passes_thresholds,
    reject,
    report_rate,
    size_ok,
    usable_book,
)

_SPOT_LIKE = frozenset({InstrumentKind.SPOT, InstrumentKind.EQUITY, InstrumentKind.FX_PAIR})
_KINDS = _SPOT_LIKE | {InstrumentKind.PERPETUAL, InstrumentKind.FUTURE}


class CrossVenueStrategy(Strategy):
    """Buy the same base asset where it is cheap and sell where it is expensive.

    Params (``strategies.cross_venue.params``):

    * ``fx_cost_bps`` (default 2): conversion cost applied to the sell proceeds
      when the two legs are quoted in different currencies.

    Spot legs need quote balance on the buy venue and base balance on the sell
    venue. Derivative legs are margined, so they need quote balance on both
    venues instead (1x, conservative).
    """

    kind = StrategyKind.CROSS_VENUE
    name = "cross_venue"

    def __init__(self, ctx: StrategyContext) -> None:
        super().__init__(ctx)
        self._vol = VolatilityEstimator()
        self._fx_cost_bps = param_decimal(ctx.config, "fx_cost_bps", "2")

    def on_book(self, update: BookUpdate) -> list[Opportunity]:
        """Evaluate this book against every other venue quoting the same base asset."""
        ctx = self.ctx
        if not ctx.config.enabled:
            return []
        mid = update.mid
        if mid is not None:
            self._vol.observe(update.key, update.recv_ts_ns, mid)
        inst = ctx.instruments.get(update.venue, update.symbol)
        if inst is None or not inst.active or inst.kind not in _KINDS:
            return []
        now = ctx.clock.now_ns()
        own = usable_book(ctx, inst.venue, inst.symbol, now, book=update)
        if own is None:
            reject(self.name, "stale_or_invalid_book", venue=inst.venue, symbol=inst.symbol)
            return []
        found: list[Opportunity] = []
        for other in ctx.instruments.by_base(inst.base, inst.kind):
            if other.venue == inst.venue or not other.active or not self._comparable(inst, other):
                continue
            other_book = usable_book(ctx, other.venue, other.symbol, now)
            if other_book is None:
                reject(self.name, "stale_or_invalid_book", venue=other.venue, symbol=other.symbol)
                continue
            for buy_i, buy_b, sell_i, sell_b in (
                (inst, own, other, other_book),
                (other, other_book, inst, own),
            ):
                opp = self._evaluate(buy_i, buy_b, sell_i, sell_b, now)
                if opp is not None:
                    found.append(opp)
        return found

    @staticmethod
    def _comparable(a: Instrument, b: Instrument) -> bool:
        """Same economic exposure: not inverse, same contract size, same expiry."""
        return (
            not a.is_inverse
            and not b.is_inverse
            and a.contract_size == b.contract_size
            and a.expiry_ns == b.expiry_ns
            and a.base == b.base
            and a.kind == b.kind
        )

    def _evaluate(
        self,
        buy: Instrument,
        buy_book: BookUpdate,
        sell: Instrument,
        sell_book: BookUpdate,
        now: int,
    ) -> Opportunity | None:
        ctx = self.ctx
        cfg = ctx.config
        r_buy = report_rate(ctx, buy.quote)
        r_sell = report_rate(ctx, sell.quote)
        if r_buy is None or r_sell is None:
            reject(self.name, "no_fx_rate", buy=buy.quote, sell=sell.quote)
            return None
        fee_buy = ctx.fees.rate(buy)
        fee_sell = ctx.fees.rate(sell)
        cost_unit = ONE + fee_buy
        rev_unit = ONE - fee_sell

        # Top-of-book screen: no point sizing when the best prices do not cross.
        best_ask, best_bid = buy_book.asks[0][0], sell_book.bids[0][0]
        if best_bid * r_sell * rev_unit <= best_ask * r_buy * cost_unit:
            return None

        # Size at which the marginal unit stops being profitable (depth only).
        qty_edge = _marginal_qty(buy_book, sell_book, r_buy * cost_unit, r_sell * rev_unit)
        if qty_edge <= ZERO:
            return None

        # Caps: max notional, quote balance on buy venue, base/margin on sell venue.
        notional_cap = walk_notional(buy_book.asks, cfg.max_notional / r_buy).filled_qty
        bal_buy = ctx.balances.available(buy.venue, buy.quote)
        balance_cap = walk_notional(buy_book.asks, max(bal_buy, ZERO) / cost_unit).filled_qty
        if sell.kind in _SPOT_LIKE:
            sell_cap = max(ctx.balances.available(sell.venue, sell.base), ZERO)
        else:
            bal_sell = max(ctx.balances.available(sell.venue, sell.quote), ZERO)
            sell_cap = walk_notional(sell_book.bids, bal_sell).filled_qty
        qty = min(qty_edge, notional_cap, balance_cap, sell_cap)
        if qty < qty_edge and min(balance_cap, sell_cap) < min(qty_edge, notional_cap):
            reject(self.name, "insufficient_balance", buy=buy.key, sell=sell.key)
        qty = floor_common(qty, buy.lot_size, sell.lot_size)
        if qty <= ZERO:
            return None

        buy_fill = complete_fill(buy_book.asks, qty)
        sell_fill = complete_fill(sell_book.bids, qty)
        if buy_fill is None or sell_fill is None:
            reject(self.name, "insufficient_depth", buy=buy.key, sell=sell.key)
            return None
        buy_avg, sell_avg = buy_fill.avg_price, sell_fill.avg_price
        if buy_avg is None or sell_avg is None:
            return None
        if not size_ok(buy, qty, buy_avg) or not size_ok(sell, qty, sell_avg):
            reject(self.name, "below_min_size", buy=buy.key, sell=sell.key, qty=str(qty))
            return None

        fee_buy_amt = ctx.fees.trade_fee(buy, qty, buy_avg)
        fee_sell_amt = ctx.fees.trade_fee(sell, qty, sell_avg)
        buy_cost_r = buy_fill.notional * r_buy
        sell_rev_r = sell_fill.notional * r_sell
        if buy_cost_r + fee_buy_amt * r_buy > max(bal_buy, ZERO) * r_buy:
            reject(self.name, "insufficient_balance_after_fees", buy=buy.key)
            return None

        gross = sell_rev_r - buy_cost_r
        fees = fee_buy_amt * r_buy + fee_sell_amt * r_sell
        conversion = sell_rev_r * self._fx_cost_bps / BPS if buy.quote != sell.quote else ZERO
        penalty = latency_penalty(
            ctx,
            self._vol,
            [
                PenaltyItem(buy.venue, buy.symbol, buy_cost_r, buy_book),
                PenaltyItem(sell.venue, sell.symbol, sell_rev_r, sell_book),
            ],
        )
        costs = CostBreakdown(gross=gross, fees=fees, conversion=conversion, latency_penalty=penalty)
        net = costs.net
        bps = net_bps(net, buy_cost_r)
        if not passes_thresholds(cfg, net, bps):
            reject(self.name, "below_threshold", buy=buy.key, sell=sell.key, net=str(net), bps=str(bps))
            return None

        coverage = min(ONE, qty_edge / notional_cap) if notional_cap > ZERO else ONE
        confidence = confidence_score(ctx, [buy_book, sell_book], coverage=coverage)
        data_ts = min(buy_book.recv_ts_ns, sell_book.recv_ts_ns)
        return Opportunity(
            id="",
            key=f"{self.kind.value}:{buy.base}:{buy.kind.value}:{buy.key}>{sell.key}",
            strategy=self.kind,
            status=OpportunityStatus.DETECTED,
            legs=(
                make_leg(buy, Side.BUY, qty, buy_fill, fee_buy),
                make_leg(sell, Side.SELL, qty, sell_fill, fee_sell),
            ),
            ccy=ctx.report_ccy,
            notional=buy_cost_r,
            costs=costs,
            net_profit=net,
            net_profit_bps=bps,
            confidence=confidence,
            detected_ns=now,
            data_ts_ns=data_ts,
            updated_ns=now,
            meta={
                "base": buy.base,
                "instrument_kind": buy.kind.value,
                "buy_venue": buy.venue,
                "sell_venue": sell.venue,
                "edge_qty": str(qty_edge),
            },
        )


def _marginal_qty(
    buy_book: BookUpdate,
    sell_book: BookUpdate,
    buy_unit: Decimal,
    sell_unit: Decimal,
) -> Decimal:
    """Quantity for which every marginal unit still earns a profit.

    ``buy_unit`` and ``sell_unit`` convert a book price into report currency
    including the proportional fee. Profit is piecewise linear between book
    level boundaries, so scanning both books level by level finds the optimum.
    """
    asks, bids = buy_book.asks, sell_book.bids
    i = j = 0
    rem_a = asks[0][1]
    rem_b = bids[0][1]
    total = ZERO
    while i < len(asks) and j < len(bids):
        if bids[j][0] * sell_unit <= asks[i][0] * buy_unit:
            break
        take = min(rem_a, rem_b)
        total += take
        rem_a -= take
        rem_b -= take
        if rem_a <= ZERO:
            i += 1
            if i < len(asks):
                rem_a = asks[i][1]
        if rem_b <= ZERO:
            j += 1
            if j < len(bids):
                rem_b = bids[j][1]
    return total
