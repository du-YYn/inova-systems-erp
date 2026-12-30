"""Processamento dos webhooks de provedores (ADR-010).

A view verifica a assinatura ANTES de chegar aqui. Cada evento grava um recibo
único (provedor + id do evento) antes de qualquer efeito: o mesmo evento nunca é
processado duas vezes (a Meta reenvia por até 7 dias; Retell e Smartlead também
reenviam). Semântica "no máximo uma vez": se o processamento falhar no meio, o
recibo fica 'failed' e um registro visível aparece no painel — nunca respondemos ao
lead duas vezes.
"""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import UTC, datetime, timedelta

from django.conf import settings as django_settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from sales import outbound
from sales.models import OutboundCadence, OutboundInteractionLog, OutboundWebhookReceipt, Prospect

from .ai_guards import detect_opt_out, norm
from .ai_qualifier import evaluate_inbound_message
from .automation import send_automated_whatsapp
from .email_sequence import stop_email_sequence
from .providers import META_ERRORS
from .state_machine import (
    OutboundRuleError,
    check_dispatch_allowed,
    get_or_create_cadence,
    is_prospect_suppressed,
    record_call_attempt,
    record_whatsapp_opt_in,
    trigger_universal_opt_out,
)

logger = logging.getLogger('sales.outbound')


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _list(value) -> list:
    return value if isinstance(value, list) else []


def claim_receipt(provider: str, event_id: str, event_type: str = '') -> OutboundWebhookReceipt | None:
    """Grava o recibo; None se o evento já chegou antes (duplicata)."""
    try:
        with transaction.atomic():
            return OutboundWebhookReceipt.objects.create(
                provider=provider, event_id=event_id[:200], event_type=(event_type or '')[:60],
            )
    except IntegrityError:
        return None


def _finish(receipt: OutboundWebhookReceipt, status: str, *, prospect: Prospect | None = None, error: str = '') -> None:
    receipt.status = status
    receipt.processed_at = timezone.now()
    receipt.error_message = (error or '')[:1000]
    fields = ['status', 'processed_at', 'error_message']
    if prospect is not None:
        receipt.prospect = prospect
        fields.append('prospect')
    receipt.save(update_fields=fields)


# ─── WhatsApp (Meta) ─────────────────────────────────────────────────────────

# Ordem dos status de entrega: nunca regride (lido não volta a entregue).
_STATUS_RANK = {'queued': 0, 'sent': 1, 'delivered': 2, 'read': 3, 'failed': 99}
_MEDIA_TYPES = frozenset({'image', 'video', 'document', 'sticker', 'location', 'contacts'})


def find_outbound_prospect_by_phone(phone_digits: str) -> Prospect | None:
    if not phone_digits:
        return None
    # Pré-filtro pelos 4 últimos dígitos (ficam juntos em qualquer formatação) antes de
    # normalizar em Python: não varre a base inteira a cada mensagem recebida.
    candidates = Prospect.objects.filter(
        Prospect.outbound_q(), contact_phone__contains=phone_digits[-4:],
    ).only('id', 'contact_phone')
    for candidate in candidates.iterator():
        if outbound.normalize_phone(candidate.contact_phone) == phone_digits:
            return Prospect.objects.get(pk=candidate.pk)
    return None


def _message_content(msg: dict) -> tuple[str, str] | None:
    """(texto, tipo) da mensagem recebida; None para eventos sem conteúdo (reação)."""
    mtype = msg.get('type')
    if mtype == 'text':
        return str(_dict(msg.get('text')).get('body') or ''), 'text'
    if mtype == 'button':
        return str(_dict(msg.get('button')).get('text') or ''), 'text'
    if mtype == 'interactive':
        inter = _dict(msg.get('interactive'))
        reply = _dict(inter.get('button_reply')) or _dict(inter.get('list_reply'))
        return str(reply.get('title') or ''), 'text'
    if mtype in ('audio', 'voice'):
        return '', 'audio'
    if mtype == 'reaction':
        return None
    return '', 'media'


def _message_time(msg: dict, now: datetime) -> datetime:
    """Hora da mensagem pelo timestamp da Meta (reenvio pode chegar horas depois)."""
    try:
        sent = datetime.fromtimestamp(int(msg.get('timestamp')), tz=UTC)
    except (TypeError, ValueError, OverflowError, OSError):
        return now
    if sent > now + timedelta(minutes=5) or sent < now - timedelta(days=7):
        return now
    return sent


