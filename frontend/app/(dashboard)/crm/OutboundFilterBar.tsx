'use client';

// Filtros rápidos do funil outbound (Segmento, Cidade, Canal do dia) e o
// botão "Exportar CSV Discador". As opções vêm de GET /outbound-facets/
// (todo o funil, não só os 500 carregados); o filtro é aplicado no servidor.

import { useId } from 'react';
import { Download, RefreshCw } from 'lucide-react';
import { Button } from '@/components/ui/Button';
import {
  cityFilterOptions, hasOutboundFilters, plural,
  type OutboundFacets, type OutboundFilters,
} from './outbound';

export type FacetsState = 'loading' | 'ready' | 'error';

interface OutboundFilterBarProps {
  filters: OutboundFilters;
  onChange: (next: OutboundFilters) => void;
  facets: OutboundFacets | null;
  facetsState: FacetsState;
  onRetryFacets: () => void;
  /** Leads que batem com os filtros (count da listagem); null enquanto carrega. */
  resultCount: number | null;
  /** false para viewer/partner: o backend nega a exportação (LGPD). */
  canExport: boolean;
  exporting: boolean;
  onExport: () => void;
}

const selectCls =
  'input-field bg-white dark:bg-gray-800 py-2 text-sm disabled:opacity-60 disabled:cursor-not-allowed';

export default function OutboundFilterBar({
  filters, onChange, facets, facetsState, onRetryFacets, resultCount, canExport, exporting, onExport,
}: OutboundFilterBarProps) {
  const uid = useId();
  const disabled = facetsState !== 'ready';
  const loadingText = facetsState === 'loading' ? 'Carregando…' : 'Indisponível';
  const cities = facets ? cityFilterOptions(facets.cities) : [];

  // Valor do filtro que não está nas opções (ex.: veio do endereço) continua visível.
  const withCurrent = <T extends { value: string; label: string }>(opts: T[], current: string) =>
    current && !opts.some(o => o.value.toLowerCase() === current.toLowerCase())
      ? [...opts, { value: current, label: current } as T]
      : opts;

  const segmentOpts = withCurrent((facets?.segments ?? []).map(s => ({ value: s.value, label: `${s.value} (${s.count})` })), filters.segment);
  const cityOpts = withCurrent(cities.map(c => ({ value: c.value, label: `${c.label} (${c.count})` })), filters.city);
  const channelOpts = withCurrent((facets?.channels ?? []).map(c => ({ value: c.value, label: `${c.label} (${c.count})` })), filters.channel);

  const helpId = `${uid}-help`;

  return (
    <div className="card p-4 mb-6">
      <div className="flex flex-col lg:flex-row lg:items-end gap-3">
        <div className="grid grid-cols-1 sm:grid-cols-3 gap-3 flex-1">
          <div>
            <label htmlFor={`${uid}-segment`} className="block text-xs font-semibold text-gray-600 dark:text-gray-400 mb-1">Segmento</label>
            <select
              id={`${uid}-segment`}
              value={filters.segment}
              onChange={e => onChange({ ...filters, segment: e.target.value })}
              disabled={disabled && !filters.segment}
              className={selectCls}
            >
              <option value="">{disabled ? loadingText : 'Todos os segmentos'}</option>
              {segmentOpts.map(o => <option key={o.value} value={o.value}>{o.label}</option>)}
            </select>
          </div>
          <div>
            <label htmlFor={`${uid}-city`} className="block text-xs font-semibold text-gray-600 dark:text-gray-400 mb-1">Cidade</label>
            <select
              id={`${uid}-city`}
              value={filters.city}
              onChange={e => onChange({ ...filters, city: e.target.value })}
              disabled={disabled && !filters.city}
              className={selectCls}
            >
              <option value="">{disabled ? loadingText : 'Todas as cidades'}</option>
              {cityOpts.map(o => <option key={o.value} value={o.value}>{o.label}</option>)}
            </select>
          </div>
          <div>
            <label htmlFor={`${uid}-channel`} className="block text-xs font-semibold text-gray-600 dark:text-gray-400 mb-1">Canal do dia</label>
            <select
              id={`${uid}-channel`}
              value={filters.channel}
              onChange={e => onChange({ ...filters, channel: e.target.value })}
              disabled={disabled && !filters.channel}
              className={selectCls}
            >
              <option value="">{disabled ? loadingText : 'Todos os canais'}</option>
              {channelOpts.map(o => <option key={o.value} value={o.value}>{o.label}</option>)}
            </select>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-3 lg:justify-end">
          <p className="text-sm text-gray-600 dark:text-gray-400 tabular-nums" aria-live="polite">
            {resultCount == null ? 'Contando…' : plural(resultCount, 'lead', 'leads')}
          </p>
          {hasOutboundFilters(filters) && (
            <button
              type="button"
              onClick={() => onChange({ segment: '', city: '', channel: '' })}
              className="text-sm font-medium text-gray-600 dark:text-gray-300 hover:text-gray-900 dark:hover:text-white underline-offset-2 hover:underline rounded-sm focus:outline-none focus-visible:ring-2 focus-visible:ring-accent-gold/50"
            >
              Limpar filtros
            </button>
          )}
          {canExport && (
            <Button
              type="button"
              variant="secondary"
              size="md"
              onClick={onExport}
              loading={exporting}
              aria-describedby={helpId}
            >
              {!exporting && <Download className="w-4 h-4" aria-hidden="true" />}
              {exporting ? 'Gerando CSV…' : 'Exportar CSV Discador'}
            </Button>
          )}
        </div>
      </div>

      {facetsState === 'error' && (
        <p role="alert" className="mt-3 text-xs text-red-700 dark:text-red-300 flex flex-wrap items-center gap-2">
          Não foi possível carregar as opções dos filtros. O funil segue funcionando.
          <button type="button" onClick={onRetryFacets} className="inline-flex items-center gap-1 font-semibold underline underline-offset-2 rounded-sm focus:outline-none focus-visible:ring-2 focus-visible:ring-accent-gold/50">
            <RefreshCw className="w-3 h-3" aria-hidden="true" /> Tentar novamente
          </button>
        </p>
      )}
      {canExport && (
        <p id={helpId} className="mt-3 text-xs text-gray-500 dark:text-gray-400">
          O CSV do discador sai com os filtros acima, só com leads em etapas ativas, com telefone e sem opt-out. Sem canal escolhido, entram Telefone, Multicanal e sem canal.
        </p>
      )}
    </div>
  );
}
