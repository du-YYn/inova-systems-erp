'use client';

import { useEffect, useMemo, useState, useCallback } from 'react';
import { X, Plus, Check, Package } from 'lucide-react';
import { useToast } from '@/components/ui/Toast';
import { Button } from '@/components/ui/Button';
import { Sensitive } from '@/components/ui/Sensitive';
import FocusTrap from '@/components/ui/FocusTrap';
import api, { ApiError } from '@/lib/api';
import { buildProposalDefaults } from '@/lib/proposalDefaults';
import { useCurrentUser } from '@/lib/useCurrentUser';

// ─── Types ─────────────────────────────────────────────────────────

export interface Service {
  id: number;
  code: string;
  name: string;
  description: string;
  default_recurrence: 'one_time' | 'monthly';
  is_active: boolean;
  display_order: number;
}

export interface ProposalServiceItem {
  id?: number;
  service: number;
  service_code?: string;
  service_name?: string;
  service_default_recurrence?: string;
}

export type PlanType = 'one_time' | 'recurring_only' | 'setup_plus_recurring';

/** Modos de cobrança do pagamento Único/Setup (D5). '' = legado. */
export type OneTimeMode =
  | ''
  | 'avista'
  | 'metade_entrega'
  | 'entrada_parcelas'
  | 'boleto'
  | 'cartao';

export type CardInterestMode = '' | 'sem' | 'com';

/** Item de "O que está incluso" (D6). */
export interface InclusionItem {
  name: string;
  status: 'incluso' | 'cliente_paga' | 'nao_tem';
}

export interface PaymentPlanData {
  plan_type: PlanType;
  one_time_amount: string;
  one_time_method: '' | 'pix' | 'credit_card' | 'boleto';
  one_time_installments: number;
  one_time_first_due: string;
  one_time_notes: string;
  // Planejado×Realizado (D5) — opcionais para não quebrar consumidores existentes
  one_time_mode?: OneTimeMode;
  one_time_entry_amount?: string;
  split_start_pct?: string;
  final_on_delivery?: boolean;
  card_interest_mode?: CardInterestMode;
  card_fee_pct?: string;
  recurring_amount: string;
  recurring_method: '' | 'pix' | 'credit_card' | 'boleto' | 'transfer';
  recurring_day_of_month: number | null;
  recurring_duration_months: number | null;
  recurring_first_due: string;
  recurring_notes: string;
}

export interface ExistingProposal {
  id: number;
  number?: string;
  title: string;
  customer_name?: string;
  prospect_company?: string;
  proposal_type: string;
  billing_type: string;
  total_value: string;
  valid_until: string | null;
  notes: string;
  services?: ProposalServiceItem[];
  // Planejado×Realizado — presentes só em backends pós-Parte 1
  table_value?: string | null;
  discount_margin_pct?: string;
  inclusions?: InclusionItem[];
  closed_value_at?: string | null;   // read-only
  floor_value?: string | null;       // read-only, derivado
  discount_pct?: string | null;      // read-only, derivado (null pré-fechamento)
  payment_plan?: {
    plan_type?: string;
    one_time_amount?: string | number;
    one_time_method?: string;
    one_time_installments?: number;
    one_time_first_due?: string | null;
    one_time_notes?: string;
    one_time_mode?: string;
    one_time_entry_amount?: string | number;
    split_start_pct?: string | number;
    final_on_delivery?: boolean;
    card_interest_mode?: string;
    card_fee_pct?: string | number;
    recurring_amount?: string | number;
    recurring_method?: string;
    recurring_day_of_month?: number | null;
    recurring_duration_months?: number | null;
    recurring_first_due?: string | null;
    recurring_notes?: string;
  } | null;
}

export interface ProspectOption {
  id: number;
  company_name: string;
  contact_name: string;
  service_interest: string[];
  estimated_value?: number;
  proposal_value?: number | null;
  description?: string;
  meeting_transcript?: string;
  usage_type?: string;
}

interface ProposalFormModalProps {
  open: boolean;
  onClose: () => void;
  onSuccess: () => void;
  editingProposal?: ExistingProposal | null;
  presetProspect?: ProspectOption | null;
  prospects?: ProspectOption[];
}

// ─── Helpers ───────────────────────────────────────────────────────

export const EMPTY_PAYMENT_PLAN: PaymentPlanData = {
  plan_type: 'one_time',
  one_time_amount: '',
  one_time_method: '',
  one_time_installments: 1,
  one_time_first_due: '',
  one_time_notes: '',
  one_time_mode: '',
  one_time_entry_amount: '',
  split_start_pct: '50',
  final_on_delivery: false,
  card_interest_mode: '',
  card_fee_pct: '',
  recurring_amount: '',
  recurring_method: 'pix',
  recurring_day_of_month: 10,
  recurring_duration_months: 12,
  recurring_first_due: '',
  recurring_notes: '',
};

/** Lista padrão do "O que está incluso" (D6) — proposta nova. */
const DEFAULT_INCLUSIONS: InclusionItem[] = [
  { name: 'Servidor', status: 'incluso' },
  { name: 'Domínio', status: 'incluso' },
  { name: 'Suporte', status: 'incluso' },
  { name: 'Treinamento', status: 'incluso' },
];

const INCLUSION_STATUS_OPTIONS: {
  key: InclusionItem['status'];
  label: string;
  activeClass: string;
}[] = [
  {
    key: 'incluso',
    label: 'Incluso',
    activeClass: 'bg-emerald-100 dark:bg-emerald-900/40 text-emerald-700 dark:text-emerald-300 border-emerald-300 dark:border-emerald-700',
  },
  {
    key: 'cliente_paga',
    label: 'Cliente paga',
    activeClass: 'bg-amber-100 dark:bg-amber-900/40 text-amber-700 dark:text-amber-300 border-amber-300 dark:border-amber-700',
  },
  {
    key: 'nao_tem',
    label: 'Não tem',
    activeClass: 'bg-gray-200 dark:bg-gray-700 text-gray-600 dark:text-gray-300 border-gray-300 dark:border-gray-600',
  },
];

