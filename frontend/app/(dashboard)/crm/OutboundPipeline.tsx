'use client';

// Kanban do funil "Prospecção Outbound" (Fase 1). O DndContext e a regra de
// soltar (modais de perda, follow-up e fechamento) ficam no FunilTab; aqui só
// as colunas, as áreas de soltar e os cards.

import { memo, useMemo } from 'react';
import { useDroppable } from '@dnd-kit/core';
import { SortableContext, useSortable, verticalListSortingStrategy } from '@dnd-kit/sortable';
import { CSS } from '@dnd-kit/utilities';
import { GripVertical, MessageSquare, Edit, Trash2, Target, Contact, RefreshCw, Plus } from 'lucide-react';
import { Badge } from '@/components/ui/Badge';
import { Skeleton } from '@/components/ui/Skeleton';
import { Sensitive } from '@/components/ui/Sensitive';
import {
  OUTBOUND_COLUMNS, OUTBOUND_DROP_STATUSES, OUTBOUND_STATUS_LABELS, OUTBOUND_STATUS_BADGE,
  channelLabel, cityUf, plural,
} from './outbound';

/** Campos que o card do kanban outbound usa. */
export interface OutboundCardProspect {
  id: number;
  company_name: string;
  status: string;
  segment?: string;
  city?: string;
  state?: string;
  outbound_channel?: string;
  opt_out_requested?: boolean;
}

export type OutboundLoadState = 'loading' | 'ready' | 'error';

interface OutboundPipelineProps<P extends OutboundCardProspect> {
  prospects: P[];
  /** Contagem exata por status (GET /prospects/pipeline/?funnel=outbound); null = usa a contagem local. */
  serverCounts: Record<string, number> | null;
  /** `count` da listagem; maior que `prospects.length` = lista truncada. */
  totalCount: number;
  loadState: OutboundLoadState;
  onRetry: () => void;
  /** Funil outbound sem nenhum lead (primeiro uso). */
  isFirstUse: boolean;
  hasFilters: boolean;
  onClearFilters: () => void;
  /** Rótulo de status fora das colunas (coluna "Outros status"). */
  otherStatusLabel: (status: string) => string;
  onOpen: (p: P) => void;
  onOpenCard: (p: P) => void;
  onChat: (p: P) => void;
  onEdit: (p: P) => void;
  onDelete: (p: P) => void;
  onNew: () => void;
}

const stop = (e: React.SyntheticEvent) => e.stopPropagation();

const iconBtn = 'p-1.5 rounded text-gray-400 dark:text-gray-500 transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-accent-gold/50';

// ─── Card ────────────────────────────────────────────────────────────────────

interface CardProps<P extends OutboundCardProspect> {
  prospect: P;
  statusBadge?: string;
  handlers: Pick<OutboundPipelineProps<P>, 'onOpen' | 'onOpenCard' | 'onChat' | 'onEdit' | 'onDelete'>;
}

function CardBody<P extends OutboundCardProspect>({ prospect, statusBadge, handlers, handle }: CardProps<P> & { handle?: React.ReactNode }) {
  const place = [prospect.segment, cityUf(prospect.city || '', prospect.state || '')].filter(Boolean).join(' · ');
  return (
    <div className="card card-hover p-3 relative cursor-pointer" onClick={() => handlers.onOpen(prospect)}>
      {handle}
      <button
        type="button"
        onClick={e => { stop(e); handlers.onOpen(prospect); }}
        className="block w-full text-left pr-6 text-sm font-semibold text-gray-900 dark:text-gray-100 break-words rounded-sm focus:outline-none focus-visible:ring-2 focus-visible:ring-accent-gold/50"
      >
        <Sensitive>{prospect.company_name}</Sensitive>
      </button>
      <p className="text-xs text-gray-500 dark:text-gray-400 mt-0.5 break-words">
        {place || <span className="italic">Segmento e cidade não informados</span>}
      </p>
      {(prospect.outbound_channel || prospect.opt_out_requested || statusBadge) && (
        <div className="flex flex-wrap items-center gap-1 mt-2">
          {statusBadge && <Badge variant="neutral">{statusBadge}</Badge>}
          {prospect.outbound_channel && (
            <Badge variant="info"><span className="sr-only">Canal do dia: </span>{channelLabel(prospect.outbound_channel)}</Badge>
          )}
          {prospect.opt_out_requested && (
            <Badge variant="error">Opt-out<span className="sr-only">: não contatar</span></Badge>
          )}
        </div>
      )}
      <div className="flex items-center justify-between mt-2">
        <button
          type="button"
          onClick={e => { stop(e); handlers.onOpenCard(prospect); }}
          className="inline-flex items-center gap-1 px-2 py-1 rounded-lg text-xs font-semibold text-accent-gold-dark dark:text-accent-gold-light border border-accent-gold/30 hover:bg-accent-gold/10 focus:outline-none focus-visible:ring-2 focus-visible:ring-accent-gold/50"
          aria-label={`Ver ficha de ${prospect.company_name}`}
        >
          <Contact className="w-3.5 h-3.5" aria-hidden="true" /> Ficha
        </button>
        <div className="flex items-center gap-0.5">
          <button type="button" onClick={e => { stop(e); handlers.onChat(prospect); }} className={`${iconBtn} hover:text-green-600`} aria-label="Mensagens">
            <MessageSquare className="w-3.5 h-3.5" />
          </button>
          <button type="button" onClick={e => { stop(e); handlers.onEdit(prospect); }} className={`${iconBtn} hover:text-accent-gold`} aria-label="Editar">
            <Edit className="w-3.5 h-3.5" />
          </button>
          <button type="button" onClick={e => { stop(e); handlers.onDelete(prospect); }} className={`${iconBtn} hover:text-red-600`} aria-label="Excluir">
            <Trash2 className="w-3.5 h-3.5" />
          </button>
        </div>
      </div>
    </div>
  );
}

