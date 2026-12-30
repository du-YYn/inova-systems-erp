"""Sequência de e-mail frio 0/1/4/8 dias (separada do Resend, que é só opt-in).

Dois modos, conforme o adaptador do provedor (ADR-006/ADR-009):
- ``per_step`` (simulado): o ERP envia cada passo 0/1/4/8.
- ``campaign`` (Smartlead): a sequência mora na campanha do provedor; o ERP inscreve o
  lead uma vez, recebe os eventos pelo webhook e propaga as paradas do lado do ERP
  (resposta no WhatsApp, agendamento, cadastro, descadastro) para o provedor.

Concorrência: cada passo é "reivindicado" com compare-and-set antes do envio, então
dois processos nunca enviam o mesmo passo. Retentativa só quando segura.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from django.db import transaction
from django.utils import timezone

from sales.models import OutboundCadence, OutboundInteractionLog, Prospect
from .adapters import DispatchResult, get_email_adapter
from .state_machine import (
    check_dispatch_allowed,
    get_automation_config,
    get_or_create_cadence,
    is_prospect_suppressed,
    trigger_universal_opt_out,
)

# Passos da cadência: dia 0 (principal) + dias 1, 4 e 8 (3 sequências)
EMAIL_SEQUENCE_OFFSETS_DAYS = (0, 1, 4, 8)

# Retentativa segura de um passo (ou da inscrição na campanha): 3 tentativas, espera 15 e 60 min.
MAX_EMAIL_ATTEMPTS = 3
EMAIL_RETRY_BACKOFF_MINUTES = {1: 15, 2: 60}
# Paradas que precisam ser avisadas ao provedor de campanha.
PROVIDER_STOP_REASONS = ('replied', 'landing_signup', 'scheduled', 'opt_out')
MAX_STOP_SYNC_ATTEMPTS = 6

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
    cadence.email_attempts = 0
    cadence.email_provider_ref = ''
    cadence.email_enrolled_at = None
    cadence.email_provider_stop_synced_at = None
    if cadence.state in ('idle', 'queued'):
        cadence.state = 'email_active'
    cadence.save(update_fields=[
        'email_step', 'email_stopped_reason', 'email_next_send_at', 'email_attempts', 'email_provider_ref',
        'email_enrolled_at', 'email_provider_stop_synced_at', 'state', 'updated_at',
    ])
    return cadence


@transaction.atomic
def stop_email_sequence(
    prospect: Prospect,
    *,
    reason: str,
    now: datetime | None = None,
    user=None,
    provider_synced: bool = False,
) -> OutboundCadence:
    """Para imediatamente a sequência de e-mail em resposta, cadastro, agendamento, bounce ou opt-out.

    ``provider_synced``: a parada veio do próprio provedor (webhook), não precisa ser avisada a ele.
    """
    valid_reasons = {'replied', 'landing_signup', 'scheduled', 'opt_out', 'bounced', 'completed'}
    if reason not in valid_reasons:
        raise ValueError(f"Motivo de parada inválido: '{reason}'.")
    ts = now or timezone.now()

    if reason == 'opt_out':
        cadence = trigger_universal_opt_out(
            prospect,
            channel='email',
            reason='Descadastro solicitado na sequência de e-mail',
            user=user,
            now=now,
        )
    else:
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
    if provider_synced:
        cadence.email_provider_stop_synced_at = ts
        cadence.save(update_fields=['email_provider_stop_synced_at', 'updated_at'])
    return cadence


def _next_delay_days(current_step: int) -> int | None:
    """Diferença em dias do passo atual (1-indexed) para o próximo passo em (0, 1, 4, 8)."""
    if current_step >= len(EMAIL_SEQUENCE_OFFSETS_DAYS):
        return None
    return EMAIL_SEQUENCE_OFFSETS_DAYS[current_step] - EMAIL_SEQUENCE_OFFSETS_DAYS[current_step - 1]


def claim_email_step(cadence: OutboundCadence) -> bool:
    """Compare-and-set: só quem ainda vê o passo devido consegue tirá-lo da fila."""
    claimed = OutboundCadence.objects.filter(
        pk=cadence.pk,
        email_step=cadence.email_step,
        email_next_send_at=cadence.email_next_send_at,
        email_stopped_reason='',
    ).update(email_next_send_at=None)
    if claimed:
        cadence.email_next_send_at = None
    return bool(claimed)


def _handle_email_failure(
    cadence: OutboundCadence,
    prospect: Prospect,
    result: DispatchResult,
    *,
    ts: datetime,
    what: str,
    user,
) -> None:
    """Falha segura -> nova tentativa com espera; incerta ou definitiva -> pausa visível."""
    cadence.email_attempts += 1
    retry_at = None
    if result.retry_safe and cadence.email_attempts < MAX_EMAIL_ATTEMPTS:
        retry_at = ts + timedelta(minutes=EMAIL_RETRY_BACKOFF_MINUTES.get(cadence.email_attempts, 60))
        cadence.email_next_send_at = retry_at
        cadence.last_error = f'Falha em {what}: {result.error} Nova tentativa automática agendada.'
    elif result.uncertain:
        cadence.email_next_send_at = None
        cadence.last_error = (
            f'Resultado incerto em {what}: {result.error} Não reenviado automaticamente; '
            'confira no provedor antes de reenviar.'
        )
    else:
        cadence.email_next_send_at = None
        cadence.last_error = f'Falha em {what}: {result.error} Sequência pausada até revisão.'
    cadence.last_error_at = ts
    cadence.save(update_fields=['email_attempts', 'email_next_send_at', 'last_error', 'last_error_at', 'updated_at'])

    OutboundInteractionLog.objects.create(
        prospect=prospect,
        channel='email',
        direction='outbound',
        provider=result.provider,
        status='uncertain' if result.uncertain else 'failed',
        outcome='provider_not_configured' if result.error_kind == 'not_configured' else 'provider_error',
        payload_summary={'what': what},
        error_message=cadence.last_error,
        error_kind=result.error_kind,
        attempt=cadence.email_attempts,
        next_retry_at=retry_at,
        created_by=user,
    )


def _split_name(full_name: str) -> tuple[str, str]:
    parts = (full_name or '').strip().split()
    if not parts:
        return '', ''
    return parts[0], ' '.join(parts[1:])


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

    stats = {
        'processed': 0, 'sent': 0, 'enrolled': 0, 'blocked': 0, 'failed': 0, 'stopped_opt_out': 0, 'reasons': [],
    }
    adapter = get_email_adapter(cfg.email_provider)
    campaign_mode = getattr(adapter, 'mode', 'per_step') == 'campaign'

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
            if reason.endswith('_daily_cap_reached'):
                break  # teto do dia: os demais ficam para amanhã, sem um bloqueio por lead
            continue

        if not claim_email_step(cadence):
            continue  # outro processo já pegou este passo

        if campaign_mode:
            first, last = _split_name(prospect.contact_name)
            result = adapter.enroll_lead(
                email=prospect.contact_email,
                first_name=first,
                last_name=last,
                company_name=prospect.company_name or '',
                custom_fields={'segmento': prospect.segment or '', 'cidade': prospect.city or ''},
            )
            if result.ok:
                stats['enrolled'] += 1
                cadence.email_enrolled_at = ts
                cadence.email_provider_ref = str(result.meta.get('campaign_id') or '')[:120]
                cadence.email_attempts = 0
                cadence.save(update_fields=['email_enrolled_at', 'email_provider_ref', 'email_attempts', 'updated_at'])
                OutboundInteractionLog.objects.create(
                    prospect=prospect,
                    channel='email',
                    direction='outbound',
                    provider=result.provider,
                    external_id=result.external_id,
                    status='queued',
                    outcome='email_enrolled',
                    payload_summary={k: v for k, v in result.meta.items() if k in ('campaign_id', 'upload_count', 'already_added')},
                    created_by=user,
                )
            else:
                stats['failed'] += 1
                _handle_email_failure(cadence, prospect, result, ts=ts, what='inscrição na campanha', user=user)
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

        if not result.ok:
            stats['failed'] += 1
            _handle_email_failure(cadence, prospect, result, ts=ts, what=f'passo {step_idx + 1}', user=user)
            continue

        stats['sent'] += 1
        new_step = step_idx + 1
        cadence.email_step = new_step
        cadence.email_attempts = 0
        delta_days = _next_delay_days(new_step)
        if delta_days is None:
            cadence.email_stopped_reason = 'completed'
            cadence.email_next_send_at = None
        else:
            cadence.email_next_send_at = ts + timedelta(days=delta_days)
        cadence.save(update_fields=[
            'email_step', 'email_attempts', 'email_stopped_reason', 'email_next_send_at', 'updated_at',
        ])

        prospect.last_contact_at = ts
        u_fields = ['last_contact_at', 'updated_at']
        if prospect.status == 'outbound_base':
            prospect.status = 'outbound_prospecting'
            u_fields.append('status')
        prospect.save(update_fields=u_fields)

        OutboundInteractionLog.objects.create(
            prospect=prospect,
            channel='email',
            direction='outbound',
            provider=result.provider,
            external_id=result.external_id,
            status=result.status,
            outcome=f'email_step_{step_idx + 1}',
            payload_summary={'step': step_idx + 1, 'subject': subject[:120]},
            created_by=user,
        )

    return stats


def sync_email_provider_stops(*, now: datetime | None = None, limit: int = 50) -> dict:
    """Avisa o provedor de campanha das paradas decididas no ERP (pausa ou descadastro).

    Roda mesmo com os interruptores desligados: só REDUZ contato (um descadastro no
    WhatsApp precisa parar a campanha de e-mail que já está no provedor).
    """
    ts = now or timezone.now()
    cfg = get_automation_config()
    adapter = get_email_adapter(cfg.email_provider)
    stats = {'stops_synced': 0, 'stop_failures': 0}
    if getattr(adapter, 'mode', 'per_step') != 'campaign':
        return stats
    pending = (
        OutboundCadence.objects.select_related('prospect')
        .filter(
            email_enrolled_at__isnull=False,
            email_provider_stop_synced_at__isnull=True,
            email_stopped_reason__in=PROVIDER_STOP_REASONS,
        )
        .order_by('updated_at', 'id')[:limit]
    )
    for cadence in pending:
        prospect = cadence.prospect
        previous_failures = OutboundInteractionLog.objects.filter(
            prospect=prospect, channel='email', outcome='email_provider_stop', status__in=('failed', 'uncertain'),
            payload_summary__reason=cadence.email_stopped_reason,
        ).count()
        if previous_failures >= MAX_STOP_SYNC_ATTEMPTS:
            continue  # já visível no painel: precisa de ação manual no provedor
        result = adapter.stop_lead(email=prospect.contact_email, reason=cadence.email_stopped_reason)
        if result.ok:
            stats['stops_synced'] += 1
            OutboundCadence.objects.filter(pk=cadence.pk).update(email_provider_stop_synced_at=ts)
            status, message = 'delivered', ''
        else:
            stats['stop_failures'] += 1
            status = 'uncertain' if result.uncertain else 'failed'
            message = (
                f'Não foi possível avisar o provedor de e-mail da parada ({cadence.email_stopped_reason}): '
                f'{result.error} Nova tentativa na próxima rodada.'
            )
        OutboundInteractionLog.objects.create(
            prospect=prospect,
            channel='email',
            direction='system',
            provider=result.provider,
            status=status,
            outcome='email_provider_stop',
            payload_summary={'reason': cadence.email_stopped_reason, **{
                k: v for k, v in result.meta.items() if k in ('action', 'lead_not_found')
            }},
            error_message=message,
            error_kind=result.error_kind,
        )
    return stats