export const ONE_TIME_MODES: { key: Exclude<OneTimeMode, ''>; label: string }[] = [
  { key: 'avista', label: 'À vista (PIX)' },
  { key: 'metade_entrega', label: '50% início + 50% na entrega' },
  { key: 'entrada_parcelas', label: 'Entrada + parcelas' },
  { key: 'boleto', label: 'Boleto (até 12×)' },
  { key: 'cartao', label: 'Cartão de crédito' },
];

export const MODE_LABELS: Record<Exclude<OneTimeMode, ''>, string> = {
  avista: 'À vista (PIX)',
  metade_entrega: '50% no início + 50% na entrega',
  entrada_parcelas: 'Entrada + parcelas',
  boleto: 'Boleto parcelado',
  cartao: 'Cartão de crédito',
};

/** Coerência modo → método (contrato da arquitetura §1.2). */
export const MODE_TO_METHOD: Record<Exclude<OneTimeMode, ''>, PaymentPlanData['one_time_method']> = {
  avista: 'pix',
  metade_entrega: 'pix',
  entrada_parcelas: 'pix',
  boleto: 'boleto',
  cartao: 'credit_card',
};

/** Proposta legada sem one_time_mode: deriva o modo do método existente. */
export const mapLegacyMethodToMode = (method?: string): OneTimeMode => {
  if (method === 'pix') return 'avista';
  if (method === 'boleto') return 'boleto';
  if (method === 'credit_card') return 'cartao';
  return '';
};

const DURATION_PRESETS = [3, 6, 9, 12];

const slugify = (text: string) =>
  text
    .toLowerCase()
    .normalize('NFD')
    .replace(/[̀-ͯ]/g, '')
    .replace(/[^a-z0-9]+/g, '_')
    .replace(/^_+|_+$/g, '')
    .slice(0, 50);

export const formatBRL = (value: string | number) =>
  new Intl.NumberFormat('pt-BR', {
    style: 'currency', currency: 'BRL',
  }).format(Number(value || 0));

// ─── Main component ────────────────────────────────────────────────

