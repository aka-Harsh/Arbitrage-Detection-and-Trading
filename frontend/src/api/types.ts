export type AppMode = 'live' | 'replay';

export interface HealthResponse {
  status: string;
  version: string;
  uptime_s: number;
  kill_switch: boolean;
  mode: AppMode;
  started_at_ms: number;
}

export interface Overview {
  ccy: string;
  equity: string;
  starting_equity: string;
  pnl_today: string;
  pnl_total: string;
  opportunities_active: number;
  opportunities_today: number;
  executions_today: number;
  win_rate: number;
  venues_healthy: number;
  venues_total: number;
  kill_switch: boolean;
}

export type VenueState =
  | 'disabled'
  | 'starting'
  | 'connecting'
  | 'syncing'
  | 'healthy'
  | 'degraded'
  | 'stale'
  | 'rate_limited'
  | 'maintenance'
  | 'disconnected'
  | 'failed';

export interface VenueHealth {
  venue: string;
  display_name: string;
  asset_class: string;
  state: VenueState;
  reason: string | null;
  latency_ms: number;
  quality: number;
  msg_rate: number;
  instruments: number;
  subscribed: number;
  books_fresh: number;
  last_update_ms: number;
  reconnects: number;
}

export type OpportunityStatus =
  | 'detected'
  | 'rejected'
  | 'approved'
  | 'executing'
  | 'executed'
  | 'missed'
  | 'expired';

export type StrategyType =
  | 'cross_venue'
  | 'triangular'
  | 'funding'
  | 'complete_set';

export interface OpportunityLeg {
  venue: string;
  symbol: string;
  side: string;
  qty: string;
  price: string;
  limit_price: string;
  quote: string;
  fee_rate: string;
}

export interface OpportunityCosts {
  gross: string;
  fees: string;
  conversion: string;
  latency_penalty: string;
  transfer: string;
  funding: string;
  other: string;
}

export interface Opportunity {
  id: string;
  key: string;
  strategy: StrategyType;
  status: OpportunityStatus;
  legs: OpportunityLeg[];
  ccy: string;
  notional: string;
  costs: OpportunityCosts;
  net_profit: string;
  net_profit_bps: string;
  confidence: number;
  detected_ms: number;
  data_ts_ms: number;
  updated_ms: number;
  expires_ms: number | null;
  reason: string | null;
  meta: Record<string, unknown>;
}

export interface ExecutionLegReport {
  leg_index: number;
  status: string;
  requested_qty: string;
  filled_qty: string;
  avg_price: string;
  reason: string | null;
}

export interface FillReport {
  id: string;
  opportunity_id: string;
  leg_index: number;
  venue: string;
  symbol: string;
  side: string;
  qty: string;
  price: string;
  fee: string;
  fee_ccy: string;
  liquidity: string;
  ts_ms: number;
  is_unwind: boolean;
}

export type ExecutionStatus =
  | 'completed'
  | 'partial'
  | 'failed'
  | 'leg_risk_unwound'
  | 'leg_risk_hedged'
  | 'leg_risk_held';

export interface ExecutionReport {
  opportunity_id: string;
  strategy: StrategyType;
  status: ExecutionStatus;
  legs: ExecutionLegReport[];
  fills: FillReport[];
  ccy: string;
  expected_net: string;
  realized_net: string;
  started_ms: number;
  finished_ms: number;
  notes: string[];
}

export interface RiskCheckResult {
  approved: boolean;
  checks: Record<string, boolean>;
  reasons: string[];
  scale: string;
}

export interface OpportunityDetailResponse {
  opportunity: Opportunity;
  execution: ExecutionReport | null;
  risk: RiskCheckResult | null;
}

export interface AssetBalance {
  total: string;
  available: string;
  reserved: string;
  value: string;
}

export interface BalancesResponse {
  ccy: string;
  equity: string;
  venues: Record<string, Record<string, AssetBalance>>;
}

export interface PnlPoint {
  ts_ms: number;
  equity: string;
  realized: string;
}

export interface PnlResponse {
  ccy: string;
  points: PnlPoint[];
  by_strategy: Record<string, string>;
  by_venue: Record<string, string>;
  costs: Record<string, string>;
}

export interface CircuitBreaker {
  scope: string;
  name: string;
  open: boolean;
  until_ms: number;
  reason: string;
}

export interface RiskUsage {
  daily_pnl: string;
  drawdown: string;
  open_positions: number;
  exposure_by_venue: Record<string, string>;
  exposure_by_asset: Record<string, string>;
}

export interface RiskStatus {
  kill_switch: boolean;
  kill_switch_reason: string | null;
  limits: Record<string, string>;
  usage: RiskUsage;
  breakers: CircuitBreaker[];
}

export interface KillSwitchRequest {
  engaged: boolean;
  reason: string;
}

export interface FundingRateRow {
  venue: string;
  symbol: string;
  base: string;
  rate: string;
  interval_s: number;
  annualised_pct: string;
  next_funding_ms: number;
  mark_price: string;
}

export interface PriceMatrixRow {
  venue: string;
  symbol: string;
  quote: string;
  bid: string;
  ask: string;
  bid_ccy: string | null;
  ask_ccy: string | null;
  age_ms: number;
  fresh: boolean;
}

export interface PriceMatrixResponse {
  base: string;
  ccy: string;
  rows: PriceMatrixRow[];
}

export type BookLevel = [string, string];

export interface BookUpdate {
  venue: string;
  symbol: string;
  bids: BookLevel[];
  asks: BookLevel[];
  recv_ts_ms: number;
  exchange_ts_ms: number;
  seq: number;
}

export type MappingStatus = 'pending' | 'approved' | 'rejected';

export interface MappingLeg {
  venue: string;
  event_key: string;
  title: string;
  outcomes: string[];
  close_ms: number;
  rules: string;
}

export interface MappingCandidate {
  id: string;
  canonical_event: string;
  status: MappingStatus;
  confidence: number;
  legs: MappingLeg[];
  warnings: string[];
}

export interface MappingDecisionRequest {
  decision: 'approve' | 'reject';
}

export type AlertSeverity = 'info' | 'warning' | 'error' | 'critical';

export interface AlertItem {
  severity: AlertSeverity;
  code: string;
  message: string;
  ts_ms: number;
  venue: string | null;
  context: Record<string, unknown>;
}

export type ConfigResponse = Record<string, unknown>;

export interface VenueStatusEvent {
  venue: string;
  state: VenueState;
  reason: string | null;
  ts_ms: number;
}

export type WsMessage =
  | { type: 'opportunity'; data: Opportunity }
  | { type: 'execution'; data: ExecutionReport }
  | { type: 'venue_status'; data: VenueStatusEvent }
  | { type: 'alert'; data: AlertItem }
  | { type: 'overview'; data: Overview };
