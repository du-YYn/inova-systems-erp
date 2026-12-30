"""Agendamento com oferta de dois horários, lembretes anti no-show e recuperação de no-show."""
from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.db import transaction
from django.utils import timezone

from sales.models import OutboundCadence, OutboundInteractionLog, Prospect
from .state_machine import (
    OutboundRuleError,
    get_automation_config,
    get_or_create_cadence,
    is_prospect_suppressed,
    whatsapp_provider_enforces_window,
    whatsapp_service_window_open,
)

WEEKDAY_NAMES_PT = ['segunda-feira', 'terça-feira', 'quarta-feira', 'quinta-feira', 'sexta-feira', 'sábado', 'domingo']


def generate_two_business_slots(
    now: datetime | None = None,
    tz_name: str = 'America/Sao_Paulo',
) -> list[dict]:
    """Gera 2 opções concretas de horário comercial (dias úteis, 10h e 15h)."""
    tz = ZoneInfo(tz_name or 'America/Sao_Paulo')
    local_now = (now or timezone.now()).astimezone(tz)
    candidate_day = local_now.date() + timedelta(days=1)
    while candidate_day.weekday() >= 5:
        candidate_day += timedelta(days=1)

    slot1 = datetime(candidate_day.year, candidate_day.month, candidate_day.day, 10, 0, tzinfo=tz)
    slot2 = datetime(candidate_day.year, candidate_day.month, candidate_day.day, 15, 0, tzinfo=tz)

    def _fmt(dt: datetime, idx: int) -> dict:
        wday = WEEKDAY_NAMES_PT[dt.weekday()]
        return {
            'index': idx,
            'iso': dt.isoformat(),
            'label': f"{wday}, {dt.strftime('%d/%m')} às {dt.strftime('%H:%M')} (horário de Brasília)",
        }

    return [_fmt(slot1, 1), _fmt(slot2, 2)]


@transaction.atomic
def offer_meeting_slots(
    prospect: Prospect,
    *,
    slots: list[dict] | None = None,
    now: datetime | None = None,
    user=None,
) -> list[dict]:
    if is_prospect_suppressed(prospect):
        raise OutboundRuleError('Lead em opt-out não pode receber oferta de horários.')
    cfg = get_automation_config()
    offered = slots if slots and len(slots) == 2 else generate_two_business_slots(now=now, tz_name=cfg.window_timezone)
    cadence = get_or_create_cadence(prospect)
    cadence.offered_slots = offered
    cadence.state = 'meeting_offered'
    cadence.save(update_fields=['offered_slots', 'state', 'updated_at'])

    OutboundInteractionLog.objects.create(
        prospect=prospect,
        channel='meeting',
        direction='outbound',
        provider='crm',
        status='sent',
        outcome='slots_offered',
        payload_summary={'slots': offered},
        created_by=user,
    )
    return offered


@transaction.atomic
def confirm_offered_slot(
    prospect: Prospect,
    slot_index: int,
    *,
    now: datetime | None = None,
    user=None,
) -> dict:
    """Confirma um dos 2 horários ofertados (1 ou 2), atualiza Prospect e para sequência de e-mail."""
    cadence = get_or_create_cadence(prospect)
    slots = cadence.offered_slots or []
    chosen = next((s for s in slots if int(s.get('index', 0)) == int(slot_index)), None)
    if not chosen:
        raise OutboundRuleError('Opção de horário inválida. Escolha 1 ou 2 entre os horários oferecidos.')

    scheduled_dt = datetime.fromisoformat(chosen['iso'])
    prospect.meeting_scheduled_at = scheduled_dt
    prospect.status = 'outbound_meeting_scheduled'
    prospect.save(update_fields=['meeting_scheduled_at', 'status', 'updated_at'])

    cadence.state = 'meeting_scheduled'
    cadence.email_stopped_reason = 'scheduled'
    cadence.email_next_send_at = None
    cadence.reminder_d1_sent_at = None
    cadence.reminder_d0_sent_at = None
    cadence.save(update_fields=[
        'state', 'email_stopped_reason', 'email_next_send_at',
        'reminder_d1_sent_at', 'reminder_d0_sent_at', 'updated_at',
    ])

    OutboundInteractionLog.objects.create(
        prospect=prospect,
        channel='meeting',
        direction='system',
        provider='crm',
        status='delivered',
        outcome='meeting_scheduled',
        payload_summary={'slot': chosen},
        created_by=user,
    )
    return chosen


@transaction.atomic
def confirm_meeting_attendance(prospect: Prospect, *, user=None) -> OutboundCadence:
    prospect.status = 'outbound_meeting_confirmed'
    prospect.save(update_fields=['status', 'updated_at'])
    cadence = get_or_create_cadence(prospect)
    cadence.state = 'meeting_confirmed'
    cadence.save(update_fields=['state', 'updated_at'])
    OutboundInteractionLog.objects.create(
        prospect=prospect,
        channel='meeting',
        direction='inbound',
        provider='crm',
        status='delivered',
        outcome='meeting_confirmed',
        created_by=user,
    )
    return cadence