export default function ProposalFormModal({
  open, onClose, onSuccess, editingProposal, presetProspect, prospects = [],
}: ProposalFormModalProps) {
  const toast = useToast();
  const [saving, setSaving] = useState(false);
  const [services, setServices] = useState<Service[]>([]);
  const [servicesLoading, setServicesLoading] = useState(false);
  // O role agora vem do backend (/accounts/me/) via hook — nunca de localStorage.
  // localStorage pode ser adulterado e não é fonte de verdade para autorização.
  const { isAdmin } = useCurrentUser();

  // Form state
  const [title, setTitle] = useState('');
  const [prospectId, setProspectId] = useState<string>('');
  const [selectedServiceIds, setSelectedServiceIds] = useState<number[]>([]);
  const [validUntil, setValidUntil] = useState('');
  const [notes, setNotes] = useState('');
  // D1: nada pré-selecionado em proposta nova — campos de valores fechados até escolher.
  const [planType, setPlanType] = useState<'' | PlanType>('');
  // D2: valor de tabela + margem autorizada (piso calculado ao vivo).
  const [tableValue, setTableValue] = useState('');
  const [marginPct, setMarginPct] = useState('');
  // D6: o que está incluso.
  const [inclusions, setInclusions] = useState<InclusionItem[]>(DEFAULT_INCLUSIONS);
  const [newInclusionName, setNewInclusionName] = useState('');
  const [paymentPlan, setPaymentPlan] = useState<PaymentPlanData>({ ...EMPTY_PAYMENT_PLAN });

  // Mini-form: criar serviço
  const [showNewServiceForm, setShowNewServiceForm] = useState(false);
  const [newServiceName, setNewServiceName] = useState('');
  const [newServiceRecurrence, setNewServiceRecurrence] = useState<'one_time' | 'monthly'>('one_time');
  const [creatingService, setCreatingService] = useState(false);

  // Carregar catálogo ao abrir
  const loadServices = useCallback(async () => {
    setServicesLoading(true);
    try {
      const data = await api.get<Service[] | { results: Service[] }>('/sales/services/');
      const list = Array.isArray(data) ? data : (data.results ?? []);
      setServices(list.filter(s => s.is_active));
    } catch (err) {
      // Graceful degradation: se o backend está numa versão antiga sem
      // /sales/services/ (404), avisa o usuário em vez de silenciar.
      if (err instanceof ApiError && err.status === 404) {
        toast.warning('Catálogo de serviços indisponível nesta versão do backend');
      } else {
        console.error('[ProposalFormModal] services error:', err);
      }
      setServices([]);
    } finally {
      setServicesLoading(false);
    }
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (open) loadServices();
  }, [open, loadServices]);

  // Piso autorizado ao vivo (D4): tabela × (1 − margem/100).
  const floorValue = useMemo(() => {
    const table = Number(tableValue);
    const margin = Number(marginPct || 0);
    if (!tableValue || !isFinite(table) || table <= 0) return null;
    if (!isFinite(margin) || margin < 0 || margin > 100) return null;
    return table * (1 - margin / 100);
  }, [tableValue, marginPct]);

  // Pré-selecionar serviços quando catálogo e presetProspect/prospect-selecionado estão disponíveis
  useEffect(() => {
    if (!open || editingProposal || services.length === 0) return;
    const prospect = presetProspect ?? prospects.find(p => String(p.id) === prospectId);
    if (!prospect) return;
    // Só pré-seleciona se nenhum serviço selecionado ainda (não sobrescreve escolha manual)
    if (selectedServiceIds.length > 0) return;
    const interestCodes = new Set(prospect.service_interest || []);
    const matches = services
      .filter(s => interestCodes.has(s.code))
      .map(s => s.id);
    if (matches.length > 0) setSelectedServiceIds(matches);
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, services, presetProspect, prospectId, editingProposal]);

  const hydratePlanFromProposal = useCallback((proposal: ExistingProposal) => {
    const plan = proposal.payment_plan || {};
    const mode = (plan.one_time_mode as OneTimeMode)
      || mapLegacyMethodToMode(plan.one_time_method);
    setPlanType((plan.plan_type as PlanType) || 'one_time');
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
  }, []);

  const hydratePlannedFieldsFromProposal = useCallback((proposal: ExistingProposal) => {
    const hasTable = proposal.table_value !== null && proposal.table_value !== undefined;
    setTableValue(hasTable ? String(proposal.table_value) : '');
    setMarginPct(hasTable ? String(proposal.discount_margin_pct ?? '0') : '');
    setInclusions(Array.isArray(proposal.inclusions) ? proposal.inclusions : []);
  }, []);

  // Inicializar form quando abre
  useEffect(() => {
    if (!open) return;

    if (editingProposal) {
      setTitle(editingProposal.title || '');
      setProspectId('');
      setValidUntil(editingProposal.valid_until || '');
      setNotes(editingProposal.notes || '');
      setSelectedServiceIds(
        (editingProposal.services || []).map(s => s.service),
      );
      hydratePlannedFieldsFromProposal(editingProposal);
      hydratePlanFromProposal(editingProposal);

      // Enriquecer com dados completos caso a lista não tenha services/payment_plan
      // ou os campos novos do planejado (table_value/inclusions).
      const needsFetch =
        editingProposal.services === undefined ||
        editingProposal.payment_plan === undefined ||
        editingProposal.table_value === undefined ||
        editingProposal.inclusions === undefined;
      if (needsFetch) {
        api.get<ExistingProposal>(`/sales/proposals/${editingProposal.id}/`)
          .then(full => {
            setSelectedServiceIds((full.services || []).map(s => s.service));
            hydratePlannedFieldsFromProposal(full);
            if (full.payment_plan) hydratePlanFromProposal(full);
          })
          .catch(() => {/* silently ignore */});
      }
    } else if (presetProspect) {
      const defaults = buildProposalDefaults(presetProspect);
      setTitle(defaults.title);
      setProspectId(String(presetProspect.id));
      setValidUntil(defaults.valid_until);
      setNotes(defaults.notes);
      setSelectedServiceIds([]);
      // Planejado abre valendo tabela: o valor do Closer vira o valor de tabela.
      setPlanType('');
      setTableValue(defaults.total_value);
      setMarginPct('');
      setInclusions(DEFAULT_INCLUSIONS.map(i => ({ ...i })));
      setPaymentPlan({ ...EMPTY_PAYMENT_PLAN });
    } else {
      setTitle('');
      setProspectId('');
      setValidUntil('');
      setNotes('');
      setSelectedServiceIds([]);
      setPlanType('');
      setTableValue('');
      setMarginPct('');
      setInclusions(DEFAULT_INCLUSIONS.map(i => ({ ...i })));
      setPaymentPlan({ ...EMPTY_PAYMENT_PLAN });
    }
    setNewInclusionName('');
    setShowNewServiceForm(false);
    setNewServiceName('');
    setNewServiceRecurrence('one_time');
  }, [open, editingProposal, presetProspect, hydratePlanFromProposal, hydratePlannedFieldsFromProposal]);

  // Pré-selecionar serviços do lead ao selecionar no dropdown (apenas nova)
  const handleProspectChange = (id: string) => {
    setProspectId(id);
    if (!id) return;
    const selected = prospects.find(p => String(p.id) === id);
    if (!selected) return;
    const defaults = buildProposalDefaults(selected);
    setTitle(defaults.title);
    setTableValue(defaults.total_value);
    setValidUntil(defaults.valid_until);
    setNotes(defaults.notes);
    // Pré-selecionar serviços do catálogo que batem com service_interest do lead
    const interestCodes = new Set(selected.service_interest || []);
    const matches = services
      .filter(s => interestCodes.has(s.code))
      .map(s => s.id);
    if (matches.length > 0) setSelectedServiceIds(matches);
  };

  const toggleService = (id: number) => {
    setSelectedServiceIds(prev =>
      prev.includes(id) ? prev.filter(x => x !== id) : [...prev, id],
    );
  };

  const handleCreateService = async () => {
    if (!newServiceName.trim()) {
      toast.error('Nome do serviço é obrigatório');
      return;
    }
    setCreatingService(true);
    try {
      const created = await api.post<Service>('/sales/services/', {
        code: slugify(newServiceName),
        name: newServiceName.trim(),
        default_recurrence: newServiceRecurrence,
        is_active: true,
        display_order: services.length + 1,
      });
      setServices(prev => [...prev, created]);
      setSelectedServiceIds(prev => [...prev, created.id]);
      setShowNewServiceForm(false);
      setNewServiceName('');
      setNewServiceRecurrence('one_time');
      toast.success('Serviço adicionado ao catálogo');
    } catch (err) {
      toast.error(err instanceof ApiError ? err.message : 'Erro ao criar serviço');
    } finally {
      setCreatingService(false);
    }
  };

  // ── Inclusos (D6) ────────────────────────────────────────────────
  const setInclusionStatus = (index: number, status: InclusionItem['status']) => {
    setInclusions(prev => prev.map((item, i) => (i === index ? { ...item, status } : item)));
  };

  const removeInclusion = (index: number) => {
    setInclusions(prev => prev.filter((_, i) => i !== index));
  };

  const handleAddInclusion = () => {
    const name = newInclusionName.trim();
    if (!name) {
      toast.error('Informe o nome do item');
      return;
    }
    if (name.length > 120) {
      toast.error('Nome do item deve ter no máximo 120 caracteres');
      return;
    }
    if (inclusions.some(i => i.name.toLowerCase() === name.toLowerCase())) {
      toast.error('Este item já está na lista');
      return;
    }
    setInclusions(prev => [...prev, { name, status: 'incluso' }]);
    setNewInclusionName('');
  };

  // ── Modo de cobrança (D5) ────────────────────────────────────────
  const handleModeChange = (mode: Exclude<OneTimeMode, ''>) => {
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
  };

  const handleDurationPreset = (months: number | 'custom') => {
    if (months === 'custom') {
      setPaymentPlan(p => ({ ...p, recurring_duration_months: p.recurring_duration_months || 1 }));
    } else {
      setPaymentPlan(p => ({ ...p, recurring_duration_months: months }));
    }
  };

  const isCustomDuration =
    paymentPlan.recurring_duration_months !== null &&
    !DURATION_PRESETS.includes(paymentPlan.recurring_duration_months);

  // Derivação de proposal_type/billing_type para manter compatibilidade
  const derivedFields = useMemo(() => {
    const selectedCodes = services
      .filter(s => selectedServiceIds.includes(s.id))
      .map(s => s.code);
    let proposal_type = 'software_dev';
    if (selectedCodes.length >= 2) proposal_type = 'mixed';
    else if (selectedCodes.length === 1) {
      const code = selectedCodes[0];
      if (['automation', 'ai', 'consulting', 'support'].includes(code)) {
        proposal_type = code;
      } else {
        proposal_type = 'software_dev';
      }
    }
    let billing_type: 'fixed' | 'monthly' = 'fixed';
    if (planType && planType !== 'one_time') billing_type = 'monthly';
    return { proposal_type, billing_type };
  }, [selectedServiceIds, services, planType]);

  const hasOneTimeComponent =
    planType === 'one_time' || planType === 'setup_plus_recurring';
  const hasRecurringComponent =
    planType === 'recurring_only' || planType === 'setup_plus_recurring';
  const oneTimeMode = paymentPlan.one_time_mode ?? '';
  // Proposta legada em edição: sem valor de tabela registrado (fluxo antigo).
  const isLegacyValues = !!editingProposal && tableValue === '';

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!title.trim()) {
      toast.error('Título é obrigatório');
      return;
    }
    if (!validUntil) {
      toast.error('Data de validade é obrigatória');
      return;
    }
    if (!editingProposal && !presetProspect && !prospectId) {
      toast.error('Selecione o lead');
      return;
    }
    if (!planType) {
      toast.error('Escolha a forma de pagamento');
      return;
    }
    if (hasOneTimeComponent) {
      // Tabela + margem obrigatórios no fluxo novo; edição de legada
      // (table_value null) pode seguir sem tabela — o backend não valida piso.
      if (!isLegacyValues) {
        if (!tableValue || Number(tableValue) <= 0) {
          toast.error('Informe o valor de tabela (maior que zero)');
          return;
        }
        if (!editingProposal && marginPct === '') {
          toast.error('Informe a margem de desconto autorizada (use 0 se não houver)');
          return;
        }
        const margin = Number(marginPct || 0);
        if (!isFinite(margin) || margin < 0 || margin > 100) {
          toast.error('Margem de desconto deve estar entre 0 e 100%');
          return;
        }
        if (!oneTimeMode) {
          toast.error('Escolha o modo de cobrança');
          return;
        }
      }
      if (oneTimeMode === 'entrada_parcelas') {
        const entry = Number(paymentPlan.one_time_entry_amount || 0);
        const total = Number(tableValue || paymentPlan.one_time_amount || 0);
        if (!entry || entry <= 0) {
          toast.error('Informe o valor da entrada');
          return;
        }
        if (entry >= total) {
          toast.error('Entrada deve ser menor que o valor total');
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
    }

    setSaving(true);
    try {
      // Contrato da arquitetura §4.3: total_value NÃO é enviado — o backend
      // calcula via _enforce_commercial_total. No planejado, one_time_amount
      // abre valendo o valor de tabela.
      const body: Record<string, unknown> = {
        title: title.trim(),
        proposal_type: derivedFields.proposal_type,
        billing_type: derivedFields.billing_type,
        notes: notes,
        valid_until: validUntil,
        inclusions,
        service_ids: selectedServiceIds,
        payment_plan: buildPaymentPlanPayload(
          planType,
          paymentPlan,
          hasOneTimeComponent && tableValue ? tableValue : null,
        ),
      };
      if (hasOneTimeComponent && tableValue) {
        body.table_value = tableValue;
        body.discount_margin_pct = marginPct === '' ? '0' : marginPct;
      }
      if (!editingProposal && prospectId) {
        body.prospect = Number(prospectId);
      }

      if (editingProposal) {
        await api.patch(`/sales/proposals/${editingProposal.id}/`, body);
        toast.success('Proposta atualizada!');
      } else {
        await api.post('/sales/proposals/', body);
        toast.success('Proposta criada!');
      }
      onSuccess();
      onClose();
    } catch (err) {
      toast.error(err instanceof ApiError ? err.message : 'Erro ao salvar proposta');
    } finally {
      setSaving(false);
    }
  };

  if (!open) return null;

  return (
    <div
      className="fixed inset-0 bg-black/40 backdrop-blur-sm flex items-center justify-center z-50 p-4 animate-fade-in"
      onClick={onClose}
    >
      <FocusTrap onClose={onClose}>
        <div
          className="bg-white dark:bg-gray-800 rounded-2xl w-full max-w-2xl max-h-[92vh] flex flex-col shadow-modal animate-modal-in"
          onClick={e => e.stopPropagation()}
        >
          <div className="flex items-center justify-between px-6 py-4 border-b border-gray-100 dark:border-gray-700">
            <div>
              <h2 className="text-lg font-bold text-gray-900 dark:text-gray-100">
                {editingProposal ? 'Editar Proposta' : 'Nova Proposta'}
              </h2>
              {(presetProspect || editingProposal?.customer_name || editingProposal?.prospect_company) && (
                <p className="text-xs text-gray-500 dark:text-gray-400 mt-0.5">
                  Lead: <span className="font-medium text-gray-700 dark:text-gray-300">
                    {presetProspect?.company_name
                      || editingProposal?.customer_name
                      || editingProposal?.prospect_company}
                  </span>
                </p>
              )}
            </div>
            <button
              onClick={onClose}
              className="p-1.5 hover:bg-gray-100 dark:hover:bg-gray-700 rounded-xl transition-colors"
              aria-label="Fechar"
            >
              <X className="w-4 h-4 text-gray-400 dark:text-gray-500" />
            </button>
          </div>

          <form onSubmit={handleSubmit} className="flex-1 overflow-y-auto px-6 py-5 space-y-5">
            {/* Seletor de lead (apenas em nova sem preset) */}
            {!editingProposal && !presetProspect && (
              <div>
                <label className="label-input">Lead *</label>
                <select
                  required
                  value={prospectId}
                  onChange={e => handleProspectChange(e.target.value)}
                  className="input-field bg-white dark:bg-gray-800"
                >
                  <option value="">Selecione o lead…</option>
                  {prospects.map(p => (
                    <option key={p.id} value={p.id}>
                      {p.company_name} — {p.contact_name}
                    </option>
                  ))}
                </select>
              </div>
            )}

            {/* Título + Validade */}
            <div>
              <label className="label-input">Título *</label>
              <input
                type="text"
                required
                value={title}
                onChange={e => setTitle(e.target.value)}
                className="input-field"
                placeholder="Ex: Proposta Sistema Web + Automação — ACME Ltda"
              />
            </div>
            <div className="grid grid-cols-2 gap-4">
              <div>
                <label className="label-input">Validade *</label>
                <input
                  type="date"
                  required
                  value={validUntil}
                  onChange={e => setValidUntil(e.target.value)}
                  className="input-field"
                />
              </div>
            </div>

            {/* Serviços */}
            <div>
              <div className="flex items-center justify-between mb-1.5">
                <label className="label-input mb-0">Serviços Incluídos *</label>
                {isAdmin && !showNewServiceForm && (
                  <button
                    type="button"
                    onClick={() => setShowNewServiceForm(true)}
                    className="text-xs font-medium text-accent-gold hover:underline flex items-center gap-1"
                  >
                    <Plus className="w-3 h-3" /> Novo serviço
                  </button>
                )}
              </div>

              <div className="border border-gray-200 dark:border-gray-700 rounded-lg bg-gray-50/50 dark:bg-gray-900/30 p-2 max-h-52 overflow-y-auto">
                {servicesLoading ? (
                  <p className="text-xs text-gray-400 px-2 py-3">Carregando serviços…</p>
                ) : services.length === 0 ? (
                  <p className="text-xs text-gray-400 px-2 py-3">
                    Nenhum serviço cadastrado. {isAdmin && 'Clique em "Novo serviço" acima.'}
                  </p>
                ) : (
                  <div className="grid grid-cols-1 sm:grid-cols-2 gap-1">
                    {services.map(s => {
                      const checked = selectedServiceIds.includes(s.id);
                      return (
                        <button
                          type="button"
                          key={s.id}
                          onClick={() => toggleService(s.id)}
                          className={`flex items-center gap-2 px-2.5 py-1.5 rounded-md text-sm text-left transition-colors border ${
                            checked
                              ? 'bg-accent-gold/10 border-accent-gold/40 text-gray-800 dark:text-gray-100'
                              : 'bg-white dark:bg-gray-800 border-transparent hover:bg-gray-100 dark:hover:bg-gray-700 text-gray-600 dark:text-gray-300'
                          }`}
                        >
                          <span className={`w-4 h-4 rounded border flex items-center justify-center flex-shrink-0 ${
                            checked ? 'bg-accent-gold border-accent-gold text-white' : 'border-gray-300 dark:border-gray-600'
                          }`}>
                            {checked && <Check className="w-3 h-3" />}
                          </span>
                          <span className="flex-1 truncate">{s.name}</span>
                          {s.default_recurrence === 'monthly' && (
                            <span className="text-[10px] px-1.5 py-0.5 rounded bg-blue-100 dark:bg-blue-900/40 text-blue-700 dark:text-blue-300 uppercase tracking-wide flex-shrink-0">
                              mensal
                            </span>
                          )}
                        </button>
                      );
                    })}
                  </div>
                )}

                {showNewServiceForm && (
                  <div className="mt-2 p-3 bg-white dark:bg-gray-800 border border-accent-gold/30 rounded-md space-y-2">
                    <div className="flex items-center gap-2">
                      <Package className="w-4 h-4 text-accent-gold" />
                      <p className="text-xs font-semibold text-gray-700 dark:text-gray-200">Adicionar ao catálogo</p>
                    </div>
                    <input
                      type="text"
                      value={newServiceName}
                      onChange={e => setNewServiceName(e.target.value)}
                      placeholder="Nome do serviço"
                      className="input-field text-sm"
                      autoFocus
                    />
                    <select
                      value={newServiceRecurrence}
                      onChange={e => setNewServiceRecurrence(e.target.value as 'one_time' | 'monthly')}
                      className="input-field text-sm bg-white dark:bg-gray-800"
                    >
                      <option value="one_time">Pagamento Único</option>
                      <option value="monthly">Mensal</option>
                    </select>
                    <div className="flex gap-2">
                      <Button
                        type="button"
                        variant="secondary"
                        size="sm"
                        onClick={() => { setShowNewServiceForm(false); setNewServiceName(''); }}
                      >
                        Cancelar
                      </Button>
                      <Button
                        type="button"
                        size="sm"
                        loading={creatingService}
                        onClick={handleCreateService}
                      >
                        Adicionar
                      </Button>
                    </div>
                  </div>
                )}
              </div>
              {selectedServiceIds.length > 0 && (
                <p className="mt-1.5 text-xs text-gray-500 dark:text-gray-400">
                  {selectedServiceIds.length} serviço(s) selecionado(s)
                </p>
              )}
            </div>

            {/* ── O que está incluso (D6) ───────────────────────────── */}
            <div className="border-t border-gray-100 dark:border-gray-700 pt-5">
              <p className="text-sm font-semibold text-gray-900 dark:text-gray-100 mb-1">
                O que está incluso
              </p>
              <p className="text-xs text-gray-500 dark:text-gray-400 mb-3">
                Deixa claro para o cliente o que faz parte da proposta.
              </p>

              <div className="border border-gray-200 dark:border-gray-700 rounded-lg divide-y divide-gray-100 dark:divide-gray-700">
                {inclusions.length === 0 && (
                  <p className="text-xs text-gray-400 px-3 py-3">
                    Nenhum item registrado. Adicione abaixo.
                  </p>
                )}
                {inclusions.map((item, idx) => (
                  <div key={`${item.name}-${idx}`} className="flex items-center gap-2 px-3 py-2">
                    <span className="flex-1 text-sm text-gray-700 dark:text-gray-200 truncate">
                      {item.name}
                    </span>
                    <div className="flex gap-1" role="group" aria-label={`Status de ${item.name}`}>
                      {INCLUSION_STATUS_OPTIONS.map(opt => {
                        const active = item.status === opt.key;
                        return (
                          <button
                            key={opt.key}
                            type="button"
                            onClick={() => setInclusionStatus(idx, opt.key)}
                            className={`px-2 py-1 rounded-md text-[11px] font-medium border transition-colors ${
                              active
                                ? opt.activeClass
                                : 'bg-white dark:bg-gray-800 border-gray-200 dark:border-gray-700 text-gray-400 dark:text-gray-500 hover:bg-gray-50 dark:hover:bg-gray-700/50'
                            }`}
                          >
                            {opt.label}
                          </button>
                        );
                      })}
                    </div>
                    <button
                      type="button"
                      onClick={() => removeInclusion(idx)}
                      className="p-1 hover:bg-gray-100 dark:hover:bg-gray-700 rounded-md transition-colors"
                      aria-label={`Remover ${item.name}`}
                    >
                      <X className="w-3.5 h-3.5 text-gray-400" />
                    </button>
                  </div>
                ))}
              </div>

              <div className="flex gap-2 mt-2">
                <input
                  type="text"
                  value={newInclusionName}
                  onChange={e => setNewInclusionName(e.target.value)}
                  onKeyDown={e => {
                    if (e.key === 'Enter') {
                      e.preventDefault();
                      handleAddInclusion();
                    }
                  }}
                  maxLength={120}
                  placeholder="Adicionar item (ex: Hospedagem, Manutenção…)"
                  className="input-field text-sm flex-1"
                />
                <Button type="button" variant="secondary" size="sm" onClick={handleAddInclusion}>
                  <Plus className="w-3.5 h-3.5" /> Adicionar
                </Button>
              </div>
            </div>

            {/* ── Forma de Pagamento (D1: nada pré-selecionado) ─────── */}
            <div className="border-t border-gray-100 dark:border-gray-700 pt-5">
              <p className="text-sm font-semibold text-gray-900 dark:text-gray-100 mb-3">
                Forma de Pagamento *
              </p>

              <div className="grid grid-cols-3 gap-2 mb-4">
                {([
                  { key: 'one_time', label: 'Único' },
                  { key: 'setup_plus_recurring', label: 'Setup + Mensal' },
                  { key: 'recurring_only', label: 'Só Mensal' },
                ] as const).map(opt => {
                  const active = planType === opt.key;
                  return (
                    <button
                      key={opt.key}
                      type="button"
                      onClick={() => setPlanType(opt.key)}
                      className={`px-3 py-2.5 rounded-lg border text-sm font-medium transition-colors ${
                        active
                          ? 'bg-accent-gold text-white border-accent-gold'
                          : 'bg-white dark:bg-gray-800 border-gray-200 dark:border-gray-700 text-gray-600 dark:text-gray-300 hover:bg-gray-50 dark:hover:bg-gray-700/50'
                      }`}
                    >
                      {opt.label}
                    </button>
                  );
                })}
              </div>

              {/* D1: campos de valores fechados até escolher a forma */}
              {!planType && (
                <p className="text-xs text-gray-400 dark:text-gray-500 mb-2">
                  Escolha a forma de pagamento para liberar os campos de valores.
                </p>
              )}

              {/* Bloco de valores do Único / Setup (D2: tabela + margem + piso) */}
              {hasOneTimeComponent && (
                <div className="space-y-3 mb-4 p-3 bg-gray-50 dark:bg-gray-900/40 rounded-lg">
                  <p className="text-xs font-semibold text-gray-700 dark:text-gray-300 uppercase tracking-wide">
                    {planType === 'one_time' ? 'Valores do Projeto' : 'Valores do Setup'}
                  </p>
                  {isLegacyValues && (
                    <p className="text-[11px] text-amber-600 dark:text-amber-400">
                      Proposta legada — sem valor de tabela registrado. Valor atual:{' '}
                      <Sensitive>{formatBRL(paymentPlan.one_time_amount || 0)}</Sensitive>.
                      Preencha tabela e margem para ativar o fluxo Planejado × Realizado.
                    </p>
                  )}
                  <div className="grid grid-cols-2 gap-3">
                    <div>
                      <label className="label-input">Valor de tabela (R$) {!isLegacyValues && '*'}</label>
                      <input
                        type="number"
                        step="0.01"
                        min="0"
                        value={tableValue}
                        onChange={e => setTableValue(e.target.value)}
                        className="input-field"
                        placeholder="0,00"
                      />
                    </div>
                    <div>
                      <label className="label-input">Margem de desconto (%) {!isLegacyValues && '*'}</label>
                      <input
                        type="number"
                        step="0.01"
                        min="0"
                        max="100"
                        value={marginPct}
                        onChange={e => setMarginPct(e.target.value)}
                        className="input-field"
                        placeholder="0"
                      />
                    </div>
                  </div>
                  {floorValue !== null && (
                    <p className="text-xs text-gray-600 dark:text-gray-300">
                      Piso autorizado:{' '}
                      <Sensitive className="font-semibold text-gray-900 dark:text-gray-100">
                        {formatBRL(floorValue)}
                      </Sensitive>
                      <span className="text-gray-400 dark:text-gray-500">
                        {' '}— abaixo disso o fechamento exige um gestor
                      </span>
                    </p>
                  )}

                  {/* Modo de cobrança (D5) */}
                  <div className="pt-1">
                    <label className="label-input">Modo de cobrança {!isLegacyValues && '*'}</label>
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
                      <EntryInstallmentHint
                        total={Number(tableValue || paymentPlan.one_time_amount || 0)}
                        entry={Number(paymentPlan.one_time_entry_amount || 0)}
                        installments={paymentPlan.one_time_installments || 1}
                      />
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
                </div>
              )}

              {/* Bloco Recorrente (Setup+Mensal e Só Mensal — sem desconto, D2) */}
              {hasRecurringComponent && (
                <div className="space-y-3 p-3 bg-blue-50/50 dark:bg-blue-900/20 rounded-lg">
                  <p className="text-xs font-semibold text-blue-700 dark:text-blue-300 uppercase tracking-wide">
                    Mensalidade
                  </p>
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
                      <label className="label-input">Forma</label>
                      <select
                        value={paymentPlan.recurring_method}
                        onChange={e => setPaymentPlan(p => ({
                          ...p, recurring_method: e.target.value as PaymentPlanData['recurring_method'],
                        }))}
                        className="input-field bg-white dark:bg-gray-800"
                      >
                        <option value="pix">PIX</option>
                        <option value="credit_card">Cartão</option>
                        <option value="boleto">Boleto</option>
                        <option value="transfer">Transferência</option>
                      </select>
                    </div>
                  </div>
                  {/* Dia do vencimento é uma INTENÇÃO (ex: todo dia 10).
                      A data efetiva da 1ª mensalidade é definida quando o
                      contrato é ativado e o financeiro gera as faturas. */}
                  <div>
                    <label className="label-input">Dia do vencimento</label>
                    <input
                      type="number"
                      min="1"
                      max="31"
                      value={paymentPlan.recurring_day_of_month ?? ''}
                      onChange={e => setPaymentPlan(p => ({
                        ...p, recurring_day_of_month: e.target.value ? Number(e.target.value) : null,
                      }))}
                      className="input-field"
                      placeholder="Ex: 10"
                    />
                  </div>
                  <div>
                    <label className="label-input">Duração</label>
                    <div className="flex flex-wrap gap-2">
                      {DURATION_PRESETS.map(m => {
                        const active = paymentPlan.recurring_duration_months === m;
                        return (
                          <button
                            key={m}
                            type="button"
                            onClick={() => handleDurationPreset(m)}
                            className={`px-3 py-1.5 rounded-md text-sm border transition-colors ${
                              active
                                ? 'bg-accent-gold text-white border-accent-gold'
                                : 'bg-white dark:bg-gray-800 border-gray-200 dark:border-gray-700 text-gray-600 dark:text-gray-300 hover:bg-gray-50'
                            }`}
                          >
                            {m} meses
                          </button>
                        );
                      })}
                      <button
                        type="button"
                        onClick={() => handleDurationPreset('custom')}
                        className={`px-3 py-1.5 rounded-md text-sm border transition-colors ${
                          isCustomDuration
                            ? 'bg-accent-gold text-white border-accent-gold'
                            : 'bg-white dark:bg-gray-800 border-gray-200 dark:border-gray-700 text-gray-600 dark:text-gray-300 hover:bg-gray-50'
                        }`}
                      >
                        Personalizado
                      </button>
                      {isCustomDuration && (
                        <input
                          type="number"
                          min="1"
                          max="120"
                          value={paymentPlan.recurring_duration_months ?? ''}
                          onChange={e => setPaymentPlan(p => ({
                            ...p, recurring_duration_months: e.target.value ? Number(e.target.value) : null,
                          }))}
                          placeholder="meses"
                          className="input-field w-28"
                        />
                      )}
                    </div>
                  </div>
                  {planType === 'setup_plus_recurring' && (
                    <p className="text-[11px] text-blue-500 dark:text-blue-400">
                      A mensalidade não tem desconto — a margem vale só para o setup.
                    </p>
                  )}
                </div>
              )}

              {/* Resumo do plano */}
              {planType && (
                <PaymentSummary
                  planType={planType}
                  tableValue={tableValue}
                  floorValue={floorValue}
                  paymentPlan={paymentPlan}
                />
              )}
            </div>

            {/* Observações */}
            <div>
              <label className="label-input">Observações</label>
              <textarea
                value={notes}
                onChange={e => setNotes(e.target.value)}
                rows={3}
                className="input-field resize-none"
                placeholder="Observações sobre a proposta…"
              />
            </div>
          </form>

          <div className="flex justify-end gap-2 px-6 py-4 border-t border-gray-100 dark:border-gray-700">
            <Button type="button" variant="secondary" onClick={onClose}>
              Cancelar
            </Button>
            <Button type="submit" loading={saving} disabled={!planType} onClick={handleSubmit}>
              {editingProposal ? 'Atualizar' : 'Criar Proposta'}
            </Button>
          </div>
        </div>
      </FocusTrap>
    </div>
  );
}

