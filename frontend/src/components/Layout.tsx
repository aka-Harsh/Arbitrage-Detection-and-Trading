import { useState, type ReactNode } from 'react';
import { NavLink } from 'react-router-dom';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  Activity,
  AlertTriangle,
  ArrowLeftRight,
  Bell,
  GitMerge,
  LayoutDashboard,
  Moon,
  Percent,
  RefreshCw,
  Server,
  ShieldAlert,
  ShieldCheck,
  Sun,
  Wallet,
  Zap,
} from 'lucide-react';
import { apiClient, IS_MOCK } from '../api/client';
import { useArbiterWs, type WsStatus } from '../hooks/useArbiterWs';
import { useTheme } from '../hooks/useTheme';
import { formatDurationMs } from '../lib/format';
import { ConfirmDialog } from './ConfirmDialog';

interface NavItem {
  to: string;
  label: string;
  icon: ReactNode;
  badge?: string | number;
}

const WS_INDICATOR: Record<
  WsStatus,
  { label: string; dotClass: string; textClass: string }
> = {
  connected: {
    label: 'WS Live',
    dotClass: 'bg-emerald-500',
    textClass: 'text-emerald-600 dark:text-emerald-400',
  },
  mock: {
    label: 'Mock Stream',
    dotClass: 'bg-sky-500 animate-pulse',
    textClass: 'text-sky-600 dark:text-sky-400',
  },
  connecting: {
    label: 'WS Connecting',
    dotClass: 'bg-amber-500 animate-pulse',
    textClass: 'text-amber-600 dark:text-amber-400',
  },
  reconnecting: {
    label: 'WS Reconnecting',
    dotClass: 'bg-amber-500 animate-pulse',
    textClass: 'text-amber-600 dark:text-amber-400',
  },
  disconnected: {
    label: 'WS Offline',
    dotClass: 'bg-rose-500',
    textClass: 'text-rose-600 dark:text-rose-400',
  },
};

