import { useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { AlertTriangle, Check, X } from 'lucide-react';
import { apiClient } from '../api/client';
import type { MappingStatus } from '../api/types';
import { formatDateTime, formatRatioPct } from '../lib/format';
import { MappingStatusBadge } from '../components/Badge';

const TABS: Array<{ value: MappingStatus | ''; label: string }> = [
  { value: 'pending', label: 'Pending Review' },
  { value: 'approved', label: 'Approved' },
  { value: 'rejected', label: 'Rejected' },
  { value: '', label: 'All' },
];

export function MappingsPage() {
  const queryClient = useQueryClient();
  const [statusTab, setStatusTab] = useState<MappingStatus | ''>('pending');
  const [pendingId, setPendingId] = useState<string | null>(null);

  const mappingsQuery = useQuery({
    queryKey: ['mappings', statusTab],
    queryFn: () => apiClient.getMappings(statusTab),
    refetchInterval: 15_000,
  });

  const decisionMutation = useMutation({
    mutationFn: ({
      id,
      decision,
    }: {
      id: string;
      decision: 'approve' | 'reject';
    }) => {
      setPendingId(id);
      return apiClient.decideMapping(id, { decision });
    },
    onSettled: () => {
      setPendingId(null);
      void queryClient.invalidateQueries({ queryKey: ['mappings'] });
    },
  });

  const candidates = mappingsQuery.data ?? [];

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-xl font-bold tracking-tight">Mapping Review Queue</h1>
          <p className="text-sm text-slate-500 dark:text-slate-400">
            Audit cross-platform prediction &amp; sports resolution rules before permitting arbitrage
          </p>
        </div>

        <div className="inline-flex rounded-xl border border-slate-200 bg-white p-1 shadow-sm dark:border-slate-800 dark:bg-slate-900">
          {TABS.map((tab) => (
            <button
              key={tab.label}
              type="button"
              onClick={() => setStatusTab(tab.value)}
              className={`rounded-lg px-3 py-1.5 text-xs font-medium transition-colors ${
                statusTab === tab.value
                  ? 'bg-slate-900 text-white dark:bg-slate-100 dark:text-slate-900'
                  : 'text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-100'
              }`}
            >
              {tab.label}
            </button>
          ))}
        </div>
      </div>

      <div className="space-y-4">
        {candidates.map((cand) => {
          const isBusy = decisionMutation.isPending && pendingId === cand.id;
          return (
            <div
              key={cand.id}
              className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm dark:border-slate-800 dark:bg-slate-900/90"
            >
              <div className="flex flex-wrap items-start justify-between gap-4">
                <div>
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="font-mono text-sm font-semibold text-slate-900 dark:text-slate-100">
                      {cand.canonical_event}
                    </span>
                    <MappingStatusBadge status={cand.status} />
                    <span className="rounded bg-slate-100 px-2 py-0.5 font-mono text-xs text-slate-600 dark:bg-slate-800 dark:text-slate-300">
                      Confidence {formatRatioPct(cand.confidence, 0)}
                    </span>
                  </div>
                  <div className="mt-1 font-mono text-xs text-slate-500">
                    ID: {cand.id}
                  </div>
                </div>

                <div className="flex items-center gap-2">
                  <button
                    type="button"
                    disabled={isBusy || cand.status === 'rejected'}
                    onClick={() =>
                      decisionMutation.mutate({ id: cand.id, decision: 'reject' })
                    }
                    className="inline-flex items-center gap-1.5 rounded-lg border border-rose-500/40 bg-rose-500/10 px-3 py-1.5 text-xs font-semibold text-rose-600 hover:bg-rose-600 hover:text-white disabled:cursor-not-allowed disabled:opacity-40 dark:text-rose-400 dark:hover:text-white"
                  >
                    <X className="h-3.5 w-3.5" />
                    Reject
                  </button>
                  <button
                    type="button"
                    disabled={isBusy || cand.status === 'approved'}
                    onClick={() =>
                      decisionMutation.mutate({ id: cand.id, decision: 'approve' })
                    }
                    className="inline-flex items-center gap-1.5 rounded-lg bg-emerald-600 px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-emerald-500 disabled:cursor-not-allowed disabled:opacity-40"
                  >
                    <Check className="h-3.5 w-3.5" />
                    Approve
                  </button>
                </div>
              </div>

              {cand.warnings.length > 0 && (
                <div className="mt-3 space-y-1 rounded-lg border border-amber-500/30 bg-amber-500/10 px-3.5 py-2.5 text-xs text-amber-700 dark:text-amber-300">
                  {cand.warnings.map((w, idx) => (
                    <div key={idx} className="flex items-center gap-2">
                      <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
                      <span>{w}</span>
                    </div>
                  ))}
                </div>
              )}

              <div className="mt-4 grid grid-cols-1 gap-4 lg:grid-cols-2">
                {cand.legs.map((leg) => (
                  <div
                    key={leg.event_key}
                    className="rounded-lg border border-slate-200 bg-slate-50/70 p-4 dark:border-slate-800 dark:bg-slate-950/60"
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="rounded bg-sky-500/15 px-2 py-0.5 font-mono text-xs font-semibold text-sky-600 dark:text-sky-400">
                        {leg.venue}
                      </span>
                      <span className="font-mono text-[11px] text-slate-500">
                        Closes {formatDateTime(leg.close_ms)}
                      </span>
                    </div>
                    <h3 className="mt-2 text-sm font-semibold text-slate-900 dark:text-slate-100">
                      {leg.title}
                    </h3>
                    <div className="mt-1 font-mono text-[11px] text-slate-500">
                      {leg.event_key}
                    </div>
                    <div className="mt-2.5 flex flex-wrap gap-1.5">
                      {leg.outcomes.map((outcome) => (
                        <span
                          key={outcome}
                          className="rounded border border-slate-200 bg-white px-2 py-0.5 text-[11px] font-medium dark:border-slate-700 dark:bg-slate-900"
                        >
                          {outcome}
                        </span>
                      ))}
                    </div>
                    <p className="mt-3 text-xs leading-relaxed text-slate-600 dark:text-slate-300">
                      {leg.rules}
                    </p>
                  </div>
                ))}
              </div>
            </div>
          );
        })}

        {!mappingsQuery.isLoading && candidates.length === 0 && (
          <div className="rounded-xl border border-dashed border-slate-200 p-12 text-center text-sm text-slate-500 dark:border-slate-800">
            No mapping candidates in this queue.
          </div>
        )}
      </div>
    </div>
  );
}
