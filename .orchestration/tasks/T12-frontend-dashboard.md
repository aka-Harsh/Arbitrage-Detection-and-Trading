# T12: Dashboard frontend

**Worker:** Google Antigravity. **Branch:** `task/T12-frontend`.

## Goal
Build the operator dashboard in `frontend/` as a React 18 + TypeScript + Vite
app styled with Tailwind CSS. It talks to the backend described in
`docs/api.md`. Read `AGENTS.md`, `docs/api.md` and the dashboard section
(4.9) of `product.md` first.

### Stack
Vite, React 18, TypeScript (strict), Tailwind CSS, React Router,
TanStack Query for REST, a small typed WebSocket hook for `/ws`, Recharts for
charts, lucide-react for icons. No other UI frameworks.

### Pages
1. **Overview**: KPI tiles (equity, PnL today and total, active
   opportunities, executions today, win rate, venues healthy), equity chart,
   live opportunity feed (last 20), kill switch button with confirm dialog.
2. **Opportunities**: filterable table (strategy, status) with net profit,
   bps, venues, confidence, age; row opens a detail drawer with legs and the
   full cost breakdown as a waterfall from gross to net, plus the execution.
3. **Venues**: health board cards with state colour, latency, quality,
   message rate, fresh books / subscribed, last update.
4. **Prices**: pick a base asset (BTC, ETH, SOL...) and show the cross-venue
   bid/ask matrix in the report currency, highlighting best bid and best ask.
5. **Trades**: execution reports table with fills.
6. **Balances**: per venue and asset, total, available, reserved, value.
7. **Risk**: limits vs usage bars, breakers, kill switch.
8. **Funding**: funding board sorted by annualised rate.
9. **Mappings**: review queue with approve and reject buttons.
10. **Alerts**: list with severity badges.

### Behaviour
* All decimal strings are rendered with a formatting helper; never do money
  maths with JS floats beyond display.
* Live updates from `/ws` patch the TanStack Query cache.
* **Mock mode**: when `VITE_MOCK=1`, serve realistic fixture data from
  `src/mocks/` so the dashboard works without the backend.
* Dark theme by default with a light theme toggle, responsive down to 1024 px wide.
* Configure the Vite dev server to proxy `/api` and `/ws` to `http://127.0.0.1:8000`.

## Files you own
Everything under `frontend/` plus `.orchestration/reports/T12.md`.

## Done when
`npm install`, `npm run build` and `npm run lint` succeed with no TypeScript
errors, and `VITE_MOCK=1 npm run dev` shows every page with mock data.
Commit on your branch with Conventional Commit messages. Do not edit anything
outside `frontend/` except your report.
