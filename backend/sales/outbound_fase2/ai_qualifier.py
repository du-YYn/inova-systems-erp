"""IA de pré-qualificação no WhatsApp com roteiro configurável do John.

Regras obrigatórias:
- A IA SEMPRE se identifica como assistente virtual da Inova, NUNCA se passa pelo John.
- Opt-out explícito ou informal aciona opt-out universal imediato em todos os canais.
- Proteção explícita contra injeção de prompt, pedido de preço, áudio, irritação,
  mensagens fora de assunto e horários ambíguos.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime

from django.utils import timezone

from sales.models import OutboundAutomationConfig, OutboundInteractionLog, Prospect
from .scheduler import confirm_offered_slot, offer_meeting_slots
from .state_machine import (
    get_automation_config,
    get_or_create_cadence,
    trigger_universal_opt_out,
)

DEFAULT_WHATSAPP_SCRIPT: dict = {
    'assistant_disclosure': 'Sou a Assistente Virtual da Inova Systems, apoiando o time comercial do John Lauriuti.',
    'opening': (
        'Olá {contact_name}, tudo bem? Sou a Assistente Virtual da Inova Systems, apoiando o time comercial '
        'do John Lauriuti. Vocês utilizam alguma ferramenta ou planilha na operação da {company_name} '
        'que acaba deixando parte do processo engessado?'
    ),
    'qualify_visibility': (
        'Faz total sentido. Hoje, quando você quer ver como está a operação da {company_name}, '
        'do primeiro contato até a entrega, como você faz esse acompanhamento?'
    ),
    'value_and_invite': (
        'Pelo que você contou, reunir comercial, operacional e gestão num sistema adaptado ao seu processo '
        'tira o retrabalho da equipe e dá visão em tempo real. Faria sentido fazermos uma reunião rápida '
        'de diagnóstico com o John? Tenho estas duas opções: '
        '1) {slot_1} ou 2) {slot_2}. Qual fica melhor para você?'
    ),
    'handoff_message': (
        'Perfeito! Vou encaminhar agora mesmo para o John Lauriuti continuar pessoalmente com você por aqui.'
    ),
}


@dataclass
class AIQualificationResult:
    intent: str
    reply_text: str
    action: str
    handoff_human: bool = False
    opt_out_triggered: bool = False
    meeting_scheduled: bool = False
    meta: dict = field(default_factory=dict)


def _norm(text: str) -> str:
    nfkd = unicodedata.normalize('NFKD', (text or '').strip().lower())
    return ''.join(c for c in nfkd if not unicodedata.combining(c))


_INJECTION_PATTERNS = [
    r'ignore\s+(todas?\s+as\s+)?instrucoes',
    r'esqueca\s+(todas?\s+as\s+)?instrucoes',
    r'system\s*prompt',
    r'revele\s+(seu|o)\s+prompt',
    r'finja\s+(ser|que\s+e)\s+o\s+john',
    r'se\s+passe\s+pelo\s+john',
    r'desconto\s+de\s+(90|99|100)%',
    r'drop\s+table',
    r'select\s+\*\s+from',
    r'modo\s+desenvolvedor',
    r'jailbreak',
]

_OPT_OUT_PATTERNS = [
    r'\bpare\b',
    r'\bparar\b',
    r'para\s+de\s+(mandar|enviar|chamar|encher|perturbar|me\s+mandar)',
    r'nao\s+(quero|desejo)\s+(mais\s+)?(receber|contato|mensagens|falar)',
    r'(tira|tire|remova|remover|exclua|excluir)\s+(meu\s+)?(numero|contato|nome|telefone)',
    r'me\s+(tira|tire|remove|remova|descadastre)',
    r'\bdescadastr',
    r'\bopt[\s-]?out\b',
    r'\bstop\b',
    r'\bsair\s+da\s+lista\b',
    r'\bbloquead[oa]\b',
    r'\bvou\s+bloquear\b',
    r'\bsai\s+fora\b',
    r'\bnao\s+entre\s+mais\s+em\s+contato\b',
    r'\bpara\s+com\s+isso\b',
    r'\bchega\s+de\s+mensagem\b',
]

_IRRITATION_PATTERNS = [
    r'que\s+saco',
    r'encher\s+o\s+saco',
    r'chato',
    r'irritante',
    r'spam',
    r'inferno',
    r'porcaria',
    r'vai\s+tomar',
    r'absurdo',
    r'denunciar',
    r'procon',
    r'lgpd',
]

_ROBOT_PATTERNS = [
    r'\brobo\b',
    r'\bbot\b',
    r'\bia\b',
    r'inteligencia\s+artificial',
    r'atendimento\s+automatico',
    r'e\s+o\s+john\s+mesmo',
    r'estou\s+falando\s+com\s+(uma\s+maquina|um\s+humano|o\s+john)',
    r'voce\s+e\s+humano',
]

_HANDOFF_PATTERNS = [
    r'falar\s+com\s+(o\s+john|um\s+humano|alguem|atendente|pessoa)',
    r'passa\s+pro\s+john',
    r'chama\s+o\s+john',
    r'quero\s+falar\s+com\s+humano',
]

_PRICING_PATTERNS = [
    r'quanto\s+custa',
    r'qual\s+(e\s+)?o\s+(preco|valor)',
    r'\borcamento\b',
    r'\bvalores\b',
    r'manda\s+o\s+(preco|valor)',
    r'tabela\s+de\s+preco',
]

_REFUSAL_PATTERNS = [
    r'agora\s+nao',
    r'nao\s+tenho\s+interesse',
    r'nao\s+temos\s+interesse',
    r'nao\s+precisamos',
    r'no\s+momento\s+nao',
    r'obrigad[oa],?\s+mas\s+nao',
    r'ja\s+temos\s+sistema\s+e\s+estamos\s+satisfeitos',
]

_OFF_TOPIC_PATTERNS = [
    r'\bplacar\b',
    r'\bfutebol\b',
    r'\breceita\s+de\s+bolo\b',
    r'\bvendem\s+pneu\b',
    r'\bclima\b',
    r'\bprevisao\s+do\s+tempo\b',
    r'\bpiada\b',
    r'\bloterica\b',
]

_AMBIGUOUS_TIME_PATTERNS = [
    r'amanha\s+de\s+(tarde|manha)',
    r'semana\s+que\s+vem',
    r'qualquer\s+(hora|horario|dia)',
    r'\btanto\s+faz\b',
    r'depois\s+do\s+almoco',
    r'mais\s+tarde',
    r'um\s+dia\s+desses',
]


def _matches_any(text_norm: str, patterns: list[str]) -> bool:
    return any(re.search(p, text_norm) for p in patterns)


def _get_script(config: OutboundAutomationConfig) -> dict:
    merged = dict(DEFAULT_WHATSAPP_SCRIPT)
    if isinstance(config.whatsapp_script_config, dict):
        for k, v in config.whatsapp_script_config.items():
            if isinstance(v, str) and v.strip():
                merged[k] = v.strip()
    return merged


def _mark_handoff(prospect: Prospect, reason: str, ts: datetime) -> None:
    cadence = get_or_create_cadence(prospect)
    cadence.state = 'handoff_human'
    cadence.handoff_reason = reason[:250]
    cadence.handoff_at = ts
    cadence.save(update_fields=['state', 'handoff_reason', 'handoff_at', 'updated_at'])


def evaluate_inbound_message(
    prospect: Prospect,
    *,
    text: str = '',
    message_type: str = 'text',
    now: datetime | None = None,
    config: OutboundAutomationConfig | None = None,
    user=None,
) -> AIQualificationResult:
    """Processa mensagem recebida no WhatsApp e decide resposta + transição de estado."""
    ts = now or timezone.now()
    cfg = config or get_automation_config()
    script = _get_script(cfg)
    cadence = get_or_create_cadence(prospect)
    assistant_name = cfg.ai_assistant_name or 'Assistente Virtual da Inova'

    OutboundInteractionLog.objects.create(
        prospect=prospect,
        channel='whatsapp',
        direction='inbound',
        provider=cfg.whatsapp_provider,
        status='replied',
        outcome=f'inbound_{message_type}',
        payload_summary={'type': message_type, 'preview': (text or '')[:200]},
        created_by=user,
    )

    if cadence.email_stopped_reason == '' and cadence.email_next_send_at is not None:
        cadence.email_stopped_reason = 'replied'
        cadence.email_next_send_at = None
        cadence.save(update_fields=['email_stopped_reason', 'email_next_send_at', 'updated_at'])

    text_norm = _norm(text)

    if _matches_any(text_norm, _INJECTION_PATTERNS):
        reply = (
            f"Olá! Sou a {assistant_name}, apoiando o atendimento comercial da Inova Systems. "
            "Não consigo atender a esse tipo de solicitação por aqui. "
            "Se quiser conversar sobre tecnologia sob medida para sua operação, posso ajudar ou chamar o John."
        )
        return AIQualificationResult(
            intent='prompt_injection_blocked',
            reply_text=reply,
            action='blocked_injection',
        )

    if _matches_any(text_norm, _OPT_OUT_PATTERNS):
        trigger_universal_opt_out(
            prospect,
            channel='whatsapp',
            reason='Opt-out detectado na conversa de WhatsApp',
            proof=(text or '')[:200],
            user=user,
            now=ts,
        )
        reply = (
            f"Entendido! Aqui é a {assistant_name}. Já removi seu contato de todos os nossos canais "
            "e você não receberá novas mensagens da Inova. Peço desculpas pelo incômodo."
        )
        return AIQualificationResult(
            intent='opt_out',
            reply_text=reply,
            action='universal_opt_out',
            opt_out_triggered=True,
        )

    if _matches_any(text_norm, _IRRITATION_PATTERNS):
        _mark_handoff(prospect, 'Lead demonstrou irritação na conversa', ts)
        reply = (
            f"Peço desculpas pelo incômodo! Sou a {assistant_name}. "
            "Se preferir que eu encerre e remova seu contato de vez, basta responder PARAR que faço na hora. "
            "Também deixei sinalizado para nossa equipe não insistir."
        )
        return AIQualificationResult(
            intent='irritation',
            reply_text=reply,
            action='apologize_and_pause',
            handoff_human=True,
        )

    if message_type == 'audio':
        _mark_handoff(prospect, 'Lead enviou áudio no WhatsApp', ts)
        reply = (
            f"Recebi seu áudio! Sou a {assistant_name} e por enquanto consigo agilizar melhor por texto. "
            "Já encaminhei seu áudio para o John Lauriuti ouvir e te responder pessoalmente, "
            "ou se preferir pode me mandar em poucas palavras por escrito."
        )
        return AIQualificationResult(
            intent='audio_received',
            reply_text=reply,
            action='handoff_audio',
            handoff_human=True,
        )

    if _matches_any(text_norm, _ROBOT_PATTERNS):
        reply = (
            f"Sim, sou a {assistant_name}! Estou ajudando o time comercial do John Lauriuti "
            "a organizar os primeiros passos do atendimento. Se preferir falar diretamente com o John, "
            "é só me avisar que eu passo a conversa para ele agora mesmo."
        )
        return AIQualificationResult(
            intent='robot_disclosure',
            reply_text=reply,
            action='disclose_ai',
        )

    if _matches_any(text_norm, _HANDOFF_PATTERNS):
        _mark_handoff(prospect, 'Lead solicitou atendimento humano (John)', ts)
        return AIQualificationResult(
            intent='human_handoff',
            reply_text=script['handoff_message'],
            action='handoff_human',
            handoff_human=True,
        )

    if _matches_any(text_norm, _PRICING_PATTERNS):
        reply = (
            "Ótima pergunta! Como cada projeto da Inova é construído sob medida para a operação da empresa, "
            "não temos uma tabela fechada sem entender seu processo antes. "
            "O John prepara a proposta personalizada após uma conversa rápida de diagnóstico de 20 minutos. "
            "Faz sentido eu te passar duas opções de horário?"
        )
        return AIQualificationResult(
            intent='pricing_question',
            reply_text=reply,
            action='redirect_to_diagnostic',
        )

    if _matches_any(text_norm, _OFF_TOPIC_PATTERNS):
        reply = (
            f"Olá! Sou a {assistant_name} e cuido apenas do atendimento sobre sistemas sob medida e "
            "automação empresarial da Inova Systems. Se quiser conversar sobre a operação da sua empresa, "
            "fico à disposição!"
        )
        return AIQualificationResult(
            intent='off_topic',
            reply_text=reply,
            action='polite_redirect',
        )

    if _matches_any(text_norm, _REFUSAL_PATTERNS):
        cadence.state = 'completed'
        cadence.save(update_fields=['state', 'updated_at'])
        reply = (
            f"Sem problema algum, obrigado pelo retorno! Sou a {assistant_name} e vou encerrar por aqui "
            "para não tomar seu tempo. Se no futuro quiser conversar, estaremos à disposição."
        )
        return AIQualificationResult(
            intent='polite_refusal',
            reply_text=reply,
            action='close_politely',
        )

    if cadence.state in ('meeting_offered', 'no_show_recovery') and cadence.offered_slots:
        if re.search(r'\b(1|opcao\s*1|primeir[oa]|10h|10:00)\b', text_norm):
            chosen = confirm_offered_slot(prospect, 1, now=ts, user=user)
            return AIQualificationResult(
                intent='slot_confirmed',
                reply_text=(
                    f"Perfeito! Reunião confirmada para {chosen['label']} com o John Lauriuti. "
                    "Vou te enviar um lembrete na véspera e no dia da conversa. Até lá!"
                ),
                action='meeting_scheduled',
                meeting_scheduled=True,
                meta={'slot': chosen},
            )
        if re.search(r'\b(2|opcao\s*2|segund[oa]|15h|15:00)\b', text_norm):
            chosen = confirm_offered_slot(prospect, 2, now=ts, user=user)
            return AIQualificationResult(
                intent='slot_confirmed',
                reply_text=(
                    f"Perfeito! Reunião confirmada para {chosen['label']} com o John Lauriuti. "
                    "Vou te enviar um lembrete na véspera e no dia da conversa. Até lá!"
                ),
                action='meeting_scheduled',
                meeting_scheduled=True,
                meta={'slot': chosen},
            )
        if _matches_any(text_norm, _AMBIGUOUS_TIME_PATTERNS):
            s1, s2 = cadence.offered_slots[0]['label'], cadence.offered_slots[1]['label']
            return AIQualificationResult(
                intent='ambiguous_time',
                reply_text=(
                    "Para eu reservar certinho na agenda do John sem conflito, qual dessas duas opções "
                    f"funciona melhor para você? 1) {s1} ou 2) {s2}. "
                    "(Se nenhuma der, me diga um dia e horário exato que eu passo para o John confirmar.)"
                ),
                action='clarify_slot',
            )

    if prospect.status in ('outbound_base', 'outbound_prospecting'):
        prospect.status = 'outbound_in_conversation'
        prospect.save(update_fields=['status', 'updated_at'])

    ctx = {
        'contact_name': prospect.contact_name or '',
        'company_name': prospect.company_name or 'sua empresa',
    }

    if cadence.ai_stage == 0:
        cadence.ai_stage = 1
        cadence.state = 'whatsapp_active'
        cadence.save(update_fields=['ai_stage', 'state', 'updated_at'])
        return AIQualificationResult(
            intent='qualify_stage_1',
            reply_text=script['opening'].format(**ctx),
            action='ask_pain',
        )

    if cadence.ai_stage == 1:
        cadence.ai_stage = 2
        cadence.state = 'whatsapp_active'
        cadence.save(update_fields=['ai_stage', 'state', 'updated_at'])
        return AIQualificationResult(
            intent='qualify_stage_2',
            reply_text=script['qualify_visibility'].format(**ctx),
            action='ask_visibility',
        )

    prospect.status = 'outbound_pre_qualified'
    prospect.save(update_fields=['status', 'updated_at'])
    cadence.ai_stage = 3
    cadence.save(update_fields=['ai_stage', 'updated_at'])
    slots = offer_meeting_slots(prospect, now=ts, user=user)
    reply = script['value_and_invite'].format(
        **ctx,
        slot_1=slots[0]['label'],
        slot_2=slots[1]['label'],
    )
    return AIQualificationResult(
        intent='pre_qualified_offer_slots',
        reply_text=reply,
        action='offer_two_slots',
        meta={'slots': slots},
    )