function DraggableOutboundCardBase<P extends OutboundCardProspect>(props: CardProps<P>) {
  const { listeners, setNodeRef, transform, transition, isDragging } = useSortable({
    id: `prospect-${props.prospect.id}`,
    data: { prospect: props.prospect },
  });
  // Estilo de posição exigido pelo dnd-kit (valor calculado a cada quadro).
  const style = { transform: CSS.Transform.toString(transform), transition, opacity: isDragging ? 0.4 : 1 };
  // Arrastar é atalho de mouse/toque; a etapa também muda pelo "Editar" (WCAG 2.5.7).
  const handle = (
    <span
      {...listeners}
      onClick={stop}
      aria-hidden="true"
      title="Arrastar para outra etapa"
      className="absolute top-2 right-2 p-0.5 rounded text-gray-400 dark:text-gray-500 hover:text-gray-600 cursor-grab active:cursor-grabbing touch-none"
    >
      <GripVertical className="w-3.5 h-3.5" />
    </span>
  );
  return (
    <div ref={setNodeRef} style={style}>
      <CardBody {...props} handle={handle} />
    </div>
  );
}

// Até 500 cards: só re-renderiza o card cujo prospect ou handlers mudaram
// (o FunilTab passa handlers estáveis). O cast mantém o tipo genérico.
const DraggableOutboundCard = memo(DraggableOutboundCardBase) as typeof DraggableOutboundCardBase;
const ReadOnlyCard = memo(CardBody) as typeof CardBody;

// ─── Colunas ─────────────────────────────────────────────────────────────────

function DropArea({ id, className = '', children }: { id: string; className?: string; children: React.ReactNode }) {
  const { setNodeRef, isOver } = useDroppable({ id, data: { type: 'column' } });
  return (
    <div
      ref={setNodeRef}
      className={`flex flex-col gap-2 rounded-xl transition-colors duration-200 ${isOver ? 'ring-2 ring-accent-gold/40 bg-accent-gold/5' : ''} ${className}`}
    >
      {children}
    </div>
  );
}

function ColumnHeader({ status, label, count }: { status: string; label: string; count: number }) {
  return (
    <div className="flex items-center justify-between px-3 py-2.5 bg-white dark:bg-gray-800 rounded-xl border border-gray-100 dark:border-gray-700 shadow-card">
      <Badge variant={OUTBOUND_STATUS_BADGE[status] || 'neutral'} dot>{label}</Badge>
      <span className="text-xs text-gray-500 dark:text-gray-400 font-semibold tabular-nums">{count.toLocaleString('pt-BR')}</span>
    </div>
  );
}

function MissingNote({ missing }: { missing: number }) {
  if (missing <= 0) return null;
  return (
    <p className="text-[11px] text-gray-500 dark:text-gray-400 px-1">
      +{plural(missing, 'lead não carregado', 'leads não carregados')}
    </p>
  );
}

function EmptyColumn({ text, action }: { text: string; action?: React.ReactNode }) {
  return (
    <div className="border-2 border-dashed border-gray-200 dark:border-gray-700 rounded-xl p-5 text-center">
      <p className="text-xs text-gray-500 dark:text-gray-400 font-medium">{text}</p>
      {action}
    </div>
  );
}

// ─── Kanban ──────────────────────────────────────────────────────────────────

