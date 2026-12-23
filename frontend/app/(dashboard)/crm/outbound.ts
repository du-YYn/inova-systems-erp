// Prospecção Fria Outbound (Fase 1) — constantes, tipos e formatadores do
// funil outbound. Fica fora do FunilTab.tsx para não inchar o componente.
// Contrato da API: docs/prospeccao-outbound-fase1.md.

import type { BadgeVariant } from '@/components/ui/Badge';

export type Funnel = 'inbound' | 'outbound';

export const FUNNEL_STORAGE_KEY = 'crm_funnel';

// ─── Etapas ──────────────────────────────────────────────────────────────────

/** As 6 etapas próprias do outbound (aditivas no backend). */
export const OUTBOUND_STAGE_STATUSES = [
  'outbound_base',
  'outbound_prospecting',
  'outbound_in_conversation',
  'outbound_pre_qualified',
  'outbound_meeting_scheduled',
  'outbound_meeting_confirmed',
] as const;

/**
 * Status que têm lugar no kanban outbound, na ordem da tela. `won` e `lost`
 * dividem a 10ª coluna ("Ganho / Perdido"), cada um com sua área de soltar.
 */
export const OUTBOUND_DROP_STATUSES: string[] = [
  ...OUTBOUND_STAGE_STATUSES,
  'meeting_1_done',
  'no_show',
  'follow_up',
  'won',
  'lost',
  'opt_out',
];

/** Rótulos no funil outbound (os do inbound valem para o resto). */
export const OUTBOUND_STATUS_LABELS: Record<string, string> = {
  outbound_base: 'Base',
  outbound_prospecting: 'Em Prospecção',
  outbound_in_conversation: 'Em Conversa',
  outbound_pre_qualified: 'Pré-qualificado',
  outbound_meeting_scheduled: 'Reunião Agendada',
  outbound_meeting_confirmed: 'Reunião Confirmada',
  meeting_1_done: 'Reunião Realizada',
  no_show: 'No-Show',
  follow_up: 'Follow-Up',
  won: 'Ganho',
  lost: 'Perdido',
  opt_out: 'Opt-out',
};

/** Cores dos 6 status novos (badge da lista e do drawer). */
// O 1º token é a cor do ponto no menu de status (statusColors[val].split(' ')[0]).
export const OUTBOUND_STATUS_COLORS: Record<string, string> = {
  outbound_base: 'bg-slate-100 dark:bg-slate-700 text-slate-800 dark:text-slate-200',
  outbound_prospecting: 'bg-sky-100 dark:bg-sky-900/40 text-sky-800 dark:text-sky-200',
  outbound_in_conversation: 'bg-cyan-100 dark:bg-cyan-900/40 text-cyan-800 dark:text-cyan-200',
  outbound_pre_qualified: 'bg-violet-100 dark:bg-violet-900/40 text-violet-800 dark:text-violet-200',
  outbound_meeting_scheduled: 'bg-indigo-100 dark:bg-indigo-900/40 text-indigo-800 dark:text-indigo-200',
  outbound_meeting_confirmed: 'bg-emerald-100 dark:bg-emerald-900/40 text-emerald-800 dark:text-emerald-200',
};

export const OUTBOUND_STATUS_BADGE: Record<string, BadgeVariant> = {
  outbound_base: 'neutral',
  outbound_prospecting: 'info',
  outbound_in_conversation: 'info',
  outbound_pre_qualified: 'purple',
  outbound_meeting_scheduled: 'gold',
  outbound_meeting_confirmed: 'gold',
  meeting_1_done: 'success',
  no_show: 'error',
  follow_up: 'warning',
  won: 'success',
  lost: 'neutral',
  opt_out: 'neutral',
};

/** Colunas do kanban outbound. A 10ª agrupa `won` e `lost`. */
export type OutboundColumn =
  | { kind: 'single'; status: string }
  | { kind: 'won_lost' };

