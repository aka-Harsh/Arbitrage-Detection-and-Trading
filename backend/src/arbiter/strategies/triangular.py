"""Triangular arbitrage: a cycle of spot trades inside one venue."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from arbiter.core.enums import InstrumentKind, OpportunityStatus, Side, StrategyKind
from arbiter.core.models import BookUpdate, CostBreakdown, Instrument, InstrumentUpdate, Leg, Opportunity
from arbiter.core.numeric import ONE, ZERO, floor_to_step
from arbiter.marketdata.depth import walk, walk_notional
from arbiter.strategies.base import Strategy, StrategyContext
from arbiter.strategies.pricing import (
    PenaltyItem,
    VolatilityEstimator,
    confidence_score,
    latency_penalty,
    net_bps,
    param_int,
    passes_thresholds,
    reject,
    report_rate,
    usable_book,
)

_MAX_CYCLES_PER_VENUE = 20_000
_GRID = tuple(
    Decimal(x) for x in ("1", "0.8", "0.6", "0.45", "0.33", "0.25", "0.18", "0.12", "0.08", "0.05", "0.03", "0.01")
)
_REFINE_STEPS = 14
_LOT_RETRIES = 3


@dataclass(frozen=True, slots=True)
class _Edge:
    """One directed trade: spend ``src``, receive ``dst``."""

    inst: Instrument
    side: Side
    src: str
    dst: str


@dataclass(frozen=True, slots=True)
class _Cycle:
    venue: str
    edges: tuple[_Edge, ...]

    @property
    def key(self) -> str:
        legs = ">".join(f"{e.inst.symbol}:{e.side.value}" for e in self.edges)
        return f"triangular:{self.venue}:{legs}"


@dataclass(frozen=True, slots=True)
class _LegSim:
    edge: _Edge
    qty: Decimal
    avg: Decimal
    worst: Decimal
    notional: Decimal
    fee: Decimal


@dataclass(frozen=True, slots=True)
class _Sim:
    legs: tuple[_LegSim, ...]
    start_used: Decimal
    final: Decimal
    fees_in_start: Decimal

    @property
    def net(self) -> Decimal:
        return self.final - self.start_used


class TriangularStrategy(Strategy):
    """Find profitable 3-asset (optionally 4-asset) cycles on a single venue.

    Params (``strategies.triangular.params``): ``max_cycle_len`` (3 or 4,
    default 3). Each leg uses the correct book side, taker fees, lot size,
    minimum quantity and minimum notional. The cycle is sized from the start
    asset's balance, ``max_notional`` and book depth. Lot-size rounding leaves
    small balances of intermediate assets; they stay in the account and are valued
    at the cycle's own conversion ratio rather than counted as loss.
    """

    kind = StrategyKind.TRIANGULAR
    name = "triangular"

    def __init__(self, ctx: StrategyContext) -> None:
        super().__init__(ctx)
        self._vol = VolatilityEstimator()
        self._max_len = min(4, max(3, param_int(ctx.config, "max_cycle_len", 3)))
        self._cycles: dict[str, list[_Cycle]] = {}
        self._index: dict[str, dict[str, list[_Cycle]]] = {}

    def on_instruments(self, update: InstrumentUpdate) -> None:
        """Drop the cached cycles of the venue so they are rebuilt from the new list."""
        self._cycles.pop(update.venue, None)
        self._index.pop(update.venue, None)

    # -- cycle construction -------------------------------------------------

    def _venue_cycles(self, venue: str) -> dict[str, list[_Cycle]]:
        if venue not in self._index:
            cycles = self._build_cycles(venue)
            self._cycles[venue] = cycles
            index: dict[str, list[_Cycle]] = {}
            for cyc in cycles:
                for sym in {e.inst.symbol for e in cyc.edges}:
                    index.setdefault(sym, []).append(cyc)
            self._index[venue] = index
        return self._index[venue]

    def _build_cycles(self, venue: str) -> list[_Cycle]:
        """Enumerate every simple cycle of length 3..max, each once (smallest asset first)."""
        out_edges: dict[str, list[_Edge]] = {}
        for inst in self.ctx.instruments.venue_instruments(venue):
            if inst.kind is not InstrumentKind.SPOT or not inst.active or inst.base == inst.quote:
                continue
            out_edges.setdefault(inst.quote, []).append(_Edge(inst, Side.BUY, inst.quote, inst.base))
            out_edges.setdefault(inst.base, []).append(_Edge(inst, Side.SELL, inst.base, inst.quote))
        cycles: list[_Cycle] = []

        def extend(start: str, path: list[_Edge], visited: set[str]) -> None:
            if len(cycles) >= _MAX_CYCLES_PER_VENUE:
                return
            here = path[-1].dst
            for edge in out_edges.get(here, ()):
                if edge.dst == start and len(path) + 1 >= 3:
                    cycles.append(_Cycle(venue, (*path, edge)))
                elif edge.dst > start and edge.dst not in visited and len(path) + 1 < self._max_len:
                    extend(start, [*path, edge], visited | {edge.dst})

        for start in sorted(out_edges):
            for edge in out_edges[start]:
                if edge.dst > start:
                    extend(start, [edge], {start, edge.dst})
        if len(cycles) >= _MAX_CYCLES_PER_VENUE:
            reject(self.name, "cycle_limit_reached", venue=venue, limit=_MAX_CYCLES_PER_VENUE)
        return cycles

    # -- evaluation ---------------------------------------------------------

    def on_book(self, update: BookUpdate) -> list[Opportunity]:
        """Re-evaluate only the cycles that contain the updated instrument."""
        ctx = self.ctx
        if not ctx.config.enabled:
            return []
        mid = update.mid
        if mid is not None:
            self._vol.observe(update.key, update.recv_ts_ns, mid)
        cycles = self._venue_cycles(update.venue).get(update.symbol, [])
        now = ctx.clock.now_ns()
        found: list[Opportunity] = []
        for cyc in cycles:
            opp = self._evaluate(cyc, update, now)
            if opp is not None:
                found.append(opp)
        return found

    def _evaluate(self, cyc: _Cycle, update: BookUpdate, now: int) -> Opportunity | None:
        ctx = self.ctx
        books: dict[str, BookUpdate] = {}
        for edge in cyc.edges:
            inst = edge.inst
            book = usable_book(
                ctx,
                inst.venue,
                inst.symbol,
                now,
                book=update if inst.symbol == update.symbol else None,
                need_bids=edge.side is Side.SELL,
                need_asks=edge.side is Side.BUY,
            )
            if book is None:
                reject(self.name, "stale_or_invalid_book", venue=inst.venue, symbol=inst.symbol)
                return None
            books[inst.symbol] = book

        # Top-of-book screen: deeper levels and lots only make the cycle worse.
        factor = ONE
        for edge in cyc.edges:
            fee = ctx.fees.rate(edge.inst)
            book = books[edge.inst.symbol]
            if edge.side is Side.BUY:
                factor = factor / (book.asks[0][0] * (ONE + fee))
            else:
                factor = factor * book.bids[0][0] * (ONE - fee)
        if factor <= ONE:
            return None

        best: tuple[_Sim, Decimal, int] | None = None  # sim, start->report rate, rotation
        saw_balance = False
        for rot in range(len(cyc.edges)):
            edges = cyc.edges[rot:] + cyc.edges[:rot]
            start = edges[0].src
            balance = ctx.balances.available(cyc.venue, start)
            if balance <= ZERO:
                continue
            saw_balance = True
            rate = report_rate(ctx, start)
            if rate is None:
                reject(self.name, "no_fx_rate", asset=start)
                continue
            x_cap = min(ctx.config.max_notional / rate, balance)
            sim = self._optimise(edges, books, x_cap, rate)
            if sim is not None and (best is None or sim.net * rate > best[0].net * best[1]):
                best = (sim, rate, rot)
        if best is None:
            if not saw_balance:
                reject(self.name, "insufficient_balance", cycle=cyc.key)
            return None
        sim, rate, _ = best
        return self._build(cyc, sim, rate, books, now)

    def _optimise(
        self,
        edges: tuple[_Edge, ...],
        books: dict[str, BookUpdate],
        x_cap: Decimal,
        rate: Decimal,
    ) -> _Sim | None:
        """Find the start amount with the highest net profit (grid, then local refinement)."""
        results: list[tuple[Decimal, Decimal, _Sim]] = []
        for frac in _GRID:
            x = x_cap * frac
            sim = self._simulate(edges, books, x)
            if sim is not None:
                results.append((frac, sim.net, sim))
        if not results:
            return None
        results.sort(key=lambda r: r[1], reverse=True)
        top_frac, top_net, top_sim = results[0]
        idx = _GRID.index(top_frac)
        lo = _GRID[idx + 1] if idx + 1 < len(_GRID) else top_frac / 2
        hi = _GRID[idx - 1] if idx > 0 else top_frac
        for _ in range(_REFINE_STEPS):
            if hi - lo <= Decimal("0.001"):
                break
            m1 = lo + (hi - lo) / 3
            m2 = hi - (hi - lo) / 3
            s1 = self._simulate(edges, books, x_cap * m1)
            s2 = self._simulate(edges, books, x_cap * m2)
            n1 = s1.net if s1 else None
            n2 = s2.net if s2 else None
            for sim in (s1, s2):
                if sim is not None and sim.net > top_net:
                    top_net, top_sim = sim.net, sim
            if n1 is None and n2 is None:
                break
            if n2 is None or (n1 is not None and n1 >= n2):
                hi = m2
            else:
                lo = m1
        if top_net * rate <= ZERO:
            return None
        return top_sim

    def _simulate(self, edges: tuple[_Edge, ...], books: dict[str, BookUpdate], x: Decimal) -> _Sim | None:
        """Run the cycle with ``x`` of the start asset. ``None`` when any leg is infeasible."""
        ctx = self.ctx
        held = x
        legs: list[_LegSim] = []
        node_amounts: list[Decimal] = [x]
        fee_nodes: list[int] = []
        start_used = ZERO
        dust: list[tuple[int, Decimal]] = []  # (node, leftover amount) of intermediate assets
        for i, edge in enumerate(edges):
            inst = edge.inst
            book = books[inst.symbol]
            if edge.side is Side.BUY:
                rate = ctx.fees.rate(inst)
                qty = floor_to_step(walk_notional(book.asks, held / (ONE + rate)).filled_qty, inst.lot_size)
                fill = None
                for _ in range(_LOT_RETRIES + 1):
                    if qty <= ZERO:
                        return None
                    fill = walk(book.asks, qty)
                    if not fill.is_complete(qty):
                        return None
                    fee = ctx.fees.trade_fee(inst, qty, fill.notional / qty)
                    spend = fill.notional + fee
                    if spend <= held:
                        break
                    if inst.lot_size <= ZERO:
                        return None
                    qty -= inst.lot_size
                else:
                    return None
                assert fill is not None
                consumed, received = spend, qty
                fee_node = i  # fee is paid in the quote asset, which is the node we spend from
            else:
                qty = floor_to_step(held, inst.lot_size)
                if qty <= ZERO:
                    return None
                fill = walk(book.bids, qty)
                if not fill.is_complete(qty):
                    return None
                fee = ctx.fees.trade_fee(inst, qty, fill.notional / qty)
                consumed, received = qty, fill.notional - fee
                fee_node = i + 1  # fee is paid in the quote asset we receive
            if qty < inst.min_qty or fill.notional < inst.min_notional or received <= ZERO:
                return None
            assert fill.worst_price is not None
            legs.append(_LegSim(edge, qty, fill.notional / qty, fill.worst_price, fill.notional, fee))
            if i == 0:
                start_used = consumed
            elif held > consumed:
                dust.append((i, held - consumed))
            held = received
            node_amounts.append(received)
            fee_nodes.append(fee_node)
        if start_used <= ZERO:
            return None
        # Value each fee in the start asset using this cycle's own conversion ratios.
        fees_start = ZERO
        for leg, node in zip(legs, fee_nodes, strict=True):
            amt = node_amounts[node]
            if amt > ZERO:
                fees_start += leg.fee * start_used / amt
        # Rounding leaves small balances of intermediate assets behind. They stay in the
        # account, so value them at this cycle's own conversion ratio instead of writing them off.
        dust_value = sum((amt * start_used / node_amounts[node] for node, amt in dust), ZERO)
        return _Sim(tuple(legs), start_used, held + dust_value, fees_start)

    def _build(
        self,
        cyc: _Cycle,
        sim: _Sim,
        rate: Decimal,
        books: dict[str, BookUpdate],
        now: int,
    ) -> Opportunity | None:
        ctx = self.ctx
        cfg = ctx.config
        notional = sim.start_used * rate
        fees = sim.fees_in_start * rate
        gross = (sim.net + sim.fees_in_start) * rate
        penalty = latency_penalty(
            ctx,
            self._vol,
            [
                PenaltyItem(ls.edge.inst.venue, ls.edge.inst.symbol, notional, books[ls.edge.inst.symbol])
                for ls in sim.legs
            ],
            sequential=True,
        )
        costs = CostBreakdown(gross=gross, fees=fees, latency_penalty=penalty)
        net = costs.net
        bps = net_bps(net, notional)
        if not passes_thresholds(cfg, net, bps):
            reject(self.name, "below_threshold", cycle=cyc.key, net=str(net), bps=str(bps))
            return None
        used_books = [books[ls.edge.inst.symbol] for ls in sim.legs]
        x_target = min(cfg.max_notional, notional)
        coverage = min(ONE, notional / x_target) if x_target > ZERO else ONE
        legs = tuple(
            Leg(
                venue=ls.edge.inst.venue,
                symbol=ls.edge.inst.symbol,
                side=ls.edge.side,
                qty=ls.qty,
                price=ls.avg,
                limit_price=ls.worst,
                quote=ls.edge.inst.quote,
                fee_rate=ctx.fees.rate(ls.edge.inst),
            )
            for ls in sim.legs
        )
        return Opportunity(
            id="",
            key=cyc.key,
            strategy=self.kind,
            status=OpportunityStatus.DETECTED,
            legs=legs,
            ccy=ctx.report_ccy,
            notional=notional,
            costs=costs,
            net_profit=net,
            net_profit_bps=bps,
            confidence=confidence_score(ctx, used_books, coverage=coverage),
            detected_ns=now,
            data_ts_ns=min(b.recv_ts_ns for b in used_books),
            updated_ns=now,
            meta={
                "venue": cyc.venue,
                "start_asset": sim.legs[0].edge.src,
                "path": ">".join([sim.legs[0].edge.src, *(ls.edge.dst for ls in sim.legs)]),
                "cycle_len": str(len(sim.legs)),
            },
        )
