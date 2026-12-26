import {
  Area,
  AreaChart,
  CartesianGrid,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts';
import type { PnlPoint } from '../api/types';
import { decimalToDisplayNumber } from '../lib/decimal';
import { formatDateTime, formatMoney, formatTimestamp } from '../lib/format';

interface ChartPoint {
  ts_ms: number;
  timeLabel: string;
  equityNum: number;
  equityRaw: string;
  realizedRaw: string;
}

interface CustomTooltipProps {
  active?: boolean;
  payload?: Array<{ payload?: ChartPoint }>;
  ccy: string;
}

function EquityTooltip({ active, payload, ccy }: CustomTooltipProps) {
  if (!active || !payload || payload.length === 0) return null;
  const point = payload[0]?.payload;
  if (!point) return null;

  return (
    <div className="rounded-lg border border-slate-200 bg-white/95 px-3 py-2 text-xs shadow-lg backdrop-blur dark:border-slate-700 dark:bg-slate-900/95">
      <div className="font-medium text-slate-500 dark:text-slate-400">
        {formatDateTime(point.ts_ms)}
      </div>
      <div className="mt-1 flex items-center justify-between gap-4">
        <span className="text-slate-600 dark:text-slate-300">Equity</span>
        <span className="font-mono font-semibold text-slate-900 dark:text-slate-100 tabular-nums">
          {formatMoney(point.equityRaw, ccy)}
        </span>
      </div>
      <div className="mt-0.5 flex items-center justify-between gap-4">
        <span className="text-slate-600 dark:text-slate-300">Realized PnL</span>
        <span className="font-mono font-medium text-emerald-600 dark:text-emerald-400 tabular-nums">
          {formatMoney(point.realizedRaw, ccy, { signed: true })}
        </span>
      </div>
    </div>
  );
}

export function EquityChart({
  points,
  ccy,
}: {
  points: PnlPoint[];
  ccy: string;
}) {
  if (points.length === 0) {
    return (
      <div className="flex h-64 items-center justify-center text-sm text-slate-500 dark:text-slate-400">
        No equity points recorded yet.
      </div>
    );
  }

  const data: ChartPoint[] = points.map((p) => ({
    ts_ms: p.ts_ms,
    timeLabel: formatTimestamp(p.ts_ms),
    equityNum: decimalToDisplayNumber(p.equity),
    equityRaw: p.equity,
    realizedRaw: p.realized,
  }));

  const values = data.map((d) => d.equityNum);
  const minVal = Math.min(...values);
  const maxVal = Math.max(...values);
  const pad = Math.max((maxVal - minVal) * 0.12, 10);

  return (
    <div className="h-64 w-full">
      <ResponsiveContainer width="100%" height="100%">
        <AreaChart
          data={data}
          margin={{ top: 8, right: 12, left: 4, bottom: 0 }}
        >
          <defs>
            <linearGradient id="arbiterEquityGrad" x1="0" y1="0" x2="0" y2="1">
              <stop offset="5%" stopColor="#10b981" stopOpacity={0.32} />
              <stop offset="95%" stopColor="#10b981" stopOpacity={0.0} />
            </linearGradient>
          </defs>
          <CartesianGrid
            strokeDasharray="3 3"
            stroke="currentColor"
            className="text-slate-200 dark:text-slate-800"
            vertical={false}
          />
          <XAxis
            dataKey="timeLabel"
            tick={{ fontSize: 11 }}
            stroke="currentColor"
            className="text-slate-400 dark:text-slate-500"
            minTickGap={36}
            tickLine={false}
            axisLine={false}
          />
          <YAxis
            domain={[minVal - pad, maxVal + pad]}
            tick={{ fontSize: 11 }}
            stroke="currentColor"
            className="text-slate-400 dark:text-slate-500"
            tickLine={false}
            axisLine={false}
            width={72}
            tickFormatter={(v: number) => {
              const prefix = ccy === 'USD' ? '$' : ccy === 'EUR' ? '€' : '';
              return `${prefix}${v.toLocaleString(undefined, { maximumFractionDigits: 0 })}`;
            }}
          />
          <Tooltip content={<EquityTooltip ccy={ccy} />} />
          <Area
            type="monotone"
            dataKey="equityNum"
            stroke="#10b981"
            strokeWidth={2}
            fill="url(#arbiterEquityGrad)"
            isAnimationActive={false}
          />
        </AreaChart>
      </ResponsiveContainer>
    </div>
  );
}