def claim_reminder(cadence_pk: int, purpose: str, ts: datetime) -> bool:
    """Compare-and-set do lembrete: só quem vê o campo vazio consegue marcá-lo (clique duplo
    no painel ou tarefa concorrente não mandam dois lembretes)."""
    field = f'{purpose}_sent_at'
    return bool(OutboundCadence.objects.filter(pk=cadence_pk, **{f'{field}__isnull': True}).update(**{field: ts}))


def _release_reminder(cadence_pk: int, purpose: str, ts: datetime) -> None:
    field = f'{purpose}_sent_at'
    OutboundCadence.objects.filter(pk=cadence_pk, **{field: ts}).update(**{field: None})


def send_due_reminders(prospect: Prospect, *, now: datetime | None = None, user=None) -> list[str]:
    """Envia lembretes anti no-show (véspera D-1 e dia D-0) de forma idempotente.

    Cada lembrete tem chave lógica (lead + horário da reunião): sai uma vez só, mesmo com
    duas tarefas rodando; falha segura é repetida pela tarefa de retentativas. Com o
    WhatsApp oficial (Meta) e a janela de 24h fechada, usa o modelo aprovado configurado
    em ``whatsapp_script_config`` (``reminder_d1_template`` / ``reminder_d0_template``).
    """
    from .automation import send_automated_whatsapp  # automation importa este módulo

    sent: list[str] = []
    if not prospect.meeting_scheduled_at or is_prospect_suppressed(prospect):
        return sent

    ts = now or timezone.now()
    cadence = get_or_create_cadence(prospect)
    if cadence.state not in ('meeting_scheduled', 'meeting_confirmed'):
        return sent

    cfg = get_automation_config()
    script = cfg.whatsapp_script_config if isinstance(cfg.whatsapp_script_config, dict) else {}
    hours_until = (prospect.meeting_scheduled_at - ts).total_seconds() / 3600.0
    tz = ZoneInfo(cfg.window_timezone or 'America/Sao_Paulo')
    local_meeting = prospect.meeting_scheduled_at.astimezone(tz)
    when_txt = local_meeting.strftime('%d/%m às %H:%M')
    use_template = whatsapp_provider_enforces_window(cfg.whatsapp_provider) and not whatsapp_service_window_open(cadence, ts)
    variables = {'nome': (prospect.contact_name or '').split(' ')[0] or 'tudo bem', 'data_hora': when_txt}

    reminders = []
    # Lembrete D-1 (entre 12h e 30h antes)
    if 12.0 <= hours_until <= 30.0 and not cadence.reminder_d1_sent_at:
        reminders.append(('reminder_d1', (
            f"Olá {prospect.contact_name or ''}! Aqui é a Assistente Virtual da Inova. "
            f"Passando para lembrar da nossa reunião amanhã ({when_txt}). Podemos manter confirmado?"
        )))
    # Lembrete D-0 (entre 0.5h e 4h antes)
    if 0.5 <= hours_until <= 4.0 and not cadence.reminder_d0_sent_at:
        reminders.append(('reminder_d0', (
            f"Olá {prospect.contact_name or ''}! Assistente Virtual da Inova por aqui. "
            f"Nossa reunião com o especialista é hoje ({when_txt}). Nos vemos em breve!"
        )))

    for purpose, text in reminders:
        if not claim_reminder(cadence.pk, purpose, ts):
            continue  # outro processo já está cuidando deste lembrete
        template = str(script.get(f'{purpose}_template') or '').strip() if use_template else ''
        res, _ = send_automated_whatsapp(
            prospect,
            purpose=purpose,
            dedupe_key=f'{purpose}:{prospect.pk}:{prospect.meeting_scheduled_at.isoformat()}',
            text='' if template else text,
            template_name=template,
            template_language=str(script.get('template_language') or ''),
            template_variables=variables if template else None,
            now=ts,
            user=user,
        )
        if res is not None and (res.ok or res.uncertain):
            # Enviado, ou incerto (pode ter chegado): fica marcado e não sai de novo.
            setattr(cadence, f'{purpose}_sent_at', ts)
            if res.ok:
                sent.append(purpose)
        else:
            # Bloqueado, falhou (a retentativa segura marca quando sair) ou já tratado antes.
            _release_reminder(cadence.pk, purpose, ts)

    return sent


@transaction.atomic
def record_no_show(prospect: Prospect, *, now: datetime | None = None, user=None) -> list[dict]:
    """Registra no-show, move card para no_show e gera 2 novos horários de recuperação."""
    ts = now or timezone.now()
    prospect.status = 'no_show'
    prospect.meeting_attended = False
    prospect.save(update_fields=['status', 'meeting_attended', 'updated_at'])

    cfg = get_automation_config()
    new_slots = generate_two_business_slots(now=ts, tz_name=cfg.window_timezone)
    cadence = get_or_create_cadence(prospect)
    cadence.state = 'no_show_recovery'
    cadence.offered_slots = new_slots
    cadence.save(update_fields=['state', 'offered_slots', 'updated_at'])

    OutboundInteractionLog.objects.create(
        prospect=prospect,
        channel='meeting',
        direction='system',
        provider='crm',
        status='delivered',
        outcome='no_show_recorded',
        payload_summary={'recovery_slots': new_slots},
        created_by=user,
    )
    return new_slots
