import type { ReactNode } from 'react';

interface KpiCardProps {
  label: string;
  value: string;
  sublabel?: string;
  tone?: 'default' | 'positive' | 'negative' | 'warning';
  icon?: ReactNode;
}

const VALUE_TONE: Record<NonNullable<KpiCardProps['tone']>, string> = {
  default: 'text-slate-900 dark:text-slate-100',
  positive: 'text-emerald-600 dark:text-emerald-400',
  negative: 'text-rose-600 dark:text-rose-400',
  warning: 'text-amber-600 dark:text-amber-400',
};

export function KpiCard({
  label,
  value,
  sublabel,
  tone = 'default',
  icon,
}: KpiCardProps) {
  return (
    <div className="rounded-xl border border-slate-200 bg-white p-4 shadow-sm dark:border-slate-800 dark:bg-slate-900/90">
      <div className="flex items-center justify-between gap-2">
        <span className="text-xs font-medium uppercase tracking-wider text-slate-500 dark:text-slate-400">
          {label}
        </span>
        {icon && (
          <span className="text-slate-400 dark:text-slate-500">{icon}</span>
        )}
      </div>
      <div
        className={`mt-2 font-mono text-2xl font-semibold tracking-tight tabular-nums ${VALUE_TONE[tone]}`}
      >
        {value}
      </div>
      {sublabel && (
        <div className="mt-1 text-xs text-slate-500 dark:text-slate-400 tabular-nums">
          {sublabel}
        </div>
      )}
    </div>
  );
}