// ─── Sub-components ─────────────────────────────────────────────────

function EntryInstallmentHint({ total, entry, installments }: {
  total: number; entry: number; installments: number;
}) {
  if (!(total > 0) || !(entry > 0) || entry >= total || installments < 1) return null;
  const perInstallment = (total - entry) / installments;
  return (
    <p className="col-span-2 text-[11px] text-gray-500 dark:text-gray-400">
      Entrada de <Sensitive className="font-medium">{formatBRL(entry)}</Sensitive>
      {' + '}{installments}× de{' '}
      <Sensitive className="font-medium">{formatBRL(perInstallment)}</Sensitive>
    </p>
  );
}

function PaymentSummary({ planType, tableValue, floorValue, paymentPlan }: {
  planType: PlanType;
  tableValue: string;
  floorValue: number | null;
  paymentPlan: PaymentPlanData;
}) {
  const hasOneTime = planType === 'one_time' || planType === 'setup_plus_recurring';
  const commercial = Number((hasOneTime && (tableValue || paymentPlan.one_time_amount)) || 0);
  const recurring = Number(paymentPlan.recurring_amount || 0);
  const months = paymentPlan.recurring_duration_months || 0;
  const recurringTotal = recurring * months;
  const tcv = commercial + recurringTotal;
  const mode = paymentPlan.one_time_mode ?? '';

  if (commercial === 0 && recurring === 0) return null;

  const showCommercial = hasOneTime && commercial > 0;
  const showRecurring = planType !== 'one_time' && recurring > 0 && months > 0;

  return (
    <div className="mt-3 text-xs rounded-md bg-gray-50 dark:bg-gray-900/40 text-gray-700 dark:text-gray-300 divide-y divide-gray-200 dark:divide-gray-700">
      {/* Planejado — valor de tabela + piso + modo de cobrança */}
      {showCommercial && (
        <div className="px-3 py-2 space-y-1">
          <p className="font-semibold text-gray-800 dark:text-gray-200 flex items-center gap-1.5">
            Planejado
            <span className="text-[10px] font-normal text-gray-400 normal-case">
              {planType === 'one_time' ? 'valor do projeto' : 'valor do setup'} — vai pro pipeline
            </span>
          </p>
          <div className="flex justify-between">
            <span>Valor de tabela</span>
            <Sensitive className="tabular-nums font-semibold text-gray-900 dark:text-gray-100">
              {formatBRL(commercial)}
            </Sensitive>
          </div>
          {floorValue !== null && (
            <div className="flex justify-between text-gray-500 dark:text-gray-400">
              <span>Piso autorizado</span>
              <Sensitive className="tabular-nums">{formatBRL(floorValue)}</Sensitive>
            </div>
          )}
          {mode && (
            <div className="flex justify-between text-gray-500 dark:text-gray-400">
              <span>Modo de cobrança</span>
              <span>{MODE_LABELS[mode]}</span>
            </div>
          )}
        </div>
      )}

      {/* Receita recorrente — informativo (só vira MRR no contrato ativo) */}
      {showRecurring && (
        <div className="px-3 py-2 space-y-1 bg-blue-50/40 dark:bg-blue-900/10">
          <p className="font-semibold text-blue-700 dark:text-blue-300 flex items-center gap-1.5">
            Receita recorrente
            <span className="text-[10px] font-normal text-blue-400 normal-case">
              informativo — só entra no MRR quando o contrato for ativado
            </span>
          </p>
          <div className="flex justify-between">
            <span>{months}× <Sensitive>{formatBRL(recurring)}</Sensitive>/mês</span>
            <Sensitive className="tabular-nums">{formatBRL(recurringTotal)}</Sensitive>
          </div>
        </div>
      )}

      {/* TCV estimado — só pra referência */}
      {showCommercial && showRecurring && (
        <div className="px-3 py-2 flex justify-between text-gray-500 dark:text-gray-400">
          <span>TCV estimado ({months} meses)</span>
          <Sensitive className="tabular-nums">{formatBRL(tcv)}</Sensitive>
        </div>
      )}
    </div>
  );
}

