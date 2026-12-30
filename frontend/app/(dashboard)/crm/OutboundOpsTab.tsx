'use client';

import { useCallback, useEffect, useState } from 'react';
import {
  AlertTriangle,
  Bot,
  CheckCircle2,
  Clock,
  Mail,
  MessageSquare,
  Phone,
  Power,
  RefreshCw,
  Send,
  ShieldAlert,
  ShieldCheck,
  UserCheck,
} from 'lucide-react';
import { api, ApiError } from '@/lib/api';
import { Sensitive } from '@/components/ui/Sensitive';
import {
  actionLabel,
  engineLabel,
  errorKindLabel,
  fallbackLabel,
  intentLabel,
  plural,
  providerLabel,
  reasonLabel,
  statusLabel,
} from './outboundLabels';

interface OutboundConfig {
  id: number;
  global_enabled: boolean;
  voice_enabled: boolean;
  whatsapp_enabled: boolean;
  email_enabled: boolean;
  whatsapp_require_opt_in: boolean;
  ai_llm_enabled?: boolean;
  daily_cap_voice: number;
  daily_cap_whatsapp: number;
  daily_cap_email: number;
  window_start_hour: number;
  window_end_hour: number;
  window_timezone: string;
  allow_weekends: boolean;
  voice_provider: string;
  whatsapp_provider: string;
  email_provider: string;
  ai_assistant_name: string;
  updated_by_name: string;
  updated_at: string;
}

interface InteractionLogItem {
  id: number;
  prospect_id: number;
  company_name: string;
  channel: string;
  direction: string;
  provider: string;
  status: string;
  outcome: string;
  error_message: string;
  error_kind?: string;
  attempt?: number;
  next_retry_at?: string | null;
  created_at: string;
}

interface ProviderStatus {
  provider: string;
  ready: boolean;
  missing: string[];
}

interface LlmInfo {
  enabled_in_panel: boolean;
  configured: boolean;
  active: boolean;
  provider: string;
  model: string;
  status_reason: string;
  usage_today: {
    calls: number;
    call_limit: number;
    tokens: number;
    token_budget: number;
    failures: number;
    budget_blocks: number;
  };
}

interface CadenceItem {
  id: number;
  prospect_id: number;
  company_name: string;
  contact_name: string;
  state: string;
  exclusive_channel: string;
  whatsapp_opt_in_granted: boolean;
  email_step: number;
  email_stopped_reason: string;
  handoff_reason: string;
  handoff_at: string | null;
  last_error: string;
  updated_at: string;
}

interface OpsDashboardResponse {
  config: OutboundConfig;
  within_window_now: boolean;
  usage_today: {
    voice: { used: number; cap: number };
    whatsapp: { used: number; cap: number };
    email: { used: number; cap: number };
  };
  cadence_by_state: Record<string, number>;
  failures_count: number;
  blocked_count: number;
  handoff_count: number;
  uncertain_count?: number;
  llm?: LlmInfo;
  providers_status?: {
    voice?: ProviderStatus;
    whatsapp?: ProviderStatus;
    email?: ProviderStatus;
  };
  recent_failures: InteractionLogItem[];
  handoff_queue: CadenceItem[];
  recent_cadences: CadenceItem[];
  recent_logs: InteractionLogItem[];
}

interface SimulationReply {
  intent: string;
  reply_text: string;
  action: string;
  handoff_human: boolean;
  opt_out_triggered: boolean;
  meeting_scheduled: boolean;
  meta?: {
    engine?: string;
    fallback_reason?: string;
    // Preenchido quando a resposta veio de uma proteção automática (descadastro, manipulação, áudio...).
    guard?: string;
  };
}

function formatTime(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleTimeString('pt-BR', { hour: '2-digit', minute: '2-digit' });
}

const STATE_LABELS: Record<string, string> = {
  idle: 'Aguardando',
  queued: 'Na Fila',
  voice_active: 'Voz Ativa',
  whatsapp_active: 'WhatsApp Ativo',
  email_active: 'E-mail Ativo',
  pre_qualified: 'Pré-qualificado',
  meeting_offered: 'Horários Oferecidos',
  meeting_scheduled: 'Reunião Agendada',
  meeting_confirmed: 'Reunião Confirmada',
  no_show_recovery: 'Recuperar falta na reunião',
  handoff_human: 'Aguardando Humano',
  completed: 'Concluída',
  stopped_opt_out: 'Parada (descadastro)',
  failed: 'Falha Operacional',
};