export function Layout({ children }: { children: ReactNode }) {
  const queryClient = useQueryClient();
  const { theme, toggleTheme } = useTheme();
  const { status: wsStatus } = useArbiterWs();
  const [killConfirmOpen, setKillConfirmOpen] = useState(false);

  const healthQuery = useQuery({
    queryKey: ['health'],
    queryFn: () => apiClient.getHealth(),
    refetchInterval: 30_000,
  });

  const overviewQuery = useQuery({
    queryKey: ['overview'],
    queryFn: () => apiClient.getOverview(),
    refetchInterval: 10_000,
  });

  const mappingsPendingQuery = useQuery({
    queryKey: ['mappings', 'pending'],
    queryFn: () => apiClient.getMappings('pending'),
    refetchInterval: 30_000,
  });

  const alertsQuery = useQuery({
    queryKey: ['alerts', 50],
    queryFn: () => apiClient.getAlerts(50),
    refetchInterval: 15_000,
  });

  const killMutation = useMutation({
    mutationFn: (payload: { engaged: boolean; reason: string }) =>
      apiClient.setKillSwitch(payload),
    onSuccess: () => {
      setKillConfirmOpen(false);
      void queryClient.invalidateQueries({ queryKey: ['risk'] });
      void queryClient.invalidateQueries({ queryKey: ['overview'] });
      void queryClient.invalidateQueries({ queryKey: ['health'] });
      void queryClient.invalidateQueries({ queryKey: ['alerts'] });
    },
  });

  const killEngaged =
    overviewQuery.data?.kill_switch ?? healthQuery.data?.kill_switch ?? false;

  const pendingMappingsCount = mappingsPendingQuery.data?.length ?? 0;
  const criticalAlertCount =
    alertsQuery.data?.filter(
      (a) => a.severity === 'critical' || a.severity === 'error',
    ).length ?? 0;

  const navItems: NavItem[] = [
    {
      to: '/',
      label: 'Overview',
      icon: <LayoutDashboard className="h-4 w-4" />,
    },
    {
      to: '/opportunities',
      label: 'Opportunities',
      icon: <Zap className="h-4 w-4" />,
      badge: overviewQuery.data?.opportunities_active,
    },
    {
      to: '/venues',
      label: 'Venues',
      icon: <Server className="h-4 w-4" />,
      badge: overviewQuery.data
        ? `${overviewQuery.data.venues_healthy}/${overviewQuery.data.venues_total}`
        : undefined,
    },
    {
      to: '/prices',
      label: 'Prices',
      icon: <ArrowLeftRight className="h-4 w-4" />,
    },
    {
      to: '/trades',
      label: 'Trades',
      icon: <Activity className="h-4 w-4" />,
      badge: overviewQuery.data?.executions_today,
    },
    {
      to: '/balances',
      label: 'Balances',
      icon: <Wallet className="h-4 w-4" />,
    },
    {
      to: '/risk',
      label: 'Risk',
      icon: <ShieldAlert className="h-4 w-4" />,
    },
    {
      to: '/funding',
      label: 'Funding',
      icon: <Percent className="h-4 w-4" />,
    },
    {
      to: '/mappings',
      label: 'Mappings',
      icon: <GitMerge className="h-4 w-4" />,
      badge: pendingMappingsCount > 0 ? pendingMappingsCount : undefined,
    },
    {
      to: '/alerts',
      label: 'Alerts',
      icon: <Bell className="h-4 w-4" />,
      badge: criticalAlertCount > 0 ? criticalAlertCount : undefined,
    },
  ];

  const wsBadge = WS_INDICATOR[wsStatus];

  return (
    <div className="flex min-h-screen min-w-[1024px] bg-slate-50 text-slate-900 dark:bg-slate-950 dark:text-slate-100">
      <aside className="sticky top-0 flex h-screen w-56 shrink-0 flex-col border-r border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900/90">
        <div className="flex h-14 items-center justify-between border-b border-slate-200 px-4 dark:border-slate-800">
          <div className="flex items-center gap-2.5">
            <div className="flex h-7 w-7 items-center justify-center rounded-lg bg-emerald-500 text-slate-950 font-bold text-sm">
              A
            </div>
            <div>
              <div className="text-sm font-bold tracking-tight">ARBITER</div>
              <div className="text-[10px] font-medium uppercase tracking-widest text-slate-500">
                Paper Terminal
              </div>
            </div>
          </div>
          <span
            className={`rounded px-1.5 py-0.5 font-mono text-[10px] font-semibold uppercase ${
              IS_MOCK
                ? 'bg-sky-500/15 text-sky-600 dark:text-sky-400'
                : healthQuery.data?.mode === 'replay'
                  ? 'bg-indigo-500/15 text-indigo-600 dark:text-indigo-400'
                  : 'bg-emerald-500/15 text-emerald-600 dark:text-emerald-400'
            }`}
          >
            {IS_MOCK ? 'MOCK' : (healthQuery.data?.mode ?? 'LIVE')}
          </span>
        </div>

        <nav className="flex-1 space-y-1 overflow-y-auto px-2.5 py-3">
          {navItems.map((item) => (
            <NavLink
              key={item.to}
              to={item.to}
              end={item.to === '/'}
              className={({ isActive }) =>
                `flex items-center justify-between rounded-lg px-3 py-2 text-sm font-medium transition-colors ${
                  isActive
                    ? 'bg-slate-900 text-white dark:bg-slate-800 dark:text-slate-50'
                    : 'text-slate-600 hover:bg-slate-100 hover:text-slate-900 dark:text-slate-400 dark:hover:bg-slate-800/60 dark:hover:text-slate-100'
                }`
              }
            >
              <span className="flex items-center gap-2.5">
                {item.icon}
                <span>{item.label}</span>
              </span>
              {item.badge !== undefined && (
                <span className="rounded-md bg-slate-200/80 px-1.5 py-0.5 font-mono text-[11px] text-slate-700 tabular-nums dark:bg-slate-800 dark:text-slate-300">
                  {item.badge}
                </span>
              )}
            </NavLink>
          ))}
        </nav>

        <div className="border-t border-slate-200 p-3 text-xs dark:border-slate-800">
          <div className="flex items-center justify-between">
            <span className={`inline-flex items-center gap-1.5 font-medium ${wsBadge.textClass}`}>
              <span className={`h-2 w-2 rounded-full ${wsBadge.dotClass}`} />
              {wsBadge.label}
            </span>
            <span className="font-mono text-[11px] text-slate-500">
              v{healthQuery.data?.version ?? '0.1.0'}
            </span>
          </div>
          {healthQuery.data && (
            <div className="mt-1 font-mono text-[11px] text-slate-500 tabular-nums">
              Uptime {formatDurationMs(healthQuery.data.uptime_s * 1000)}
            </div>
          )}
        </div>
      </aside>

      <div className="flex min-w-0 flex-1 flex-col">
        {killEngaged && (
          <div className="flex items-center justify-between bg-rose-600 px-6 py-2 text-xs font-medium text-white">
            <div className="flex items-center gap-2">
              <AlertTriangle className="h-4 w-4 shrink-0" />
              <span>
                GLOBAL KILL SWITCH ENGAGED — All new executions are halted.
              </span>
            </div>
            <button
              type="button"
              onClick={() => setKillConfirmOpen(true)}
              className="rounded bg-white/20 px-2.5 py-1 font-semibold hover:bg-white/30"
            >
              Disengage
            </button>
          </div>
        )}

        <header className="sticky top-0 z-20 flex h-14 items-center justify-between border-b border-slate-200 bg-white/90 px-6 backdrop-blur dark:border-slate-800 dark:bg-slate-950/90">
          <div className="flex items-center gap-3 text-xs text-slate-500 dark:text-slate-400">
            <span className="font-medium text-slate-700 dark:text-slate-200">
              Base Currency: {overviewQuery.data?.ccy ?? 'USD'}
            </span>
            <span>·</span>
            <span>
              Venues Healthy:{' '}
              <span className="font-mono font-semibold text-slate-800 dark:text-slate-200">
                {overviewQuery.data?.venues_healthy ?? '—'}/
                {overviewQuery.data?.venues_total ?? '—'}
              </span>
            </span>
          </div>

          <div className="flex items-center gap-2.5">
            <button
              type="button"
              onClick={() => void queryClient.invalidateQueries()}
              className="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 px-2.5 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-800 dark:text-slate-300 dark:hover:bg-slate-800"
              title="Refresh all queries"
            >
              <RefreshCw className="h-3.5 w-3.5" />
              Refresh
            </button>

            <button
              type="button"
              onClick={toggleTheme}
              className="inline-flex items-center justify-center rounded-lg border border-slate-200 p-1.5 text-slate-700 hover:bg-slate-100 dark:border-slate-800 dark:text-slate-300 dark:hover:bg-slate-800"
              aria-label="Toggle color theme"
              title={theme === 'dark' ? 'Switch to light theme' : 'Switch to dark theme'}
            >
              {theme === 'dark' ? (
                <Sun className="h-4 w-4 text-amber-400" />
              ) : (
                <Moon className="h-4 w-4 text-slate-600" />
              )}
            </button>

            <button
              type="button"
              onClick={() => setKillConfirmOpen(true)}
              className={`inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-semibold shadow-sm transition-colors ${
                killEngaged
                  ? 'bg-emerald-600 text-white hover:bg-emerald-500'
                  : 'bg-rose-600 text-white hover:bg-rose-500'
              }`}
            >
              {killEngaged ? (
                <>
                  <ShieldCheck className="h-3.5 w-3.5" />
                  Resume Trading
                </>
              ) : (
                <>
                  <ShieldAlert className="h-3.5 w-3.5" />
                  Kill Switch
                </>
              )}
            </button>
          </div>
        </header>

        <main className="flex-1 p-6">{children}</main>
      </div>

      <ConfirmDialog
        open={killConfirmOpen}
        title={killEngaged ? 'Disengage Global Kill Switch' : 'Engage Global Kill Switch'}
        description={
          killEngaged
            ? 'Resuming will allow validated opportunities to execute under active risk limits.'
            : 'Engaging the global kill switch immediately halts all new simulated executions across every strategy and venue.'
        }
        confirmLabel={killEngaged ? 'Resume Trading' : 'Engage Kill Switch'}
        variant={killEngaged ? 'primary' : 'danger'}
        withReasonInput={!killEngaged}
        defaultReason="manual"
        loading={killMutation.isPending}
        onConfirm={(reason) =>
          killMutation.mutate({ engaged: !killEngaged, reason })
        }
        onCancel={() => setKillConfirmOpen(false)}
      />
    </div>
  );
}
