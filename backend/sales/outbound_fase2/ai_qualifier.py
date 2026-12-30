"""Assistente de pré-qualificação no WhatsApp com roteiro configurável do John.

Regras obrigatórias:
- A assistente SEMPRE se identifica como assistente virtual da Inova e NUNCA se passa pelo John.
- Descadastro explícito ou informal aciona o opt-out universal imediato em todos os canais.
- Proteção contra injeção de prompt, irritação, áudio/arquivo e pedido de humano ANTES do
  modelo; validação da resposta DEPOIS do modelo (ai_guards / ai_engine).

Motor: modelo de linguagem (ADR-007) quando o interruptor do painel está ligado e as
variáveis de ambiente estão completas; senão, as regras fixas abaixo (reserva), com o
motivo registrado no log.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime

from django.db import transaction
from django.utils import timezone

from sales.models import OutboundAutomationConfig, OutboundInteractionLog, Prospect
from .ai_engine import append_turn, run_llm_turn
from .ai_guards import (
    MEDIA_TYPES,
    detect_human_request,
    detect_injection,
    detect_opt_out,
    detect_robot_question,
    detect_strong_irritation,
    ensure_disclosure,
    has_disclosure,
    mask_personal_data,
    norm,
    truncate_for_model,
)
from .ai_types import AIQualificationResult
from .llm import LLMResolution, UsageCountingAdapter, record_llm_usage, resolve_llm
from .scheduler import confirm_offered_slot, offer_meeting_slots
from .state_machine import (
    get_automation_config,
    get_or_create_cadence,
    is_prospect_suppressed,
    mark_handoff,
    trigger_universal_opt_out,
)

__all__ = ['DEFAULT_WHATSAPP_SCRIPT', 'AIQualificationResult', 'evaluate_inbound_message', 'simulate_inbound_message']

logger = logging.getLogger('sales.outbound')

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
    # Mensagens de base do roteiro do John (doc 29/12/2026), adaptadas para a assistente
    # falar do John na terceira pessoa. Usadas como referência pelo modelo de linguagem.
    'base_message_1': (
        'Hoje a gente vê muito empresário que já sabe o que precisa melhorar na empresa, mas fica travado '
        'pelas ferramentas e até pelas pessoas. O que a Inova faz é deixar a empresa funcionando do jeito que '
        'o negócio exige, e não do jeito que as ferramentas permitem: o sistema se adapta ao processo, e não '
        'o contrário.'
    ),
    'base_message_2': (
        'Quando a ferramenta não acompanha o processo, o natural é a equipe criar um jeito próprio de '
        'controlar: uma planilha aqui, uma anotação ali, um grupo de WhatsApp para não perder nada. Funciona '
        'no começo, mas a informação fica espalhada e a tomada de decisão vira um desafio.'
    ),
    'pain_conclusion': (
        'Pelo que você me contou, hoje a operação depende de ferramentas que não acompanham o processo e de '
        'controles paralelos para cobrir o que falta. O que fazemos é reunir tudo em um só lugar, do '
        'comercial ao operacional e à gestão, com o sistema adaptado ao seu processo.'
    ),
    'invite_question': 'Hoje faria sentido ter algo nesse formato dentro do seu negócio?',
    'invite_meeting': (
        'Pelo que você me contou, vejo bastante potencial no seu negócio. O próximo passo seria uma análise '
        'da sua operação em uma reunião online com o John. Essa conversa não é para vender nada: primeiro '
        'queremos entender como a empresa funciona hoje e mostrar alguns resultados de parceiros.'
    ),
}

_TYPE_PLACEHOLDER = {'text': '[mensagem vazia]', 'audio': '[o lead enviou um áudio]', 'media': '[o lead enviou um arquivo]'}

# Regras fixas (reserva): também cobrem a irritação "leve", que no motor com modelo
# fica a cargo do modelo (só a irritação forte é proteção de entrada nos dois motores).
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


def _norm(text: str) -> str:
    return norm(text)


def _matches_any(text_norm: str, patterns: list[str]) -> bool:
    return any(re.search(p, text_norm) for p in patterns)


def _get_script(config: OutboundAutomationConfig) -> dict:
    merged = dict(DEFAULT_WHATSAPP_SCRIPT)
    if isinstance(config.whatsapp_script_config, dict):
        for k, v in config.whatsapp_script_config.items():
            if isinstance(v, str) and v.strip():
                merged[k] = v.strip()
    return merged


def _email_sequence_active(cadence) -> bool:
    return cadence.email_stopped_reason == '' and (
        cadence.email_next_send_at is not None or cadence.email_enrolled_at is not None
    )


def _opt_out_reply(assistant_name: str) -> str:
    return (
        f"Entendido! Aqui é a {assistant_name}. Já removi seu contato de todos os nossos canais "
        "e você não receberá novas mensagens da Inova. Peço desculpas pelo incômodo."
    )


def _guard_reply(
    prospect: Prospect,
    cadence,
    *,
    text: str,
    text_norm: str,
    message_type: str,
    engine: str,
    assistant_name: str,
    script: dict,
    ts: datetime,
    user,
    reply_allowed: bool = True,
    reply_block_reason: str = '',
) -> AIQualificationResult | None:
    """Proteções de entrada. Devolve a resposta fixa, ou None para seguir ao motor."""
    if cadence.state == 'stopped_opt_out' or is_prospect_suppressed(prospect):
        return AIQualificationResult(intent='opted_out', reply_text='', action='no_reply', meta={'guard': 'opted_out'})

    if detect_opt_out(text_norm):
        trigger_universal_opt_out(
            prospect,
            channel='whatsapp',
            reason='Opt-out detectado na conversa de WhatsApp',
            proof=(text or '')[:200],
            user=user,
            now=ts,
        )
        return AIQualificationResult(
            intent='opt_out',
            reply_text=_opt_out_reply(assistant_name),
            action='universal_opt_out',
            opt_out_triggered=True,
            meta={'guard': 'opt_out'},
        )

    if not reply_allowed:
        # A automação não pode responder agora (interruptor, autorização do lead, janela ou
        # teto): a mensagem fica registrada, o descadastro acima já valeu, e nenhuma resposta
        # é gerada (sem custo de modelo nem turno "fantasma" no histórico). Em coexistência,
        # o John vê a mensagem no WhatsApp do celular.
        return AIQualificationResult(
            intent='reply_not_allowed', reply_text='', action='no_reply',
            meta={'guard': 'reply_not_allowed', 'block_reason': reply_block_reason},
        )

    if cadence.state == 'handoff_human':
        return AIQualificationResult(
            intent='human_handling', reply_text='', action='no_reply', meta={'guard': 'human_handling'},
        )

    if detect_injection(text_norm):
        reply = (
            f"Olá! Sou a {assistant_name}, apoiando o atendimento comercial da Inova Systems. "
            "Não consigo atender a esse tipo de solicitação por aqui. "
            "Se quiser conversar sobre tecnologia sob medida para sua operação, posso ajudar ou chamar o John."
        )
        return AIQualificationResult(
            intent='prompt_injection_blocked', reply_text=reply, action='blocked_injection', meta={'guard': 'injection'},
        )

    irritated = detect_strong_irritation(text_norm) or (
        engine == 'deterministic' and _matches_any(text_norm, _IRRITATION_PATTERNS)
    )
    if irritated:
        mark_handoff(prospect, 'Lead demonstrou irritação na conversa', ts)
        reply = (
            f"Peço desculpas pelo incômodo! Sou a {assistant_name}. "
            "Se preferir que eu encerre e remova seu contato de vez, basta responder PARAR que faço na hora. "
            "Também deixei sinalizado para nossa equipe não insistir."
        )
        return AIQualificationResult(
            intent='irritation', reply_text=reply, action='apologize_and_pause', handoff_human=True,
            meta={'guard': 'irritation'},
        )

    if message_type in MEDIA_TYPES:
        is_audio = message_type == 'audio'
        mark_handoff(prospect, 'Lead enviou áudio no WhatsApp' if is_audio else 'Lead enviou arquivo no WhatsApp', ts)
        what = 'seu áudio' if is_audio else 'seu arquivo'
        reply = (
            f"Recebi {what}! Sou a {assistant_name} e por enquanto consigo agilizar melhor por texto. "
            f"Já encaminhei {what} para o John Lauriuti ver e te responder pessoalmente, "
            "ou se preferir pode me mandar em poucas palavras por escrito."
        )
        return AIQualificationResult(
            intent='audio_received' if is_audio else 'media_received',
            reply_text=reply,
            action='handoff_audio' if is_audio else 'handoff_media',
            handoff_human=True,
            meta={'guard': message_type},
        )

    if detect_human_request(text_norm):
        mark_handoff(prospect, 'Lead solicitou atendimento humano (John)', ts)
        return AIQualificationResult(
            intent='human_handoff', reply_text=script['handoff_message'], action='handoff_human',
            handoff_human=True, meta={'guard': 'human_request'},
        )
    return None


def _deterministic_reply(
    prospect: Prospect,
    cadence,
    *,
    text_norm: str,
    assistant_name: str,
    script: dict,
    ts: datetime,
    user,
) -> AIQualificationResult:
    """Fluxo de regras fixas (reserva quando o modelo não está disponível)."""
    if detect_robot_question(text_norm):
        reply = (
            f"Sim, sou a {assistant_name}! Estou ajudando o time comercial do John Lauriuti "
            "a organizar os primeiros passos do atendimento. Se preferir falar diretamente com o John, "
            "é só me avisar que eu passo a conversa para ele agora mesmo."
        )
        return AIQualificationResult(intent='robot_disclosure', reply_text=reply, action='disclose_ai')

    if _matches_any(text_norm, _PRICING_PATTERNS):
        reply = (
            "Ótima pergunta! Como cada projeto da Inova é construído sob medida para a operação da empresa, "
            "não temos uma tabela fechada sem entender seu processo antes. "
            "O John prepara a proposta personalizada após uma conversa rápida de diagnóstico de 20 minutos. "
            "Faz sentido eu te passar duas opções de horário?"
        )
        return AIQualificationResult(intent='pricing_question', reply_text=reply, action='redirect_to_diagnostic')

    if _matches_any(text_norm, _OFF_TOPIC_PATTERNS):
        reply = (
            f"Olá! Sou a {assistant_name} e cuido apenas do atendimento sobre sistemas sob medida e "
            "automação empresarial da Inova Systems. Se quiser conversar sobre a operação da sua empresa, "
            "fico à disposição!"
        )
        return AIQualificationResult(intent='off_topic', reply_text=reply, action='polite_redirect')

    if _matches_any(text_norm, _REFUSAL_PATTERNS):
        cadence.state = 'completed'
        cadence.save(update_fields=['state', 'updated_at'])
        reply = (
            f"Sem problema algum, obrigado pelo retorno! Sou a {assistant_name} e vou encerrar por aqui "
            "para não tomar seu tempo. Se no futuro quiser conversar, estaremos à disposição."
        )
        return AIQualificationResult(intent='polite_refusal', reply_text=reply, action='close_politely')

    if cadence.state in ('meeting_offered', 'no_show_recovery') and cadence.offered_slots:
        for index, pattern in ((1, r'\b(1|opcao\s*1|primeir[oa]|10h|10:00)\b'), (2, r'\b(2|opcao\s*2|segund[oa]|15h|15:00)\b')):
            if re.search(pattern, text_norm):
                chosen = confirm_offered_slot(prospect, index, now=ts, user=user)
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
        return AIQualificationResult(intent='qualify_stage_1', reply_text=script['opening'].format(**ctx), action='ask_pain')

    if cadence.ai_stage == 1:
        cadence.ai_stage = 2
        cadence.state = 'whatsapp_active'
        cadence.save(update_fields=['ai_stage', 'state', 'updated_at'])
        return AIQualificationResult(
            intent='qualify_stage_2', reply_text=script['qualify_visibility'].format(**ctx), action='ask_visibility',
        )

    prospect.status = 'outbound_pre_qualified'
    prospect.save(update_fields=['status', 'updated_at'])
    cadence.ai_stage = 3
    cadence.save(update_fields=['ai_stage', 'updated_at'])
    slots = offer_meeting_slots(prospect, now=ts, user=user)
    reply = script['value_and_invite'].format(**ctx, slot_1=slots[0]['label'], slot_2=slots[1]['label'])
    return AIQualificationResult(
        intent='pre_qualified_offer_slots', reply_text=reply, action='offer_two_slots', meta={'slots': slots},
    )


def evaluate_inbound_message(
    prospect: Prospect,
    *,
    text: str = '',
    message_type: str = 'text',
    now: datetime | None = None,
    config: OutboundAutomationConfig | None = None,
    user=None,
    llm: LLMResolution | None = None,
    service_window_at: datetime | None = None,
    inbound_message_id: str = '',
    reply_allowed: bool = True,
    reply_block_reason: str = '',
) -> AIQualificationResult:
    """Processa mensagem recebida no WhatsApp e decide resposta + transição de estado.

    ``llm``: resolução já pronta (testes e bateria); sem ela, resolve pelo painel + ambiente.
    ``service_window_at``: hora da mensagem real (webhook), que abre a janela de 24h da
    Meta. O simulador não passa este valor e por isso não abre a janela.
    ``reply_allowed``: o webhook informa se a resposta poderá ser enviada; se não, só o
    registro e o descadastro acontecem.
    """
    ts = now or timezone.now()
    cfg = config or get_automation_config()
    script = _get_script(cfg)
    cadence = get_or_create_cadence(prospect)
    assistant_name = cfg.ai_assistant_name or 'Assistente Virtual da Inova'
    resolution = llm if llm is not None else resolve_llm(cfg)
    engine = 'llm' if resolution.adapter is not None else 'deterministic'
    fallback_reason = '' if engine == 'llm' else (resolution.reason or 'llm_not_configured')
    message_type = message_type if message_type in ('text', 'audio', 'media') else 'text'
    history_limit = resolution.settings.history_turns

    payload = {
        'type': message_type,
        'preview': mask_personal_data(text or '')[:200],
        'engine': engine,
        'fallback_reason': fallback_reason,
    }
    if inbound_message_id:
        payload['message_id'] = inbound_message_id[:120]
    OutboundInteractionLog.objects.create(
        prospect=prospect,
        channel='whatsapp',
        direction='inbound',
        provider=cfg.whatsapp_provider,
        status='replied',
        outcome=f'inbound_{message_type}',
        payload_summary=payload,
        created_by=user,
    )
    if engine == 'deterministic':
        logger.info(
            'IA outbound em modo reserva (regras fixas): motivo=%s prospect=%s.', fallback_reason, prospect.pk,
        )

    update_fields = ['ai_context']
    if _email_sequence_active(cadence):
        cadence.email_stopped_reason = 'replied'
        cadence.email_next_send_at = None
        update_fields += ['email_stopped_reason', 'email_next_send_at']
    if service_window_at is not None and (
        cadence.whatsapp_last_inbound_at is None or service_window_at > cadence.whatsapp_last_inbound_at
    ):
        cadence.whatsapp_last_inbound_at = service_window_at
        update_fields.append('whatsapp_last_inbound_at')
    masked = truncate_for_model(mask_personal_data(text)) if (text or '').strip() else ''
    append_turn(cadence, 'user', masked or _TYPE_PLACEHOLDER[message_type], ts, history_limit)
    cadence.save(update_fields=[*update_fields, 'updated_at'])

    text_norm = _norm(text)
    asked_robot = detect_robot_question(text_norm)
    result = _guard_reply(
        prospect, cadence, text=text, text_norm=text_norm, message_type=message_type, engine=engine,
        assistant_name=assistant_name, script=script, ts=ts, user=user,
        reply_allowed=reply_allowed, reply_block_reason=reply_block_reason,
    )
    used_engine = 'deterministic'
    if result is None and engine == 'llm':
        result = run_llm_turn(
            prospect, cadence, llm=resolution, assistant_name=assistant_name, script=script,
            window_timezone=cfg.window_timezone, opt_out_reply=_opt_out_reply(assistant_name),
            last_user_text=text or '', ts=ts, user=user,
        )
        used_engine = 'llm'
    elif result is None:
        result = _deterministic_reply(
            prospect, cadence, text_norm=text_norm, assistant_name=assistant_name, script=script, ts=ts, user=user,
        )

    # Saída: identificação como assistente virtual (1ª resposta e "é robô?") + histórico.
    if result.reply_text:
        ctx = dict(cadence.ai_context or {})
        if not ctx.get('disclosed') or asked_robot:
            result.reply_text = ensure_disclosure(result.reply_text, assistant_name)
        if has_disclosure(result.reply_text):
            ctx['disclosed'] = True
        cadence.ai_context = ctx
        append_turn(cadence, 'assistant', result.reply_text, ts, history_limit)
        cadence.save(update_fields=['ai_context', 'updated_at'])

    result.meta = {
        **result.meta,
        'engine': result.meta.get('engine', used_engine),
        'fallback_reason': fallback_reason if engine == 'deterministic' else '',
    }
    return result


def simulate_inbound_message(
    prospect: Prospect,
    *,
    text: str = '',
    message_type: str = 'text',
    user=None,
) -> AIQualificationResult:
    """Simulador do painel: mesmo motor da conversa real, SEM efeito no lead.

    Roda dentro de uma transação desfeita no fim (não descadastra, não agenda, não grava
    histórico). O uso do modelo, que é custo real, é somado ao teto diário depois.
    """
    cfg = get_automation_config()
    resolution = resolve_llm(cfg)
    counter = None
    if resolution.adapter is not None:
        counter = UsageCountingAdapter(resolution.adapter)
        resolution = LLMResolution(adapter=counter, settings=resolution.settings, reason='')
    with transaction.atomic():
        result = evaluate_inbound_message(
            prospect, text=text, message_type=message_type, config=cfg, user=user, llm=resolution,
        )
        transaction.set_rollback(True)
    if counter is not None:
        record_llm_usage(
            calls=counter.calls, input_tokens=counter.input_tokens, output_tokens=counter.output_tokens,
            failures=counter.failures, tz_name=cfg.window_timezone,
        )
    result.meta = {**result.meta, 'simulated': True}
    return result
