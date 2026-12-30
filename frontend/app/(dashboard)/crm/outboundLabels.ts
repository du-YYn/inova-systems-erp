// Rótulos em português para códigos técnicos da automação de prospecção.
// Regra: se o código não estiver no mapa, devolve o próprio código.

export function plural(n: number, singular: string, pluralForm: string): string {
  return `${n.toLocaleString('pt-BR')} ${n === 1 ? singular : pluralForm}`;
}

function lookup(map: Record<string, string>, code: string | null | undefined): string {
  if (!code) return '';
  return map[code] ?? code;
}

export const PROVIDER_LABELS: Record<string, string> = {
  simulated: 'Simulado (sem envio real)',
  meta_cloud_api: 'WhatsApp oficial (Meta)',
  twilio_retell: 'Retell + Twilio',
  twilio_vapi: 'Vapi + Twilio',
  smartlead: 'Smartlead',
  instantly: 'Instantly',
  crm: 'CRM',
  anthropic: 'Anthropic (Claude)',
  openai: 'OpenAI',
  gemini: 'Google Gemini',
};

export const STATUS_LABELS: Record<string, string> = {
  queued: 'Na fila',
  sent: 'Enviado',
  delivered: 'Entregue',
  read: 'Lido',
  answered: 'Atendida',
  no_answer: 'Não atendida',
  voicemail: 'Caixa postal',
  busy: 'Ocupado',
  replied: 'Respondido',
  blocked: 'Bloqueado',
  failed: 'Falhou',
  uncertain: 'Incerto (não reenviado)',
};

export const REASON_LABELS: Record<string, string> = {
  global_kill_switch_off: 'Interruptor geral desligado',
  voice_kill_switch_off: 'Canal de ligação desligado',
  whatsapp_kill_switch_off: 'Canal de WhatsApp desligado',
  email_kill_switch_off: 'Canal de e-mail desligado',
  opt_out_suppressed: 'Lead pediu descadastro',
  cadence_stopped_opt_out: 'Cadência parada por descadastro',
  outside_operational_window: 'Fora do horário de envio',
  voice_daily_cap_reached: 'Limite diário de ligações atingido',
  whatsapp_daily_cap_reached: 'Limite diário de WhatsApp atingido',
  email_daily_cap_reached: 'Limite diário de e-mails atingido',
  exclusivity_conflict_whatsapp_api: 'Lead já está na abordagem por WhatsApp (não recebe ligação)',
  exclusivity_conflict_voice: 'Lead já está na abordagem por ligação (não recebe WhatsApp frio)',
  whatsapp_opt_in_required: 'Falta a autorização do lead para WhatsApp',
  whatsapp_24h_window_closed: 'Janela de 24 horas do WhatsApp fechada (só com modelo aprovado)',
  provider_error: 'Erro no provedor',
  provider_not_configured: 'Provedor sem configuração',
  dispatched: 'Ligação enviada',
  sent: 'Enviado',
  universal_opt_out: 'Descadastro em todos os canais',
  llm_failure: 'Falha na IA (conversa passada para humano)',
  llm_timeout: 'A IA demorou demais para responder',
  llm_http_error: 'Erro de comunicação com a IA',
  llm_network: 'Sem conexão com a IA',
  llm_auth: 'Chave da IA recusada',
  llm_rate_limited: 'IA com excesso de pedidos',
  llm_invalid_output: 'A IA respondeu fora das regras',
  llm_invalid_response: 'Resposta inválida do provedor de IA',
  llm_budget_exceeded: 'Limite diário de uso da IA atingido',
  email_enrolled: 'Lead inscrito na campanha de e-mail',
  email_provider_stop: 'Parada enviada ao provedor de e-mail',
  webhook_processing_failed: 'Falha ao processar evento recebido',
  reminder_d1: 'Lembrete da véspera',
  reminder_d0: 'Lembrete do dia',
};

export const ERROR_KIND_LABELS: Record<string, string> = {
  timeout: 'Tempo esgotado',
  network: 'Sem conexão',
  auth: 'Credencial recusada',
  rate_limited: 'Limite do provedor',
  invalid_request: 'Pedido recusado pelo provedor',
  server_error: 'Erro no servidor do provedor',
  unavailable: 'Provedor indisponível',
  invalid_response: 'Resposta inválida do provedor',
  not_configured: 'Faltam variáveis de ambiente',
  outside_24h_window: 'Fora da janela de 24h',
  budget_exceeded: 'Limite diário atingido',
  invalid_output: 'Resposta fora das regras',
  http_error: 'Erro de comunicação com o provedor',
};

