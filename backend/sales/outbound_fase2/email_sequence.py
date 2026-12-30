"""Sequência de e-mail frio 0/1/4/8 dias (separada do Resend, que é só opt-in)."""
from __future__ import annotations

from datetime import datetime, timedelta

from django.db import transaction
from django.utils import timezone

from sales.models import OutboundCadence, OutboundInteractionLog, Prospect
from .adapters import get_email_adapter
from .state_machine import (
    check_dispatch_allowed,
    get_automation_config,
    get_or_create_cadence,
    is_prospect_suppressed,
    trigger_universal_opt_out,
)

# Passos da cadência: dia 0 (principal) + dias 1, 4 e 8 (3 sequências)
EMAIL_SEQUENCE_OFFSETS_DAYS = (0, 1, 4, 8)

DEFAULT_EMAIL_TEMPLATES = [
    {
        'step': 1,
        'subject': 'Operação sob medida na {company_name}',
        'body': (
            'Olá {contact_name}, tudo bem? Ajudamos empresas do segmento de {segment} a eliminar '
            'retrabalho em planilhas e ter controle em tempo real. Veja exemplos na nossa página.'
        ),
    },
    {
        'step': 2,
        'subject': 'Re: Operação sob medida na {company_name}',
        'body': (
            'Olá {contact_name}, passando rapidinho para saber se faz sentido conversarmos sobre '
            'como reduzir controles paralelos na {company_name}.'
        ),
    },
    {
        'step': 3,
        'subject': 'Como empresários estão enxergando a operação em tempo real',
        'body': (
            'Olá {contact_name}, quando a ferramenta não acompanha o processo, a equipe acaba '
            'criando controles paralelos. Se quiser ver um diagnóstico rápido, basta responder.'
        ),
    },
    {
        'step': 4,
        'subject': 'Encerrando por aqui — {company_name}',
        'body': (
            'Olá {contact_name}, último contato por aqui para não tomar seu tempo. '
            'Se em outro momento quiser conversar, fico à disposição.'
        ),
    },
]


@transaction.atomic
def enroll_email_sequence(prospect: Prospect, *, now: datetime | None = None) -> OutboundCadence:
    """Inscreve um prospect na sequência de e-mail 0/1/4/8."""
    ts = now or timezone.now()
    cadence = get_or_create_cadence(prospect)
    if is_prospect_suppressed(prospect):
        cadence.email_stopped_reason = 'opt_out'
        cadence.email_next_send_at = None
        cadence.save(update_fields=['email_stopped_reason', 'email_next_send_at', 'updated_at'])
        return cadence
    if not prospect.contact_email:
        cadence.email_stopped_reason = 'bounced'
        cadence.email_next_send_at = None
        cadence.save(update_fields=['email_stopped_reason', 'email_next_send_at', 'updated_at'])
        return cadence

    cadence.email_step = 0
    cadence.email_stopped_reason = ''
    cadence.email_next_send_at = ts
    if cadence.state in ('idle', 'queued'):
        cadence.state = 'email_active'
    cadence.save(update_fields=['email_step', 'email_stopped_reason', 'email_next_send_at', 'state', 'updated_at'])
    return cadence


@transaction.atomic
def stop_email_sequence(
    prospect: Prospect,
    *,
    reason: str,
    now: datetime | None = None,
    user=None,
) -> OutboundCadence:
    """Para imediatamente a sequência de e-mail em resposta, cadastro, agendamento, bounce ou opt-out."""
    valid_reasons = {'replied', 'landing_signup', 'scheduled', 'opt_out', 'bounced', 'completed'}
    if reason not in valid_reasons:
        raise ValueError(f"Motivo de parada inválido: '{reason}'.")

    if reason == 'opt_out':
        return trigger_universal_opt_out(
            prospect,
            channel='email',
            reason='Descadastro solicitado na sequência de e-mail',
            user=user,
            now=now,
        )

    cadence = get_or_create_cadence(prospect)
    cadence.email_stopped_reason = reason
    cadence.email_next_send_at = None
    cadence.save(update_fields=['email_stopped_reason', 'email_next_send_at', 'updated_at'])

    OutboundInteractionLog.objects.create(
        prospect=prospect,
        channel='email',
        direction='inbound' if reason in ('replied', 'landing_signup') else 'system',
        provider='crm',
        status='replied' if reason == 'replied' else 'delivered',
        outcome=f'email_sequence_stopped_{reason}',
        created_by=user,
    )
    return cadence


