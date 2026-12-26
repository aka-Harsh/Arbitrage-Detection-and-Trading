import type {
  AlertItem,
  BalancesResponse,
  BookUpdate,
  ConfigResponse,
  ExecutionReport,
  FundingRateRow,
  HealthResponse,
  KillSwitchRequest,
  MappingCandidate,
  MappingDecisionRequest,
  MappingStatus,
  Opportunity,
  OpportunityDetailResponse,
  Overview,
  PnlResponse,
  PriceMatrixResponse,
  RiskCheckResult,
  RiskStatus,
  VenueHealth,
} from '../api/types';
import { buildMockFixtures } from './fixtures';

class MockStore {
  private state = buildMockFixtures(Date.now());

  getHealth(): HealthResponse {
    return {
      ...this.state.health,
      kill_switch: this.state.risk.kill_switch,
    };
  }

  getOverview(): Overview {
    const healthyCount = this.state.venues.filter((v) => v.state === 'healthy').length;
    const activeCount = this.state.opportunities.filter(
      (o) => o.status === 'detected' || o.status === 'approved' || o.status === 'executing',
    ).length;

    return {
      ...this.state.overview,
      opportunities_active: activeCount,
      venues_healthy: healthyCount,
      venues_total: this.state.venues.length,
      kill_switch: this.state.risk.kill_switch,
    };
  }

  getVenues(): VenueHealth[] {
    return this.state.venues.map((v) => ({ ...v }));
  }

  getOpportunities(params: {
    status?: string;
    strategy?: string;
    limit?: number;
  }): Opportunity[] {
    let items = this.state.opportunities;
    if (params.status) {
      items = items.filter((o) => o.status === params.status);
    }
    if (params.strategy) {
      items = items.filter((o) => o.strategy === params.strategy);
    }
    const limit = params.limit ?? 100;
    return items.slice(0, limit).map((o) => ({ ...o }));
  }

  getOpportunityDetail(id: string): OpportunityDetailResponse | null {
    const opp = this.state.opportunities.find((o) => o.id === id);
    if (!opp) {
      return null;
    }
    const execution =
      this.state.executions.find((e) => e.opportunity_id === id) ?? null;
    const risk: RiskCheckResult | null =
      this.state.riskChecksByOppId[id] ?? {
        approved: opp.status !== 'rejected',
        checks: {
          kill_switch: !this.state.risk.kill_switch,
          max_notional_per_trade: true,
          daily_loss_limit: true,
        },
        reasons: opp.reason ? [opp.reason] : [],
        scale: opp.status === 'rejected' ? '0' : '1',
      };

    return { opportunity: opp, execution, risk };
  }

  getExecutions(limit = 100): ExecutionReport[] {
    return this.state.executions.slice(0, limit).map((e) => ({ ...e }));
  }

  getBalances(): BalancesResponse {
    return this.state.balances;
  }

  getPnl(): PnlResponse {
    return this.state.pnl;
  }

  getRisk(): RiskStatus {
    return {
      ...this.state.risk,
      breakers: this.state.risk.breakers.map((b) => ({ ...b })),
    };
  }

  setKillSwitch(body: KillSwitchRequest): RiskStatus {
    this.state.risk.kill_switch = body.engaged;
    this.state.risk.kill_switch_reason = body.engaged ? body.reason || 'manual' : null;
    this.state.overview.kill_switch = body.engaged;
    this.state.health.kill_switch = body.engaged;

    const alert: AlertItem = {
      severity: body.engaged ? 'critical' : 'info',
      code: body.engaged ? 'kill_switch_engaged' : 'kill_switch_cleared',
      message: body.engaged
        ? `Kill switch engaged (${this.state.risk.kill_switch_reason})`
        : 'Kill switch disengaged by operator',
      ts_ms: Date.now(),
      venue: null,
      context: { reason: body.reason },
    };
    this.state.alerts = [alert, ...this.state.alerts];
    return this.getRisk();
  }

  getFunding(): FundingRateRow[] {
    return this.state.funding.map((f) => ({ ...f }));
  }

  getPrices(base: string, kind = 'spot'): PriceMatrixResponse {
    const upperBase = base.toUpperCase();
    const byKind = this.state.priceMatrices[kind] ?? this.state.priceMatrices.spot;
    const found = byKind?.[upperBase];
    if (found) {
      return found;
    }
    return {
      base: upperBase,
      ccy: 'USD',
      rows: [],
    };
  }

  getBook(venue: string, symbol: string): BookUpdate {
    const key = `${venue}:${symbol}`;
    const existing = this.state.books[key];
    if (existing) {
      return existing;
    }
    const now = Date.now();
    // Synthesize a clean book from the price matrix row if available
    for (const kindMap of Object.values(this.state.priceMatrices)) {
      for (const matrix of Object.values(kindMap)) {
        const row = matrix.rows.find(
          (r) => r.venue === venue && r.symbol === symbol,
        );
        if (row) {
          return {
            venue,
            symbol,
            bids: [
              [row.bid, '0.5000'],
              [row.bid, '1.2000'],
            ],
            asks: [
              [row.ask, '0.4500'],
              [row.ask, '1.1000'],
            ],
            recv_ts_ms: now - row.age_ms,
            exchange_ts_ms: now - row.age_ms - 45,
            seq: 10042,
          };
        }
      }
    }
    return {
      venue,
      symbol,
      bids: [],
      asks: [],
      recv_ts_ms: now,
      exchange_ts_ms: now,
      seq: 0,
    };
  }

  getMappings(status?: MappingStatus | ''): MappingCandidate[] {
    if (!status) {
      return this.state.mappings.map((m) => ({ ...m }));
    }
    return this.state.mappings
      .filter((m) => m.status === status)
      .map((m) => ({ ...m }));
  }

  decideMapping(id: string, body: MappingDecisionRequest): MappingCandidate {
    const target = this.state.mappings.find((m) => m.id === id);
    if (!target) {
      throw new Error(`Mapping ${id} not found`);
    }
    target.status = body.decision === 'approve' ? 'approved' : 'rejected';
    return { ...target };
  }

  getAlerts(limit = 100): AlertItem[] {
    return this.state.alerts.slice(0, limit).map((a) => ({ ...a }));
  }

  getConfig(): ConfigResponse {
    return this.state.config;
  }
}

export const mockStore = new MockStore();