def _process_whatsapp_status(status_obj: dict, result: dict) -> None:
    wamid = str(status_obj.get('id') or '')[:120]
    status = status_obj.get('status')
    if not wamid or status not in ('sent', 'delivered', 'read', 'failed'):
        result['ignored'] += 1
        return
    receipt = claim_receipt('meta_whatsapp', f'status:{wamid}:{status}', f'status_{status}')
    if receipt is None:
        result['duplicates'] += 1
        return
    logs = list(OutboundInteractionLog.objects.filter(channel='whatsapp', direction='outbound', external_id=wamid))
    for log in logs:
        current = _STATUS_RANK.get(log.status, -1)
        if status == 'failed':
            if current >= _STATUS_RANK['delivered']:
                continue  # já entregue/lida: falha tardia não muda o histórico
            err = _dict((_list(status_obj.get('errors')) or [{}])[0])
            try:
                code = int(err.get('code'))
            except (TypeError, ValueError):
                code = None
            title = str(err.get('title') or err.get('message') or 'sem detalhe')[:200]
            log.status = 'failed'
            log.error_kind = META_ERRORS.get(code, ('invalid_request',))[0] if code is not None else 'invalid_request'
            log.error_message = f'A Meta informou falha na entrega: {title} (código {code}).'
            log.save(update_fields=['status', 'error_kind', 'error_message'])
        elif _STATUS_RANK[status] > current:
            log.status = status
            log.save(update_fields=['status'])
    result['statuses'] += 1
    _finish(receipt, 'processed' if logs else 'ignored', prospect=logs[0].prospect if logs else None)