export default function OutboundPipeline<P extends OutboundCardProspect>(props: OutboundPipelineProps<P>) {
  const {
    prospects, serverCounts, totalCount, loadState, onRetry, isFirstUse, hasFilters, onClearFilters,
    otherStatusLabel, onNew,
  } = props;
  const { onOpen, onOpenCard, onChat, onEdit, onDelete } = props;
  const handlers = useMemo(
    () => ({ onOpen, onOpenCard, onChat, onEdit, onDelete }),
    [onOpen, onOpenCard, onChat, onEdit, onDelete],
  );

  if (loadState === 'loading' && prospects.length === 0) {
    return (
      <div className="flex gap-3 overflow-hidden pb-4" aria-busy="true">
        <p role="status" className="sr-only">Carregando o funil outbound…</p>
        {Array.from({ length: 5 }).map((_, i) => (
          <div key={i} className="w-60 shrink-0 space-y-2" aria-hidden="true">
            <Skeleton className="h-11 w-full rounded-xl" />
            <Skeleton className="h-24 w-full rounded-2xl" />
            <Skeleton className="h-24 w-full rounded-2xl" />
          </div>
        ))}
      </div>
    );
  }

  if (loadState === 'error' && prospects.length === 0) {
    return (
      <div role="alert" className="card p-8 text-center">
        <p className="text-sm font-medium text-gray-900 dark:text-gray-100">Não foi possível carregar os leads da prospecção outbound.</p>
        <p className="text-sm text-gray-600 dark:text-gray-400 mt-1">Confira a conexão e tente de novo.</p>
        <button
          type="button"
          onClick={onRetry}
          className="mt-4 inline-flex items-center gap-1.5 px-3 py-2 rounded-lg text-sm font-medium border border-gray-200 dark:border-gray-600 text-gray-700 dark:text-gray-200 hover:bg-gray-50 dark:hover:bg-gray-700 focus:outline-none focus-visible:ring-2 focus-visible:ring-accent-gold/50"
        >
          <RefreshCw className="w-4 h-4" aria-hidden="true" /> Tentar novamente
        </button>
      </div>
    );
  }

  if (prospects.length === 0) {
    return (
      <div className="card p-8 text-center">
        <div className="w-12 h-12 bg-gray-50 dark:bg-gray-700/50 rounded-2xl flex items-center justify-center mx-auto mb-3">
          <Target className="w-6 h-6 text-gray-400" aria-hidden="true" />
        </div>
        {hasFilters ? (
          <>
            <p className="text-sm font-medium text-gray-900 dark:text-gray-100">Nenhum lead outbound com esses filtros.</p>
            <button type="button" onClick={onClearFilters} className="mt-3 text-sm font-semibold text-accent-gold-dark dark:text-accent-gold-light hover:underline focus:outline-none focus-visible:ring-2 focus-visible:ring-accent-gold/50 rounded-sm">
              Limpar filtros
            </button>
          </>
        ) : (
          <>
            <p className="text-sm font-medium text-gray-900 dark:text-gray-100">
              {isFirstUse ? 'Ainda não há leads na prospecção outbound.' : 'Nenhum lead outbound encontrado.'}
            </p>
            <p className="text-sm text-gray-600 dark:text-gray-400 mt-1 max-w-md mx-auto">
              Os leads chegam pela importação do pipeline de prospecção (Receita Federal e LinkedIn) e entram na coluna Base. Também dá para cadastrar um à mão.
            </p>
            <button type="button" onClick={onNew} className="mt-3 inline-flex items-center gap-1 text-sm font-semibold text-accent-gold-dark dark:text-accent-gold-light hover:underline focus:outline-none focus-visible:ring-2 focus-visible:ring-accent-gold/50 rounded-sm">
              <Plus className="w-4 h-4" aria-hidden="true" /> Novo lead outbound
            </button>
          </>
        )}
      </div>
    );
  }

  const byStatus = (status: string) => prospects.filter(p => p.status === status);
  const countOf = (status: string, loaded: number) => serverCounts?.[status] ?? loaded;
  const others = prospects.filter(p => !OUTBOUND_DROP_STATUSES.includes(p.status));
  const truncated = totalCount > prospects.length;

  const cardsOf = (list: P[]) => (
    <SortableContext items={list.map(p => `prospect-${p.id}`)} strategy={verticalListSortingStrategy}>
      <div className="flex flex-col gap-2 min-h-[60px]">
        {list.map(p => <DraggableOutboundCard key={p.id} prospect={p} handlers={handlers} />)}
      </div>
    </SortableContext>
  );

  return (
    <div>
      {/* Falha ao atualizar (ex.: depois de trocar o filtro): os cards abaixo são os de antes */}
      {loadState === 'error' && (
        <div role="alert" className="mb-3 flex flex-wrap items-center gap-2 text-xs text-red-800 dark:text-red-300 bg-red-50 dark:bg-red-900/20 border border-red-200 dark:border-red-800/40 rounded-lg px-3 py-2">
          Não foi possível atualizar o funil com os filtros atuais; os cards abaixo podem estar desatualizados.
          <button type="button" onClick={onRetry} className="inline-flex items-center gap-1 font-semibold underline underline-offset-2 rounded-sm focus:outline-none focus-visible:ring-2 focus-visible:ring-accent-gold/50">
            <RefreshCw className="w-3 h-3" aria-hidden="true" /> Tentar novamente
          </button>
        </div>
      )}
      {truncated && (
        <p role="status" className="mb-3 text-xs text-amber-800 dark:text-amber-300 bg-amber-50 dark:bg-amber-900/20 border border-amber-200 dark:border-amber-800/40 rounded-lg px-3 py-2">
          Mostrando {prospects.length.toLocaleString('pt-BR')} de {plural(totalCount, 'lead', 'leads')}. Use os filtros de segmento, cidade ou canal para ver os demais. As contagens das colunas são do total.
        </p>
      )}
      {/* Barra de rolagem no topo (mesmo truque do kanban inbound, .kanban-scroll) */}
      <div className="overflow-x-auto pb-4 kanban-scroll" style={{ transform: 'rotateX(180deg)' }}>
        <div className="flex gap-3 min-w-max" style={{ transform: 'rotateX(180deg)' }}>
          {OUTBOUND_COLUMNS.map(col => {
            if (col.kind === 'won_lost') {
              const won = byStatus('won');
              const lost = byStatus('lost');
              const wonCount = countOf('won', won.length);
              const lostCount = countOf('lost', lost.length);
              return (
                <div key="won_lost" className="w-60 flex flex-col gap-2">
                  <div className="flex items-center justify-between px-3 py-2.5 bg-white dark:bg-gray-800 rounded-xl border border-gray-100 dark:border-gray-700 shadow-card">
                    <Badge variant="neutral" dot>Ganho / Perdido</Badge>
                    <span className="text-xs text-gray-500 dark:text-gray-400 font-semibold tabular-nums">{(wonCount + lostCount).toLocaleString('pt-BR')}</span>
                  </div>
                  {([['won', won, wonCount, 'success'], ['lost', lost, lostCount, 'neutral']] as const).map(([status, list, count, variant]) => (
                    <DropArea key={status} id={status} className="p-1.5 border border-gray-100 dark:border-gray-700 bg-gray-50/60 dark:bg-gray-800/40">
                      <div className="flex items-center justify-between px-1">
                        <Badge variant={variant}>{OUTBOUND_STATUS_LABELS[status]}</Badge>
                        <span className="text-xs text-gray-500 dark:text-gray-400 font-semibold tabular-nums">{count.toLocaleString('pt-BR')}</span>
                      </div>
                      <MissingNote missing={count - list.length} />
                      {list.length > 0
                        ? cardsOf(list)
                        : <EmptyColumn text={status === 'won' ? 'Solte aqui o lead ganho' : 'Solte aqui o lead perdido'} />}
                    </DropArea>
                  ))}
                </div>
              );
            }
            const list = byStatus(col.status);
            const count = countOf(col.status, list.length);
            return (
              <DropArea key={col.status} id={col.status} className="w-60">
                <ColumnHeader status={col.status} label={OUTBOUND_STATUS_LABELS[col.status]} count={count} />
                <MissingNote missing={count - list.length} />
                {list.length > 0 ? cardsOf(list) : (
                  <EmptyColumn
                    text="Nenhum lead nesta etapa"
                    action={col.status === 'outbound_base' ? (
                      <button type="button" onClick={onNew} className="text-xs text-accent-gold-dark dark:text-accent-gold-light font-semibold mt-2 hover:underline focus:outline-none focus-visible:ring-2 focus-visible:ring-accent-gold/50 rounded-sm">
                        + Adicionar lead
                      </button>
                    ) : undefined}
                  />
                )}
              </DropArea>
            );
          })}

          {/* Lead outbound com status sem coluna (ex.: veio do inbound): somente leitura */}
          {others.length > 0 && (
            <div className="w-60 flex flex-col gap-2 rounded-xl">
              <div className="flex items-center justify-between px-3 py-2.5 bg-gray-50 dark:bg-gray-800/60 rounded-xl border border-dashed border-gray-300 dark:border-gray-600">
                <Badge variant="neutral" dot>Outros status</Badge>
                <span className="text-xs text-gray-500 dark:text-gray-400 font-semibold tabular-nums">{others.length.toLocaleString('pt-BR')}</span>
              </div>
              <p className="text-[11px] text-gray-500 dark:text-gray-400 px-1 leading-tight">
                Somente leitura: mude a etapa pelo Editar.
              </p>
              <div className="flex flex-col gap-2">
                {others.map(p => (
                  <ReadOnlyCard key={p.id} prospect={p} statusBadge={otherStatusLabel(p.status)} handlers={handlers} />
                ))}
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
