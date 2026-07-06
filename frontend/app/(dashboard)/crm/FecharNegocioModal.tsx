'use client';

import { useCallback, useEffect, useMemo, useState } from 'react';
import { X, Lock, CheckCircle, AlertTriangle } from 'lucide-react';
import { useToast } from '@/components/ui/Toast';
import { Button } from '@/components/ui/Button';
import { Badge } from '@/components/ui/Badge';
import { Sensitive } from '@/components/ui/Sensitive';
import FocusTrap from '@/components/ui/FocusTrap';
import api, { ApiError } from '@/lib/api';
import { useCurrentUser } from '@/lib/useCurrentUser';
import {
  EMPTY_PAYMENT_PLAN,
  ONE_TIME_MODES,
  MODE_TO_METHOD,
  buildPaymentPlanPayload,
  formatBRL,
  mapLegacyMethodToMode,
  type CardInterestMode,
  type ExistingProposal,
  type OneTimeMode,
  type PaymentPlanData,
  type PlanType,
} from './ProposalFormModal';

// ─── Types ─────────────────────────────────────────────────────────

/**
 * Subconjunto mínimo que as listas (PropostasTab / FunilTab / rota /sales)
 * têm em mãos para abrir o modal. O detalhe completo (tabela/piso/plano)
 * é buscado pelo próprio modal em /sales/proposals/{id}/.
 */
export interface ClosableProposal {
  id: number;
  number?: string;
  title: string;
  customer_name?: string;
  prospect_company?: string;
  total_value: string;
  status: string;
  prospect?: number | null;
}

type FullProposal = ExistingProposal & { status?: string };

interface FecharNegocioModalProps {
  open: boolean;
  onClose: () => void;
  onSuccess: () => void;
  proposal: ClosableProposal | null;
}

// ─── Badge de % desconto (D7) ──────────────────────────────────────

/**
 * Badge do indicador Planejado × Realizado: `−12.5%` (warning) quando
 * fechou com desconto, `+3.0%` (success) quando fechou acima da tabela.
 * Renderiza null fora de `approved`/`converted` ou sem desconto calculado
 * (proposta legada / pré-fechamento).
 */
export function DiscountBadge({ status, discountPct }: {
  status: string;
  discountPct: string | null | undefined;
}) {
  if (!['approved', 'converted'].includes(status)) return null;
  if (discountPct === null || discountPct === undefined) return null;
  const pct = Number(discountPct);
  if (!isFinite(pct)) return null;
  const label = pct >= 0
    ? `−${pct.toFixed(1).replace('.', ',')}%`
    : `+${Math.abs(pct).toFixed(1).replace('.', ',')}%`;
  return (
    <Badge variant={pct >= 0 ? 'warning' : 'success'}>
      <Sensitive>{label}</Sensitive>
    </Badge>
  );
}

// ─── Modal ─────────────────────────────────────────────────────────

/**
 * Modal do REALIZADO (D3 — tela mínima): valor de tabela travado → valor
 * fechado + nota dentro/abaixo do piso ao vivo → forma final herdada da
 * planejada (editável; mensalidade readonly p/ operator — D2/R7).
 * Confirmar → POST /sales/proposals/{id}/approve/ com payload de fechamento
 * (§2.1 da arquitetura). Só Mensal e legadas aprovam sem payload.
 */