export const OUTBOUND_COLUMNS: OutboundColumn[] = [
  ...OUTBOUND_STAGE_STATUSES.map(status => ({ kind: 'single' as const, status })),
  { kind: 'single', status: 'meeting_1_done' },
  { kind: 'single', status: 'no_show' },
  { kind: 'single', status: 'follow_up' },
  { kind: 'won_lost' },
  { kind: 'single', status: 'opt_out' },
];

/**
 * Etapas que entram em "Mover para..." em massa no outbound. `won`, `lost` e
 * `follow_up` ficam de fora: pedem o modal de cada um (cadastro do cliente,
 * motivo da perda, data de retomada) e o PATCH direto falharia ou pularia
 * dados obrigatórios.
 */
export const OUTBOUND_BULK_STATUSES = OUTBOUND_DROP_STATUSES.filter(
  s => !['won', 'lost', 'follow_up'].includes(s),
);

// ─── Origens, canais e UF ────────────────────────────────────────────────────

export const OUTBOUND_SOURCE_OPTIONS = [
  { value: 'receita_federal', label: 'Receita Federal' },
  { value: 'linkedin_outbound', label: 'LinkedIn Outbound' },
];

export const OUTBOUND_CHANNEL_OPTIONS = [
  { value: 'phone', label: 'Telefone' },
  { value: 'whatsapp', label: 'WhatsApp' },
  { value: 'email', label: 'E-mail' },
  { value: 'social_selling', label: 'Social Selling' },
  { value: 'multi', label: 'Multicanal' },
];

export const channelLabel = (value: string | null | undefined): string =>
  OUTBOUND_CHANNEL_OPTIONS.find(o => o.value === value)?.label ?? (value || '');

export const BRAZIL_STATES = [
  'AC', 'AL', 'AP', 'AM', 'BA', 'CE', 'DF', 'ES', 'GO', 'MA', 'MT', 'MS', 'MG', 'PA',
  'PB', 'PR', 'PE', 'PI', 'RJ', 'RN', 'RS', 'RO', 'RR', 'SC', 'SP', 'SE', 'TO',
];

/** Os 4 segmentos do PDF da prospecção; as facets acrescentam os que existem. */
export const SEGMENT_SUGGESTIONS = [
  'Revenda de insumos agrícolas',
  'Empresa de estética',
  'Metalúrgica',
  'Transporte e logística',
];

// ─── Facets (GET /sales/prospects/outbound-facets/) ──────────────────────────

export interface OutboundFacets {
  total: number;
  segments: { value: string; count: number }[];
  cities: { value: string; state: string; count: number }[];
  channels: { value: string; label: string; count: number }[];
}

export interface OutboundFilters {
  segment: string;
  city: string;
  channel: string;
}

export const EMPTY_OUTBOUND_FILTERS: OutboundFilters = { segment: '', city: '', channel: '' };

export const hasOutboundFilters = (f: OutboundFilters) => Boolean(f.segment || f.city || f.channel);

/** Query string dos filtros rápidos (nomes da API). */
export const outboundFilterParams = (f: OutboundFilters): Record<string, string> => {
  const params: Record<string, string> = {};
  if (f.segment) params.segment = f.segment;
  if (f.city) params.city = f.city;
  if (f.channel) params.outbound_channel = f.channel;
  return params;
};

/**
 * O filtro de cidade do backend compara só o nome (sem UF). Cidades com o
 * mesmo nome em UFs diferentes viram uma opção só, com as UFs juntas.
 */
export function cityFilterOptions(cities: OutboundFacets['cities']) {
  const byName = new Map<string, { value: string; states: string[]; count: number }>();
  for (const c of cities) {
    const key = c.value.trim().toLowerCase();
    if (!key) continue;
    const entry = byName.get(key);
    if (entry) {
      entry.count += c.count;
      if (c.state && !entry.states.includes(c.state)) entry.states.push(c.state);
    } else {
      byName.set(key, { value: c.value, states: c.state ? [c.state] : [], count: c.count });
    }
  }
  return Array.from(byName.values()).map(e => ({
    value: e.value,
    label: e.states.length ? `${e.value} - ${e.states.join(', ')}` : e.value,
    count: e.count,
  }));
}

