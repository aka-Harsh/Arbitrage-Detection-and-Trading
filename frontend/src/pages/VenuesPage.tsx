import { useMemo, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { apiClient } from '../api/client';
import type { VenueState } from '../api/types';
import { useNow } from '../hooks/useNow';
import { formatAge, formatRatioPct } from '../lib/format';
import { VenueStateBadge } from '../components/Badge';

const STATE_BORDER: Record<VenueState, string> = {
  healthy: 'border-l-emerald-500',
  syncing: 'border-l-sky-500',
  connecting: 'border-l-sky-500',
  starting: 'border-l-sky-400',
  degraded: 'border-l-amber-500',
  stale: 'border-l-amber-400',
  rate_limited: 'border-l-amber-500',
  maintenance: 'border-l-indigo-500',
  disconnected: 'border-l-rose-500',
  failed: 'border-l-rose-600',
  disabled: 'border-l-slate-400',
};

export function VenuesPage() {
  const nowMs = useNow(1000);
  const [assetClass, setAssetClass] = useState<string>('all');
  const [stateFilter, setStateFilter] = useState<string>('all');

  const venuesQuery = useQuery({
    queryKey: ['venues'],
    queryFn: () => apiClient.getVenues(),
    refetchInterval: 5000,
  });

  const venues = venuesQuery.data ?? [];

  const assetClasses = useMemo(() => {
    const unique = Array.from(new Set(venues.map((v) => v.asset_class)));
    return ['all', ...unique];
  }, [venues]);

  const filtered = useMemo(() => {
    return venues.filter((v) => {
      if (assetClass !== 'all' && v.asset_class !== assetClass) return false;
      if (stateFilter === 'healthy' && v.state !== 'healthy') return false;
      if (stateFilter === 'issues' && v.state === 'healthy') return false;
      return true;
    });
  }, [venues, assetClass, stateFilter]);

  const healthyCount = venues.filter((v) => v.state === 'healthy').length;

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-xl font-bold tracking-tight">Venues</h1>
          <p className="text-sm text-slate-500 dark:text-slate-400">
            Live connectivity, feed quality, latency, and order book freshness per venue
          </p>
        </div>
        <div className="flex items-center gap-3 text-xs">
          <span className="rounded-lg border border-emerald-500/30 bg-emerald-500/10 px-3 py-1.5 font-mono font-semibold text-emerald-600 dark:text-emerald-400">
            {healthyCount} / {venues.length} Healthy
          </span>
        </div>
      </div>

      <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-slate-200 bg-white p-3.5 shadow-sm dark:border-slate-800 dark:bg-slate-900/90">
        <div className="flex flex-wrap items-center gap-1.5">
          {assetClasses.map((cls) => (
            <button
              key={cls}
              type="button"
              onClick={() => setAssetClass(cls)}
              className={`rounded-lg px-3 py-1.5 text-xs font-medium capitalize transition-colors ${
                assetClass === cls
                  ? 'bg-slate-900 text-white dark:bg-slate-100 dark:text-slate-900'
                  : 'text-slate-600 hover:bg-slate-100 dark:text-slate-400 dark:hover:bg-slate-800'
              }`}
            >
              {cls}
            </button>
          ))}
        </div>

        <div className="flex items-center gap-1.5">
          {(
            [
              { id: 'all', label: 'All states' },
              { id: 'healthy', label: 'Healthy only' },
              { id: 'issues', label: 'Degraded / Issues' },
            ] as const
          ).map((opt) => (
            <button
              key={opt.id}
              type="button"
              onClick={() => setStateFilter(opt.id)}
              className={`rounded-lg px-3 py-1.5 text-xs font-medium transition-colors ${
                stateFilter === opt.id
                  ? 'bg-sky-600 text-white'
                  : 'text-slate-600 hover:bg-slate-100 dark:text-slate-400 dark:hover:bg-slate-800'
              }`}
            >
              {opt.label}
            </button>
          ))}
        </div>
      </div>

      <div className="grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-3">
        {filtered.map((v) => {
          const freshPct =
            v.subscribed > 0
              ? Math.min(100, Math.round((v.books_fresh / v.subscribed) * 100))
              : 0;
          const qualityPct = Math.min(100, Math.max(0, v.quality * 100));

          return (
            <div
              key={v.venue}
              className={`rounded-xl border border-slate-200 border-l-4 bg-white p-4 shadow-sm dark:border-slate-800 dark:bg-slate-900/90 ${STATE_BORDER[v.state]}`}
            >
              <div className="flex items-start justify-between gap-2">
                <div>
                  <div className="flex items-center gap-2">
                    <h2 className="text-sm font-semibold text-slate-900 dark:text-slate-100">
                      {v.display_name}
                    </h2>
                    <span className="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[10px] uppercase text-slate-600 dark:bg-slate-800 dark:text-slate-400">
                      {v.asset_class}
                    </span>
                  </div>
                  <div className="font-mono text-xs text-slate-500">{v.venue}</div>
                </div>
                <VenueStateBadge state={v.state} />
              </div>

              {v.reason && (
                <div className="mt-3 rounded-lg border border-amber-500/30 bg-amber-500/10 px-2.5 py-1.5 text-xs text-amber-700 dark:text-amber-300">
                  {v.reason}
                </div>
              )}

              <div className="mt-4 grid grid-cols-3 gap-3 text-xs">
                <div>
                  <div className="text-slate-500">Latency</div>
                  <div className="mt-0.5 font-mono font-semibold tabular-nums">
                    {v.latency_ms.toFixed(1)} ms
                  </div>
                </div>
                <div>
                  <div className="text-slate-500">Msg Rate</div>
                  <div className="mt-0.5 font-mono font-semibold tabular-nums">
                    {v.msg_rate.toFixed(1)} /s
                  </div>
                </div>
                <div>
                  <div className="text-slate-500">Last Update</div>
                  <div className="mt-0.5 font-mono font-semibold tabular-nums">
                    {formatAge(v.last_update_ms, nowMs)}
                  </div>
                </div>
              </div>

              <div className="mt-4 space-y-2.5 text-xs">
                <div>
                  <div className="mb-1 flex justify-between text-slate-500">
                    <span>Feed Quality</span>
                    <span className="font-mono font-medium text-slate-800 dark:text-slate-200 tabular-nums">
                      {formatRatioPct(v.quality, 0)}
                    </span>
                  </div>
                  <div className="h-1.5 w-full overflow-hidden rounded-full bg-slate-100 dark:bg-slate-800">
                    <div
                      className={`h-full rounded-full ${
                        qualityPct >= 90
                          ? 'bg-emerald-500'
                          : qualityPct >= 75
                            ? 'bg-amber-500'
                            : 'bg-rose-500'
                      }`}
                      style={{ width: `${qualityPct}%` }}
                    />
                  </div>
                </div>

                <div>
                  <div className="mb-1 flex justify-between text-slate-500">
                    <span>Fresh Books / Subscribed</span>
                    <span className="font-mono font-medium text-slate-800 dark:text-slate-200 tabular-nums">
                      {v.books_fresh} / {v.subscribed}
                    </span>
                  </div>
                  <div className="h-1.5 w-full overflow-hidden rounded-full bg-slate-100 dark:bg-slate-800">
                    <div
                      className="h-full rounded-full bg-sky-500"
                      style={{ width: `${freshPct}%` }}
                    />
                  </div>
                </div>
              </div>

              <div className="mt-3 flex items-center justify-between border-t border-slate-100 pt-2.5 font-mono text-[11px] text-slate-500 dark:border-slate-800 tabular-nums">
                <span>{v.instruments} instruments</span>
                <span>{v.reconnects} reconnects</span>
              </div>
            </div>
          );
        })}
      </div>
    </div>
  );
}
