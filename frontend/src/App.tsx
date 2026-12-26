import { BrowserRouter, Navigate, Route, Routes } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { Layout } from './components/Layout';
import { AlertsPage } from './pages/AlertsPage';
import { BalancesPage } from './pages/BalancesPage';
import { FundingPage } from './pages/FundingPage';
import { MappingsPage } from './pages/MappingsPage';
import { OpportunitiesPage } from './pages/OpportunitiesPage';
import { OverviewPage } from './pages/OverviewPage';
import { PricesPage } from './pages/PricesPage';
import { RiskPage } from './pages/RiskPage';
import { TradesPage } from './pages/TradesPage';
import { VenuesPage } from './pages/VenuesPage';

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      staleTime: 2000,
      retry: 1,
      refetchOnWindowFocus: false,
    },
  },
});

export function App() {
  return (
    <QueryClientProvider client={queryClient}>
      <BrowserRouter>
        <Layout>
          <Routes>
            <Route path="/" element={<OverviewPage />} />
            <Route path="/opportunities" element={<OpportunitiesPage />} />
            <Route path="/venues" element={<VenuesPage />} />
            <Route path="/prices" element={<PricesPage />} />
            <Route path="/trades" element={<TradesPage />} />
            <Route path="/balances" element={<BalancesPage />} />
            <Route path="/risk" element={<RiskPage />} />
            <Route path="/funding" element={<FundingPage />} />
            <Route path="/mappings" element={<MappingsPage />} />
            <Route path="/alerts" element={<AlertsPage />} />
            <Route path="*" element={<Navigate to="/" replace />} />
          </Routes>
        </Layout>
      </BrowserRouter>
    </QueryClientProvider>
  );
}
