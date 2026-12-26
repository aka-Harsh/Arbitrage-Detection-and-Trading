import { useEffect, useState } from 'react';
import { useQueryClient, type QueryKey } from '@tanstack/react-query';
import { IS_MOCK, type OpportunityFilterParams } from '../api/client';
import type {
  AlertItem,
  ExecutionReport,
  Opportunity,
  OpportunityDetailResponse,
  Overview,
  VenueHealth,
  VenueStatusEvent,
  WsMessage,
} from '../api/types';
import { mockStore } from '../mocks/store';

export type WsStatus =
  | 'connecting'
  | 'connected'
  | 'reconnecting'
  | 'disconnected'
  | 'mock';

function matchesOppFilter(
  opp: Opportunity,
  filter?: OpportunityFilterParams,
): boolean {
  if (!filter) return true;
  if (filter.status && opp.status !== filter.status) return false;
  if (filter.strategy && opp.strategy !== filter.strategy) return false;
  return true;
}

function upsertOpportunityList(
  existing: Opportunity[] | undefined,
  opp: Opportunity,
  filter?: OpportunityFilterParams,
): Opportunity[] | undefined {
  if (!existing) return existing;
  const limit = filter?.limit ?? 100;
  const without = existing.filter((item) => item.id !== opp.id);
  if (!matchesOppFilter(opp, filter)) {
    return without;
  }
  return [opp, ...without].slice(0, limit);
}

function patchQueryCaches(
  queryClient: ReturnType<typeof useQueryClient>,
  msg: WsMessage,
): void {
  switch (msg.type) {
    case 'overview': {
      queryClient.setQueryData<Overview>(['overview'], msg.data);
      break;
    }
    case 'opportunity': {
      const opp = msg.data;
      const queries = queryClient
        .getQueryCache()
        .findAll({ queryKey: ['opportunities'] });

      for (const query of queries) {
        const key = query.queryKey as [string, OpportunityFilterParams?];
        const filter = key[1];
        queryClient.setQueryData<Opportunity[]>(key as QueryKey, (prev) =>
          upsertOpportunityList(prev, opp, filter),
        );
      }

      queryClient.setQueryData<OpportunityDetailResponse>(
        ['opportunity', opp.id],
        (prev) => (prev ? { ...prev, opportunity: opp } : prev),
      );
      break;
    }
    case 'execution': {
      const exec = msg.data;
      const queries = queryClient
        .getQueryCache()
        .findAll({ queryKey: ['executions'] });

      for (const query of queries) {
        const key = query.queryKey as [string, number?];
        const limit = key[1] ?? 100;
        queryClient.setQueryData<ExecutionReport[]>(key as QueryKey, (prev) => {
          if (!prev) return prev;
          const without = prev.filter(
            (item) => item.opportunity_id !== exec.opportunity_id,
          );
          return [exec, ...without].slice(0, limit);
        });
      }

      queryClient.setQueryData<OpportunityDetailResponse>(
        ['opportunity', exec.opportunity_id],
        (prev) => (prev ? { ...prev, execution: exec } : prev),
      );

      void queryClient.invalidateQueries({ queryKey: ['balances'] });
      void queryClient.invalidateQueries({ queryKey: ['pnl'] });
      break;
    }
    case 'venue_status': {
      const evt: VenueStatusEvent = msg.data;
      queryClient.setQueryData<VenueHealth[]>(['venues'], (prev) => {
        if (!prev) return prev;
        return prev.map((v) =>
          v.venue === evt.venue
            ? {
                ...v,
                state: evt.state,
                reason: evt.reason,
                last_update_ms: evt.ts_ms,
              }
            : v,
        );
      });
      break;
    }
    case 'alert': {
      const alert: AlertItem = msg.data;
      const queries = queryClient
        .getQueryCache()
        .findAll({ queryKey: ['alerts'] });

      for (const query of queries) {
        const key = query.queryKey as [string, number?];
        const limit = key[1] ?? 100;
        queryClient.setQueryData<AlertItem[]>(key as QueryKey, (prev) => {
          if (!prev) return prev;
          return [alert, ...prev].slice(0, limit);
        });
      }
      break;
    }
  }
}

export function useArbiterWs(): {
  status: WsStatus;
  lastMessageMs: number | null;
} {
  const queryClient = useQueryClient();
  const [status, setStatus] = useState<WsStatus>(
    IS_MOCK ? 'mock' : 'connecting',
  );
  const [lastMessageMs, setLastMessageMs] = useState<number | null>(null);

  useEffect(() => {
    if (IS_MOCK) {
      setStatus('mock');
      const timer = window.setInterval(() => {
        const overview = mockStore.getOverview();
        patchQueryCaches(queryClient, { type: 'overview', data: overview });
        setLastMessageMs(Date.now());
      }, 2000);
      return () => window.clearInterval(timer);
    }

    let disposed = false;
    let socket: WebSocket | null = null;
    let reconnectTimer: number | null = null;
    let attempt = 0;

    const connect = () => {
      if (disposed) return;
      setStatus(attempt === 0 ? 'connecting' : 'reconnecting');

      const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
      const wsUrl = `${proto}//${window.location.host}/ws`;
      socket = new WebSocket(wsUrl);

      socket.onopen = () => {
        if (disposed) return;
        attempt = 0;
        setStatus('connected');
      };

      socket.onmessage = (event) => {
        if (disposed) return;
        try {
          const msg = JSON.parse(String(event.data)) as WsMessage;
          if (msg && typeof msg.type === 'string' && 'data' in msg) {
            patchQueryCaches(queryClient, msg);
            setLastMessageMs(Date.now());
          }
        } catch {
          // Ignore malformed frames
        }
      };

      socket.onclose = () => {
        if (disposed) return;
        setStatus('disconnected');
        const baseDelay = Math.min(15_000, 1000 * 2 ** Math.min(attempt, 4));
        const jitter = Math.floor(Math.random() * 400);
        attempt += 1;
        reconnectTimer = window.setTimeout(connect, baseDelay + jitter);
      };

      socket.onerror = () => {
        socket?.close();
      };
    };

    connect();

    return () => {
      disposed = true;
      if (reconnectTimer !== null) {
        window.clearTimeout(reconnectTimer);
      }
      socket?.close();
    };
  }, [queryClient]);

  return { status, lastMessageMs };
}