// ─── enrichment_data (somente leitura, gravado pela ingestão) ───────────────

export interface DecisionMaker { name: string; role: string; url: string }
export interface BioLink { label: string; url: string; display: string }

export interface Enrichment {
  company: {
    segment: string; city: string; state: string;
    opening_date: string; years_open: number | null; opening_display: string;
    company_size_rfb: string; registration_status: string; establishment_type: string;
    legal_nature: string; share_capital: number | null; tax_regime: string;
    full_address: string; cnpj: string;
  };
  contact: {
    partners: string[]; landline: string; mobile: string; has_whatsapp: boolean | null;
    email: string; email_verification: string; email_status: string; website: string;
  };
  google_maps: {
    profile_url: string; profile_name: string; rating: number | null; reviews_count: number | null;
    has_website: boolean | null; phone: string; category: string; opening_hours: string;
  };
  linkedin: {
    company_url: string; company_name: string; employee_range: string;
    decision_makers: DecisionMaker[]; partners_profile: string; posts_summary: string;
    last_post_date: string;
  };
  instagram: {
    handle: string; profile_url: string; bio: string; bio_links: BioLink[];
    last_post_date: string; last_post_summary: string; owner_handle: string; owner_url: string;
  };
}

type Obj = Record<string, unknown>;

const isObj = (v: unknown): v is Obj => typeof v === 'object' && v !== null && !Array.isArray(v);
const str = (v: unknown): string => (typeof v === 'string' ? v.trim() : typeof v === 'number' ? String(v) : '');
const num = (v: unknown): number | null => {
  if (typeof v === 'number' && Number.isFinite(v)) return v;
  if (typeof v === 'string' && v.trim() !== '' && Number.isFinite(Number(v))) return Number(v);
  return null;
};
const bool = (v: unknown): boolean | null => (typeof v === 'boolean' ? v : null);
const block = (raw: Obj, key: string): Obj => (isObj(raw[key]) ? (raw[key] as Obj) : {});

/**
 * Lê o `enrichment_data` de forma defensiva: lead manual vem `{}`, e um valor
 * com tipo inesperado vira vazio em vez de quebrar a ficha.
 */
export function readEnrichment(raw: unknown): Enrichment {
  const data = isObj(raw) ? raw : {};
  const company = block(data, 'company');
  const contact = block(data, 'contact');
  const maps = block(data, 'google_maps');
  const linkedin = block(data, 'linkedin');
  const instagram = block(data, 'instagram');

  return {
    company: {
      segment: str(company.segment),
      city: str(company.city),
      state: str(company.state),
      opening_date: str(company.opening_date),
      years_open: num(company.years_open),
      opening_display: str(company.opening_display),
      company_size_rfb: str(company.company_size_rfb),
      registration_status: str(company.registration_status),
      establishment_type: str(company.establishment_type),
      legal_nature: str(company.legal_nature),
      share_capital: num(company.share_capital),
      tax_regime: str(company.tax_regime),
      full_address: str(company.full_address),
      cnpj: str(company.cnpj),
    },
    contact: {
      partners: Array.isArray(contact.partners) ? contact.partners.map(str).filter(Boolean) : [],
      landline: str(contact.landline),
      mobile: str(contact.mobile),
      has_whatsapp: bool(contact.has_whatsapp),
      email: str(contact.email),
      email_verification: str(contact.email_verification),
      email_status: str(contact.email_status),
      website: str(contact.website),
    },
    google_maps: {
      profile_url: str(maps.profile_url),
      profile_name: str(maps.profile_name),
      rating: num(maps.rating),
      reviews_count: num(maps.reviews_count),
      has_website: bool(maps.has_website),
      phone: str(maps.phone),
      category: str(maps.category),
      opening_hours: str(maps.opening_hours),
    },
    linkedin: {
      company_url: str(linkedin.company_url),
      company_name: str(linkedin.company_name),
      employee_range: str(linkedin.employee_range),
      decision_makers: Array.isArray(linkedin.decision_makers)
        ? linkedin.decision_makers.filter(isObj).map(d => ({
            name: str(d.name), role: str(d.role), url: str(d.url),
          })).filter(d => d.name || d.url)
        : [],
      partners_profile: str(linkedin.partners_profile),
      posts_summary: str(linkedin.posts_summary),
      last_post_date: str(linkedin.last_post_date),
    },
    instagram: {
      handle: str(instagram.handle),
      profile_url: str(instagram.profile_url),
      bio: str(instagram.bio),
      bio_links: Array.isArray(instagram.bio_links)
        ? instagram.bio_links.filter(isObj).map(l => ({
            label: str(l.label), url: str(l.url), display: str(l.display),
          })).filter(l => l.url || l.display)
        : [],
      last_post_date: str(instagram.last_post_date),
      last_post_summary: str(instagram.last_post_summary),
      owner_handle: str(instagram.owner_handle),
      owner_url: str(instagram.owner_url),
    },
  };
}

