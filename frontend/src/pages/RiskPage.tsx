import { useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { ShieldAlert, ShieldCheck } from 'lucide-react';
import { apiClient } from '../api/client';
import { useNow } from '../hooks/useNow';
import {
  absDecimal,
  decimalRatioPct,
  isNegativeDecimal,
} from '../lib/decimal';
import { formatDateTime, formatDurationMs, formatMoney } from '../lib/format';
import { Pill } from '../components/Badge';
import { ConfirmDialog } from '../components/ConfirmDialog';

function UsageBar({
  label,
  used,
  limit,
  ccy,
  invertHint,
}: {
  label: string;
  used: string;
  limit: string;
  ccy?: string;
  invertHint?: string;
}) {
  const pct = decimalRatioPct(used, limit);
  const barTone =
    pct >= 85 ? 'bg-rose-500' : pct >= 60 ? 'bg-amber-500' : 'bg-emerald-500';

  return (
    <div className="space-y-1.5">
      <div className="flex items-center justify-between text-xs">
        <span className="font-medium text-slate-700 dark:text-slate-300">
          {label}
        </span>
        <span className="font-mono tabular-nums text-slate-600 dark:text-slate-300">
          {ccy ? formatMoney(used, ccy) : used} /{' '}
          {ccy ? formatMoney(limit, ccy) : limit}{' '}
          <span className="text-slate-400">({pct.toFixed(1)}%)</span>
        </span>
      </div>
      <div className="h-2 w-full overflow-hidden rounded-full bg-slate-100 dark:bg-slate-800">
        <div
          className={`h-full rounded-full transition-all ${barTone}`}
          style={{ width: `${pct}%` }}
        />
      </div>
      {invertHint && (
        <div className="text-[11px] text-slate-500">{invertHint}</div>
      )}
    </div>
  );
}

export function RiskPage() {
  const queryClient = useQueryClient();
  const nowMs = useNow(1000);
  const [confirmOpen, setConfirmOpen] = useState(false);

  const riskQuery = useQuery({
    queryKey: ['risk'],
    queryFn: () => apiClient.getRisk(),
    refetchInterval: 5000,
  });

  const killMutation = useMutation({
    mutationFn: (payload: { engaged: boolean; reason: string }) =>
      apiClient.setKillSwitch(payload),
    onSuccess: () => {
      setConfirmOpen(false);
      void queryClient.invalidateQueries({ queryKey: ['risk'] });
      void queryClient.invalidateQueries({ queryKey: ['overview'] });
      void queryClient.invalidateQueries({ queryKey: ['health'] });
      void queryClient.invalidateQueries({ queryKey: ['alerts'] });
    },
  });

  const risk = riskQuery.data;
  const killEngaged = risk?.kill_switch ?? false;

  const dailyLossUsed =
    risk && isNegativeDecimal(risk.usage.daily_pnl)
      ? absDecimal(risk.usage.daily_pnl)
      : '0';

  const venueLimit =
    risk?.limits.max_venue_exposure ??
    risk?.limits.max_notional_per_trade ??
    '10000';
  const assetLimit =
    risk?.limits.max_asset_exposure ??
    risk?.limits.max_notional_per_trade ??
    '10000';

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-xl font-bold tracking-tight">Risk Controls</h1>
        <p className="text-sm text-slate-500 dark:text-slate-400">
          Pre-trade limits, exposure utilization, circuit breakers, and global kill switch
        </p>
      </div>

      <div
        className={`flex flex-wrap items-center justify-between gap-4 rounded-xl border p-5 shadow-sm ${
          killEngaged
            ? 'border-rose-500/40 bg-rose-500/10'
            : 'border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900/90'
        }`}
      >
        <div className="flex items-start gap-3.5">
          <div
            className={`flex h-11 w-11 shrink-0 items-center justify-center rounded-xl ${
              killEngaged
                ? 'bg-rose-600 text-white'
                : 'bg-emerald-500/15 text-emerald-600 dark:text-emerald-400'
            }`}
          >
            {killEngaged ? (
              <ShieldAlert className="h-6 w-6" />
            ) : (
              <ShieldCheck className="h-6 w-6" />
            )}
          </div>
          <div>
            <div className="flex items-center gap-2">
              <h2 className="text-base font-semibold">Global Kill Switch</h2>
              <Pill tone={killEngaged ? 'rose' : 'emerald'}>
                {killEngaged ? 'ENGAGED' : 'ARMED / NORMAL'}
              </Pill>
            </div>
            <p className="mt-1 text-xs text-slate-600 dark:text-slate-300">
              {killEngaged
                ? `Halted — Reason: ${risk?.kill_switch_reason ?? 'manual'}`
                : 'All strategies permitted subject to pre-trade risk limits and circuit breakers.'}
            </p>
          </div>
        </div>

        <button
          type="button"
          onClick={() => setConfirmOpen(true)}
          className={`rounded-lg px-4 py-2 text-sm font-semibold text-white shadow-sm ${
            killEngaged
              ? 'bg-emerald-600 hover:bg-emerald-500'
              : 'bg-rose-600 hover:bg-rose-500'
          }`}
        >
          {killEngaged ? 'Disengage Kill Switch' : 'Engage Kill Switch'}
        </button>
      </div>

      {risk && (
        <div className="grid grid-cols-1 gap-6 lg:grid-cols-2">
          <div className="space-y-4 rounded-xl border border-slate-200 bg-white p-5 shadow-sm dark:border-slate-800 dark:bg-slate-900/90">
            <h2 className="text-sm font-semibold">Core Risk Limits vs Usage</h2>

            <UsageBar
              label="Daily Loss Limit"
              used={dailyLossUsed}
              limit={risk.limits.daily_loss_limit ?? '250'}
              ccy="USD"
              invertHint={`Current Daily PnL: ${formatMoney(risk.usage.daily_pnl, 'USD', { signed: true })}`}
            />

            <UsageBar
              label="Max Drawdown"
              used={risk.usage.drawdown}
              limit={risk.limits.max_drawdown ?? '1000'}
              ccy="USD"
            />

            {risk.limits.max_open_positions && (
              <UsageBar
                label="Open Positions"
                used={String(risk.usage.open_positions)}
                limit={risk.limits.max_open_positions}
              />
            )}

            <div className="border-t border-slate-100 pt-3 dark:border-slate-800">
              <div className="mb-2 text-xs font-semibold uppercase tracking-wider text-slate-500">
                Configured Limits
              </div>
              <div className="grid grid-cols-2 gap-2 text-xs">
                {Object.entries(risk.limits).map(([k, val]) => (
                  <div
                    key={k}
                    className="flex items-center justify-between rounded-lg bg-slate-50 px-3 py-2 dark:bg-slate-950/60"
                  >
                    <span className="text-slate-500">{k.replaceAll('_', ' ')}</span>
                    <span className="font-mono font-semibold tabular-nums">
                      {val}
                    </span>
                  </div>
                ))}
              </div>
            </div>
          </div>

          <div className="space-y-5 rounded-xl border border-slate-200 bg-white p-5 shadow-sm dark:border-slate-800 dark:bg-slate-900/90">
            <div>
              <h2 className="mb-3 text-sm font-semibold">Exposure by Venue</h2>
              <div className="space-y-3">
                {Object.entries(risk.usage.exposure_by_venue).length === 0 ? (
                  <div className="text-xs text-slate-500">No active venue exposure.</div>
                ) : (
                  Object.entries(risk.usage.exposure_by_venue).map(
                    ([venue, amount]) => (
                      <UsageBar
                        key={venue}
                        label={venue}
                        used={amount}
                        limit={venueLimit}
                        ccy="USD"
                      />
                    ),
                  )
                )}
              </div>
            </div>

            <div className="border-t border-slate-100 pt-4 dark:border-slate-800">
              <h2 className="mb-3 text-sm font-semibold">Exposure by Asset</h2>
              <div className="space-y-3">
                {Object.entries(risk.usage.exposure_by_asset).length === 0 ? (
                  <div className="text-xs text-slate-500">No active asset exposure.</div>
                ) : (
                  Object.entries(risk.usage.exposure_by_asset).map(
                    ([asset, amount]) => (
                      <UsageBar
                        key={asset}
                        label={asset}
                        used={amount}
                        limit={assetLimit}
                        ccy="USD"
                      />
                    ),
                  )
                )}
              </div>
            </div>
          </div>
        </div>
      )}

      <div className="overflow-hidden rounded-xl border border-slate-200 bg-white shadow-sm dark:border-slate-800 dark:bg-slate-900/90">
        <div className="border-b border-slate-200 px-5 py-3.5 dark:border-slate-800">
          <h2 className="text-sm font-semibold">Circuit Breakers</h2>
        </div>
        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead className="border-b border-slate-200 bg-slate-50 text-slate-500 dark:border-slate-800 dark:bg-slate-950/60 dark:text-slate-400">
              <tr>
                <th className="px-4 py-2.5 font-medium">Scope</th>
                <th className="px-4 py-2.5 font-medium">Name</th>
                <th className="px-4 py-2.5 font-medium">State</th>
                <th className="px-4 py-2.5 font-medium">Until / Cooldown</th>
                <th className="px-4 py-2.5 font-medium">Reason</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-200 dark:divide-slate-800">
              {(risk?.breakers ?? []).map((b) => {
                const remaining = Math.max(0, b.until_ms - nowMs);
                return (
                  <tr key={`${b.scope}-${b.name}`}>
                    <td className="px-4 py-3 font-mono uppercase text-slate-500">
                      {b.scope}
                    </td>
                    <td className="px-4 py-3 font-mono font-semibold">
                      {b.name}
                    </td>
                    <td className="px-4 py-3">
                      <Pill tone={b.open ? 'rose' : 'emerald'}>
                        {b.open ? 'OPEN (Tripped)' : 'CLOSED'}
                      </Pill>
                    </td>
                    <td className="px-4 py-3 font-mono tabular-nums text-slate-500">
                      {b.open && remaining > 0
                        ? `${formatDurationMs(remaining)} (${formatDateTime(b.until_ms)})`
                        : formatDateTime(b.until_ms)}
                    </td>
                    <td className="px-4 py-3 text-slate-600 dark:text-slate-300">
                      {b.reason}
                    </td>
                  </tr>
                );
              })}
              {!riskQuery.isLoading && (risk?.breakers.length ?? 0) === 0 && (
                <tr>
                  <td
                    colSpan={5}
                    className="px-4 py-8 text-center text-sm text-slate-500"
                  >
                    No circuit breakers registered.
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </div>

      <ConfirmDialog
        open={confirmOpen}
        title={
          killEngaged ? 'Disengage Global Kill Switch' : 'Engage Global Kill Switch'
        }
        description={
          killEngaged
            ? 'Trading will resume immediately for validated opportunities.'
            : 'All new trade executions will stop immediately across every strategy.'
        }
        confirmLabel={killEngaged ? 'Disengage & Resume' : 'Engage Kill Switch'}
        variant={killEngaged ? 'primary' : 'danger'}
        withReasonInput={!killEngaged}
        defaultReason="manual"
        loading={killMutation.isPending}
        onConfirm={(reason) =>
          killMutation.mutate({ engaged: !killEngaged, reason })
        }
        onCancel={() => setConfirmOpen(false)}
      />
    </div>
  );
}
