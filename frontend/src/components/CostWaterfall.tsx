import type { OpportunityCosts } from '../api/types';
import {
  absDecimal,
  addDecimals,
  compareDecimals,
  decimalRatioPct,
  isNegativeDecimal,
  isZeroDecimal,
  subDecimals,
} from '../lib/decimal';
import { formatMoney } from '../lib/format';

interface WaterfallStep {
  key: string;
  label: string;
  amount: string;
  runningStart: string;
  runningEnd: string;
  kind: 'gross' | 'cost' | 'net';
}

const COST_LABELS: Array<{ key: keyof OpportunityCosts; label: string }> = [
  { key: 'fees', label: 'Venue Fees' },
  { key: 'conversion', label: 'FX / Conversion' },
  { key: 'latency_penalty', label: 'Latency Penalty' },
  { key: 'transfer', label: 'Transfer / Gas' },
  { key: 'funding', label: 'Funding Cost' },
  { key: 'other', label: 'Other Costs' },
];

export function CostWaterfall({
  costs,
  netProfit,
  ccy,
}: {
  costs: OpportunityCosts;
  netProfit: string;
  ccy: string;
}) {
  const steps: WaterfallStep[] = [];
  let running = costs.gross;

  steps.push({
    key: 'gross',
    label: 'Gross Spread',
    amount: costs.gross,
    runningStart: '0',
    runningEnd: costs.gross,
    kind: 'gross',
  });

  for (const item of COST_LABELS) {
    const val = costs[item.key];
    if (isZeroDecimal(val)) {
      continue;
    }
    const nextRunning = subDecimals(running, val);
    steps.push({
      key: item.key,
      label: item.label,
      amount: val,
      runningStart: running,
      runningEnd: nextRunning,
      kind: 'cost',
    });
    running = nextRunning;
  }

  steps.push({
    key: 'net',
    label: 'Net Profit',
    amount: netProfit,
    runningStart: '0',
    runningEnd: netProfit,
    kind: 'net',
  });

  // Reference scale: max of gross and abs(net)
  const scaleRef =
    compareDecimals(absDecimal(costs.gross), absDecimal(netProfit)) >= 0
      ? absDecimal(costs.gross)
      : absDecimal(netProfit);
  const totalSpan = isZeroDecimal(scaleRef)
    ? '1'
    : addDecimals(scaleRef, '0');

  return (
    <div className="space-y-2.5">
      {steps.map((step) => {
        let leftPct = 0;
        let widthPct = 0;

        if (step.kind === 'gross') {
          leftPct = 0;
          widthPct = decimalRatioPct(step.amount, totalSpan);
        } else if (step.kind === 'net') {
          leftPct = 0;
          widthPct = decimalRatioPct(absDecimal(step.amount), totalSpan);
        } else {
          const low =
            compareDecimals(step.runningStart, step.runningEnd) < 0
              ? step.runningStart
              : step.runningEnd;
          const clampedLow = isNegativeDecimal(low) ? '0' : low;
          leftPct = decimalRatioPct(clampedLow, totalSpan);
          widthPct = decimalRatioPct(absDecimal(step.amount), totalSpan);
        }

        widthPct = Math.max(widthPct, 2);
        if (leftPct + widthPct > 100) {
          leftPct = Math.max(0, 100 - widthPct);
        }

        const netIsNeg = step.kind === 'net' && isNegativeDecimal(step.amount);

        const barColor =
          step.kind === 'gross'
            ? 'bg-sky-500'
            : step.kind === 'cost'
              ? 'bg-rose-500/80'
              : netIsNeg
                ? 'bg-rose-600'
                : 'bg-emerald-500';

        const amountText =
          step.kind === 'cost'
            ? `-${formatMoney(step.amount, ccy)}`
            : formatMoney(step.amount, ccy, { signed: step.kind === 'net' });

        return (
          <div key={step.key} className="grid grid-cols-12 items-center gap-3 text-xs">
            <div className="col-span-4 font-medium text-slate-600 dark:text-slate-300">
              {step.label}
            </div>
            <div className="col-span-5">
              <div className="relative h-4 w-full overflow-hidden rounded bg-slate-100 dark:bg-slate-800/80">
                <div
                  className={`absolute top-0.5 bottom-0.5 rounded-sm transition-all ${barColor}`}
                  style={{
                    left: `${leftPct}%`,
                    width: `${widthPct}%`,
                  }}
                />
              </div>
            </div>
            <div
              className={`col-span-3 text-right font-mono tabular-nums font-medium ${
                step.kind === 'cost'
                  ? 'text-rose-600 dark:text-rose-400'
                  : step.kind === 'net'
                    ? netIsNeg
                      ? 'text-rose-600 dark:text-rose-400 font-semibold'
                      : 'text-emerald-600 dark:text-emerald-400 font-semibold'
                    : 'text-slate-900 dark:text-slate-100'
              }`}
            >
              {amountText}
            </div>
          </div>
        );
      })}
    </div>
  );
}
