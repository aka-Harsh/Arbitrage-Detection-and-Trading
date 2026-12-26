import { useMemo, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { apiClient } from '../api/client';
import {
  compareDecimals,
  decimalRatioPct,
  isPositiveDecimal,
  sumDecimals,
} from '../lib/decimal';
import { formatMoney, formatQty } from '../lib/format';
import { KpiCard } from '../components/KpiCard';

export function BalancesPage() {
  const [venueFilter, setVenueFilter] = useState('all');
  const [assetSearch, setAssetSearch] = useState('');

  const balancesQuery = useQuery({
    queryKey: ['balances'],
    queryFn: () => apiClient.getBalances(),
    refetchInterval: 10_000,
  });

  const data = balancesQuery.data;
  const ccy = data?.ccy ?? 'USD';

  const venueEntries = useMemo(() => {
    if (!data) return [];
    const entries = Object.entries(data.venues).map(([venue, assets]) => {
      const assetRows = Object.entries(assets)
        .map(([asset, bal]) => ({ asset, ...bal }))
        .sort((a, b) => compareDecimals(b.value, a.value));
      const venueTotalValue = sumDecimals(assetRows.map((r) => r.value));
      return { venue, assetRows, venueTotalValue };
    });
    return entries.sort((a, b) =>
      compareDecimals(b.venueTotalValue, a.venueTotalValue),
    );
  }, [data]);

  const filteredVenues = useMemo(() => {
    const q = assetSearch.trim().toLowerCase();
    return venueEntries
      .filter((v) => venueFilter === 'all' || v.venue === venueFilter)
      .map((v) => ({
        ...v,
        assetRows: q
          ? v.assetRows.filter((r) => r.asset.toLowerCase().includes(q))
          : v.assetRows,
      }))
      .filter((v) => v.assetRows.length > 0);
  }, [venueEntries, venueFilter, assetSearch]);

  const totalAssets = useMemo(() => {
    return venueEntries.reduce((acc, v) => acc + v.assetRows.length, 0);
  }, [venueEntries]);

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-xl font-bold tracking-tight">Balances</h1>
          <p className="text-sm text-slate-500 dark:text-slate-400">
            Virtual inventory per venue and asset with reserved execution holds
          </p>
        </div>
      </div>

      <div className="grid grid-cols-1 gap-4 sm:grid-cols-3">
        <KpiCard
          label="Total Equity"
          value={data ? formatMoney(data.equity, ccy) : '—'}
          sublabel={`Reported in ${ccy}`}
        />
        <KpiCard
          label="Funded Venues"
          value={data ? String(venueEntries.length) : '—'}
        />
        <KpiCard
          label="Tracked Positions"
          value={data ? String(totalAssets) : '—'}
          sublabel="Venue × asset balances"
        />
      </div>

      <div className="flex flex-wrap items-center gap-3 rounded-xl border border-slate-200 bg-white p-3.5 shadow-sm dark:border-slate-800 dark:bg-slate-900/90">
        <select
          value={venueFilter}
          onChange={(e) => setVenueFilter(e.target.value)}
          aria-label="Filter by venue"
          className="rounded-lg border border-slate-200 bg-slate-50 px-3 py-1.5 text-sm dark:border-slate-700 dark:bg-slate-950"
        >
          <option value="all">All venues</option>
          {venueEntries.map((v) => (
            <option key={v.venue} value={v.venue}>
              {v.venue}
            </option>
          ))}
        </select>

        <input
          type="text"
          value={assetSearch}
          onChange={(e) => setAssetSearch(e.target.value)}
          placeholder="Filter by asset (BTC, USDT, USD...)"
          className="w-64 rounded-lg border border-slate-200 bg-slate-50 px-3 py-1.5 text-sm focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950"
        />
      </div>

      <div className="space-y-4">
        {filteredVenues.map(({ venue, assetRows, venueTotalValue }) => (
          <div
            key={venue}
            className="overflow-hidden rounded-xl border border-slate-200 bg-white shadow-sm dark:border-slate-800 dark:bg-slate-900/90"
          >
            <div className="flex items-center justify-between border-b border-slate-200 bg-slate-50 px-5 py-3 dark:border-slate-800 dark:bg-slate-950/60">
              <div className="flex items-center gap-2.5">
                <h2 className="text-sm font-semibold">{venue}</h2>
                <span className="rounded bg-slate-200/80 px-1.5 py-0.5 font-mono text-[11px] text-slate-600 dark:bg-slate-800 dark:text-slate-400">
                  {assetRows.length} assets
                </span>
              </div>
              <div className="font-mono text-sm font-semibold tabular-nums">
                {formatMoney(venueTotalValue, ccy)}
              </div>
            </div>

            <div className="overflow-x-auto">
              <table className="w-full text-left text-xs">
                <thead className="border-b border-slate-200 text-slate-500 dark:border-slate-800 dark:text-slate-400">
                  <tr>
                    <th className="px-5 py-2.5 font-medium">Asset</th>
                    <th className="px-5 py-2.5 text-right font-medium">Total</th>
                    <th className="px-5 py-2.5 text-right font-medium">Available</th>
                    <th className="px-5 py-2.5 text-right font-medium">Reserved</th>
                    <th className="px-5 py-2.5 font-medium">Reservation</th>
                    <th className="px-5 py-2.5 text-right font-medium">
                      Value ({ccy})
                    </th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-200 font-mono tabular-nums dark:divide-slate-800">
                  {assetRows.map((row) => {
                    const reservedPct = decimalRatioPct(row.reserved, row.total);
                    return (
                      <tr key={row.asset}>
                        <td className="px-5 py-2.5 font-semibold text-slate-900 dark:text-slate-100">
                          {row.asset}
                        </td>
                        <td className="px-5 py-2.5 text-right">
                          {formatQty(row.total)}
                        </td>
                        <td className="px-5 py-2.5 text-right text-emerald-600 dark:text-emerald-400">
                          {formatQty(row.available)}
                        </td>
                        <td
                          className={`px-5 py-2.5 text-right ${
                            isPositiveDecimal(row.reserved)
                              ? 'text-amber-600 dark:text-amber-400'
                              : 'text-slate-400'
                          }`}
                        >
                          {formatQty(row.reserved)}
                        </td>
                        <td className="px-5 py-2.5">
                          <div className="flex items-center gap-2">
                            <div className="h-1.5 w-24 overflow-hidden rounded-full bg-slate-100 dark:bg-slate-800">
                              <div
                                className="h-full bg-amber-500"
                                style={{ width: `${reservedPct}%` }}
                              />
                            </div>
                            <span className="text-[11px] text-slate-500">
                              {reservedPct.toFixed(0)}%
                            </span>
                          </div>
                        </td>
                        <td className="px-5 py-2.5 text-right font-semibold">
                          {formatMoney(row.value, ccy)}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          </div>
        ))}

        {!balancesQuery.isLoading && filteredVenues.length === 0 && (
          <div className="rounded-xl border border-dashed border-slate-200 p-10 text-center text-sm text-slate-500 dark:border-slate-800">
            No matching balances found.
          </div>
        )}
      </div>
    </div>
  );
}
