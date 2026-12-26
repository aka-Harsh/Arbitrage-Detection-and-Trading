import { useMemo, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Search } from 'lucide-react';
import { apiClient } from '../api/client';
import type { OpportunityStatus, StrategyType } from '../api/types';
import { useNow } from '../hooks/useNow';
import { isNegativeDecimal } from '../lib/decimal';
import {
  formatAge,
  formatBps,
  formatMoney,
  formatRatioPct,
} from '../lib/format';
import { OpportunityStatusBadge, StrategyBadge } from '../components/Badge';
import { OpportunityDrawer } from '../components/OpportunityDrawer';

const STRATEGIES: Array<{ value: '' | StrategyType; label: string }> = [
  { value: '', label: 'All strategies' },
  { value: 'cross_venue', label: 'Cross-Venue' },
  { value: 'triangular', label: 'Triangular' },
  { value: 'funding', label: 'Funding' },
  { value: 'complete_set', label: 'Complete Set' },
];

const STATUSES: Array<{ value: '' | OpportunityStatus; label: string }> = [
  { value: '', label: 'All statuses' },
  { value: 'detected', label: 'Detected' },
  { value: 'approved', label: 'Approved' },
  { value: 'executing', label: 'Executing' },
  { value: 'executed', label: 'Executed' },
  { value: 'rejected', label: 'Rejected' },
  { value: 'missed', label: 'Missed' },
  { value: 'expired', label: 'Expired' },
];

