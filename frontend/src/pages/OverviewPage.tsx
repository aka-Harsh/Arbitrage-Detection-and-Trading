import { useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  Activity,
  Award,
  DollarSign,
  Server,
  ShieldAlert,
  ShieldCheck,
  TrendingUp,
  Zap,
} from 'lucide-react';
import { apiClient } from '../api/client';
import { useNow } from '../hooks/useNow';
import { isNegativeDecimal } from '../lib/decimal';
import {
  formatAge,
  formatBps,
  formatMoney,
  formatRatioPct,
} from '../lib/format';
import { OpportunityStatusBadge, StrategyBadge } from '../components/Badge';
import { ConfirmDialog } from '../components/ConfirmDialog';
import { EquityChart } from '../components/EquityChart';
import { KpiCard } from '../components/KpiCard';
import { OpportunityDrawer } from '../components/OpportunityDrawer';

export function OverviewPage() {
  const queryClient = useQueryClient();
  const nowMs = useNow(1000);
  const [selectedOppId, setSelectedOppId] = useState<string | null>(null);
  const [killConfirmOpen, setKillConfirmOpen] = useState(false);

  const overviewQuery = useQuery({
    queryKey: ['overview'],
    queryFn: () => apiClient.getOverview(),
    refetchInterval: 5000,
  });

  const pnlQuery = useQuery({
    queryKey: ['pnl'],
    queryFn: () => apiClient.getPnl(),
    refetchInterval: 15_000,
  });

  const oppsQuery = useQuery({
    queryKey: ['opportunities', { limit: 20 }],
    queryFn: () => apiClient.getOpportunities({ limit: 20 }),
    refetchInterval: 5000,
  });

  const killMutation = useMutation({
    mutationFn: (payload: { engaged: boolean; reason: string }) =>
      apiClient.setKillSwitch(payload),
    onSuccess: () => {
      setKillConfirmOpen(false);
      void queryClient.invalidateQueries({ queryKey: ['overview'] });
      void queryClient.invalidateQueries({ queryKey: ['risk'] });
      void queryClient.invalidateQueries({ queryKey: ['health'] });
      void queryClient.invalidateQueries({ queryKey: ['alerts'] });
    },
  });

  const ov = overviewQuery.data;
  const pnl = pnlQuery.data;
  const ccy = ov?.ccy ?? pnl?.ccy ?? 'USD';
  const killEngaged = ov?.kill_switch ?? false;

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-xl font-bold tracking-tight">Overview</h1>
          <p className="text-sm text-slate-500 dark:text-slate-400">
            Real-time portfolio performance, venue health, and live arbitrage flow
          </p>
        </div>

        <button
          type="button"
          onClick={() => setKillConfirmOpen(true)}
          className={`inline-flex items-center gap-2 rounded-lg px-4 py-2 text-sm font-semibold shadow-sm transition-colors ${
            killEngaged
              ? 'bg-emerald-600 text-white hover:bg-emerald-500'
              : 'border border-rose-500/40 bg-rose-500/10 text-rose-600 hover:bg-rose-600 hover:text-white dark:text-rose-400 dark:hover:text-white'
          }`}
        >
          {killEngaged ? (
            <>
              <ShieldCheck className="h-4 w-4" />
              Kill Switch Engaged — Resume
            </>
          ) : (
            <>
              <ShieldAlert className="h-4 w-4" />
              Emergency Kill Switch
            </>
          )}
        </button>
      </div>

      <div className="grid grid-cols-2 gap-4 lg:grid-cols-3 xl:grid-cols-6">
        <KpiCard
          label="Total Equity"
          value={ov ? formatMoney(ov.equity, ccy) : '—'}
          sublabel={ov ? `Start ${formatMoney(ov.starting_equity, ccy)}` : undefined}
          icon={<DollarSign className="h-4 w-4" />}
        />
        <KpiCard
          label="PnL Today"
          value={ov ? formatMoney(ov.pnl_today, ccy, { signed: true }) : '—'}
          tone={
            ov
              ? isNegativeDecimal(ov.pnl_today)
                ? 'negative'
                : 'positive'
              : 'default'
          }
          icon={<TrendingUp className="h-4 w-4" />}
        />
        <KpiCard
          label="PnL Total"
          value={ov ? formatMoney(ov.pnl_total, ccy, { signed: true }) : '—'}
          tone={
            ov
              ? isNegativeDecimal(ov.pnl_total)
                ? 'negative'
                : 'positive'
              : 'default'
          }
          icon={<TrendingUp className="h-4 w-4" />}
        />
        <KpiCard
          label="Active Opps"
          value={ov ? String(ov.opportunities_active) : '—'}
          sublabel={ov ? `${ov.opportunities_today} detected today` : undefined}
          icon={<Zap className="h-4 w-4" />}
        />
        <KpiCard
          label="Executions / Win"
          value={ov ? `${ov.executions_today}` : '—'}
          sublabel={ov ? `Win rate ${formatRatioPct(ov.win_rate, 1)}` : undefined}
          icon={<Award className="h-4 w-4" />}
        />
        <KpiCard
          label="Venues Healthy"
          value={ov ? `${ov.venues_healthy} / ${ov.venues_total}` : '—'}
          tone={
            ov && ov.venues_healthy < ov.venues_total ? 'warning' : 'positive'
          }
          sublabel={killEngaged ? 'Kill switch active' : 'Trading active'}
          icon={<Server className="h-4 w-4" />}
        />
      </div>

      <div className="grid grid-cols-1 gap-6 xl:grid-cols-3">
        <div className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm dark:border-slate-800 dark:bg-slate-900/90 xl:col-span-2">
          <div className="mb-4 flex items-center justify-between">
            <div>
              <h2 className="text-sm font-semibold">Equity Curve</h2>
              <p className="text-xs text-slate-500 dark:text-slate-400">
                Marked in {ccy} across paper accounts
              </p>
            </div>
            {pnl && (
              <span className="font-mono text-xs text-slate-500 tabular-nums">
                {pnl.points.length} snapshots
              </span>
            )}
          </div>
          <EquityChart points={pnl?.points ?? []} ccy={ccy} />
        </div>

        <div className="space-y-4 rounded-xl border border-slate-200 bg-white p-5 shadow-sm dark:border-slate-800 dark:bg-slate-900/90">
          <div>
            <h2 className="text-sm font-semibold">PnL by Strategy</h2>
            <p className="text-xs text-slate-500 dark:text-slate-400">
              Realized net contribution
            </p>
          </div>
          <div className="space-y-2.5">
            {pnl ? (
              Object.entries(pnl.by_strategy).map(([strategy, amount]) => (
                <div
                  key={strategy}
                  className="flex items-center justify-between rounded-lg border border-slate-100 px-3 py-2 text-xs dark:border-slate-800"
                >
                  <span className="font-medium capitalize text-slate-700 dark:text-slate-300">
                    {strategy.replaceAll('_', ' ')}
                  </span>
                  <span
                    className={`font-mono font-semibold tabular-nums ${
                      isNegativeDecimal(amount)
                        ? 'text-rose-600 dark:text-rose-400'
                        : 'text-emerald-600 dark:text-emerald-400'
                    }`}
                  >
                    {formatMoney(amount, ccy, { signed: true })}
                  </span>
                </div>
              ))
            ) : (
              <div className="text-xs text-slate-500">Loading attribution...</div>
            )}
          </div>

          {pnl && Object.keys(pnl.costs).length > 0 && (
            <div className="border-t border-slate-200 pt-3 dark:border-slate-800">
              <div className="mb-2 text-xs font-semibold uppercase tracking-wider text-slate-500">
                Cumulative Costs
              </div>
              <div className="grid grid-cols-2 gap-2 text-xs">
                {Object.entries(pnl.costs).map(([costKey, amount]) => (
                  <div
                    key={costKey}
                    className="rounded-lg bg-slate-50 px-2.5 py-1.5 dark:bg-slate-950/60"
                  >
                    <div className="capitalize text-slate-500">
                      {costKey.replaceAll('_', ' ')}
                    </div>
                    <div className="font-mono font-medium text-rose-600 dark:text-rose-400 tabular-nums">
                      -{formatMoney(amount, ccy)}
                    </div>
                  </div>
                ))}
              </div>
            </div>
          )}
        </div>
      </div>

      <div className="rounded-xl border border-slate-200 bg-white shadow-sm dark:border-slate-800 dark:bg-slate-900/90">
        <div className="flex items-center justify-between border-b border-slate-200 px-5 py-3.5 dark:border-slate-800">
          <div className="flex items-center gap-2">
            <Activity className="h-4 w-4 text-emerald-500" />
            <h2 className="text-sm font-semibold">Live Opportunity Feed (Last 20)</h2>
          </div>
          <span className="text-xs text-slate-500">
            Click any row for cost waterfall &amp; fills
          </span>
        </div>

        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead className="border-b border-slate-200 bg-slate-50 text-slate-500 dark:border-slate-800 dark:bg-slate-950/60 dark:text-slate-400">
              <tr>
                <th className="px-4 py-2.5 font-medium">Strategy</th>
                <th className="px-4 py-2.5 font-medium">Key / Route</th>
                <th className="px-4 py-2.5 font-medium">Status</th>
                <th className="px-4 py-2.5 text-right font-medium">Notional</th>
                <th className="px-4 py-2.5 text-right font-medium">Net Profit</th>
                <th className="px-4 py-2.5 text-right font-medium">Edge</th>
                <th className="px-4 py-2.5 text-right font-medium">Confidence</th>
                <th className="px-4 py-2.5 text-right font-medium">Age</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-200 dark:divide-slate-800">
              {(oppsQuery.data ?? []).slice(0, 20).map((opp) => {
                const venues = Array.from(
                  new Set(opp.legs.map((l) => l.venue)),
                ).join(' → ');
                return (
                  <tr
                    key={opp.id}
                    onClick={() => setSelectedOppId(opp.id)}
                    className="cursor-pointer transition-colors hover:bg-slate-50 dark:hover:bg-slate-800/60"
                  >
                    <td className="px-4 py-2.5">
                      <StrategyBadge strategy={opp.strategy} />
                    </td>
                    <td className="px-4 py-2.5">
                      <div className="font-mono font-medium text-slate-900 dark:text-slate-100">
                        {opp.key}
                      </div>
                      <div className="text-[11px] text-slate-500">{venues}</div>
                    </td>
                    <td className="px-4 py-2.5">
                      <OpportunityStatusBadge status={opp.status} />
                    </td>
                    <td className="px-4 py-2.5 text-right font-mono tabular-nums">
                      {formatMoney(opp.notional, opp.ccy)}
                    </td>
                    <td
                      className={`px-4 py-2.5 text-right font-mono font-semibold tabular-nums ${
                        isNegativeDecimal(opp.net_profit)
                          ? 'text-rose-600 dark:text-rose-400'
                          : 'text-emerald-600 dark:text-emerald-400'
                      }`}
                    >
                      {formatMoney(opp.net_profit, opp.ccy, { signed: true })}
                    </td>
                    <td className="px-4 py-2.5 text-right font-mono tabular-nums">
                      {formatBps(opp.net_profit_bps)}
                    </td>
                    <td className="px-4 py-2.5 text-right font-mono tabular-nums">
                      {formatRatioPct(opp.confidence, 0)}
                    </td>
                    <td className="px-4 py-2.5 text-right font-mono text-slate-500 tabular-nums">
                      {formatAge(opp.detected_ms, nowMs)}
                    </td>
                  </tr>
                );
              })}
              {!oppsQuery.isLoading && (oppsQuery.data?.length ?? 0) === 0 && (
                <tr>
                  <td
                    colSpan={8}
                    className="px-4 py-8 text-center text-sm text-slate-500"
                  >
                    No opportunities detected yet.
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

      <ConfirmDialog
        open={killConfirmOpen}
        title={killEngaged ? 'Disengage Global Kill Switch' : 'Engage Global Kill Switch'}
        description={
          killEngaged
            ? 'Resuming allows validated opportunities to execute again.'
            : 'Engaging the global kill switch immediately halts all new paper executions.'
        }
        confirmLabel={killEngaged ? 'Resume Trading' : 'Engage Kill Switch'}
        variant={killEngaged ? 'primary' : 'danger'}
        withReasonInput={!killEngaged}
        defaultReason="manual"
        loading={killMutation.isPending}
        onConfirm={(reason) =>
          killMutation.mutate({ engaged: !killEngaged, reason })
        }
        onCancel={() => setKillConfirmOpen(false)}
      />
    </div>
  );
}