const CHANNEL_LABELS: Record<string, string> = {
  voice: 'Voz / Ligação',
  whatsapp: 'WhatsApp',
  email: 'E-mail Frio',
  meeting: 'Agenda',
  system: 'Sistema',
};

function SwitchRow({
  label,
  description,
  checked,
  disabled,
  dangerWhenOn,
  onToggle,
}: {
  label: string;
  description: string;
  checked: boolean;
  disabled?: boolean;
  dangerWhenOn?: boolean;
  onToggle: () => void;
}) {
  return (
    <div className="flex items-center justify-between gap-4 py-3 border-b border-gray-100 dark:border-gray-700/60 last:border-b-0">
      <div className="min-w-0">
        <p className="text-sm font-medium text-gray-900 dark:text-gray-100">{label}</p>
        <p className="text-xs text-gray-500 dark:text-gray-400 mt-0.5">{description}</p>
      </div>
      <button
        type="button"
        role="switch"
        aria-checked={checked}
        aria-label={label}
        disabled={disabled}
        onClick={onToggle}
        className={`relative inline-flex h-6 w-11 shrink-0 cursor-pointer rounded-full border-2 border-transparent transition-colors duration-200 focus:outline-none focus:ring-2 focus:ring-accent-gold focus:ring-offset-2 disabled:opacity-50 ${
          checked
            ? dangerWhenOn
              ? 'bg-emerald-600'
              : 'bg-accent-gold'
            : 'bg-gray-300 dark:bg-gray-600'
        }`}
      >
        <span
          className={`pointer-events-none inline-block h-5 w-5 transform rounded-full bg-white shadow ring-0 transition duration-200 ${
            checked ? 'translate-x-5' : 'translate-x-0'
          }`}
        />
      </button>
    </div>
  );
}