export function OpportunitiesPage() {
  const nowMs = useNow(1000);
  const [strategy, setStrategy] = useState<'' | StrategyType>('');
  const [status, setStatus] = useState<'' | OpportunityStatus>('');
  const [search, setSearch] = useState('');
  const [selectedOppId, setSelectedOppId] = useState<string | null>(null);

  const oppsQuery = useQuery({
    queryKey: ['opportunities', { strategy, status, limit: 100 }],
    queryFn: () =>
      apiClient.getOpportunities({
        strategy: strategy || undefined,
        status: status || undefined,
        limit: 100,
      }),
    refetchInterval: 5000,
  });

  const filtered = useMemo(() => {
    const items = oppsQuery.data ?? [];
    const q = search.trim().toLowerCase();
    if (!q) return items;
    return items.filter(
      (opp) =>
        opp.key.toLowerCase().includes(q) ||
        opp.id.toLowerCase().includes(q) ||
        opp.legs.some(
          (l) =>
            l.venue.toLowerCase().includes(q) ||
            l.symbol.toLowerCase().includes(q),
        ),
    );
  }, [oppsQuery.data, search]);

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-xl font-bold tracking-tight">Opportunities</h1>
          <p className="text-sm text-slate-500 dark:text-slate-400">
            Detected arbitrage candidates with full net-of-cost scoring and execution trace
          </p>
        </div>
        <span className="font-mono text-xs text-slate-500 tabular-nums">
          Showing {filtered.length} opportunities
        </span>
      </div>

      <div className="flex flex-wrap items-center gap-3 rounded-xl border border-slate-200 bg-white p-3.5 shadow-sm dark:border-slate-800 dark:bg-slate-900/90">
        <div className="relative min-w-[220px] flex-1">
          <Search className="pointer-events-none absolute left-3 top-2.5 h-4 w-4 text-slate-400" />
          <input
            type="text"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder="Filter by key, venue, or symbol..."
            className="w-full rounded-lg border border-slate-200 bg-slate-50 py-1.5 pl-9 pr-3 text-sm focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950"
          />
        </div>

        <select
          value={strategy}
          onChange={(e) => setStrategy(e.target.value as '' | StrategyType)}
          aria-label="Filter by strategy"
          className="rounded-lg border border-slate-200 bg-slate-50 px-3 py-1.5 text-sm dark:border-slate-700 dark:bg-slate-950"
        >
          {STRATEGIES.map((s) => (
            <option key={s.label} value={s.value}>
              {s.label}
            </option>
          ))}
        </select>

        <select
          value={status}
          onChange={(e) => setStatus(e.target.value as '' | OpportunityStatus)}
          aria-label="Filter by status"
          className="rounded-lg border border-slate-200 bg-slate-50 px-3 py-1.5 text-sm dark:border-slate-700 dark:bg-slate-950"
        >
          {STATUSES.map((s) => (
            <option key={s.label} value={s.value}>
              {s.label}
            </option>
          ))}
        </select>
      </div>

      <div className="overflow-hidden rounded-xl border border-slate-200 bg-white shadow-sm dark:border-slate-800 dark:bg-slate-900/90">
        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead className="border-b border-slate-200 bg-slate-50 text-slate-500 dark:border-slate-800 dark:bg-slate-950/60 dark:text-slate-400">
              <tr>
                <th className="px-4 py-3 font-medium">Strategy</th>
                <th className="px-4 py-3 font-medium">Key &amp; Reason</th>
                <th className="px-4 py-3 font-medium">Venues</th>
                <th className="px-4 py-3 font-medium">Status</th>
                <th className="px-4 py-3 text-right font-medium">Notional</th>
                <th className="px-4 py-3 text-right font-medium">Net Profit</th>
                <th className="px-4 py-3 text-right font-medium">Net Bps</th>
                <th className="px-4 py-3 text-right font-medium">Confidence</th>
                <th className="px-4 py-3 text-right font-medium">Age</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-200 dark:divide-slate-800">
              {filtered.map((opp) => {
                const venues = Array.from(
                  new Set(opp.legs.map((l) => l.venue)),
                ).join(' → ');
                return (
                  <tr
                    key={opp.id}
                    onClick={() => setSelectedOppId(opp.id)}
                    className="cursor-pointer transition-colors hover:bg-slate-50 dark:hover:bg-slate-800/60"
                  >
                    <td className="px-4 py-3">
                      <StrategyBadge strategy={opp.strategy} />
                    </td>
                    <td className="px-4 py-3">
                      <div className="font-mono font-medium text-slate-900 dark:text-slate-100">
                        {opp.key}
                      </div>
                      {opp.reason && (
                        <div className="mt-0.5 font-mono text-[11px] text-amber-600 dark:text-amber-400">
                          {opp.reason}
                        </div>
                      )}
                    </td>
                    <td className="px-4 py-3 font-medium text-slate-600 dark:text-slate-300">
                      {venues}
                    </td>
                    <td className="px-4 py-3">
                      <OpportunityStatusBadge status={opp.status} />
                    </td>
                    <td className="px-4 py-3 text-right font-mono tabular-nums">
                      {formatMoney(opp.notional, opp.ccy)}
                    </td>
                    <td
                      className={`px-4 py-3 text-right font-mono font-semibold tabular-nums ${
                        isNegativeDecimal(opp.net_profit)
                          ? 'text-rose-600 dark:text-rose-400'
                          : 'text-emerald-600 dark:text-emerald-400'
                      }`}
                    >
                      {formatMoney(opp.net_profit, opp.ccy, { signed: true })}
                    </td>
                    <td className="px-4 py-3 text-right font-mono tabular-nums">
                      {formatBps(opp.net_profit_bps)}
                    </td>
                    <td className="px-4 py-3 text-right">
                      <div className="inline-flex items-center gap-2">
                        <div className="h-1.5 w-12 overflow-hidden rounded-full bg-slate-200 dark:bg-slate-800">
                          <div
                            className="h-full bg-sky-500"
                            style={{
                              width: `${Math.min(100, Math.max(0, opp.confidence * 100))}%`,
                            }}
                          />
                        </div>
                        <span className="font-mono tabular-nums">
                          {formatRatioPct(opp.confidence, 0)}
                        </span>
                      </div>
                    </td>
                    <td className="px-4 py-3 text-right font-mono text-slate-500 tabular-nums">
                      {formatAge(opp.detected_ms, nowMs)}
                    </td>
                  </tr>
                );
              })}

              {!oppsQuery.isLoading && filtered.length === 0 && (
                <tr>
                  <td
                    colSpan={9}
                    className="px-4 py-10 text-center text-sm text-slate-500"
                  >
                    No opportunities match the active filters.
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </div>

      <OpportunityDrawer
        opportunityId={selectedOppId}
        onClose={() => setSelectedOppId(null)}
      />
    </div>
  );
}