export default function FecharNegocioModal({
  open, onClose, onSuccess, proposal,
}: FecharNegocioModalProps) {
  const toast = useToast();
  const { user } = useCurrentUser();
  const isGestor = user?.role === 'manager' || user?.role === 'admin';

  const [loadingDetail, setLoadingDetail] = useState(false);
  const [full, setFull] = useState<FullProposal | null>(null);
  const [submitting, setSubmitting] = useState(false);

  // Estado do fechamento
  const [closedValue, setClosedValue] = useState('');
  const [planType, setPlanType] = useState<Extract<PlanType, 'one_time' | 'setup_plus_recurring'>>('one_time');
  const [paymentPlan, setPaymentPlan] = useState<PaymentPlanData>({ ...EMPTY_PAYMENT_PLAN });
  // Forma planejada (para o guard R7 e para o modo Só Mensal)
  const [plannedPlanType, setPlannedPlanType] = useState<PlanType>('one_time');

  // Carrega o detalhe completo (tabela/piso/plano) ao abrir
  useEffect(() => {
    if (!open || !proposal) return;
    setFull(null);
    setLoadingDetail(true);
    api.get<FullProposal>(`/sales/proposals/${proposal.id}/`)
      .then(detail => {
        setFull(detail);
        const plan = detail.payment_plan || {};
        const pType = (plan.plan_type as PlanType) || 'one_time';
        setPlannedPlanType(pType);
        setPlanType(pType === 'setup_plus_recurring' ? 'setup_plus_recurring' : 'one_time');
        const mode = (plan.one_time_mode as OneTimeMode)
          || mapLegacyMethodToMode(plan.one_time_method);
        setPaymentPlan({
          ...EMPTY_PAYMENT_PLAN,
          ...plan,
          one_time_amount: String(plan.one_time_amount ?? ''),
          recurring_amount: String(plan.recurring_amount ?? ''),
          one_time_mode: mode,
          one_time_entry_amount: String(plan.one_time_entry_amount ?? ''),
          split_start_pct: String(plan.split_start_pct ?? '50'),
          card_interest_mode: (plan.card_interest_mode as CardInterestMode)
            || (mode === 'cartao' ? 'sem' : ''),
          card_fee_pct: String(plan.card_fee_pct ?? ''),
        } as PaymentPlanData);
        // O planejado abre valendo tabela: o fechado default é o valor corrente.
        const current = plan.one_time_amount ?? detail.total_value;
        setClosedValue(current != null && Number(current) > 0 ? String(current) : '');
      })
      .catch(() => {
        toast.error('Erro ao carregar a proposta.');
        onClose();
      })
      .finally(() => setLoadingDetail(false));
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, proposal?.id]);

  // ── Derivados (piso/desconto ao vivo) ────────────────────────────
  const isRecurringOnly = plannedPlanType === 'recurring_only';
  const isLegacy = !!full && (full.table_value === null || full.table_value === undefined);
  const tableNum = full?.table_value != null ? Number(full.table_value) : null;
  const floorNum = full?.floor_value != null ? Number(full.floor_value) : null;
  const closedNum = Number(closedValue);
  const hasClosed = closedValue !== '' && isFinite(closedNum) && closedNum > 0;
  const belowFloor = floorNum !== null && hasClosed && closedNum < floorNum;
  // Mensalidade planejada travada p/ operator (D2/R7 — divergência é 403 no backend).
  const plannedHasRecurring =
    plannedPlanType === 'setup_plus_recurring' || plannedPlanType === 'recurring_only';
  const recurringLocked = plannedHasRecurring && !isGestor;
  const oneTimeMode = paymentPlan.one_time_mode ?? '';

  const liveDiscountPct = useMemo(() => {
    if (tableNum === null || tableNum <= 0 || !hasClosed) return null;
    return (1 - closedNum / tableNum) * 100;
  }, [tableNum, closedNum, hasClosed]);

  const handleModeChange = useCallback((mode: Exclude<OneTimeMode, ''>) => {
    setPaymentPlan(p => ({
      ...p,
      one_time_mode: mode,
      one_time_method: MODE_TO_METHOD[mode],
      one_time_installments:
        mode === 'avista' ? 1
        : mode === 'metade_entrega' ? 2
        : Math.max(1, p.one_time_installments || 1),
      final_on_delivery: mode === 'metade_entrega',
      card_interest_mode: mode === 'cartao' ? (p.card_interest_mode || 'sem') : '',
    }));
  }, []);

  // ── Submit ───────────────────────────────────────────────────────
  const handleSubmit = async () => {
    if (!proposal) return;

    let body: Record<string, unknown> | undefined;
    if (isRecurringOnly) {
      // Só Mensal: fechamento com closed_value é 400 no backend (§2.3-b) —
      // aprova sem payload (a mensalidade não tem desconto, D2).
      body = undefined;
    } else {
      if (!hasClosed) {
        toast.error('Informe o valor fechado (maior que zero)');
        return;
      }
      if (oneTimeMode === 'entrada_parcelas') {
        const entry = Number(paymentPlan.one_time_entry_amount || 0);
        if (!entry || entry <= 0) {
          toast.error('Informe o valor da entrada');
          return;
        }
        if (entry >= closedNum) {
          toast.error('Entrada deve ser menor que o valor fechado');
          return;
        }
      }
      if (oneTimeMode === 'metade_entrega') {
        const split = Number(paymentPlan.split_start_pct || 0);
        if (!(split > 0 && split <= 100)) {
          toast.error('Percentual do início deve estar entre 0 (exclusivo) e 100');
          return;
        }
      }
      if (oneTimeMode === 'cartao' && !paymentPlan.card_interest_mode) {
        toast.error('Informe se o cartão é com ou sem juros');
        return;
      }
      // §2.3-b (R2): one_time_amount da forma final SEMPRE espelha closed_value.
      body = {
        closed_value: closedValue,
        payment_plan: buildPaymentPlanPayload(planType, paymentPlan, closedValue),
      };
    }

    setSubmitting(true);
    try {
      await api.post(`/sales/proposals/${proposal.id}/approve/`, body);
      toast.success('Negócio fechado! Proposta aprovada.');
      onSuccess();
      onClose();
    } catch (err) {
      // 403 (piso / mensalidade — requer gestor) e 400 (payload) mostram a
      // mensagem do backend SEM fechar o modal (§4.3 da arquitetura).
      toast.error(err instanceof ApiError ? err.message : 'Erro ao fechar negócio.');
    } finally {
      setSubmitting(false);
    }
  };

  if (!open || !proposal) return null;

  return (
    <div
      className="fixed inset-0 bg-black/40 backdrop-blur-sm flex items-center justify-center z-50 p-4 animate-fade-in"
      onClick={onClose}
    >
      <FocusTrap onClose={onClose}>
        <div
          className="bg-white dark:bg-gray-800 rounded-2xl w-full max-w-lg max-h-[92vh] flex flex-col shadow-modal animate-modal-in"
          onClick={e => e.stopPropagation()}
        >
          {/* Header */}
          <div className="flex items-center justify-between px-6 py-4 border-b border-gray-100 dark:border-gray-700">
            <div>
              <h2 className="text-lg font-bold text-gray-900 dark:text-gray-100 flex items-center gap-2">
                <CheckCircle className="w-5 h-5 text-accent-gold" /> Fechar Negócio
              </h2>
              <p className="text-xs text-gray-500 dark:text-gray-400 mt-0.5">
                {proposal.number ? `${proposal.number} · ` : ''}
                <span className="font-medium text-gray-700 dark:text-gray-300">
                  <Sensitive>{proposal.title}</Sensitive>
                </span>
                {(proposal.customer_name || proposal.prospect_company) && (
                  <> — <Sensitive>{proposal.customer_name || proposal.prospect_company}</Sensitive></>
                )}
              </p>
            </div>
            <button
              onClick={onClose}
              className="p-1.5 hover:bg-gray-100 dark:hover:bg-gray-700 rounded-xl transition-colors"
              aria-label="Fechar"
            >
              <X className="w-4 h-4 text-gray-400 dark:text-gray-500" />
            </button>
          </div>

          {/* Body */}
          <div className="flex-1 overflow-y-auto px-6 py-5 space-y-5">
            {loadingDetail || !full ? (
              <p className="text-sm text-gray-400 py-8 text-center">Carregando proposta…</p>
            ) : (
              <>
                {/* ── PLANEJADO (travado) ─────────────────────────── */}
                <div className="p-3 bg-gray-50 dark:bg-gray-900/40 rounded-lg space-y-1.5">
                  <p className="text-xs font-semibold text-gray-700 dark:text-gray-300 uppercase tracking-wide flex items-center gap-1.5">
                    <Lock className="w-3 h-3" /> Planejado
                  </p>
                  {isLegacy ? (
                    <p className="text-xs text-amber-600 dark:text-amber-400">
                      Sem valor de tabela registrado (proposta legada) — o fechamento
                      segue sem validação de piso.
                    </p>
                  ) : isRecurringOnly ? (
                    <p className="text-xs text-gray-600 dark:text-gray-300">
                      Proposta <strong>Só Mensal</strong> — sem valor de tabela nem
                      desconto (a mensalidade não tem desconto).
                    </p>
                  ) : (
                    <>
                      <div className="flex justify-between text-sm">
                        <span className="text-gray-500 dark:text-gray-400">Valor de tabela</span>
                        <Sensitive className="tabular-nums font-semibold text-gray-900 dark:text-gray-100">
                          {formatBRL(full.table_value ?? 0)}
                        </Sensitive>
                      </div>
                      {floorNum !== null && (
                        <div className="flex justify-between text-xs text-gray-500 dark:text-gray-400">
                          <span>Piso autorizado (margem {Number(full.discount_margin_pct ?? 0).toFixed(0)}%)</span>
                          <Sensitive className="tabular-nums">{formatBRL(floorNum)}</Sensitive>
                        </div>
                      )}
                    </>
                  )}
                  {plannedHasRecurring && (
                    <div className="flex justify-between text-xs text-gray-500 dark:text-gray-400">
                      <span>Mensalidade planejada</span>
                      <Sensitive className="tabular-nums">
                        {formatBRL(paymentPlan.recurring_amount || 0)}/mês
                        {paymentPlan.recurring_duration_months
                          ? ` × ${paymentPlan.recurring_duration_months}` : ''}
                      </Sensitive>
                    </div>
                  )}
                </div>

                {/* ── REALIZADO ───────────────────────────────────── */}
                {isRecurringOnly ? (
                  <p className="text-sm text-gray-600 dark:text-gray-300">
                    Confirmar fecha o negócio com a mensalidade planejada de{' '}
                    <Sensitive className="font-semibold">
                      {formatBRL(paymentPlan.recurring_amount || 0)}
                    </Sensitive>{' '}
                    e aprova a proposta.
                  </p>
                ) : (
                  <>
                    <div>
                      <label className="label-input">
                        Valor fechado (R$) * {plannedPlanType === 'setup_plus_recurring' && (
                          <span className="font-normal text-gray-400">— do setup</span>
                        )}
                      </label>
                      <input
                        type="number"
                        step="0.01"
                        min="0"
                        value={closedValue}
                        onChange={e => setClosedValue(e.target.value)}
                        className="input-field text-lg font-semibold"
                        placeholder="0,00"
                        autoFocus
                      />
                      {/* Nota de piso ao vivo (D4) */}
                      {belowFloor && floorNum !== null && (
                        <p className="mt-1.5 text-xs text-amber-600 dark:text-amber-400 flex items-start gap-1.5">
                          <AlertTriangle className="w-3.5 h-3.5 mt-0.5 flex-shrink-0" />
                          <span>
                            Abaixo do piso autorizado (<Sensitive>{formatBRL(floorNum)}</Sensitive>)
                            — será exigido perfil de gestor.
                          </span>
                        </p>
                      )}
                      {!belowFloor && hasClosed && floorNum !== null && (
                        <p className="mt-1.5 text-xs text-emerald-600 dark:text-emerald-400">
                          Dentro do piso autorizado.
                        </p>
                      )}
                      {liveDiscountPct !== null && (
                        <p className="mt-1 text-xs text-gray-500 dark:text-gray-400">
                          {liveDiscountPct >= 0 ? 'Desconto' : 'Acima da tabela'}:{' '}
                          <Sensitive className="font-semibold">
                            {Math.abs(liveDiscountPct).toFixed(1).replace('.', ',')}%
                          </Sensitive>
                        </p>
                      )}
                    </div>

                    {/* ── Forma final (herda a planejada, editável) ── */}
                    <div className="border-t border-gray-100 dark:border-gray-700 pt-4 space-y-3">
                      <p className="text-sm font-semibold text-gray-900 dark:text-gray-100">
                        Forma final de pagamento
                      </p>

                      {/* Sem opção Só Mensal no fechamento (§2.3-b). Remover a
                          recorrência planejada (Setup+Mensal → Único) é
                          divergência R7/D2 — 403 no backend p/ operator, então
                          a opção fica travada aqui também. */}
                      <div className="grid grid-cols-2 gap-2">
                        {([
                          { key: 'one_time', label: 'Único' },
                          { key: 'setup_plus_recurring', label: 'Setup + Mensal' },
                        ] as const).map(opt => {
                          const active = planType === opt.key;
                          const locked = opt.key === 'one_time' && recurringLocked;
                          return (
                            <button
                              key={opt.key}
                              type="button"
                              disabled={locked}
                              onClick={() => setPlanType(opt.key)}
                              className={`px-3 py-2 rounded-lg border text-sm font-medium transition-colors ${
                                active
                                  ? 'bg-accent-gold text-white border-accent-gold'
                                  : locked
                                    ? 'bg-gray-50 dark:bg-gray-800 border-gray-200 dark:border-gray-700 text-gray-400 dark:text-gray-500 cursor-not-allowed'
                                    : 'bg-white dark:bg-gray-800 border-gray-200 dark:border-gray-700 text-gray-600 dark:text-gray-300 hover:bg-gray-50 dark:hover:bg-gray-700/50'
                              }`}
                            >
                              {locked && <Lock className="w-3 h-3 inline-block mr-1 -mt-0.5" />}
                              {opt.label}
                            </button>
                          );
                        })}
                      </div>
                      {recurringLocked && (
                        <p className="text-[11px] text-gray-400 dark:text-gray-500">
                          Remover a mensalidade planejada requer um gestor.
                        </p>
                      )}
                      {plannedHasRecurring && isGestor && planType === 'one_time' && (
                        <p className="text-xs text-amber-600 dark:text-amber-400 flex items-start gap-1.5">
                          <AlertTriangle className="w-3.5 h-3.5 mt-0.5 flex-shrink-0" />
                          <span>
                            Fechar como Único remove a mensalidade planejada
                            (<Sensitive>{formatBRL(paymentPlan.recurring_amount || 0)}</Sensitive>/mês)
                            — a alteração fica registrada no audit.
                          </span>
                        </p>
                      )}

                      {/* Modo de cobrança (D5) — reusa os modos do planejado */}
                      <div>
                        <label className="label-input">Modo de cobrança</label>
                        <div className="grid grid-cols-1 sm:grid-cols-2 gap-1.5">
                          {ONE_TIME_MODES.map(m => {
                            const active = oneTimeMode === m.key;
                            return (
                              <button
                                key={m.key}
                                type="button"
                                onClick={() => handleModeChange(m.key)}
                                className={`px-2.5 py-2 rounded-md text-xs font-medium text-left border transition-colors ${
                                  active
                                    ? 'bg-accent-gold/10 border-accent-gold/60 text-gray-900 dark:text-gray-100'
                                    : 'bg-white dark:bg-gray-800 border-gray-200 dark:border-gray-700 text-gray-600 dark:text-gray-300 hover:bg-gray-50 dark:hover:bg-gray-700/50'
                                }`}
                              >
                                {m.label}
                              </button>
                            );
                          })}
                        </div>
                      </div>

                      {/* Campos condicionais por modo */}
                      {oneTimeMode === 'metade_entrega' && (
                        <div>
                          <label className="label-input">% no início</label>
                          <input
                            type="number"
                            step="0.01"
                            min="1"
                            max="100"
                            value={paymentPlan.split_start_pct ?? '50'}
                            onChange={e => setPaymentPlan(p => ({ ...p, split_start_pct: e.target.value }))}
                            className="input-field w-32"
                          />
                          <p className="mt-1 text-[11px] text-gray-400 dark:text-gray-500">
                            A parcela final vence no gatilho da <strong>entrega</strong> do projeto.
                          </p>
                        </div>
                      )}

                      {oneTimeMode === 'entrada_parcelas' && (
                        <div className="grid grid-cols-2 gap-3">
                          <div>
                            <label className="label-input">Entrada (R$)</label>
                            <input
                              type="number"
                              step="0.01"
                              min="0"
                              value={paymentPlan.one_time_entry_amount ?? ''}
                              onChange={e => setPaymentPlan(p => ({ ...p, one_time_entry_amount: e.target.value }))}
                              className="input-field"
                              placeholder="0,00"
                            />
                          </div>
                          <div>
                            <label className="label-input">Parcelas restantes</label>
                            <select
                              value={paymentPlan.one_time_installments}
                              onChange={e => setPaymentPlan(p => ({ ...p, one_time_installments: Number(e.target.value) }))}
                              className="input-field bg-white dark:bg-gray-800"
                            >
                              {Array.from({ length: 12 }).map((_, i) => (
                                <option key={i + 1} value={i + 1}>{i + 1}x</option>
                              ))}
                            </select>
                          </div>
                        </div>
                      )}

                      {(oneTimeMode === 'boleto' || oneTimeMode === 'cartao') && (
                        <div className="grid grid-cols-2 gap-3">
                          <div>
                            <label className="label-input">Parcelas</label>
                            <select
                              value={paymentPlan.one_time_installments}
                              onChange={e => setPaymentPlan(p => ({ ...p, one_time_installments: Number(e.target.value) }))}
                              className="input-field bg-white dark:bg-gray-800"
                            >
                              {Array.from({ length: 12 }).map((_, i) => (
                                <option key={i + 1} value={i + 1}>{i + 1}x</option>
                              ))}
                            </select>
                          </div>
                          {oneTimeMode === 'cartao' && (
                            <>
                              <div>
                                <label className="label-input">Juros</label>
                                <select
                                  value={paymentPlan.card_interest_mode ?? ''}
                                  onChange={e => setPaymentPlan(p => ({
                                    ...p, card_interest_mode: e.target.value as CardInterestMode,
                                  }))}
                                  className="input-field bg-white dark:bg-gray-800"
                                >
                                  <option value="sem">Sem juros (taxa nossa)</option>
                                  <option value="com">Com juros (repassa ao cliente)</option>
                                </select>
                              </div>
                              <div>
                                <label className="label-input">Taxa da operadora (%)</label>
                                <input
                                  type="number"
                                  step="0.01"
                                  min="0"
                                  value={paymentPlan.card_fee_pct ?? ''}
                                  onChange={e => setPaymentPlan(p => ({ ...p, card_fee_pct: e.target.value }))}
                                  className="input-field"
                                  placeholder="Ex: 4.99"
                                />
                              </div>
                            </>
                          )}
                        </div>
                      )}

                      {/* Mensalidade (Setup+Mensal): readonly p/ operator — D2/R7 */}
                      {planType === 'setup_plus_recurring' && (
                        <div className="space-y-2 p-3 bg-blue-50/50 dark:bg-blue-900/20 rounded-lg">
                          <p className="text-xs font-semibold text-blue-700 dark:text-blue-300 uppercase tracking-wide">
                            Mensalidade
                          </p>
                          {recurringLocked ? (
                            <>
                              <div className="flex justify-between text-sm">
                                <span className="text-gray-500 dark:text-gray-400">Valor mensal</span>
                                <Sensitive className="tabular-nums font-semibold text-gray-900 dark:text-gray-100">
                                  {formatBRL(paymentPlan.recurring_amount || 0)}
                                </Sensitive>
                              </div>
                              <div className="flex justify-between text-xs text-gray-500 dark:text-gray-400">
                                <span>Duração</span>
                                <span>{paymentPlan.recurring_duration_months ?? '—'} meses</span>
                              </div>
                              <p className="text-[11px] text-blue-500 dark:text-blue-400">
                                A mensalidade não tem desconto — alteração no fechamento
                                requer um gestor.
                              </p>
                            </>
                          ) : (
                            <>
                              <div className="grid grid-cols-2 gap-3">
                                <div>
                                  <label className="label-input">Valor mensal (R$)</label>
                                  <input
                                    type="number"
                                    step="0.01"
                                    min="0"
                                    value={paymentPlan.recurring_amount}
                                    onChange={e => setPaymentPlan(p => ({ ...p, recurring_amount: e.target.value }))}
                                    className="input-field"
                                    placeholder="0,00"
                                  />
                                </div>
                                <div>
                                  <label className="label-input">Duração (meses)</label>
                                  <input
                                    type="number"
                                    min="1"
                                    max="120"
                                    value={paymentPlan.recurring_duration_months ?? ''}
                                    onChange={e => setPaymentPlan(p => ({
                                      ...p, recurring_duration_months: e.target.value ? Number(e.target.value) : null,
                                    }))}
                                    className="input-field"
                                  />
                                </div>
                              </div>
                              {plannedHasRecurring && isGestor && (
                                <p className="text-[11px] text-amber-600 dark:text-amber-400">
                                  Alterar a mensalidade planejada no fechamento fica
                                  registrado no log de auditoria.
                                </p>
                              )}
                            </>
                          )}
                        </div>
                      )}
                    </div>
                  </>
                )}
              </>
            )}
          </div>

          {/* Footer */}
          <div className="flex justify-end gap-2 px-6 py-4 border-t border-gray-100 dark:border-gray-700">
            <Button type="button" variant="secondary" onClick={onClose}>
              Cancelar
            </Button>
            <Button
              type="button"
              loading={submitting}
              disabled={loadingDetail || !full || (!isRecurringOnly && !hasClosed)}
              onClick={handleSubmit}
            >
              Confirmar Fechamento
            </Button>
          </div>
        </div>
      </FocusTrap>
    </div>
  );
}
