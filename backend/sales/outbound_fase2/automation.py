"""Automação agendada da Fase 2 (ADR-009).

- ``send_automated_whatsapp``: envio automático com chave lógica (dedupe) — o mesmo
  lembrete ou a mesma resposta nunca sai duas vezes, nem com duas tarefas rodando.
- ``run_meeting_reminders``, ``run_email_sequence``, ``run_safe_retries``: chamadas
  pelas tarefas Celery (tasks.py). Antes de qualquer item, checam interruptor geral,
  interruptor do canal, janela de horário e teto diário; com algo desligado, não fazem
  nada e não registram nada (o painel não enche de bloqueios a cada 15 minutos).
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from django.db.models import Q
from django.utils import timezone

from sales.models import OutboundCadence, OutboundInteractionLog, Prospect

from .email_sequence import process_due_email_steps, sync_email_provider_stops
from .retry_policy import (
    AUTO_RETRY_PURPOSES,
    HANDLED_STATUSES,
    PERSISTENT_BLOCK_QUIET_HOURS,
    SENT_OR_UNKNOWN,
    TRANSIENT_BLOCKS,
)
from .state_machine import (
    daily_dispatch_count,
    dispatch_whatsapp_message,
    get_automation_config,
    get_or_create_cadence,
    is_within_window,
)

logger = logging.getLogger('sales.outbound')

AI_REPLY_MAX_AGE = timedelta(hours=2)


def _already_handled(prospect: Prospect, dedupe_key: str, ts: datetime, *, is_retry: bool) -> bool:
    logs = OutboundInteractionLog.objects.filter(
        prospect=prospect, channel='whatsapp', direction='outbound', dedupe_key=dedupe_key,
    )
    if logs.filter(status__in=SENT_OR_UNKNOWN if is_retry else HANDLED_STATUSES).exists():
        return True
    return logs.filter(
        status='blocked', created_at__gte=ts - timedelta(hours=PERSISTENT_BLOCK_QUIET_HOURS),
    ).exclude(outcome__in=TRANSIENT_BLOCKS).exists()


def send_automated_whatsapp(
    prospect: Prospect,
    *,
    purpose: str,
    dedupe_key: str,
    text: str = '',
    template_name: str = '',
    template_language: str = '',
    template_variables=None,
    now: datetime | None = None,
    attempt: int = 1,
    is_retry: bool = False,
    user=None,
):
    """Envia uma mensagem automática uma única vez por chave lógica.

    Devolve (None, None) quando a chave já foi tratada (enviada, incerta, falha
    definitiva ou retentativa pendente)."""
    ts = now or timezone.now()
    if dedupe_key and _already_handled(prospect, dedupe_key, ts, is_retry=is_retry):
        return None, None
    return dispatch_whatsapp_message(
        prospect,
        text,
        is_cold_api=False,
        template_name=template_name,
        template_language=template_language,
        template_variables=template_variables,
        purpose=purpose,
        dedupe_key=dedupe_key,
        attempt=attempt,
        user=user,
        now=now,
    )


def _pre_check(cfg, channel: str, now: datetime) -> str:
    """Motivo para a rodada não fazer nada ('' = pode seguir)."""
    if not cfg.global_enabled:
        return 'global_kill_switch_off'
    if not {'whatsapp': cfg.whatsapp_enabled, 'email': cfg.email_enabled, 'voice': cfg.voice_enabled}.get(channel):
        return f'{channel}_kill_switch_off'
    if not is_within_window(cfg, now=now):
        return 'outside_operational_window'
    cap = {'whatsapp': cfg.daily_cap_whatsapp, 'email': cfg.daily_cap_email, 'voice': cfg.daily_cap_voice}[channel]
    if daily_dispatch_count(channel, config=cfg, now=now) >= cap:
        return f'{channel}_daily_cap_reached'
    return ''


# ─── Lembretes anti no-show ──────────────────────────────────────────────────


def run_meeting_reminders(*, now: datetime | None = None, limit: int = 200) -> dict:
    from .scheduler import send_due_reminders  # scheduler importa este módulo

    ts = now or timezone.now()
    cfg = get_automation_config()
    skipped = _pre_check(cfg, 'whatsapp', ts)
    if skipped:
        return {'skipped': skipped}
    candidates = (
        OutboundCadence.objects.select_related('prospect')
        .filter(
            state__in=('meeting_scheduled', 'meeting_confirmed'),
            prospect__meeting_scheduled_at__gt=ts,
            prospect__meeting_scheduled_at__lte=ts + timedelta(hours=30),
        )
        .filter(Q(reminder_d1_sent_at__isnull=True) | Q(reminder_d0_sent_at__isnull=True))
        .order_by('prospect__meeting_scheduled_at', 'id')[:limit]
    )
    stats = {'checked': 0, 'sent': 0}
    for cadence in candidates:
        if daily_dispatch_count('whatsapp', config=cfg, now=ts) >= cfg.daily_cap_whatsapp:
            stats['stopped'] = 'whatsapp_daily_cap_reached'
            break
        stats['checked'] += 1
        stats['sent'] += len(send_due_reminders(cadence.prospect, now=ts))
    return stats


# ─── Sequência de e-mail ─────────────────────────────────────────────────────


def run_email_sequence(*, now: datetime | None = None, limit: int = 50) -> dict:
    """Propaga paradas ao provedor de campanha (sempre: só reduz contato) e envia os passos devidos."""
    ts = now or timezone.now()
    stops = sync_email_provider_stops(now=ts, limit=limit)
    cfg = get_automation_config()
    skipped = _pre_check(cfg, 'email', ts)
    sending = {'skipped': skipped} if skipped else process_due_email_steps(now=ts, limit=limit)
    return {
        **stops,
        'sending': sending,
        'enrolled': sending.get('enrolled', 0),
        'sent': sending.get('sent', 0),
    }


# ─── Retentativas seguras ────────────────────────────────────────────────────


def _retry_cancel_reason(log: OutboundInteractionLog, now: datetime) -> str:
    payload = log.payload_summary or {}
    purpose = payload.get('purpose', '')
    if purpose not in AUTO_RETRY_PURPOSES:
        return 'tipo de envio sem retentativa automática'
    prospect = log.prospect
    cadence = get_or_create_cadence(prospect)
    if purpose == 'ai_reply':
        if cadence.whatsapp_last_inbound_at and cadence.whatsapp_last_inbound_at > log.created_at:
            return 'o lead mandou mensagem nova depois desta resposta'
        if now - log.created_at > AI_REPLY_MAX_AGE:
            return 'a resposta ficou antiga'
        return ''
    meeting = prospect.meeting_scheduled_at
    if not meeting or not log.dedupe_key.endswith(meeting.isoformat()):
        return 'a reunião mudou'
    if now >= meeting:
        return 'o horário da reunião já passou'
    sent_at = cadence.reminder_d1_sent_at if purpose == 'reminder_d1' else cadence.reminder_d0_sent_at
    if sent_at:
        return 'o lembrete já foi enviado'
    return ''


def _on_retry_success(log: OutboundInteractionLog, now: datetime) -> None:
    purpose = (log.payload_summary or {}).get('purpose', '')
    if purpose in ('reminder_d1', 'reminder_d0'):
        field = f'{purpose}_sent_at'
        OutboundCadence.objects.filter(prospect_id=log.prospect_id, **{f'{field}__isnull': True}).update(**{field: now})


def run_safe_retries(*, now: datetime | None = None, limit: int = 50) -> dict:
    ts = now or timezone.now()
    cfg = get_automation_config()
    skipped = _pre_check(cfg, 'whatsapp', ts)
    if skipped:
        return {'skipped': skipped}
    due = list(
        OutboundInteractionLog.objects.select_related('prospect')
        .filter(channel='whatsapp', direction='outbound', status='failed',
                next_retry_at__isnull=False, next_retry_at__lte=ts)
        .order_by('next_retry_at', 'id')[:limit]
    )
    stats = {'due': 0, 'resent': 0, 'cancelled': 0, 'failed': 0}
    for log in due:
        # Reivindica a retentativa: só um processo consegue zerar o next_retry_at.
        if not OutboundInteractionLog.objects.filter(pk=log.pk, next_retry_at__isnull=False).update(next_retry_at=None):
            continue
        stats['due'] += 1
        reason = _retry_cancel_reason(log, ts)
        if reason:
            OutboundInteractionLog.objects.filter(pk=log.pk).update(
                error_message=f'{log.error_message} Nova tentativa cancelada: {reason}.'.strip(),
            )
            stats['cancelled'] += 1
            continue
        payload = log.payload_summary or {}
        result, _ = send_automated_whatsapp(
            log.prospect,
            purpose=payload.get('purpose', ''),
            dedupe_key=log.dedupe_key,
            text=payload.get('text', ''),
            template_name=payload.get('template', ''),
            template_language=payload.get('template_language', ''),
            template_variables=payload.get('template_variables'),
            now=ts,
            attempt=log.attempt + 1,
            is_retry=True,
        )
        if result is None:
            stats['cancelled'] += 1
        elif result.ok:
            stats['resent'] += 1
            _on_retry_success(log, ts)
        else:
            stats['failed'] += 1
    if stats['due']:
        logger.info('Retentativas seguras outbound: %s', stats)
    return stats