def _next_delay_days(current_step: int) -> int | None:
    """Diferença em dias do passo atual (1-indexed) para o próximo passo em (0, 1, 4, 8)."""
    if current_step >= len(EMAIL_SEQUENCE_OFFSETS_DAYS):
        return None
    return EMAIL_SEQUENCE_OFFSETS_DAYS[current_step] - EMAIL_SEQUENCE_OFFSETS_DAYS[current_step - 1]


def process_due_email_steps(*, now: datetime | None = None, limit: int = 50, user=None) -> dict:
    """Processa envios devidos da sequência 0/1/4/8 respeitando kill switch, janela, teto e supressão."""
    ts = now or timezone.now()
    cfg = get_automation_config()
    due_qs = (
        OutboundCadence.objects.select_related('prospect')
        .filter(
            email_stopped_reason='',
            email_next_send_at__isnull=False,
            email_next_send_at__lte=ts,
            email_step__lt=len(EMAIL_SEQUENCE_OFFSETS_DAYS),
        )
        .order_by('email_next_send_at', 'id')[:limit]
    )

    stats = {'processed': 0, 'sent': 0, 'blocked': 0, 'failed': 0, 'stopped_opt_out': 0, 'reasons': []}
    adapter = get_email_adapter(cfg.email_provider)

    for cadence in due_qs:
        stats['processed'] += 1
        prospect = cadence.prospect

        if is_prospect_suppressed(prospect):
            cadence.email_stopped_reason = 'opt_out'
            cadence.email_next_send_at = None
            cadence.state = 'stopped_opt_out'
            cadence.save(update_fields=['email_stopped_reason', 'email_next_send_at', 'state', 'updated_at'])
            stats['stopped_opt_out'] += 1
            continue

        allowed, reason = check_dispatch_allowed(prospect, 'email', now=ts, config=cfg)
        if not allowed:
            stats['blocked'] += 1
            if reason not in stats['reasons']:
                stats['reasons'].append(reason)
            OutboundInteractionLog.objects.create(
                prospect=prospect,
                channel='email',
                direction='outbound',
                provider=cfg.email_provider,
                status='blocked',
                outcome=reason,
                error_message=f'Envio de e-mail bloqueado: {reason}',
                created_by=user,
            )
            continue

        step_idx = cadence.email_step  # 0..3
        tpl = DEFAULT_EMAIL_TEMPLATES[step_idx]
        ctx = {
            'company_name': prospect.company_name or 'sua empresa',
            'contact_name': prospect.contact_name or 'tudo bem',
            'segment': prospect.segment or 'seu setor',
        }
        subject = tpl['subject'].format(**ctx)
        body = tpl['body'].format(**ctx)

        result = adapter.send_email(
            to_email=prospect.contact_email,
            subject=subject,
            body=body,
            step=step_idx + 1,
            unsubscribe_url=f'https://inova.local/unsubscribe/{prospect.pk}',
        )

        if result.ok:
            stats['sent'] += 1
            new_step = step_idx + 1
            cadence.email_step = new_step
            delta_days = _next_delay_days(new_step)
            if delta_days is None:
                cadence.email_stopped_reason = 'completed'
                cadence.email_next_send_at = None
            else:
                cadence.email_next_send_at = ts + timedelta(days=delta_days)
            cadence.save(update_fields=['email_step', 'email_stopped_reason', 'email_next_send_at', 'updated_at'])

            prospect.last_contact_at = ts
            u_fields = ['last_contact_at', 'updated_at']
            if prospect.status == 'outbound_base':
                prospect.status = 'outbound_prospecting'
                u_fields.append('status')
            prospect.save(update_fields=u_fields)
        else:
            stats['failed'] += 1
            cadence.last_error = result.error
            cadence.last_error_at = ts
            cadence.save(update_fields=['last_error', 'last_error_at', 'updated_at'])

        OutboundInteractionLog.objects.create(
            prospect=prospect,
            channel='email',
            direction='outbound',
            provider=result.provider,
            external_id=result.external_id,
            status=result.status if result.ok else 'failed',
            outcome=f'email_step_{step_idx + 1}' if result.ok else 'provider_error',
            payload_summary={'step': step_idx + 1, 'subject': subject[:120]},
            error_message=result.error,
            created_by=user,
        )

    return stats
