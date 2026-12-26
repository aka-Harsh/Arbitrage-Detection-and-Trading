import { useEffect } from 'react';
import { useQuery } from '@tanstack/react-query';
import { X } from 'lucide-react';
import { apiClient } from '../api/client';
import { compareDecimals, decimalRatioPct } from '../lib/decimal';
import { formatDateTime, formatPrice, formatQty } from '../lib/format';

export function OrderBookModal({
  target,
  onClose,
}: {
  target: { venue: string; symbol: string } | null;
  onClose: () => void;
}) {
  useEffect(() => {
    if (!target) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [target, onClose]);

  const bookQuery = useQuery({
    queryKey: ['book', target?.venue, target?.symbol],
    queryFn: () => apiClient.getBook(target!.venue, target!.symbol),
    enabled: Boolean(target),
  });

  if (!target) return null;

  const book = bookQuery.data;
  const allSizes = [
    ...(book?.bids.map((b) => b[1]) ?? []),
    ...(book?.asks.map((a) => a[1]) ?? []),
  ];
  const maxSize =
    allSizes.length > 0
      ? allSizes.reduce((acc, s) => (compareDecimals(s, acc) > 0 ? s : acc), '0')
      : '1';

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/70 p-4 backdrop-blur-sm"
      role="dialog"
      aria-modal="true"
    >
      <div className="w-full max-w-2xl rounded-xl border border-slate-200 bg-white shadow-2xl dark:border-slate-800 dark:bg-slate-900">
        <div className="flex items-center justify-between border-b border-slate-200 px-5 py-3.5 dark:border-slate-800">
          <div>
            <h3 className="text-sm font-semibold text-slate-900 dark:text-slate-100">
              Order Book — <span className="font-mono">{target.venue}</span> /{' '}
              <span className="font-mono text-sky-500">{target.symbol}</span>
            </h3>
            {book && (
              <p className="mt-0.5 font-mono text-[11px] text-slate-500">
                seq {book.seq} · recv {formatDateTime(book.recv_ts_ms)}
              </p>
            )}
          </div>
          <button
            type="button"
            onClick={onClose}
            className="rounded-lg p-1 text-slate-400 hover:bg-slate-100 hover:text-slate-700 dark:hover:bg-slate-800 dark:hover:text-slate-200"
            aria-label="Close order book"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <div className="p-5">
          {bookQuery.isLoading && (
            <div className="py-10 text-center text-sm text-slate-500">
              Loading order book...
            </div>
          )}
          {bookQuery.isError && (
            <div className="rounded-lg border border-rose-500/30 bg-rose-500/10 p-3 text-xs text-rose-500">
              {bookQuery.error.message}
            </div>
          )}
          {book && (
            <div className="grid grid-cols-2 gap-4">
              <div>
                <div className="mb-2 flex justify-between text-[11px] font-semibold uppercase tracking-wider text-emerald-600 dark:text-emerald-400">
                  <span>Bid Size</span>
                  <span>Bid Price</span>
                </div>
                <div className="space-y-1">
                  {book.bids.length === 0 ? (
                    <div className="text-xs text-slate-500">No bids</div>
                  ) : (
                    book.bids.slice(0, 12).map(([price, size], idx) => {
                      const pct = decimalRatioPct(size, maxSize);
                      return (
                        <div
                          key={`${price}-${idx}`}
                          className="relative flex items-center justify-between overflow-hidden rounded px-2 py-1 font-mono text-xs tabular-nums"
                        >
                          <div
                            className="absolute inset-y-0 right-0 bg-emerald-500/15"
                            style={{ width: `${pct}%` }}
                          />
                          <span className="relative text-slate-600 dark:text-slate-300">
                            {formatQty(size)}
                          </span>
                          <span className="relative font-medium text-emerald-600 dark:text-emerald-400">
                            {formatPrice(price)}
                          </span>
                        </div>
                      );
                    })
                  )}
                </div>
              </div>

              <div>
                <div className="mb-2 flex justify-between text-[11px] font-semibold uppercase tracking-wider text-rose-600 dark:text-rose-400">
                  <span>Ask Price</span>
                  <span>Ask Size</span>
                </div>
                <div className="space-y-1">
                  {book.asks.length === 0 ? (
                    <div className="text-xs text-slate-500">No asks</div>
                  ) : (
                    book.asks.slice(0, 12).map(([price, size], idx) => {
                      const pct = decimalRatioPct(size, maxSize);
                      return (
                        <div
                          key={`${price}-${idx}`}
                          className="relative flex items-center justify-between overflow-hidden rounded px-2 py-1 font-mono text-xs tabular-nums"
                        >
                          <div
                            className="absolute inset-y-0 left-0 bg-rose-500/15"
                            style={{ width: `${pct}%` }}
                          />
                          <span className="relative font-medium text-rose-600 dark:text-rose-400">
                            {formatPrice(price)}
                          </span>
                          <span className="relative text-slate-600 dark:text-slate-300">
                            {formatQty(size)}
                          </span>
                        </div>
                      );
                    })
                  )}
                </div>
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
