import { Fragment, useMemo, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { ChevronDown, ChevronRight } from 'lucide-react';
import { apiClient } from '../api/client';
import type { ExecutionStatus } from '../api/types';
import { isNegativeDecimal, subDecimals } from '../lib/decimal';
import {
  formatDateTime,
  formatDurationMs,
  formatMoney,
  formatPrice,
  formatQty,
} from '../lib/format';
import { ExecutionStatusBadge, StrategyBadge } from '../components/Badge';

const STATUS_OPTIONS: Array<{ value: '' | ExecutionStatus; label: string }> = [
  { value: '', label: 'All statuses' },
  { value: 'completed', label: 'Completed' },
  { value: 'partial', label: 'Partial' },
  { value: 'failed', label: 'Failed' },
  { value: 'leg_risk_unwound', label: 'Leg Risk Unwound' },
  { value: 'leg_risk_hedged', label: 'Leg Risk Hedged' },
  { value: 'leg_risk_held', label: 'Leg Risk Held' },
];

export function TradesPage() {
  const [statusFilter, setStatusFilter] = useState<'' | ExecutionStatus>('');
  const [expandedId, setExpandedId] = useState<string | null>(null);

  const executionsQuery = useQuery({
    queryKey: ['executions', 100],
    queryFn: () => apiClient.getExecutions(100),
    refetchInterval: 5000,
  });

  const rows = useMemo(() => {
    const items = executionsQuery.data ?? [];
    if (!statusFilter) return items;
    return items.filter((e) => e.status === statusFilter);
  }, [executionsQuery.data, statusFilter]);

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-xl font-bold tracking-tight">Trades &amp; Executions</h1>
          <p className="text-sm text-slate-500 dark:text-slate-400">
            Simulated execution reports comparing expected vs realized profit and leg fills
          </p>
        </div>

        <select
          value={statusFilter}
          onChange={(e) => setStatusFilter(e.target.value as '' | ExecutionStatus)}
          aria-label="Filter executions by status"
          className="rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-sm dark:border-slate-700 dark:bg-slate-900"
        >
          {STATUS_OPTIONS.map((opt) => (
            <option key={opt.label} value={opt.value}>
              {opt.label}
            </option>
          ))}
        </select>
      </div>

      <div className="overflow-hidden rounded-xl border border-slate-200 bg-white shadow-sm dark:border-slate-800 dark:bg-slate-900/90">
        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead className="border-b border-slate-200 bg-slate-50 text-slate-500 dark:border-slate-800 dark:bg-slate-950/60 dark:text-slate-400">
              <tr>
                <th className="w-8 px-3 py-3" />
                <th className="px-4 py-3 font-medium">Opportunity</th>
                <th className="px-4 py-3 font-medium">Strategy</th>
                <th className="px-4 py-3 font-medium">Status</th>
                <th className="px-4 py-3 text-right font-medium">Expected Net</th>
                <th className="px-4 py-3 text-right font-medium">Realized Net</th>
                <th className="px-4 py-3 text-right font-medium">Slippage Δ</th>
                <th className="px-4 py-3 text-right font-medium">Fills</th>
                <th className="px-4 py-3 text-right font-medium">Duration</th>
                <th className="px-4 py-3 text-right font-medium">Finished</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-200 dark:divide-slate-800">
              {rows.map((exec) => {
                const isOpen = expandedId === exec.opportunity_id;
                const diff = subDecimals(exec.realized_net, exec.expected_net);
                return (
                  <Fragment key={exec.opportunity_id}>
                    <tr
                      onClick={() =>
                        setExpandedId(isOpen ? null : exec.opportunity_id)
                      }
                      className="cursor-pointer transition-colors hover:bg-slate-50 dark:hover:bg-slate-800/60"
                    >
                      <td className="px-3 py-3 text-slate-400">
                        {isOpen ? (
                          <ChevronDown className="h-4 w-4" />
                        ) : (
                          <ChevronRight className="h-4 w-4" />
                        )}
                      </td>
                      <td className="px-4 py-3 font-mono font-medium">
                        {exec.opportunity_id}
                      </td>
                      <td className="px-4 py-3">
                        <StrategyBadge strategy={exec.strategy} />
                      </td>
                      <td className="px-4 py-3">
                        <ExecutionStatusBadge status={exec.status} />
                      </td>
                      <td className="px-4 py-3 text-right font-mono tabular-nums">
                        {formatMoney(exec.expected_net, exec.ccy, { signed: true })}
                      </td>
                      <td
                        className={`px-4 py-3 text-right font-mono font-semibold tabular-nums ${
                          isNegativeDecimal(exec.realized_net)
                            ? 'text-rose-600 dark:text-rose-400'
                            : 'text-emerald-600 dark:text-emerald-400'
                        }`}
                      >
                        {formatMoney(exec.realized_net, exec.ccy, { signed: true })}
                      </td>
                      <td
                        className={`px-4 py-3 text-right font-mono tabular-nums ${
                          isNegativeDecimal(diff)
                            ? 'text-amber-600 dark:text-amber-400'
                            : 'text-emerald-600 dark:text-emerald-400'
                        }`}
                      >
                        {formatMoney(diff, exec.ccy, { signed: true })}
                      </td>
                      <td className="px-4 py-3 text-right font-mono tabular-nums">
                        {exec.fills.length}
                      </td>
                      <td className="px-4 py-3 text-right font-mono text-slate-500 tabular-nums">
                        {formatDurationMs(
                          Math.max(0, exec.finished_ms - exec.started_ms),
                        )}
                      </td>
                      <td className="px-4 py-3 text-right font-mono text-slate-500 tabular-nums">
                        {formatDateTime(exec.finished_ms)}
                      </td>
                    </tr>

                    {isOpen && (
                      <tr className="bg-slate-50/70 dark:bg-slate-950/60">
                        <td colSpan={10} className="px-6 py-4">
                          <div className="space-y-4">
                            <div>
                              <div className="mb-2 text-[11px] font-semibold uppercase tracking-wider text-slate-500">
                                Fills ({exec.fills.length})
                              </div>
                              <div className="overflow-x-auto rounded-lg border border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900">
                                <table className="w-full text-left text-xs">
                                  <thead className="border-b border-slate-200 bg-slate-50 text-slate-500 dark:border-slate-800 dark:bg-slate-950">
                                    <tr>
                                      <th className="px-3 py-2 font-medium">Fill ID</th>
                                      <th className="px-3 py-2 font-medium">Leg</th>
                                      <th className="px-3 py-2 font-medium">Venue</th>
                                      <th className="px-3 py-2 font-medium">Symbol</th>
                                      <th className="px-3 py-2 font-medium">Side</th>
                                      <th className="px-3 py-2 text-right font-medium">Qty</th>
                                      <th className="px-3 py-2 text-right font-medium">Price</th>
                                      <th className="px-3 py-2 text-right font-medium">Fee</th>
                                      <th className="px-3 py-2 font-medium">Liquidity</th>
                                      <th className="px-3 py-2 text-right font-medium">Time</th>
                                    </tr>
                                  </thead>
                                  <tbody className="divide-y divide-slate-200 font-mono tabular-nums dark:divide-slate-800">
                                    {exec.fills.map((f) => (
                                      <tr key={f.id}>
                                        <td className="px-3 py-2 text-slate-500">{f.id}</td>
                                        <td className="px-3 py-2">#{f.leg_index}</td>
                                        <td className="px-3 py-2 font-sans font-medium">
                                          {f.venue}
                                        </td>
                                        <td className="px-3 py-2">{f.symbol}</td>
                                        <td className="px-3 py-2">
                                          <span
                                            className={`font-semibold uppercase ${
                                              f.side.toLowerCase() === 'buy'
                                                ? 'text-emerald-600 dark:text-emerald-400'
                                                : 'text-rose-600 dark:text-rose-400'
                                            }`}
                                          >
                                            {f.side}
                                          </span>
                                          {f.is_unwind && (
                                            <span className="ml-1.5 rounded bg-amber-500/20 px-1.5 py-0.5 text-[10px] font-semibold uppercase text-amber-600 dark:text-amber-400">
                                              unwind
                                            </span>
                                          )}
                                        </td>
                                        <td className="px-3 py-2 text-right">
                                          {formatQty(f.qty)}
                                        </td>
                                        <td className="px-3 py-2 text-right">
                                          {formatPrice(f.price)}
                                        </td>
                                        <td className="px-3 py-2 text-right">
                                          {formatPrice(f.fee)} {f.fee_ccy}
                                        </td>
                                        <td className="px-3 py-2 capitalize">
                                          {f.liquidity}
                                        </td>
                                        <td className="px-3 py-2 text-right text-slate-500">
                                          {formatDateTime(f.ts_ms)}
                                        </td>
                                      </tr>
                                    ))}
                                  </tbody>
                                </table>
                              </div>
                            </div>

                            {exec.legs.some((l) => l.reason) && (
                              <div className="text-xs text-amber-600 dark:text-amber-400">
                                Leg notes:{' '}
                                {exec.legs
                                  .filter((l) => l.reason)
                                  .map((l) => `Leg ${l.leg_index}: ${l.reason}`)
                                  .join(' · ')}
                              </div>
                            )}

                            {exec.notes.length > 0 && (
                              <div className="text-xs text-slate-500 dark:text-slate-400">
                                Notes: {exec.notes.join(' · ')}
                              </div>
                            )}
                          </div>
                        </td>
                      </tr>
                    )}
                  </Fragment>
                );
              })}

              {!executionsQuery.isLoading && rows.length === 0 && (
                <tr>
                  <td
                    colSpan={10}
                    className="px-4 py-10 text-center text-sm text-slate-500"
                  >
                    No execution reports available.
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  );
}
