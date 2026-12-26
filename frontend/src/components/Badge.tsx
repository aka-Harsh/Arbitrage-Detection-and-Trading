import type { ReactNode } from 'react';
import type {
  AlertSeverity,
  ExecutionStatus,
  MappingStatus,
  OpportunityStatus,
  StrategyType,
  VenueState,
} from '../api/types';

type Tone = 'emerald' | 'amber' | 'rose' | 'sky' | 'indigo' | 'slate';

const TONE_CLASSES: Record<Tone, string> = {
  emerald:
    'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border-emerald-500/30',
  amber:
    'bg-amber-500/15 text-amber-700 dark:text-amber-300 border-amber-500/30',
  rose: 'bg-rose-500/15 text-rose-700 dark:text-rose-300 border-rose-500/30',
  sky: 'bg-sky-500/15 text-sky-700 dark:text-sky-300 border-sky-500/30',
  indigo:
    'bg-indigo-500/15 text-indigo-700 dark:text-indigo-300 border-indigo-500/30',
  slate:
    'bg-slate-500/15 text-slate-700 dark:text-slate-300 border-slate-500/30',
};

export function Pill({
  tone = 'slate',
  children,
  className = '',
}: {
  tone?: Tone;
  children: ReactNode;
  className?: string;
}) {
  return (
    <span
      className={`inline-flex items-center gap-1.5 rounded-md border px-2 py-0.5 text-xs font-medium leading-5 ${TONE_CLASSES[tone]} ${className}`}
    >
      {children}
    </span>
  );
}

const VENUE_STATE_TONE: Record<VenueState, Tone> = {
  healthy: 'emerald',
  syncing: 'sky',
  connecting: 'sky',
  starting: 'sky',
  degraded: 'amber',
  stale: 'amber',
  rate_limited: 'amber',
  maintenance: 'indigo',
  disconnected: 'rose',
  failed: 'rose',
  disabled: 'slate',
};

const VENUE_DOT_CLASS: Record<VenueState, string> = {
  healthy: 'bg-emerald-500',
  syncing: 'bg-sky-500 animate-pulse',
  connecting: 'bg-sky-500 animate-pulse',
  starting: 'bg-sky-400 animate-pulse',
  degraded: 'bg-amber-500',
  stale: 'bg-amber-400',
  rate_limited: 'bg-amber-500',
  maintenance: 'bg-indigo-500',
  disconnected: 'bg-rose-500',
  failed: 'bg-rose-600',
  disabled: 'bg-slate-400',
};

export function VenueStateBadge({ state }: { state: VenueState }) {
  return (
    <Pill tone={VENUE_STATE_TONE[state]}>
      <span className={`h-1.5 w-1.5 rounded-full ${VENUE_DOT_CLASS[state]}`} />
      <span className="capitalize">{state.replace('_', ' ')}</span>
    </Pill>
  );
}

const OPP_STATUS_TONE: Record<OpportunityStatus, Tone> = {
  detected: 'sky',
  approved: 'indigo',
  executing: 'amber',
  executed: 'emerald',
  rejected: 'rose',
  missed: 'slate',
  expired: 'slate',
};

export function OpportunityStatusBadge({
  status,
}: {
  status: OpportunityStatus;
}) {
  return (
    <Pill tone={OPP_STATUS_TONE[status]}>
      <span className="capitalize">{status}</span>
    </Pill>
  );
}

const STRATEGY_LABEL: Record<StrategyType, string> = {
  cross_venue: 'Cross-Venue',
  triangular: 'Triangular',
  funding: 'Funding',
  complete_set: 'Complete Set',
};

const STRATEGY_TONE: Record<StrategyType, Tone> = {
  cross_venue: 'sky',
  triangular: 'indigo',
  funding: 'emerald',
  complete_set: 'amber',
};

export function StrategyBadge({ strategy }: { strategy: StrategyType }) {
  return (
    <Pill tone={STRATEGY_TONE[strategy]}>
      {STRATEGY_LABEL[strategy] ?? strategy}
    </Pill>
  );
}

const EXEC_STATUS_TONE: Record<ExecutionStatus, Tone> = {
  completed: 'emerald',
  partial: 'amber',
  failed: 'rose',
  leg_risk_unwound: 'amber',
  leg_risk_hedged: 'indigo',
  leg_risk_held: 'rose',
};

export function ExecutionStatusBadge({ status }: { status: ExecutionStatus }) {
  return (
    <Pill tone={EXEC_STATUS_TONE[status]}>
      <span className="capitalize">{status.replaceAll('_', ' ')}</span>
    </Pill>
  );
}

const SEVERITY_TONE: Record<AlertSeverity, Tone> = {
  info: 'sky',
  warning: 'amber',
  error: 'rose',
  critical: 'rose',
};

export function SeverityBadge({ severity }: { severity: AlertSeverity }) {
  return (
    <Pill tone={SEVERITY_TONE[severity]}>
      <span className="uppercase tracking-wide">{severity}</span>
    </Pill>
  );
}

const MAPPING_TONE: Record<MappingStatus, Tone> = {
  pending: 'amber',
  approved: 'emerald',
  rejected: 'rose',
};

export function MappingStatusBadge({ status }: { status: MappingStatus }) {
  return (
    <Pill tone={MAPPING_TONE[status]}>
      <span className="capitalize">{status}</span>
    </Pill>
  );
}