// ─── Verificação do e-mail (email_status do pipeline) ────────────────────────

export type EmailTone = 'green' | 'yellow' | 'orange' | 'red' | 'neutral';

export const EMAIL_STATUS_TONE: Record<string, EmailTone> = {
  domain_company: 'green',
  gmail_match: 'yellow',
  gmail_generic: 'yellow',
  domain_mismatch: 'orange',
  accounting_discarded: 'red',
  invalid: 'red',
  missing: 'neutral',
};

/** Texto quando o pipeline não mandou `email_verification`. */
export const EMAIL_STATUS_FALLBACK: Record<string, string> = {
  domain_company: 'Domínio próprio, da empresa',
  gmail_match: 'Provedor gratuito, com o nome da empresa',
  gmail_generic: 'Provedor gratuito, genérico',
  domain_mismatch: 'Domínio diferente do site da empresa',
  accounting_discarded: 'E-mail da contabilidade, descartado',
  invalid: 'E-mail inválido',
  missing: 'Sem e-mail',
};

export const EMAIL_TONE_CLASSES: Record<EmailTone, string> = {
  green: 'bg-emerald-50 text-emerald-800 border-emerald-200 dark:bg-emerald-900/30 dark:text-emerald-300 dark:border-emerald-800',
  yellow: 'bg-yellow-50 text-yellow-800 border-yellow-200 dark:bg-yellow-900/30 dark:text-yellow-300 dark:border-yellow-800',
  orange: 'bg-orange-50 text-orange-800 border-orange-200 dark:bg-orange-900/30 dark:text-orange-300 dark:border-orange-800',
  red: 'bg-red-50 text-red-800 border-red-200 dark:bg-red-900/30 dark:text-red-300 dark:border-red-800',
  neutral: 'bg-gray-100 text-gray-700 border-gray-200 dark:bg-gray-700 dark:text-gray-200 dark:border-gray-600',
};

// ─── Formatadores (formato brasileiro, §6.7 do guia) ─────────────────────────

/** DD/MM/AAAA. Aceita data pura (AAAA-MM-DD, sem fuso) ou data e hora ISO. */
export function formatDateBR(value: string | null | undefined): string {
  if (!value) return '';
  const pure = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value.trim());
  if (pure) return `${pure[3]}/${pure[2]}/${pure[1]}`;
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return '';
  return d.toLocaleDateString('pt-BR');
}

/** "23 anos (04/2003)" — usa `opening_display` do pipeline quando vier. */
export function formatOpening(c: Enrichment['company']): string {
  if (c.opening_display) return c.opening_display;
  const m = /^(\d{4})-(\d{2})/.exec(c.opening_date);
  if (!m) return c.years_open != null ? pluralYears(c.years_open) : '';
  let years = c.years_open;
  if (years == null) {
    const now = new Date();
    years = now.getFullYear() - Number(m[1]) - (now.getMonth() + 1 < Number(m[2]) ? 1 : 0);
  }
  return `${pluralYears(Math.max(0, years))} (${m[2]}/${m[1]})`;
}

