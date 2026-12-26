import { useMemo, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Search } from 'lucide-react';
import { apiClient } from '../api/client';
import type { AlertSeverity } from '../api/types';
import { useNow } from '../hooks/useNow';
import { formatAge, formatDateTime } from '../lib/format';
import { SeverityBadge } from '../components/Badge';

const SEVERITIES: Array<{ value: '' | AlertSeverity; label: string }> = [
  { value: '', label: 'All' },
  { value: 'critical', label: 'Critical' },
  { value: 'error', label: 'Error' },
  { value: 'warning', label: 'Warning' },
  { value: 'info', label: 'Info' },
];

export function AlertsPage() {
  const nowMs = useNow(1000);
  const [severity, setSeverity] = useState<'' | AlertSeverity>('');
  const [search, setSearch] = useState('');

  const alertsQuery = useQuery({
    queryKey: ['alerts', 100],
    queryFn: () => apiClient.getAlerts(100),
    refetchInterval: 10_000,
  });

  const filtered = useMemo(() => {
    const items = alertsQuery.data ?? [];
    const q = search.trim().toLowerCase();
    return items.filter((a) => {
      if (severity && a.severity !== severity) return false;
      if (!q) return true;
      return (
        a.code.toLowerCase().includes(q) ||
        a.message.toLowerCase().includes(q) ||
        (a.venue?.toLowerCase().includes(q) ?? false)
      );
    });
  }, [alertsQuery.data, severity, search]);

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-xl font-bold tracking-tight">Alerts</h1>
          <p className="text-sm text-slate-500 dark:text-slate-400">
            System notifications for venue outages, circuit breakers, leg risks, and executions
          </p>
        </div>
        <span className="font-mono text-xs text-slate-500 tabular-nums">
          {filtered.length} alerts
        </span>
      </div>

      <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-slate-200 bg-white p-3.5 shadow-sm dark:border-slate-800 dark:bg-slate-900/90">
        <div className="flex items-center gap-1.5">
          {SEVERITIES.map((s) => (
            <button
              key={s.label}
              type="button"
              onClick={() => setSeverity(s.value)}
              className={`rounded-lg px-3 py-1.5 text-xs font-medium transition-colors ${
                severity === s.value
                  ? 'bg-slate-900 text-white dark:bg-slate-100 dark:text-slate-900'
                  : 'text-slate-600 hover:bg-slate-100 dark:text-slate-400 dark:hover:bg-slate-800'
              }`}
            >
              {s.label}
            </button>
          ))}
        </div>

        <div className="relative min-w-[240px]">
          <Search className="pointer-events-none absolute left-3 top-2.5 h-4 w-4 text-slate-400" />
          <input
            type="text"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder="Search code, venue, message..."
            className="w-full rounded-lg border border-slate-200 bg-slate-50 py-1.5 pl-9 pr-3 text-sm focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950"
          />
        </div>
      </div>

      <div className="space-y-2.5">
        {filtered.map((alert, idx) => {
          const hasContext = Object.keys(alert.context).length > 0;
          return (
            <div
              key={`${alert.ts_ms}-${alert.code}-${idx}`}
              className="rounded-xl border border-slate-200 bg-white p-4 shadow-sm dark:border-slate-800 dark:bg-slate-900/90"
            >
              <div className="flex flex-wrap items-start justify-between gap-3">
                <div className="space-y-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <SeverityBadge severity={alert.severity} />
                    <span className="font-mono text-xs font-semibold text-slate-700 dark:text-slate-200">
                      {alert.code}
                    </span>
                    {alert.venue && (
                      <span className="rounded bg-slate-100 px-2 py-0.5 font-mono text-[11px] text-slate-600 dark:bg-slate-800 dark:text-slate-300">
                        {alert.venue}
                      </span>
                    )}
                  </div>
                  <p className="text-sm text-slate-800 dark:text-slate-200">
                    {alert.message}
                  </p>
                </div>

                <div className="text-right font-mono text-xs text-slate-500 tabular-nums">
                  <div>{formatAge(alert.ts_ms, nowMs)} ago</div>
                  <div className="text-[11px]">{formatDateTime(alert.ts_ms)}</div>
                </div>
              </div>

              {hasContext && (
                <div className="mt-2.5 rounded-lg bg-slate-50 px-3 py-2 font-mono text-[11px] text-slate-600 dark:bg-slate-950/70 dark:text-slate-400">
                  {JSON.stringify(alert.context)}
                </div>
              )}
            </div>
          );
        })}

        {!alertsQuery.isLoading && filtered.length === 0 && (
          <div className="rounded-xl border border-dashed border-slate-200 p-12 text-center text-sm text-slate-500 dark:border-slate-800">
            No alerts match the current filter.
          </div>
        )}
      </div>
    </div>
  );
}
