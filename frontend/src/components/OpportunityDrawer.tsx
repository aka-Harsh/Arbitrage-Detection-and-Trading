import { useEffect } from 'react';
import { useQuery } from '@tanstack/react-query';
import { CheckCircle2, X, XCircle } from 'lucide-react';
import { apiClient } from '../api/client';
import { isNegativeDecimal } from '../lib/decimal';
import {
  formatBps,
  formatDateTime,
  formatDurationMs,
  formatMoney,
  formatPrice,
  formatQty,
  formatRatioPct,
} from '../lib/format';
import {
  ExecutionStatusBadge,
  OpportunityStatusBadge,
  StrategyBadge,
} from './Badge';
import { CostWaterfall } from './CostWaterfall';

export function OpportunityDrawer({
  opportunityId,
  onClose,
}: {
  opportunityId: string | null;
  onClose: () => void;
}) {
  useEffect(() => {
    if (!opportunityId) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [opportunityId, onClose]);

  const detailQuery = useQuery({
    queryKey: ['opportunity', opportunityId],
    queryFn: () => apiClient.getOpportunityDetail(opportunityId!),
    enabled: Boolean(opportunityId),
  });

  if (!opportunityId) return null;

  const detail = detailQuery.data;
  const opp = detail?.opportunity;
  const exec = detail?.execution ?? null;
  const risk = detail?.risk ?? null;

  return (
    <div className="fixed inset-0 z-40 flex justify-end bg-slate-950/60 backdrop-blur-sm">
      <div
        className="flex h-full w-full max-w-2xl flex-col border-l border-slate-200 bg-white shadow-2xl dark:border-slate-800 dark:bg-slate-900"
        role="dialog"
        aria-modal="true"
      >
        <div className="flex items-start justify-between gap-4 border-b border-slate-200 px-6 py-4 dark:border-slate-800">
          <div>
            <div className="flex flex-wrap items-center gap-2">
              <span className="font-mono text-xs text-slate-500 dark:text-slate-400">
                {opportunityId}
              </span>
              {opp && <StrategyBadge strategy={opp.strategy} />}
              {opp && <OpportunityStatusBadge status={opp.status} />}
            </div>
            <h2 className="mt-1 font-mono text-base font-semibold text-slate-900 dark:text-slate-100">
              {opp?.key ?? 'Loading opportunity...'}
            </h2>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="rounded-lg p-1.5 text-slate-400 hover:bg-slate-100 hover:text-slate-700 dark:hover:bg-slate-800 dark:hover:text-slate-200"
            aria-label="Close detail drawer"
          >
            <X className="h-5 w-5" />
          </button>
        </div>

        <div className="flex-1 space-y-6 overflow-y-auto px-6 py-5">
          {detailQuery.isLoading && (
            <div className="py-12 text-center text-sm text-slate-500">
              Loading opportunity breakdown...
            </div>
          )}

          {detailQuery.isError && (
            <div className="rounded-lg border border-rose-500/30 bg-rose-500/10 p-4 text-sm text-rose-600 dark:text-rose-300">
              Failed to load opportunity detail: {detailQuery.error.message}
            </div>
          )}

          {opp && (
            <>
              <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
                <div className="rounded-lg border border-slate-200 p-3 dark:border-slate-800">
                  <div className="text-[11px] uppercase tracking-wider text-slate-500">
                    Notional
                  </div>
                  <div className="mt-1 font-mono text-sm font-semibold tabular-nums">
                    {formatMoney(opp.notional, opp.ccy)}
                  </div>
                </div>
                <div className="rounded-lg border border-slate-200 p-3 dark:border-slate-800">
                  <div className="text-[11px] uppercase tracking-wider text-slate-500">
                    Net Profit
                  </div>
                  <div
                    className={`mt-1 font-mono text-sm font-semibold tabular-nums ${
                      isNegativeDecimal(opp.net_profit)
                        ? 'text-rose-600 dark:text-rose-400'
                        : 'text-emerald-600 dark:text-emerald-400'
                    }`}
                  >
                    {formatMoney(opp.net_profit, opp.ccy, { signed: true })}
                  </div>
                </div>
                <div className="rounded-lg border border-slate-200 p-3 dark:border-slate-800">
                  <div className="text-[11px] uppercase tracking-wider text-slate-500">
                    Net Edge
                  </div>
                  <div className="mt-1 font-mono text-sm font-semibold tabular-nums">
                    {formatBps(opp.net_profit_bps)}
                  </div>
                </div>
                <div className="rounded-lg border border-slate-200 p-3 dark:border-slate-800">
                  <div className="text-[11px] uppercase tracking-wider text-slate-500">
                    Confidence
                  </div>
                  <div className="mt-1 font-mono text-sm font-semibold tabular-nums">
                    {formatRatioPct(opp.confidence, 0)}
                  </div>
                </div>
              </div>

              {opp.reason && (
                <div className="rounded-lg border border-amber-500/30 bg-amber-500/10 px-3.5 py-2.5 text-xs text-amber-700 dark:text-amber-300">
                  <span className="font-semibold">Status Reason: </span>
                  <span className="font-mono">{opp.reason}</span>
                </div>
              )}

              <section>
                <h3 className="mb-2.5 text-xs font-semibold uppercase tracking-wider text-slate-500 dark:text-slate-400">
                  Cost Breakdown Waterfall ({opp.ccy})
                </h3>
                <div className="rounded-xl border border-slate-200 p-4 dark:border-slate-800">
                  <CostWaterfall
                    costs={opp.costs}
                    netProfit={opp.net_profit}
                    ccy={opp.ccy}
                  />
                </div>
              </section>

              <section>
                <h3 className="mb-2.5 text-xs font-semibold uppercase tracking-wider text-slate-500 dark:text-slate-400">
                  Legs ({opp.legs.length})
                </h3>
                <div className="overflow-x-auto rounded-xl border border-slate-200 dark:border-slate-800">
                  <table className="w-full text-left text-xs">
                    <thead className="border-b border-slate-200 bg-slate-50 text-slate-500 dark:border-slate-800 dark:bg-slate-950/60 dark:text-slate-400">
                      <tr>
                        <th className="px-3 py-2 font-medium">Venue</th>
                        <th className="px-3 py-2 font-medium">Symbol</th>
                        <th className="px-3 py-2 font-medium">Side</th>
                        <th className="px-3 py-2 text-right font-medium">Qty</th>
                        <th className="px-3 py-2 text-right font-medium">Price</th>
                        <th className="px-3 py-2 text-right font-medium">Limit</th>
                        <th className="px-3 py-2 text-right font-medium">Fee Rate</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-slate-200 font-mono tabular-nums dark:divide-slate-800">
                      {opp.legs.map((leg, idx) => (
                        <tr key={`${leg.venue}-${leg.symbol}-${idx}`}>
                          <td className="px-3 py-2 font-sans font-medium text-slate-900 dark:text-slate-100">
                            {leg.venue}
                          </td>
                          <td className="px-3 py-2">{leg.symbol}</td>
                          <td className="px-3 py-2">
                            <span
                              className={`font-semibold uppercase ${
                                leg.side.toLowerCase() === 'buy'
                                  ? 'text-emerald-600 dark:text-emerald-400'
                                  : 'text-rose-600 dark:text-rose-400'
                              }`}
                            >
                              {leg.side}
                            </span>
                          </td>
                          <td className="px-3 py-2 text-right">{formatQty(leg.qty)}</td>
                          <td className="px-3 py-2 text-right">
                            {formatPrice(leg.price)} {leg.quote}
                          </td>
                          <td className="px-3 py-2 text-right text-slate-500">
                            {formatPrice(leg.limit_price)}
                          </td>
                          <td className="px-3 py-2 text-right text-slate-500">
                            {leg.fee_rate}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </section>

              {risk && (
                <section>
                  <div className="mb-2.5 flex items-center justify-between">
                    <h3 className="text-xs font-semibold uppercase tracking-wider text-slate-500 dark:text-slate-400">
                      Pre-Trade Risk Checks
                    </h3>
                    <span className="font-mono text-xs text-slate-500">
                      Scale: {risk.scale}
                    </span>
                  </div>
                  <div className="rounded-xl border border-slate-200 p-4 dark:border-slate-800">
                    <div className="flex flex-wrap gap-2">
                      {Object.entries(risk.checks).map(([name, passed]) => (
                        <span
                          key={name}
                          className={`inline-flex items-center gap-1.5 rounded-md border px-2.5 py-1 font-mono text-xs ${
                            passed
                              ? 'border-emerald-500/30 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300'
                              : 'border-rose-500/30 bg-rose-500/10 text-rose-700 dark:text-rose-300'
                          }`}
                        >
                          {passed ? (
                            <CheckCircle2 className="h-3.5 w-3.5" />
                          ) : (
                            <XCircle className="h-3.5 w-3.5" />
                          )}
                          {name}
                        </span>
                      ))}
                    </div>
                    {risk.reasons.length > 0 && (
                      <div className="mt-3 text-xs text-rose-600 dark:text-rose-400">
                        {risk.reasons.join(' · ')}
                      </div>
                    )}
                  </div>
                </section>
              )}

              <section>
                <div className="mb-2.5 flex items-center justify-between">
                  <h3 className="text-xs font-semibold uppercase tracking-wider text-slate-500 dark:text-slate-400">
                    Execution Report
                  </h3>
                  {exec && <ExecutionStatusBadge status={exec.status} />}
                </div>
                {!exec ? (
                  <div className="rounded-xl border border-dashed border-slate-200 p-4 text-xs text-slate-500 dark:border-slate-800">
                    No execution recorded for this opportunity.
                  </div>
                ) : (
                  <div className="space-y-3 rounded-xl border border-slate-200 p-4 dark:border-slate-800">
                    <div className="grid grid-cols-3 gap-3 text-xs">
                      <div>
                        <div className="text-slate-500">Expected Net</div>
                        <div className="mt-0.5 font-mono font-semibold tabular-nums">
                          {formatMoney(exec.expected_net, exec.ccy, { signed: true })}
                        </div>
                      </div>
                      <div>
                        <div className="text-slate-500">Realized Net</div>
                        <div
                          className={`mt-0.5 font-mono font-semibold tabular-nums ${
                            isNegativeDecimal(exec.realized_net)
                              ? 'text-rose-600 dark:text-rose-400'
                              : 'text-emerald-600 dark:text-emerald-400'
                          }`}
                        >
                          {formatMoney(exec.realized_net, exec.ccy, { signed: true })}
                        </div>
                      </div>
                      <div>
                        <div className="text-slate-500">Duration</div>
                        <div className="mt-0.5 font-mono tabular-nums">
                          {formatDurationMs(
                            Math.max(0, exec.finished_ms - exec.started_ms),
                          )}
                        </div>
                      </div>
                    </div>

                    {exec.fills.length > 0 && (
                      <div className="overflow-x-auto rounded-lg border border-slate-200 dark:border-slate-800">
                        <table className="w-full text-left text-xs">
                          <thead className="border-b border-slate-200 bg-slate-50 text-slate-500 dark:border-slate-800 dark:bg-slate-950/60">
                            <tr>
                              <th className="px-2.5 py-1.5 font-medium">Venue</th>
                              <th className="px-2.5 py-1.5 font-medium">Side</th>
                              <th className="px-2.5 py-1.5 text-right font-medium">Qty</th>
                              <th className="px-2.5 py-1.5 text-right font-medium">Price</th>
                              <th className="px-2.5 py-1.5 text-right font-medium">Fee</th>
                              <th className="px-2.5 py-1.5 font-medium">Role</th>
                            </tr>
                          </thead>
                          <tbody className="divide-y divide-slate-200 font-mono tabular-nums dark:divide-slate-800">
                            {exec.fills.map((fill) => (
                              <tr key={fill.id}>
                                <td className="px-2.5 py-1.5 font-sans">
                                  {fill.venue}{' '}
                                  <span className="text-slate-400">
                                    ({fill.symbol})
                                  </span>
                                </td>
                                <td className="px-2.5 py-1.5 uppercase">
                                  {fill.side}
                                  {fill.is_unwind && (
                                    <span className="ml-1 rounded bg-amber-500/20 px-1 text-[10px] text-amber-500">
                                      unwind
                                    </span>
                                  )}
                                </td>
                                <td className="px-2.5 py-1.5 text-right">
                                  {formatQty(fill.qty)}
                                </td>
                                <td className="px-2.5 py-1.5 text-right">
                                  {formatPrice(fill.price)}
                                </td>
                                <td className="px-2.5 py-1.5 text-right">
                                  {formatPrice(fill.fee)} {fill.fee_ccy}
                                </td>
                                <td className="px-2.5 py-1.5 capitalize">
                                  {fill.liquidity}
                                </td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                    )}

                    {exec.notes.length > 0 && (
                      <ul className="list-disc space-y-1 pl-4 text-xs text-slate-500 dark:text-slate-400">
                        {exec.notes.map((note, idx) => (
                          <li key={idx}>{note}</li>
                        ))}
                      </ul>
                    )}
                  </div>
                )}
              </section>

              <section className="grid grid-cols-2 gap-2 border-t border-slate-200 pt-4 text-xs text-slate-500 dark:border-slate-800 dark:text-slate-400">
                <div>Detected: {formatDateTime(opp.detected_ms)}</div>
                <div>Data TS: {formatDateTime(opp.data_ts_ms)}</div>
                <div>Updated: {formatDateTime(opp.updated_ms)}</div>
                <div>
                  Expires: {opp.expires_ms ? formatDateTime(opp.expires_ms) : '—'}
                </div>
              </section>
            </>
          )}
        </div>
      </div>
    </div>
  );
}
