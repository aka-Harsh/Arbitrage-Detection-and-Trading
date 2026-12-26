import { mockStore } from '../mocks/store';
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
  RiskStatus,
  VenueHealth,
} from './types';

export const IS_MOCK =
  import.meta.env.VITE_MOCK === '1' || import.meta.env.VITE_MOCK === 'true';

export class ApiError extends Error {
  readonly status: number;

  constructor(status: number, message: string) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
  }
}

async function requestJson<T>(url: string, init?: RequestInit): Promise<T> {
  const response = await fetch(url, {
    ...init,
    headers: {
      'Content-Type': 'application/json',
      ...(init?.headers ?? {}),
    },
  });

  if (!response.ok) {
    let detail = response.statusText || `HTTP ${response.status}`;
    try {
      const payload = (await response.json()) as { detail?: unknown };
      if (typeof payload.detail === 'string') {
        detail = payload.detail;
      }
    } catch {
      // Ignore non-JSON error bodies
    }
    throw new ApiError(response.status, detail);
  }

  return (await response.json()) as T;
}

export interface OpportunityFilterParams {
  status?: string;
  strategy?: string;
  limit?: number;
}

export const apiClient = {
  async getHealth(): Promise<HealthResponse> {
    if (IS_MOCK) return mockStore.getHealth();
    return requestJson<HealthResponse>('/api/health');
  },

  async getOverview(): Promise<Overview> {
    if (IS_MOCK) return mockStore.getOverview();
    return requestJson<Overview>('/api/overview');
  },

  async getVenues(): Promise<VenueHealth[]> {
    if (IS_MOCK) return mockStore.getVenues();
    return requestJson<VenueHealth[]>('/api/venues');
  },

  async getOpportunities(
    params: OpportunityFilterParams = {},
  ): Promise<Opportunity[]> {
    if (IS_MOCK) return mockStore.getOpportunities(params);
    const search = new URLSearchParams();
    if (params.status) search.set('status', params.status);
    if (params.strategy) search.set('strategy', params.strategy);
    search.set('limit', String(params.limit ?? 100));
    return requestJson<Opportunity[]>(`/api/opportunities?${search.toString()}`);
  },

  async getOpportunityDetail(id: string): Promise<OpportunityDetailResponse> {
    if (IS_MOCK) {
      const detail = mockStore.getOpportunityDetail(id);
      if (!detail) throw new ApiError(404, `Opportunity ${id} not found`);
      return detail;
    }
    return requestJson<OpportunityDetailResponse>(
      `/api/opportunities/${encodeURIComponent(id)}`,
    );
  },

  async getExecutions(limit = 100): Promise<ExecutionReport[]> {
    if (IS_MOCK) return mockStore.getExecutions(limit);
    return requestJson<ExecutionReport[]>(`/api/executions?limit=${limit}`);
  },

  async getBalances(): Promise<BalancesResponse> {
    if (IS_MOCK) return mockStore.getBalances();
    return requestJson<BalancesResponse>('/api/balances');
  },

  async getPnl(): Promise<PnlResponse> {
    if (IS_MOCK) return mockStore.getPnl();
    return requestJson<PnlResponse>('/api/pnl');
  },

  async getRisk(): Promise<RiskStatus> {
    if (IS_MOCK) return mockStore.getRisk();
    return requestJson<RiskStatus>('/api/risk');
  },

  async setKillSwitch(body: KillSwitchRequest): Promise<RiskStatus> {
    if (IS_MOCK) return mockStore.setKillSwitch(body);
    return requestJson<RiskStatus>('/api/risk/kill-switch', {
      method: 'POST',
      body: JSON.stringify(body),
    });
  },

  async getFunding(): Promise<FundingRateRow[]> {
    if (IS_MOCK) return mockStore.getFunding();
    return requestJson<FundingRateRow[]>('/api/funding');
  },

  async getPrices(base: string, kind = 'spot'): Promise<PriceMatrixResponse> {
    if (IS_MOCK) return mockStore.getPrices(base, kind);
    const search = new URLSearchParams({ kind });
    return requestJson<PriceMatrixResponse>(
      `/api/prices/${encodeURIComponent(base)}?${search.toString()}`,
    );
  },

  async getBook(venue: string, symbol: string): Promise<BookUpdate> {
    if (IS_MOCK) return mockStore.getBook(venue, symbol);
    return requestJson<BookUpdate>(
      `/api/books/${encodeURIComponent(venue)}/${encodeURIComponent(symbol)}`,
    );
  },

  async getMappings(status?: MappingStatus | ''): Promise<MappingCandidate[]> {
    if (IS_MOCK) return mockStore.getMappings(status);
    const query = status ? `?status=${encodeURIComponent(status)}` : '';
    return requestJson<MappingCandidate[]>(`/api/mappings${query}`);
  },

  async decideMapping(
    id: string,
    body: MappingDecisionRequest,
  ): Promise<MappingCandidate> {
    if (IS_MOCK) return mockStore.decideMapping(id, body);
    return requestJson<MappingCandidate>(
      `/api/mappings/${encodeURIComponent(id)}`,
      {
        method: 'POST',
        body: JSON.stringify(body),
      },
    );
  },

  async getAlerts(limit = 100): Promise<AlertItem[]> {
    if (IS_MOCK) return mockStore.getAlerts(limit);
    return requestJson<AlertItem[]>(`/api/alerts?limit=${limit}`);
  },

  async getConfig(): Promise<ConfigResponse> {
    if (IS_MOCK) return mockStore.getConfig();
    return requestJson<ConfigResponse>('/api/config');
  },
};