// ─── Payload builder ────────────────────────────────────────────────

/**
 * Contrato §4.3 da arquitetura:
 * - `one_time_amount` = valor de tabela no planejado (o fechado só muda no
 *   FecharNegocio); em edição de legada mantém o valor existente.
 * - método derivado do modo (avista|metade_entrega|entrada_parcelas → pix,
 *   boleto → boleto, cartao → credit_card).
 * - campos condicionais zerados quando o modo não os usa (normaliza estado
 *   antigo do plano).
 */
export function buildPaymentPlanPayload(
  planType: PlanType,
  plan: PaymentPlanData,
  tableValue: string | null,
) {
  const isRecurringOnly = planType === 'recurring_only';
  const mode: OneTimeMode = isRecurringOnly ? '' : (plan.one_time_mode ?? '');

  const out: Record<string, unknown> = {
    plan_type: planType,
    one_time_amount: isRecurringOnly ? '0' : ((tableValue ?? plan.one_time_amount) || '0'),
    one_time_method: mode ? MODE_TO_METHOD[mode] : (isRecurringOnly ? '' : plan.one_time_method || ''),
    one_time_installments:
      mode === 'avista' ? 1
      : mode === 'metade_entrega' ? 2
      : (plan.one_time_installments || 1),
    one_time_notes: plan.one_time_notes || '',
    one_time_mode: mode,
    one_time_entry_amount: mode === 'entrada_parcelas' ? (plan.one_time_entry_amount || '0') : '0',
    split_start_pct: mode === 'metade_entrega' ? (plan.split_start_pct || '50') : '50',
    final_on_delivery: mode === 'metade_entrega',
    card_interest_mode: mode === 'cartao' ? (plan.card_interest_mode || 'sem') : '',
    card_fee_pct: mode === 'cartao' ? (plan.card_fee_pct || '0') : '0',
    recurring_amount: plan.recurring_amount || '0',
    recurring_method: plan.recurring_method || '',
    recurring_notes: plan.recurring_notes || '',
  };
  if (plan.one_time_first_due) out.one_time_first_due = plan.one_time_first_due;
  else out.one_time_first_due = null;
  if (plan.recurring_first_due) out.recurring_first_due = plan.recurring_first_due;
  else out.recurring_first_due = null;
  out.recurring_day_of_month = plan.recurring_day_of_month;
  out.recurring_duration_months = plan.recurring_duration_months;
  return out;
}