const pluralYears = (n: number) => `${n} ${n === 1 ? 'ano' : 'anos'}`;

/** "R$ 500.000" — capital social sem centavos. */
export function formatShareCapital(value: number | null): string {
  if (value == null) return '';
  return new Intl.NumberFormat('pt-BR', {
    style: 'currency', currency: 'BRL', minimumFractionDigits: 0, maximumFractionDigits: 0,
  }).format(value);
}

export const formatRating = (value: number | null) =>
  value == null ? '' : value.toLocaleString('pt-BR', { minimumFractionDigits: 1, maximumFractionDigits: 1 });

export const formatCount = (value: number | null) => (value == null ? '' : value.toLocaleString('pt-BR'));

export const formatYesNo = (value: boolean | null) => (value == null ? '' : value ? 'Sim' : 'Não');

/** "@handle" sem duplicar o @ que o pipeline já manda. */
export const withAt = (handle: string) => (!handle ? '' : handle.startsWith('@') ? handle : `@${handle}`);

/** URL curta para exibir: sem esquema, sem "www." e sem barra final. */
export const shortUrl = (url: string) =>
  url.replace(/^https?:\/\//i, '').replace(/^www\./i, '').replace(/\/$/, '');

/** Só os dígitos, sem o 55/0 da frente — para comparar telefones. */
export const phoneDigits = (value: string) => value.replace(/\D/g, '').replace(/^(55|0)(?=\d{10,11}$)/, '');

/**
 * Telefone brasileiro para exibir: "+5516981680012" ou "16981680012" →
 * "(16) 98168-0012"; fixo → "(16) 3626-4212". Valor que não é só número
 * (já formatado, mascarado para viewer, estrangeiro) volta como veio.
 * Só muda a exibição; o valor salvo fica em E.164.
 */
export function formatPhoneBR(value: string | null | undefined): string {
  const raw = (value || '').trim();
  if (!raw) return '';
  if (!/^\+?[\d\s().-]+$/.test(raw)) return raw;
  let digits = raw.replace(/\D/g, '');
  if (raw.startsWith('+')) {
    if (!digits.startsWith('55')) return raw;
    digits = digits.slice(2);
  } else if (digits.length >= 12 && digits.startsWith('55')) {
    digits = digits.slice(2);
  } else if (digits.length === 11 && digits.startsWith('0')) {
    digits = digits.slice(1);
  }
  if (digits.length === 11) return `(${digits.slice(0, 2)}) ${digits.slice(2, 7)}-${digits.slice(7)}`;
  if (digits.length === 10) return `(${digits.slice(0, 2)}) ${digits.slice(2, 6)}-${digits.slice(6)}`;
  return raw;
}

/**
 * Máscara do CNPJ enquanto digita: `XX.XXX.XXX/XXXX-XX`. Aceita letras nas 12
 * primeiras posições (CNPJ alfanumérico de 2026), em maiúsculas.
 */
export function maskCnpj(value: string): string {
  const raw = value.toUpperCase().replace(/[^0-9A-Z]/g, '').slice(0, 14);
  const parts = [raw.slice(0, 2), raw.slice(2, 5), raw.slice(5, 8), raw.slice(8, 12), raw.slice(12, 14)];
  let out = parts[0];
  if (parts[1]) out += `.${parts[1]}`;
  if (parts[2]) out += `.${parts[2]}`;
  if (parts[3]) out += `/${parts[3]}`;
  if (parts[4]) out += `-${parts[4]}`;
  return out;
}

/** "Cidade/UF", "Cidade" ou "UF". */
export const cityUf = (city: string, state: string) => [city, state].filter(Boolean).join('/');

/** Plural simples: plural(1, 'lead', 'leads') → "1 lead". */
export const plural = (n: number, one: string, many: string) =>
  `${n.toLocaleString('pt-BR')} ${n === 1 ? one : many}`;