export default function OutboundOpsTab() {
  const [data, setData] = useState<OpsDashboardResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [errorBanner, setErrorBanner] = useState<string | null>(null);
  const [feedbackBanner, setFeedbackBanner] = useState<string | null>(null);

  // Simulador local da IA
  const [simProspectId, setSimProspectId] = useState<string>('');
  const [simText, setSimText] = useState('');
  const [simType, setSimType] = useState<'text' | 'audio'>('text');
  const [simLoading, setSimLoading] = useState(false);
  const [simResult, setSimResult] = useState<SimulationReply | null>(null);

  const loadDashboard = useCallback(async () => {
    setLoading(true);
    setErrorBanner(null);
    try {
      const res = await api.get<OpsDashboardResponse>('/sales/outbound/ops-dashboard/');
      setData(res);
      if (!simProspectId && res.recent_cadences.length > 0) {
        setSimProspectId(String(res.recent_cadences[0].prospect_id));
      }
    } catch (err) {
      const msg = err instanceof ApiError ? err.message : 'Falha ao carregar painel operacional outbound.';
      setErrorBanner(msg);
    } finally {
      setLoading(false);
    }
  }, [simProspectId]);

  useEffect(() => {
    loadDashboard();
  }, [loadDashboard]);

  const patchConfig = async (patch: Partial<OutboundConfig>, label: string) => {
    setSaving(true);
    setErrorBanner(null);
    setFeedbackBanner(null);
    try {
      await api.patch<OutboundConfig>('/sales/outbound/config/', patch);
      setFeedbackBanner(`Configuração atualizada: ${label}.`);
      await loadDashboard();
    } catch (err) {
      const msg = err instanceof ApiError ? err.message : 'Não foi possível salvar a configuração.';
      setErrorBanner(msg);
    } finally {
      setSaving(false);
    }
  };

  const runSimulation = async () => {
    if (!simProspectId) {
      setErrorBanner('Selecione um prospect com cadência para testar o simulador local.');
      return;
    }
    setSimLoading(true);
    setErrorBanner(null);
    try {
      const res = await api.post<SimulationReply>(
        `/sales/outbound/prospects/${simProspectId}/ai-simulate/`,
        { text: simText, message_type: simType },
      );
      setSimResult(res);
      await loadDashboard();
    } catch (err) {
      const msg = err instanceof ApiError ? err.message : 'Falha ao executar simulação local da IA.';
      setErrorBanner(msg);
    } finally {
      setSimLoading(false);
    }
  };

  if (loading && !data) {
    return (
      <div className="space-y-4">
        <div className="h-24 rounded-xl bg-gray-100 dark:bg-gray-800 animate-pulse" />
        <div className="grid grid-cols-1 lg:grid-cols-3 gap-4">
          <div className="h-44 rounded-xl bg-gray-100 dark:bg-gray-800 animate-pulse" />
          <div className="h-44 rounded-xl bg-gray-100 dark:bg-gray-800 animate-pulse" />
          <div className="h-44 rounded-xl bg-gray-100 dark:bg-gray-800 animate-pulse" />
        </div>
      </div>
    );
  }

  const cfg = data?.config;

  return (
    <div className="space-y-6">
      {/* Banner de erro visível para o operador */}
      {errorBanner && (
        <div
          role="alert"
          className="flex items-start gap-3 p-4 rounded-xl border border-red-200 dark:border-red-800 bg-red-50 dark:bg-red-900/20 text-red-800 dark:text-red-200"
        >
          <AlertTriangle className="w-5 h-5 shrink-0 mt-0.5" />
          <div className="text-sm">
            <p className="font-semibold">Atenção operacional</p>
            <p className="mt-0.5">{errorBanner}</p>
          </div>
        </div>
      )}

      {feedbackBanner && (
        <div className="flex items-center gap-2 p-3 rounded-xl border border-emerald-200 dark:border-emerald-800 bg-emerald-50 dark:bg-emerald-900/20 text-emerald-800 dark:text-emerald-200 text-sm">
          <CheckCircle2 className="w-4 h-4 shrink-0" />
          <span>{feedbackBanner}</span>
        </div>
      )}

      {/* Cabeçalho de status geral e modo seguro */}
      {cfg && data && (
        <div
          className={`rounded-xl border p-4 sm:p-5 flex flex-col sm:flex-row sm:items-center justify-between gap-4 ${
            cfg.global_enabled
              ? 'border-emerald-200 dark:border-emerald-800 bg-emerald-50/70 dark:bg-emerald-900/15'
              : 'border-amber-200 dark:border-amber-800 bg-amber-50/70 dark:bg-amber-900/15'
          }`}
        >
          <div className="flex items-start gap-3">
            {cfg.global_enabled ? (
              <ShieldCheck className="w-6 h-6 text-emerald-600 dark:text-emerald-400 shrink-0 mt-0.5" />
            ) : (
              <ShieldAlert className="w-6 h-6 text-amber-600 dark:text-amber-400 shrink-0 mt-0.5" />
            )}
            <div>
              <div className="flex flex-wrap items-center gap-2">
                <h2 className="text-base font-semibold text-gray-900 dark:text-gray-100">
                  Automação da prospecção ativa: {cfg.global_enabled ? 'Ativa' : 'Desligada (Modo Seguro)'}
                </h2>
                <span className="inline-flex items-center gap-1 text-xs font-medium px-2.5 py-0.5 rounded-full bg-white/80 dark:bg-gray-800 text-gray-700 dark:text-gray-200 border border-gray-200 dark:border-gray-700">
                  <Clock className="w-3.5 h-3.5" />
                  Janela {String(cfg.window_start_hour).padStart(2, '0')}h às {String(cfg.window_end_hour).padStart(2, '0')}h ({data.within_window_now ? 'aberta agora' : 'fechada agora'})
                </span>
              </div>
              <p className="text-xs sm:text-sm text-gray-600 dark:text-gray-300 mt-1">
                Provedores atuais: Voz ({providerLabel(cfg.voice_provider)}), WhatsApp ({providerLabel(cfg.whatsapp_provider)}), E-mail ({providerLabel(cfg.email_provider)}). Identidade da IA: {cfg.ai_assistant_name}.
              </p>
              {(
                [
                  ['Voz', cfg.voice_provider, data.providers_status?.voice],
                  ['WhatsApp', cfg.whatsapp_provider, data.providers_status?.whatsapp],
                  ['E-mail', cfg.email_provider, data.providers_status?.email],
                ] as const
              )
                .filter(([, provider, st]) => st && !st.ready && provider !== 'simulated')
                .map(([label, , st]) => (
                  <p key={label} className="text-xs text-amber-700 dark:text-amber-300 mt-1">
                    {label}: faltam variáveis no servidor{st && st.missing.length > 0 ? `: ${st.missing.join(', ')}` : ''}
                  </p>
                ))}
            </div>
          </div>

          <button
            type="button"
            onClick={loadDashboard}
            disabled={loading}
            className="inline-flex items-center justify-center gap-2 px-3.5 py-2 rounded-lg text-sm font-medium bg-white dark:bg-gray-800 border border-gray-200 dark:border-gray-700 text-gray-700 dark:text-gray-200 hover:bg-gray-50 dark:hover:bg-gray-700 transition-colors shrink-0"
          >
            <RefreshCw className={`w-4 h-4 ${loading ? 'animate-spin' : ''}`} />
            Atualizar
          </button>
        </div>
      )}

      {/* KPIs de uso diário vs teto */}
      {data && (
        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
          {[
            { key: 'voice', label: 'Ligações hoje', icon: Phone, used: data.usage_today.voice.used, cap: data.usage_today.voice.cap },
            { key: 'whatsapp', label: 'WhatsApp hoje', icon: MessageSquare, used: data.usage_today.whatsapp.used, cap: data.usage_today.whatsapp.cap },
            { key: 'email', label: 'E-mails hoje', icon: Mail, used: data.usage_today.email.used, cap: data.usage_today.email.cap },
          ].map(({ key, label, icon: Icon, used, cap }) => {
            const pct = cap > 0 ? Math.min(100, Math.round((used / cap) * 100)) : 0;
            return (
              <div
                key={key}
                className="bg-white dark:bg-gray-800 border border-gray-200 dark:border-gray-700 rounded-xl p-4 shadow-card"
              >
                <div className="flex items-center justify-between text-gray-500 dark:text-gray-400 text-xs font-medium">
                  <span>{label}</span>
                  <Icon className="w-4 h-4 text-accent-gold" />
                </div>
                <div className="mt-2 flex items-baseline gap-1.5">
                  <span className="text-2xl font-bold text-gray-900 dark:text-gray-100">{used}</span>
                  <span className="text-xs text-gray-500 dark:text-gray-400">/ {cap} teto diário</span>
                </div>
                <div className="mt-3 h-2 w-full rounded-full bg-gray-100 dark:bg-gray-700 overflow-hidden">
                  <div
                    className={`h-full rounded-full transition-all ${pct >= 90 ? 'bg-red-500' : 'bg-accent-gold'}`}
                    style={{ width: `${pct}%` }}
                  />
                </div>
              </div>
            );
          })}

          <div className="bg-white dark:bg-gray-800 border border-gray-200 dark:border-gray-700 rounded-xl p-4 shadow-card">
            <div className="flex items-center justify-between text-gray-500 dark:text-gray-400 text-xs font-medium">
              <span>Falhas e fila humana</span>
              <AlertTriangle className={`w-4 h-4 ${data.failures_count > 0 ? 'text-red-500' : 'text-emerald-500'}`} />
            </div>
            <div className="mt-2 flex items-baseline gap-3">
              <div>
                <span className="text-2xl font-bold text-gray-900 dark:text-gray-100">{data.failures_count}</span>
                <span className="text-xs text-gray-500 dark:text-gray-400 ml-1">{data.failures_count === 1 ? 'falha' : 'falhas'}</span>
              </div>
              <div>
                <span className="text-2xl font-bold text-amber-600 dark:text-amber-400">{data.handoff_count}</span>
                <span className="text-xs text-gray-500 dark:text-gray-400 ml-1">aguardando humano</span>
              </div>
            </div>
            <p className="text-xs text-gray-500 dark:text-gray-400 mt-2">
              {plural(data.blocked_count, 'bloqueio preventivo', 'bloqueios preventivos')} por regra (descadastro, limite diário ou interruptor).
            </p>
            {(data.uncertain_count ?? 0) > 0 && (
              <p className="text-xs text-amber-700 dark:text-amber-300 mt-1">
                {plural(data.uncertain_count ?? 0, 'envio incerto', 'envios incertos')} (não reenviados).
              </p>
            )}
          </div>
        </div>
      )}

      {/* Grid principal: Interruptores + Falhas Visíveis */}
      {cfg && data && (
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
          {/* Interruptores de segurança */}
          <div className="bg-white dark:bg-gray-800 border border-gray-200 dark:border-gray-700 rounded-xl p-5 shadow-card">
            <div className="flex items-center gap-2 mb-3">
              <Power className="w-5 h-5 text-accent-gold" />
              <h3 className="text-base font-semibold text-gray-900 dark:text-gray-100">
                Interruptores de emergência e regras de contato
              </h3>
            </div>
            <p className="text-xs text-gray-500 dark:text-gray-400 mb-3">
              Todos os canais iniciam desligados por padrão. Alterações exigem perfil admin ou gerente e ficam auditadas.
            </p>

            <SwitchRow
              label="Interruptor geral"
              description="Desliga imediatamente todos os disparos automáticos em voz, WhatsApp e e-mail."
              checked={cfg.global_enabled}
              disabled={saving}
              dangerWhenOn
              onToggle={() => patchConfig({ global_enabled: !cfg.global_enabled }, 'Interruptor geral')}
            />
            <SwitchRow
              label="Canal de ligações com voz de IA"
              description={`Limite de ${cfg.daily_cap_voice} ligações por dia. Quem recebe ligação não recebe abordagem fria pelo WhatsApp.`}
              checked={cfg.voice_enabled}
              disabled={saving}
              onToggle={() => patchConfig({ voice_enabled: !cfg.voice_enabled }, 'Canal Voz')}
            />
            <SwitchRow
              label="Canal WhatsApp oficial"
              description={`Limite de ${cfg.daily_cap_whatsapp} mensagens automáticas por dia, no mesmo número do WhatsApp do celular.`}
              checked={cfg.whatsapp_enabled}
              disabled={saving}
              onToggle={() => patchConfig({ whatsapp_enabled: !cfg.whatsapp_enabled }, 'Canal WhatsApp')}
            />
            <SwitchRow
              label="Canal de e-mail (sequência nos dias 0, 1, 4 e 8)"
              description={`Limite de ${cfg.daily_cap_email} envios por dia, por ferramenta própria de e-mail (fora do Resend).`}
              checked={cfg.email_enabled}
              disabled={saving}
              onToggle={() => patchConfig({ email_enabled: !cfg.email_enabled }, 'Canal E-mail')}
            />
            <SwitchRow
              label="Exigir autorização do lead para WhatsApp"
              description="Padrão recomendado: dispara WhatsApp automático apenas para leads com prova registrada."
              checked={cfg.whatsapp_require_opt_in}
              disabled={saving}
              onToggle={() => patchConfig({ whatsapp_require_opt_in: !cfg.whatsapp_require_opt_in }, 'Exigência de autorização')}
            />
            <SwitchRow
              label="Responder com modelo de IA no WhatsApp"
              description="Com a chave configurada no servidor, a assistente usa o modelo de IA; sem chave, segue as regras fixas."
              checked={cfg.ai_llm_enabled ?? false}
              disabled={saving}
              onToggle={() => patchConfig({ ai_llm_enabled: !cfg.ai_llm_enabled }, 'Resposta com modelo de IA')}
            />
          </div>

          {/* Falhas e bloqueios visíveis para o operador */}
          <div className="bg-white dark:bg-gray-800 border border-gray-200 dark:border-gray-700 rounded-xl p-5 shadow-card flex flex-col">
            <div className="flex items-center justify-between gap-2 mb-3">
              <div className="flex items-center gap-2">
                <AlertTriangle className="w-5 h-5 text-red-500" />
                <h3 className="text-base font-semibold text-gray-900 dark:text-gray-100">
                  Falhas e Bloqueios Recentes
                </h3>
              </div>
              <span className="text-xs font-medium px-2 py-0.5 rounded-full bg-gray-100 dark:bg-gray-700 text-gray-600 dark:text-gray-300">
                {plural(data.recent_failures.length, 'evento', 'eventos')}
              </span>
            </div>

            {data.recent_failures.length === 0 ? (
              <div className="flex-1 flex flex-col items-center justify-center text-center py-8 text-gray-400 dark:text-gray-500">
                <CheckCircle2 className="w-8 h-8 text-emerald-500 mb-2" />
                <p className="text-sm font-medium text-gray-700 dark:text-gray-300">Nenhuma falha registrada</p>
                <p className="text-xs mt-1">Qualquer erro de provedor ou bloqueio de regra aparecerá aqui na hora.</p>
              </div>
            ) : (
              <div className="space-y-2.5 max-h-80 overflow-y-auto pr-1">
                {data.recent_failures.map(item => (
                  <div
                    key={item.id}
                    className={`p-3 rounded-lg border text-xs ${
                      item.status === 'failed'
                        ? 'border-red-200 dark:border-red-800/70 bg-red-50/70 dark:bg-red-900/15'
                        : 'border-amber-200 dark:border-amber-800/70 bg-amber-50/70 dark:bg-amber-900/15'
                    }`}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="font-semibold text-gray-900 dark:text-gray-100 truncate">
                        <Sensitive>{item.company_name || `Lead #${item.prospect_id}`}</Sensitive>
                      </span>
                      <span className="shrink-0 tracking-wide text-[10px] font-bold px-1.5 py-0.5 rounded bg-white/80 dark:bg-gray-800 text-gray-700 dark:text-gray-300">
                        {CHANNEL_LABELS[item.channel] || item.channel} · {statusLabel(item.status)}
                      </span>
                    </div>
                    <p className="text-gray-700 dark:text-gray-300 mt-1">
                      {reasonLabel(item.outcome) || item.error_message || item.outcome}
                    </p>
                    {(item.status === 'failed' || item.status === 'uncertain') &&
                      item.error_message &&
                      item.error_message !== item.outcome && (
                        <p className="text-gray-500 dark:text-gray-400 mt-0.5">
                          {item.error_kind ? `${errorKindLabel(item.error_kind)}: ` : ''}
                          {item.error_message}
                        </p>
                      )}
                    {item.status === 'uncertain' && (
                      <p className="text-amber-700 dark:text-amber-300 mt-0.5">
                        Pode ter sido entregue; confira antes de reenviar.
                      </p>
                    )}
                    {item.next_retry_at && (
                      <p className="text-gray-500 dark:text-gray-400 mt-0.5">
                        Nova tentativa automática às {formatTime(item.next_retry_at)}.
                      </p>
                    )}
                  </div>
                ))}
              </div>
            )}
          </div>
        </div>
      )}

      {/* Assistente com IA */}
      {data?.llm && (
        <div className="bg-white dark:bg-gray-800 border border-gray-200 dark:border-gray-700 rounded-xl p-5 shadow-card">
          <div className="flex flex-wrap items-center justify-between gap-2 mb-3">
            <div className="flex items-center gap-2">
              <Bot className="w-5 h-5 text-accent-gold" />
              <h3 className="text-base font-semibold text-gray-900 dark:text-gray-100">Assistente com IA</h3>
            </div>
            <span
              className={`text-xs font-medium px-2.5 py-0.5 rounded-full ${
                data.llm.active
                  ? 'bg-emerald-100 dark:bg-emerald-900/40 text-emerald-800 dark:text-emerald-200'
                  : 'bg-amber-100 dark:bg-amber-900/40 text-amber-800 dark:text-amber-200'
              }`}
            >
              {data.llm.active
                ? `Ativa com ${data.llm.model} (${providerLabel(data.llm.provider)})`
                : `Usando regras fixas: ${fallbackLabel(data.llm.status_reason) || 'motivo não informado'}`}
            </span>
          </div>
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
            {[
              {
                key: 'calls',
                label: 'Chamadas hoje',
                used: data.llm.usage_today.calls,
                cap: data.llm.usage_today.call_limit,
              },
              {
                key: 'tokens',
                label: 'Tokens hoje',
                used: data.llm.usage_today.tokens,
                cap: data.llm.usage_today.token_budget,
              },
            ].map(({ key, label, used, cap }) => {
              const pct = cap > 0 ? Math.min(100, Math.round((used / cap) * 100)) : 0;
              return (
                <div key={key}>
                  <div className="flex items-baseline justify-between text-xs text-gray-500 dark:text-gray-400">
                    <span className="font-medium">{label}</span>
                    <span>
                      <span className="text-base font-bold text-gray-900 dark:text-gray-100">
                        {used.toLocaleString('pt-BR')}
                      </span>{' '}
                      / {cap.toLocaleString('pt-BR')}
                    </span>
                  </div>
                  <div
                    className="mt-2 h-2 w-full rounded-full bg-gray-100 dark:bg-gray-700 overflow-hidden"
                    role="progressbar"
                    aria-label={label}
                    aria-valuemin={0}
                    aria-valuemax={100}
                    aria-valuenow={pct}
                  >
                    <div
                      className={`h-full rounded-full transition-all ${pct >= 90 ? 'bg-red-500' : 'bg-accent-gold'}`}
                      style={{ width: `${pct}%` }}
                    />
                  </div>
                </div>
              );
            })}
          </div>
          <p className="text-xs text-gray-500 dark:text-gray-400 mt-3">
            {plural(data.llm.usage_today.failures, 'falha', 'falhas')} hoje
            {data.llm.usage_today.budget_blocks > 0
              ? `; ${plural(data.llm.usage_today.budget_blocks, 'bloqueio', 'bloqueios')} por limite diário`
              : ''}
            .
          </p>
        </div>
      )}

      {/* Grid secundário: Fila de atendimento humano + Simulador Local da IA */}
      {data && (
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
          {/* Fila de Handoff Humano */}
          <div className="bg-white dark:bg-gray-800 border border-gray-200 dark:border-gray-700 rounded-xl p-5 shadow-card">
            <div className="flex items-center gap-2 mb-3">
              <UserCheck className="w-5 h-5 text-accent-gold" />
              <h3 className="text-base font-semibold text-gray-900 dark:text-gray-100">
                Fila de atendimento humano (John)
              </h3>
            </div>
            {data.handoff_queue.length === 0 ? (
              <p className="text-sm text-gray-500 dark:text-gray-400 py-6 text-center">
                Nenhum lead aguardando intervenção humana no momento.
              </p>
            ) : (
              <div className="space-y-2.5 max-h-72 overflow-y-auto pr-1">
                {data.handoff_queue.map(item => (
                  <div
                    key={item.id}
                    className="p-3 rounded-lg border border-gray-200 dark:border-gray-700 bg-gray-50/70 dark:bg-gray-900/30"
                  >
                    <div className="flex items-center justify-between gap-2">
                      <p className="text-sm font-medium text-gray-900 dark:text-gray-100 truncate">
                        <Sensitive>{item.company_name}</Sensitive>
                      </p>
                      <span className="text-[11px] font-medium px-2 py-0.5 rounded-full bg-amber-100 dark:bg-amber-900/40 text-amber-800 dark:text-amber-200 shrink-0">
                        {STATE_LABELS[item.state] || item.state}
                      </span>
                    </div>
                    <p className="text-xs text-gray-600 dark:text-gray-400 mt-1">
                      Motivo: {reasonLabel(item.handoff_reason) || 'Solicitado pelo lead'}
                    </p>
                  </div>
                ))}
              </div>
            )}
          </div>

          {/* Simulador Local da IA de Pré-qualificação */}
          <div className="bg-white dark:bg-gray-800 border border-gray-200 dark:border-gray-700 rounded-xl p-5 shadow-card">
            <div className="flex items-center gap-2 mb-2">
              <Bot className="w-5 h-5 text-accent-gold" />
              <h3 className="text-base font-semibold text-gray-900 dark:text-gray-100">
                Simulador Local da IA (Sem Envio Externo)
              </h3>
            </div>
            <p className="text-xs text-gray-500 dark:text-gray-400 mb-3">
              Usa o mesmo motor da conversa real (modelo de IA, se ligado), não envia nada ao lead e não altera o cadastro. Teste respostas fora do roteiro: descadastro informal, preço, &quot;é robô?&quot;, áudio, tentativas de manipular a assistente.
            </p>

            <div className="space-y-3">
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
                <select
                  aria-label="Selecionar lead para simulação"
                  value={simProspectId}
                  onChange={e => setSimProspectId(e.target.value)}
                  className="w-full rounded-lg border border-gray-300 dark:border-gray-600 bg-white dark:bg-gray-900 px-3 py-2 text-sm text-gray-900 dark:text-gray-100"
                >
                  <option value="">Selecione uma cadência...</option>
                  {data.recent_cadences.map(c => (
                    <option key={c.id} value={String(c.prospect_id)}>
                      {c.company_name} ({STATE_LABELS[c.state] || c.state})
                    </option>
                  ))}
                </select>

                <select
                  aria-label="Tipo de mensagem simulada"
                  value={simType}
                  onChange={e => setSimType(e.target.value as 'text' | 'audio')}
                  className="w-full rounded-lg border border-gray-300 dark:border-gray-600 bg-white dark:bg-gray-900 px-3 py-2 text-sm text-gray-900 dark:text-gray-100"
                >
                  <option value="text">Mensagem de texto</option>
                  <option value="audio">Áudio recebido</option>
                </select>
              </div>

              <div className="flex gap-2">
                <input
                  type="text"
                  value={simText}
                  onChange={e => setSimText(e.target.value)}
                  placeholder="Ex.: Quanto custa? / Você é robô? / Para de mandar mensagem"
                  className="flex-1 min-w-0 rounded-lg border border-gray-300 dark:border-gray-600 bg-white dark:bg-gray-900 px-3 py-2 text-sm text-gray-900 dark:text-gray-100"
                />
                <button
                  type="button"
                  onClick={runSimulation}
                  disabled={simLoading}
                  className="inline-flex items-center gap-1.5 px-4 py-2 rounded-lg bg-accent-gold text-white text-sm font-medium hover:opacity-90 disabled:opacity-50 shrink-0"
                >
                  <Send className="w-4 h-4" />
                  Simular
                </button>
              </div>

              {simResult && (
                <div className="p-3 rounded-lg border border-gray-200 dark:border-gray-700 bg-gray-50 dark:bg-gray-900/50 text-xs space-y-1.5">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="font-semibold text-gray-900 dark:text-gray-100">
                      Intenção: {intentLabel(simResult.intent)}
                    </span>
                    <span className="px-2 py-0.5 rounded bg-gray-200 dark:bg-gray-700 text-gray-700 dark:text-gray-200">
                      Ação: {actionLabel(simResult.action)}
                    </span>
                    {simResult.meta?.engine && (
                      <span className="px-2 py-0.5 rounded bg-gray-200 dark:bg-gray-700 text-gray-700 dark:text-gray-200">
                        {simResult.meta.guard
                          ? 'Quem respondeu: proteção automática (resposta fixa)'
                          : `Quem respondeu: ${engineLabel(simResult.meta.engine)}${
                              simResult.meta.fallback_reason
                                ? ` (${fallbackLabel(simResult.meta.fallback_reason) || reasonLabel(simResult.meta.fallback_reason)})`
                                : ''
                            }`}
                      </span>
                    )}
                    {simResult.opt_out_triggered && (
                      <span className="px-2 py-0.5 rounded bg-red-100 dark:bg-red-900/40 text-red-700 dark:text-red-300 font-semibold">
                        Descadastro feito em todos os canais
                      </span>
                    )}
                    {simResult.handoff_human && (
                      <span className="px-2 py-0.5 rounded bg-amber-100 dark:bg-amber-900/40 text-amber-800 dark:text-amber-200 font-semibold">
                        Passada para humano
                      </span>
                    )}
                  </div>
                  <p className="text-gray-700 dark:text-gray-300 leading-relaxed">{simResult.reply_text}</p>
                </div>
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