export const INTENT_LABELS: Record<string, string> = {
  prompt_injection_blocked: 'Tentativa de manipular a assistente (bloqueada)',
  opt_out: 'Pedido de descadastro',
  irritation: 'Irritação',
  legal_threat: 'Reclamação formal / ameaça legal',
  audio_received: 'Áudio recebido',
  media_received: 'Arquivo recebido',
  robot_disclosure: 'Perguntou se é robô',
  robot_question: 'Perguntou se é robô',
  human_handoff: 'Pediu para falar com pessoa',
  human_request: 'Pediu para falar com pessoa',
  pricing_question: 'Perguntou preço',
  off_topic: 'Fora do assunto',
  polite_refusal: 'Recusou',
  refusal: 'Recusou',
  slot_confirmed: 'Escolheu horário',
  slot_choice: 'Escolheu horário',
  ambiguous_time: 'Horário ambíguo',
  qualify_stage_1: 'Qualificação: etapa 1',
  qualify_stage_2: 'Qualificação: etapa 2',
  pre_qualified_offer_slots: 'Pré-qualificado: horários oferecidos',
  human_handling: 'Em atendimento humano',
  opted_out: 'Lead já descadastrado (sem resposta)',
  reply_not_allowed: 'Automação sem permissão para responder (mensagem registrada)',
  llm_failure: 'Falha na IA',
  greeting: 'Saudação',
  qualification: 'Qualificação',
  pain_shared: 'Contou a dor',
  scheduling: 'Agendamento',
  competitor: 'Citou concorrente',
  personal_data: 'Dados pessoais',
  other: 'Outro',
};

export const ACTION_LABELS: Record<string, string> = {
  blocked_injection: 'Bloqueou e respondeu de forma neutra',
  universal_opt_out: 'Descadastrou de todos os canais',
  opt_out: 'Descadastrou de todos os canais',
  apologize_and_pause: 'Pediu desculpas e pausou',
  handoff_audio: 'Passou o áudio para humano',
  handoff_media: 'Passou o arquivo para humano',
  handoff_legal: 'Passou para humano (assunto sensível)',
  disclose_ai: 'Disse que é assistente virtual',
  handoff_human: 'Passou para humano',
  redirect_to_diagnostic: 'Explicou que o preço vem após o diagnóstico',
  polite_redirect: 'Voltou ao assunto com gentileza',
  close_politely: 'Encerrou com cordialidade',
  meeting_scheduled: 'Agendou a reunião',
  confirm_slot: 'Agendou a reunião',
  clarify_slot: 'Pediu para escolher entre os 2 horários',
  ask_pain: 'Perguntou sobre ferramentas e planilhas',
  ask_visibility: 'Perguntou como acompanha a operação',
  offer_two_slots: 'Ofereceu 2 horários',
  offer_slots: 'Ofereceu 2 horários',
  reply: 'Respondeu',
  ask_question: 'Fez pergunta de qualificação',
  no_reply: 'Não respondeu (humano no comando)',
};

export const ENGINE_LABELS: Record<string, string> = {
  llm: 'Modelo de IA',
  deterministic: 'Regras fixas (reserva)',
};

export const FALLBACK_LABELS: Record<string, string> = {
  llm_disabled: 'IA desligada no painel',
  llm_not_configured: 'Modelo de IA não configurado no servidor',
  llm_missing_key: 'Sem chave do modelo de IA no servidor',
  llm_missing_model: 'Modelo de IA não informado no servidor',
  llm_unknown_provider: 'Provedor de IA desconhecido',
  llm_invalid_model: 'Nome do modelo de IA inválido no servidor',
};

export const providerLabel = (c: string) => lookup(PROVIDER_LABELS, c);
export const statusLabel = (c: string) => lookup(STATUS_LABELS, c);
export const errorKindLabel = (c: string) => lookup(ERROR_KIND_LABELS, c);
export const intentLabel = (c: string) => lookup(INTENT_LABELS, c);
export const actionLabel = (c: string) => lookup(ACTION_LABELS, c);
export const engineLabel = (c: string) => lookup(ENGINE_LABELS, c);
export const fallbackLabel = (c: string) => lookup(FALLBACK_LABELS, c);

export function reasonLabel(code: string | null | undefined): string {
  if (!code) return '';
  const step = /^email_step_(\d+)$/.exec(code);
  if (step) return `E-mail do passo ${step[1]} enviado`;
  return REASON_LABELS[code] ?? code;
}
