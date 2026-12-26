import { useMemo, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { ArrowDownUp } from 'lucide-react';
import { apiClient } from '../api/client';
import { useNow } from '../hooks/useNow';
import {
  absDecimal,
  compareDecimals,
  isNegativeDecimal,
  subDecimals,
} from '../lib/decimal';
import {
  formatDurationMs,
  formatIntervalSeconds,
  formatPrice,
  formatSignedPctString,
} from '../lib/format';

type SortKey = 'annualised_pct' | 'rate' | 'next_funding_ms' | 'base' | 'venue';

export function FundingPage() {
  const nowMs = useNow(1000);
  const [baseFilter, setBaseFilter] = useState('ALL');
  const [sortKey, setSortKey] = useState<SortKey>('annualised_pct');
  const [sortDesc, setSortDesc] = useState(true);

  const fundingQuery = useQuery({
    queryKey: ['funding'],
    queryFn: () => apiClient.getFunding(),
    refetchInterval: 10_000,
  });

  const rows = fundingQuery.data ?? [];

  const bases = useMemo(() => {
    const unique = Array.from(new Set(rows.map((r) => r.base))).sort();
    return ['ALL', ...unique];
  }, [rows]);

  const sorted = useMemo(() => {
    const filtered =
      baseFilter === 'ALL'
        ? rows
        : rows.filter((r) => r.base === baseFilter);

    return [...filtered].sort((a, b) => {
      let cmp = 0;
      switch (sortKey) {
        case 'annualised_pct':
          cmp = compareDecimals(a.annualised_pct, b.annualised_pct);
          break;
        case 'rate':
          cmp = compareDecimals(a.rate, b.rate);
          break;
        case 'next_funding_ms':
          cmp = a.next_funding_ms - b.next_funding_ms;
          break;
        case 'base':
          cmp = a.base.localeCompare(b.base);
          break;
        case 'venue':
          cmp = a.venue.localeCompare(b.venue);
          break;
      }
      return sortDesc ? -cmp : cmp;
    });
  }, [rows, baseFilter, sortKey, sortDesc]);

  const spreadHighlights = useMemo(() => {
    const byBase: Record<
      string,
      { minRow: (typeof rows)[number]; maxRow: (typeof rows)[number] }
    > = {};
    for (const row of rows) {
      const existing = byBase[row.base];
      if (!existing) {
        byBase[row.base] = { minRow: row, maxRow: row };
      } else {
        if (compareDecimals(row.annualised_pct, existing.minRow.annualised_pct) < 0) {
          existing.minRow = row;
        }
        if (compareDecimals(row.annualised_pct, existing.maxRow.annualised_pct) > 0) {
          existing.maxRow = row;
        }
      }
    }

    return Object.entries(byBase)
      .filter(([, pair]) => pair.minRow.venue !== pair.maxRow.venue)
      .map(([base, pair]) => ({
        base,
        longVenue: pair.minRow.venue,
        shortVenue: pair.maxRow.venue,
        spreadPct: absDecimal(
          subDecimals(pair.maxRow.annualised_pct, pair.minRow.annualised_pct),
        ),
      }))
      .sort((a, b) => compareDecimals(b.spreadPct, a.spreadPct));
  }, [rows]);

  const toggleSort = (key: SortKey) => {
    if (sortKey === key) {
      setSortDesc((prev) => !prev);
    } else {
      setSortKey(key);
      setSortDesc(key === 'annualised_pct' || key === 'rate');
    }
  };

  return (
    <div className="space-y-5">
      <div>
        <h1 className="text-xl font-bold tracking-tight">Funding Rates</h1>
        <p className="text-sm text-slate-500 dark:text-slate-400">
          Perpetual funding rates across derivatives venues, normalised to annualised yield
        </p>
      </div>

      {spreadHighlights.length > 0 && (
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
          {spreadHighlights.slice(0, 4).map((item) => (
            <div
              key={item.base}
              className="rounded-xl border border-slate-200 bg-white p-3.5 shadow-sm dark:border-slate-800 dark:bg-slate-900/90"
            >
              <div className="flex items-center justify-between text-xs">
                <span className="font-mono font-bold">{item.base} Spread</span>
                <span className="font-mono font-semibold text-emerald-600 dark:text-emerald-400">
                  {formatSignedPctString(item.spreadPct)} APR
                </span>
              </div>
              <div className="mt-1 text-[11px] text-slate-500">
                Long <span className="font-mono">{item.longVenue}</span> / Short{' '}
                <span className="font-mono">{item.shortVenue}</span>
              </div>
            </div>
          ))}
        </div>
      )}

      <div className="flex flex-wrap items-center gap-2 rounded-xl border border-slate-200 bg-white p-3.5 shadow-sm dark:border-slate-800 dark:bg-slate-900/90">
        {bases.map((base) => (
          <button
            key={base}
            type="button"
            onClick={() => setBaseFilter(base)}
            className={`rounded-lg px-3 py-1 font-mono text-xs font-semibold transition-colors ${
              baseFilter === base
                ? 'bg-slate-900 text-white dark:bg-slate-100 dark:text-slate-900'
                : 'text-slate-600 hover:bg-slate-100 dark:text-slate-400 dark:hover:bg-slate-800'
            }`}
          >
            {base}
          </button>
        ))}
      </div>

      <div className="overflow-hidden rounded-xl border border-slate-200 bg-white shadow-sm dark:border-slate-800 dark:bg-slate-900/90">
        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead className="border-b border-slate-200 bg-slate-50 text-slate-500 dark:border-slate-800 dark:bg-slate-950/60 dark:text-slate-400">
              <tr>
                <th className="px-4 py-3 font-medium">
                  <button
                    type="button"
                    onClick={() => toggleSort('venue')}
                    className="inline-flex items-center gap-1 hover:text-slate-900 dark:hover:text-slate-100"
                  >
                    Venue <ArrowDownUp className="h-3 w-3" />
                  </button>
                </th>
                <th className="px-4 py-3 font-medium">Symbol</th>
                <th className="px-4 py-3 font-medium">
                  <button
                    type="button"
                    onClick={() => toggleSort('base')}
                    className="inline-flex items-center gap-1 hover:text-slate-900 dark:hover:text-slate-100"
                  >
                    Base <ArrowDownUp className="h-3 w-3" />
                  </button>
                </th>
                <th className="px-4 py-3 text-right font-medium">
                  <button
                    type="button"
                    onClick={() => toggleSort('rate')}
                    className="inline-flex items-center gap-1 hover:text-slate-900 dark:hover:text-slate-100"
                  >
                    Period Rate <ArrowDownUp className="h-3 w-3" />
                  </button>
                </th>
                <th className="px-4 py-3 text-right font-medium">Interval</th>
                <th className="px-4 py-3 text-right font-medium">
                  <button
                    type="button"
                    onClick={() => toggleSort('annualised_pct')}
                    className="inline-flex items-center gap-1 hover:text-slate-900 dark:hover:text-slate-100"
                  >
                    Annualised % <ArrowDownUp className="h-3 w-3" />
                  </button>
                </th>
                <th className="px-4 py-3 text-right font-medium">Mark Price</th>
                <th className="px-4 py-3 text-right font-medium">
                  <button
                    type="button"
                    onClick={() => toggleSort('next_funding_ms')}
                    className="inline-flex items-center gap-1 hover:text-slate-900 dark:hover:text-slate-100"
                  >
                    Next Funding <ArrowDownUp className="h-3 w-3" />
                  </button>
                </th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-200 dark:divide-slate-800">
              {sorted.map((row) => {
                const neg = isNegativeDecimal(row.annualised_pct);
                const untilMs = Math.max(0, row.next_funding_ms - nowMs);
                return (
                  <tr
                    key={`${row.venue}-${row.symbol}`}
                    className="hover:bg-slate-50 dark:hover:bg-slate-800/60"
                  >
                    <td className="px-4 py-3 font-medium">{row.venue}</td>
                    <td className="px-4 py-3 font-mono">{row.symbol}</td>
                    <td className="px-4 py-3 font-mono font-semibold">
                      {row.base}
                    </td>
                    <td
                      className={`px-4 py-3 text-right font-mono tabular-nums ${
                        neg
                          ? 'text-rose-600 dark:text-rose-400'
                          : 'text-emerald-600 dark:text-emerald-400'
                      }`}
                    >
                      {row.rate}
                    </td>
                    <td className="px-4 py-3 text-right font-mono text-slate-500">
                      {formatIntervalSeconds(row.interval_s)}
                    </td>
                    <td
                      className={`px-4 py-3 text-right font-mono font-semibold tabular-nums ${
                        neg
                          ? 'text-rose-600 dark:text-rose-400'
                          : 'text-emerald-600 dark:text-emerald-400'
                      }`}
                    >
                      {formatSignedPctString(row.annualised_pct)}
                    </td>
                    <td className="px-4 py-3 text-right font-mono tabular-nums">
                      {formatPrice(row.mark_price)}
                    </td>
                    <td className="px-4 py-3 text-right font-mono text-slate-500 tabular-nums">
                      {formatDurationMs(untilMs)}
                    </td>
                  </tr>
                );
              })}
              {!fundingQuery.isLoading && sorted.length === 0 && (
                <tr>
                  <td
                    colSpan={8}
                    className="px-4 py-10 text-center text-sm text-slate-500"
                  >
                    No funding rate rows available.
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