def _message_id(msg: dict) -> str:
    """Id da Meta (wamid). Sem id, deriva um estável do conteúdo: o mesmo payload
    reenviado continua sendo reconhecido como duplicata."""
    msg_id = str(msg.get('id') or '').strip()[:150]
    if msg_id:
        return msg_id
    digest = hashlib.sha256(json.dumps(msg, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()
    return f'derivado-{digest[:40]}'


def _process_whatsapp_message(msg: dict, result: dict, now: datetime) -> None:
    """Grava o recibo (dedupe imediato) e manda o processamento para a fila do Celery, para
    o webhook responder rápido (a Meta espera ~20 s). Se a fila estiver fora do ar, processa
    aqui mesmo: mais lento, mas a mensagem não se perde."""
    msg_id = _message_id(msg)
    receipt = claim_receipt('meta_whatsapp', f'msg:{msg_id}', f"message_{msg.get('type', '')}")
    if receipt is None:
        result['duplicates'] += 1
        return
    from .tasks import process_whatsapp_message as task  # tasks importa este módulo

    try:
        async_result = task.delay(receipt.pk, msg, now.isoformat())
    except Exception as exc:  # noqa: BLE001 - fila indisponível: processamento síncrono de reserva
        logger.warning('Fila do Celery indisponível (%s); processando a mensagem no próprio webhook.',
                       type(exc).__name__)
        outcome = handle_whatsapp_message(receipt.pk, msg, now)
    else:
        if not async_result.ready():
            result['queued'] += 1
            return
        outcome = async_result.result if async_result.successful() else {
            'status': 'failed', 'item': {'intent': 'error', 'action': 'webhook_processing_failed', 'dispatched': False},
        }
    if outcome.get('status') == 'ignored':
        result['ignored'] += 1
    elif outcome.get('item'):
        result['processed'].append(outcome['item'])


def handle_whatsapp_message(receipt_id: int, msg: dict, now: datetime) -> dict:
    """Processa uma mensagem já com recibo: acha o lead, avalia e responde (se permitido)."""
    receipt = OutboundWebhookReceipt.objects.get(pk=receipt_id)
    msg_id = receipt.event_id.removeprefix('msg:')
    content = _message_content(msg)
    prospect = find_outbound_prospect_by_phone(outbound.normalize_phone(msg.get('from', '')))
    if content is None or prospect is None:
        _finish(receipt, 'ignored', error='' if prospect else 'Número não encontrado entre os leads outbound.')
        return {'status': 'ignored'}
    text, message_type = content
    try:
        # Só gera resposta se ela puder sair (interruptores, autorização, janela, teto).
        reply_allowed, block_reason = check_dispatch_allowed(prospect, 'whatsapp')
        ai_res = evaluate_inbound_message(
            prospect, text=text, message_type=message_type,
            service_window_at=_message_time(msg, now), inbound_message_id=msg_id,
            reply_allowed=reply_allowed, reply_block_reason='' if reply_allowed else block_reason,
        )
        dispatched = False
        if ai_res.reply_text and reply_allowed and not ai_res.opt_out_triggered:
            res, _ = send_automated_whatsapp(
                prospect, purpose='ai_reply', dedupe_key=f'ai_reply:{msg_id}', text=ai_res.reply_text,
            )
            dispatched = bool(res is not None and res.ok)
    except Exception as exc:  # noqa: BLE001 - falha vira registro visível; o recibo impede responder duas vezes
        logger.error('Falha ao processar mensagem do WhatsApp (prospect=%s): %s', prospect.pk, type(exc).__name__)
        _finish(receipt, 'failed', prospect=prospect, error=type(exc).__name__)
        OutboundInteractionLog.objects.create(
            prospect=prospect, channel='whatsapp', direction='inbound', provider='meta_cloud_api',
            status='failed', outcome='webhook_processing_failed', error_kind='invalid_response',
            error_message=(
                f'Falha ao processar a mensagem recebida ({type(exc).__name__}); '
                'confira a conversa direto no WhatsApp.'
            ),
        )
        return {'status': 'failed', 'item': {'prospect_id': prospect.pk, 'intent': 'error',
                                             'action': 'webhook_processing_failed', 'dispatched': False}}
    _finish(receipt, 'processed', prospect=prospect)
    return {'status': 'processed', 'item': {
        'prospect_id': prospect.pk, 'intent': ai_res.intent, 'action': ai_res.action, 'dispatched': dispatched,
    }}


def process_whatsapp_payload(payload: dict, *, now: datetime | None = None) -> dict:
    ts = now or timezone.now()
    result = {'processed': [], 'duplicates': 0, 'statuses': 0, 'ignored': 0, 'queued': 0}
    own_number = str(getattr(django_settings, 'WHATSAPP_PHONE_NUMBER_ID', '') or '').strip()
    for entry in _list(_dict(payload).get('entry')):
        for change in _list(_dict(entry).get('changes')):
            value = _dict(_dict(change).get('value'))
            target = str(_dict(value.get('metadata')).get('phone_number_id') or '').strip()
            if own_number and target and target != own_number:
                # Evento de outro número do mesmo app da Meta: não é desta operação.
                result['ignored'] += len(_list(value.get('messages'))) + len(_list(value.get('statuses')))
                continue
            for status_obj in _list(value.get('statuses')):
                _process_whatsapp_status(_dict(status_obj), result)
            for msg in _list(value.get('messages')):
                _process_whatsapp_message(_dict(msg), result, ts)
    return result


# ─── Retell (voz) ────────────────────────────────────────────────────────────

_RETELL_OUTCOMES = {
    'dial_no_answer': 'no_answer',
    'dial_busy': 'busy',
    'voicemail_reached': 'voicemail',
    'invalid_destination': 'invalid_number',
    'dial_failed': 'no_answer',
}


def _truthy(value) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or '').strip().lower() in ('true', 'sim', 'yes', '1')


def _retell_outcome(call: dict) -> str:
    reason = str(call.get('disconnection_reason') or '')
    if reason in _RETELL_OUTCOMES:
        return _RETELL_OUTCOMES[reason]
    try:
        duration = int(call.get('duration_ms') or 0)
    except (TypeError, ValueError):
        duration = 0
    return 'answered' if duration > 0 else 'no_answer'


def process_retell_event(payload: dict) -> dict:
    payload = _dict(payload)
    event = str(payload.get('event') or '')[:60]
    call = _dict(payload.get('call'))
    call_id = str(call.get('call_id') or '')[:120]
    if not event or not call_id:
        return {'status': 'ignored', 'reason': 'payload_incompleto'}
    receipt = claim_receipt('retell', f'{call_id}:{event}', event)
    if receipt is None:
        return {'status': 'duplicate'}
    # Só ligações disparadas pelo ERP: o id precisa existir no registro de disparo.
    dispatch_log = (
        OutboundInteractionLog.objects.select_related('prospect')
        .filter(channel='voice', direction='outbound', external_id=call_id).order_by('id').first()
    )
    if dispatch_log is None:
        _finish(receipt, 'ignored', error='Ligação não encontrada entre os disparos do ERP.')
        return {'status': 'ignored'}
    prospect = dispatch_log.prospect
    try:
        if event == 'call_ended':
            try:
                duration_s = max(0, int(call.get('duration_ms') or 0) // 1000)
            except (TypeError, ValueError):
                duration_s = 0
            record_call_attempt(
                prospect,
                outcome=_retell_outcome(call),
                duration_seconds=duration_s,
                summary=f"Retell: {call.get('disconnection_reason') or 'ligação encerrada'}",
                provider='twilio_retell',
                external_id=call_id,
                existing_log=dispatch_log,
            )
        elif event == 'call_analyzed':
            analysis = _dict(call.get('call_analysis'))
            custom = _dict(analysis.get('custom_analysis_data'))
            summary = str(analysis.get('call_summary') or '')[:200]
            if _truthy(custom.get('opt_out')):
                if not is_prospect_suppressed(prospect):
                    trigger_universal_opt_out(
                        prospect, channel='voice', reason='Descadastro pedido na ligação (análise da Retell)',
                        proof=f'Retell {call_id}: {summary}'.strip(),
                    )
            elif _truthy(custom.get('whatsapp_authorized')) and not is_prospect_suppressed(prospect):
                record_whatsapp_opt_in(
                    prospect, channel='voice_call', proof=f'Autorizado na ligação (Retell {call_id}): {summary}'.strip(),
                )
        else:
            _finish(receipt, 'ignored', prospect=prospect)
            return {'status': 'ignored', 'event': event}
    except OutboundRuleError as exc:
        _finish(receipt, 'ignored', prospect=prospect, error=str(exc))
        return {'status': 'ignored', 'event': event}
    _finish(receipt, 'processed', prospect=prospect)
    return {'status': 'processed', 'event': event}


# ─── Smartlead (e-mail) ──────────────────────────────────────────────────────

# A documentação da Smartlead mostra dois formatos (EMAIL_REPLY plano e EMAIL_REPLIED
# aninhado): o leitor aceita os dois e confere a existência de cada campo.
_SMARTLEAD_EVENTS = {
    'EMAIL_SENT': 'sent',
    'EMAIL_REPLY': 'reply',
    'EMAIL_REPLIED': 'reply',
    'LEAD_UNSUBSCRIBED': 'unsubscribe',
    'EMAIL_UNSUBSCRIBED': 'unsubscribe',
    'EMAIL_BOUNCE': 'bounce',
    'EMAIL_BOUNCED': 'bounce',
}


def _smartlead_prospect(payload: dict) -> Prospect | None:
    lead = _dict(payload.get('lead'))
    candidates = [payload.get(k) for k in ('to_email', 'lead_email', 'sl_lead_email', 'email')] + [
        lead.get('email'), payload.get('from_email'),
    ]
    for email in candidates:
        if isinstance(email, str) and '@' in email:
            prospect = (
                Prospect.objects.filter(Prospect.outbound_q(), contact_email__iexact=email.strip())
                .order_by('-id').first()
            )
            if prospect:
                return prospect
    return None


def _smartlead_reply_text(payload: dict) -> str:
    for value in (
        payload.get('reply_body'),
        _dict(payload.get('reply_message')).get('text'),
        _dict(payload.get('reply')).get('text'),
        payload.get('preview_text'),
    ):
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ''


def process_smartlead_event(payload: dict, *, event_id: str) -> dict:
    payload = _dict(payload)
    raw_type = str(payload.get('event_type') or payload.get('event') or payload.get('type') or '').upper()[:60]
    kind = _SMARTLEAD_EVENTS.get(raw_type)
    receipt = claim_receipt('smartlead', event_id, raw_type)
    if receipt is None:
        return {'status': 'duplicate'}
    if kind is None:
        _finish(receipt, 'ignored')
        return {'status': 'ignored', 'event': raw_type}
    prospect = _smartlead_prospect(payload)
    if prospect is None:
        _finish(receipt, 'ignored', error='E-mail não encontrado entre os leads outbound.')
        return {'status': 'ignored', 'event': raw_type}

    now = timezone.now()
    cadence = get_or_create_cadence(prospect)
    if kind == 'sent':
        try:
            step = int(payload.get('sequence_number') or 0)
        except (TypeError, ValueError):
            step = 0
        if step > cadence.email_step:
            cadence.email_step = step
            cadence.save(update_fields=['email_step', 'updated_at'])
        OutboundInteractionLog.objects.create(
            prospect=prospect, channel='email', direction='outbound', provider='smartlead', status='sent',
            outcome=f'email_step_{step}' if step else 'email_sent', payload_summary={'step': step},
        )
        prospect.last_contact_at = now
        fields = ['last_contact_at', 'updated_at']
        if prospect.status == 'outbound_base':
            prospect.status = 'outbound_prospecting'
            fields.append('status')
        prospect.save(update_fields=fields)
    elif kind == 'reply':
        text = _smartlead_reply_text(payload)
        if detect_opt_out(norm(text)):
            # Pedido de descadastro escrito na resposta: a Smartlead só pausou pela
            # resposta; o descadastro precisa ser propagado (fica pendente).
            if not is_prospect_suppressed(prospect):
                trigger_universal_opt_out(
                    prospect, channel='email', reason='Pedido de descadastro na resposta ao e-mail', proof=text[:200],
                )
        elif not cadence.email_stopped_reason:
            stop_email_sequence(prospect, reason='replied', provider_synced=True)
    elif kind == 'unsubscribe':
        if not is_prospect_suppressed(prospect):
            trigger_universal_opt_out(prospect, channel='email', reason='Descadastro pelo link do e-mail (Smartlead)')
        # O descadastro veio do próprio provedor: não há o que propagar.
        OutboundCadence.objects.filter(pk=cadence.pk).update(email_provider_stop_synced_at=now)
    elif kind == 'bounce' and not cadence.email_stopped_reason:
        stop_email_sequence(prospect, reason='bounced', provider_synced=True)
    _finish(receipt, 'processed', prospect=prospect)
    return {'status': 'processed', 'event': raw_type}
