import { useMemo, useState, type FormEvent } from 'react';
import { useQuery } from '@tanstack/react-query';
import { BookOpen } from 'lucide-react';
import { apiClient } from '../api/client';
import {
  compareDecimals,
  decimalRatioBps,
  isPositiveDecimal,
  subDecimals,
} from '../lib/decimal';
import { formatDurationMs, formatMoney, formatPrice } from '../lib/format';
import { Pill } from '../components/Badge';
import { OrderBookModal } from '../components/OrderBookModal';

const PRESET_ASSETS = ['BTC', 'ETH', 'SOL', 'ARB', 'AVAX'];

export function PricesPage() {
  const [baseAsset, setBaseAsset] = useState('BTC');
  const [customAsset, setCustomAsset] = useState('');
  const [kind, setKind] = useState<'spot' | 'perp'>('spot');
  const [bookTarget, setBookTarget] = useState<{
    venue: string;
    symbol: string;
  } | null>(null);

  const pricesQuery = useQuery({
    queryKey: ['prices', baseAsset, kind],
    queryFn: () => apiClient.getPrices(baseAsset, kind),
    refetchInterval: 3000,
  });

  const matrix = pricesQuery.data;
  const rows = matrix?.rows ?? [];
  const ccy = matrix?.ccy ?? 'USD';

  const { bestBidVenue, bestBidPrice, bestAskVenue, bestAskPrice, rawSpread, rawSpreadBps } =
    useMemo(() => {
      let highBid: { venue: string; price: string } | null = null;
      let lowAsk: { venue: string; price: string } | null = null;

      for (const row of rows) {
        if (!row.fresh) continue;
        if (row.bid_ccy !== null) {
          if (!highBid || compareDecimals(row.bid_ccy, highBid.price) > 0) {
            highBid = { venue: row.venue, price: row.bid_ccy };
          }
        }
        if (row.ask_ccy !== null) {
          if (!lowAsk || compareDecimals(row.ask_ccy, lowAsk.price) < 0) {
            lowAsk = { venue: row.venue, price: row.ask_ccy };
          }
        }
      }

      let spread: string | null = null;
      let spreadBps: number | null = null;
      if (highBid && lowAsk) {
        spread = subDecimals(highBid.price, lowAsk.price);
        spreadBps = decimalRatioBps(spread, lowAsk.price);
      }

      return {
        bestBidVenue: highBid?.venue ?? null,
        bestBidPrice: highBid?.price ?? null,
        bestAskVenue: lowAsk?.venue ?? null,
        bestAskPrice: lowAsk?.price ?? null,
        rawSpread: spread,
        rawSpreadBps: spreadBps,
      };
    }, [rows]);

  const applyCustomAsset = (e: FormEvent) => {
    e.preventDefault();
    const cleaned = customAsset.trim().toUpperCase();
    if (cleaned) {
      setBaseAsset(cleaned);
    }
  };

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-xl font-bold tracking-tight">Cross-Venue Prices</h1>
          <p className="text-sm text-slate-500 dark:text-slate-400">
            Bid/ask comparison normalised into {ccy}; click any row to inspect book depth
          </p>
        </div>
      </div>

      <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-slate-200 bg-white p-3.5 shadow-sm dark:border-slate-800 dark:bg-slate-900/90">
        <div className="flex flex-wrap items-center gap-2">
          {PRESET_ASSETS.map((asset) => (
            <button
              key={asset}
              type="button"
              onClick={() => setBaseAsset(asset)}
              className={`rounded-lg px-3.5 py-1.5 font-mono text-xs font-semibold transition-colors ${
                baseAsset === asset
                  ? 'bg-slate-900 text-white dark:bg-slate-100 dark:text-slate-900'
                  : 'bg-slate-100 text-slate-700 hover:bg-slate-200 dark:bg-slate-800 dark:text-slate-300 dark:hover:bg-slate-700'
              }`}
            >
              {asset}
            </button>
          ))}
          <form onSubmit={applyCustomAsset} className="flex items-center gap-1.5">
            <input
              type="text"
              value={customAsset}
              onChange={(e) => setCustomAsset(e.target.value)}
              placeholder="Other (e.g. LINK)"
              className="w-32 rounded-lg border border-slate-200 bg-slate-50 px-2.5 py-1.5 font-mono text-xs uppercase dark:border-slate-700 dark:bg-slate-950"
            />
            <button
              type="submit"
              className="rounded-lg border border-slate-200 px-2.5 py-1.5 text-xs font-medium hover:bg-slate-100 dark:border-slate-700 dark:hover:bg-slate-800"
            >
              Go
            </button>
          </form>
        </div>

        <div className="inline-flex rounded-lg border border-slate-200 p-0.5 dark:border-slate-700">
          {(['spot', 'perp'] as const).map((k) => (
            <button
              key={k}
              type="button"
              onClick={() => setKind(k)}
              className={`rounded-md px-3 py-1 text-xs font-medium uppercase transition-colors ${
                kind === k
                  ? 'bg-sky-600 text-white'
                  : 'text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-100'
              }`}
            >
              {k}
            </button>
          ))}
        </div>
      </div>

      <div className="grid grid-cols-1 gap-4 md:grid-cols-3">
        <div className="rounded-xl border border-slate-200 bg-white p-4 shadow-sm dark:border-slate-800 dark:bg-slate-900/90">
          <div className="text-xs font-medium uppercase tracking-wider text-slate-500">
            Best Ask (Buy Cheapest)
          </div>
          <div className="mt-1.5 font-mono text-xl font-semibold text-sky-600 dark:text-sky-400 tabular-nums">
            {bestAskPrice ? formatPrice(bestAskPrice, ccy) : '—'}
          </div>
          <div className="mt-0.5 text-xs text-slate-500">
            Venue: <span className="font-mono font-medium">{bestAskVenue ?? '—'}</span>
          </div>
        </div>

        <div className="rounded-xl border border-slate-200 bg-white p-4 shadow-sm dark:border-slate-800 dark:bg-slate-900/90">
          <div className="text-xs font-medium uppercase tracking-wider text-slate-500">
            Best Bid (Sell Highest)
          </div>
          <div className="mt-1.5 font-mono text-xl font-semibold text-emerald-600 dark:text-emerald-400 tabular-nums">
            {bestBidPrice ? formatPrice(bestBidPrice, ccy) : '—'}
          </div>
          <div className="mt-0.5 text-xs text-slate-500">
            Venue: <span className="font-mono font-medium">{bestBidVenue ?? '—'}</span>
          </div>
        </div>

        <div className="rounded-xl border border-slate-200 bg-white p-4 shadow-sm dark:border-slate-800 dark:bg-slate-900/90">
          <div className="text-xs font-medium uppercase tracking-wider text-slate-500">
            Raw Cross-Venue Spread
          </div>
          <div
            className={`mt-1.5 font-mono text-xl font-semibold tabular-nums ${
              rawSpread && isPositiveDecimal(rawSpread)
                ? 'text-emerald-600 dark:text-emerald-400'
                : 'text-slate-600 dark:text-slate-300'
            }`}
          >
            {rawSpread ? formatMoney(rawSpread, ccy, { signed: true }) : '—'}
          </div>
          <div className="mt-0.5 font-mono text-xs text-slate-500 tabular-nums">
            {rawSpreadBps !== null
              ? `${rawSpreadBps >= 0 ? '+' : ''}${rawSpreadBps.toFixed(1)} bps before fees`
              : 'Requires at least 2 fresh venues'}
          </div>
        </div>
      </div>

      <div className="overflow-hidden rounded-xl border border-slate-200 bg-white shadow-sm dark:border-slate-800 dark:bg-slate-900/90">
        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead className="border-b border-slate-200 bg-slate-50 text-slate-500 dark:border-slate-800 dark:bg-slate-950/60 dark:text-slate-400">
              <tr>
                <th className="px-4 py-3 font-medium">Venue</th>
                <th className="px-4 py-3 font-medium">Symbol</th>
                <th className="px-4 py-3 font-medium">Quote</th>
                <th className="px-4 py-3 text-right font-medium">Native Bid</th>
                <th className="px-4 py-3 text-right font-medium">Native Ask</th>
                <th className="px-4 py-3 text-right font-medium">Bid ({ccy})</th>
                <th className="px-4 py-3 text-right font-medium">Ask ({ccy})</th>
                <th className="px-4 py-3 text-right font-medium">Age</th>
                <th className="px-4 py-3 font-medium">Freshness</th>
                <th className="px-4 py-3 text-right font-medium">Book</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-200 dark:divide-slate-800">
              {rows.map((row) => {
                const isBestBid =
                  row.fresh &&
                  row.venue === bestBidVenue &&
                  row.bid_ccy === bestBidPrice;
                const isBestAsk =
                  row.fresh &&
                  row.venue === bestAskVenue &&
                  row.ask_ccy === bestAskPrice;

                return (
                  <tr
                    key={`${row.venue}-${row.symbol}`}
                    onClick={() =>
                      setBookTarget({ venue: row.venue, symbol: row.symbol })
                    }
                    className={`cursor-pointer transition-colors hover:bg-slate-50 dark:hover:bg-slate-800/60 ${
                      !row.fresh ? 'opacity-60' : ''
                    }`}
                  >
                    <td className="px-4 py-3 font-medium text-slate-900 dark:text-slate-100">
                      {row.venue}
                    </td>
                    <td className="px-4 py-3 font-mono">{row.symbol}</td>
                    <td className="px-4 py-3 font-mono text-slate-500">
                      {row.quote}
                    </td>
                    <td className="px-4 py-3 text-right font-mono tabular-nums text-slate-500">
                      {formatPrice(row.bid)}
                    </td>
                    <td className="px-4 py-3 text-right font-mono tabular-nums text-slate-500">
                      {formatPrice(row.ask)}
                    </td>
                    <td
                      className={`px-4 py-3 text-right font-mono tabular-nums ${
                        isBestBid
                          ? 'bg-emerald-500/15 font-bold text-emerald-600 dark:text-emerald-400'
                          : 'font-medium'
                      }`}
                    >
                      {row.bid_ccy ? formatPrice(row.bid_ccy, ccy) : '—'}
                      {isBestBid && (
                        <span className="ml-1.5 rounded bg-emerald-500/20 px-1 py-0.5 text-[10px] uppercase">
                          Best
                        </span>
                      )}
                    </td>
                    <td
                      className={`px-4 py-3 text-right font-mono tabular-nums ${
                        isBestAsk
                          ? 'bg-sky-500/15 font-bold text-sky-600 dark:text-sky-400'
                          : 'font-medium'
                      }`}
                    >
                      {row.ask_ccy ? formatPrice(row.ask_ccy, ccy) : '—'}
                      {isBestAsk && (
                        <span className="ml-1.5 rounded bg-sky-500/20 px-1 py-0.5 text-[10px] uppercase">
                          Best
                        </span>
                      )}
                    </td>
                    <td className="px-4 py-3 text-right font-mono text-slate-500 tabular-nums">
                      {formatDurationMs(row.age_ms)}
                    </td>
                    <td className="px-4 py-3">
                      <Pill tone={row.fresh ? 'emerald' : 'amber'}>
                        {row.fresh ? 'Fresh' : 'Stale'}
                      </Pill>
                    </td>
                    <td className="px-4 py-3 text-right">
                      <span className="inline-flex items-center gap-1 text-sky-600 dark:text-sky-400">
                        <BookOpen className="h-3.5 w-3.5" />
                      </span>
                    </td>
                  </tr>
                );
              })}

              {!pricesQuery.isLoading && rows.length === 0 && (
                <tr>
                  <td
                    colSpan={10}
                    className="px-4 py-10 text-center text-sm text-slate-500"
                  >
                    No {kind} quotes found for {baseAsset}.
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </div>

      <OrderBookModal
        target={bookTarget}
        onClose={() => setBookTarget(null)}
      />
    </div>
  );
}
