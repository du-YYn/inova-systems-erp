"""Máquina de estados, governança, exclusividade, opt-in e opt-out universal (Fase 2)."""
from __future__ import annotations

from datetime import datetime, time
from zoneinfo import ZoneInfo

from django.db import transaction
from django.utils import timezone

from core.audit import log_audit
from sales import outbound
from sales.models import (
    OutboundAutomationConfig,
    OutboundCadence,
    OutboundInteractionLog,
    Prospect,
)
from .adapters import (
    DispatchResult,
    get_voice_adapter,
    get_whatsapp_adapter,
)

# Transições válidas da máquina de estados da cadência outbound
VALID_TRANSITIONS: dict[str, set[str]] = {
    'idle': {'queued', 'voice_active', 'whatsapp_active', 'email_active', 'handoff_human', 'stopped_opt_out', 'failed'},
    'queued': {'voice_active', 'whatsapp_active', 'email_active', 'handoff_human', 'stopped_opt_out', 'failed'},
    'voice_active': {'whatsapp_active', 'pre_qualified', 'meeting_offered', 'handoff_human', 'completed', 'stopped_opt_out', 'failed'},
    'whatsapp_active': {'pre_qualified', 'meeting_offered', 'meeting_scheduled', 'handoff_human', 'completed', 'stopped_opt_out', 'failed'},
    'email_active': {'voice_active', 'whatsapp_active', 'pre_qualified', 'handoff_human', 'completed', 'stopped_opt_out', 'failed'},
    'pre_qualified': {'meeting_offered', 'meeting_scheduled', 'handoff_human', 'stopped_opt_out', 'failed'},
    'meeting_offered': {'meeting_scheduled', 'whatsapp_active', 'handoff_human', 'stopped_opt_out', 'failed'},
    'meeting_scheduled': {'meeting_confirmed', 'no_show_recovery', 'completed', 'handoff_human', 'stopped_opt_out', 'failed'},
    'meeting_confirmed': {'completed', 'no_show_recovery', 'handoff_human', 'stopped_opt_out'},
    'no_show_recovery': {'meeting_offered', 'meeting_scheduled', 'handoff_human', 'completed', 'stopped_opt_out', 'failed'},
    'handoff_human': {'whatsapp_active', 'pre_qualified', 'meeting_offered', 'meeting_scheduled', 'completed', 'stopped_opt_out'},
    'failed': {'queued', 'voice_active', 'whatsapp_active', 'email_active', 'handoff_human', 'stopped_opt_out'},
    'completed': {'stopped_opt_out'},
    'stopped_opt_out': set(),  # Terminal na automação: exige intervenção explícita
}

VALID_CALL_OUTCOMES = frozenset({
    'answered',
    'no_answer',
    'voicemail',
    'busy',
    'invalid_number',
    'opt_out',
    'whatsapp_authorized',
    'not_interested',
    'callback_requested',
})


class OutboundRuleError(ValueError):
    """Violação de regra de domínio da Fase 2 (exclusividade, opt-out, transição)."""


class ExclusivityViolationError(OutboundRuleError):
    """Tentativa de abordar no canal exclusivo oposto (ligação x API WhatsApp)."""


def get_automation_config() -> OutboundAutomationConfig:
    """Retorna o singleton de configuração (criado com todos interruptores DESLIGADOS)."""
    config = OutboundAutomationConfig.objects.order_by('id').first()
    if config is None:
        config = OutboundAutomationConfig.objects.create(
            global_enabled=False,
            voice_enabled=False,
            whatsapp_enabled=False,
            email_enabled=False,
            whatsapp_require_opt_in=True,
        )
    return config


def get_or_create_cadence(prospect: Prospect) -> OutboundCadence:
    cadence, _ = OutboundCadence.objects.get_or_create(prospect=prospect)
    return cadence


def transition_cadence(cadence: OutboundCadence, new_state: str, *, save: bool = True) -> OutboundCadence:
    if cadence.state == new_state:
        return cadence
    allowed = VALID_TRANSITIONS.get(cadence.state, set())
    if new_state not in allowed:
        raise OutboundRuleError(
            f"Transição inválida na cadência: '{cadence.state}' -> '{new_state}'."
        )
    cadence.state = new_state
    if new_state != 'failed':
        cadence.last_error = ''
    if save:
        cadence.save(update_fields=['state', 'last_error', 'updated_at'])
    return cadence


def is_within_window(config: OutboundAutomationConfig, now: datetime | None = None) -> bool:
    """Verifica se now está dentro da janela operacional configurada (America/Sao_Paulo)."""
    current = now or timezone.now()
    tz = ZoneInfo(config.window_timezone or 'America/Sao_Paulo')
    local_dt = current.astimezone(tz)
    if not config.allow_weekends and local_dt.weekday() >= 5:
        return False
    return config.window_start_hour <= local_dt.hour < config.window_end_hour


def daily_dispatch_count(channel: str, *, config: OutboundAutomationConfig | None = None, now: datetime | None = None) -> int:
    """Quantidade de envios outbound efetivos hoje na timezone operacional."""
    cfg = config or get_automation_config()
    current = now or timezone.now()
    tz = ZoneInfo(cfg.window_timezone or 'America/Sao_Paulo')
    local_dt = current.astimezone(tz)
    start_of_day = datetime.combine(local_dt.date(), time.min, tzinfo=tz)
    return OutboundInteractionLog.objects.filter(
        channel=channel,
        direction='outbound',
        status__in=['queued', 'sent', 'delivered', 'answered'],
        created_at__gte=start_of_day,
    ).count()


def is_prospect_suppressed(prospect: Prospect) -> bool:
    """True se o prospect pediu opt-out ou se algum identificador está na lista de supressão."""
    if prospect.opt_out_requested or prospect.status == 'opt_out':
        return True
    keys = outbound.prospect_identity_keys(prospect)
    if not keys:
        return False
    return bool(outbound.suppression_hits(keys))


def assign_exclusive_channel(cadence: OutboundCadence, channel: str, *, save: bool = True) -> OutboundCadence:
    """Garante a exclusividade estrita: quem entra na API do WhatsApp não recebe ligação e vice-versa."""
    if channel not in ('voice', 'whatsapp_api'):
        raise OutboundRuleError(f"Canal exclusivo inválido: '{channel}'.")
    if cadence.exclusive_channel and cadence.exclusive_channel != channel:
        raise ExclusivityViolationError(
            f"Conflito de exclusividade: lead já alocado em '{cadence.exclusive_channel}', "
            f"não pode ser abordado por '{channel}'."
        )
    if not cadence.exclusive_channel:
        cadence.exclusive_channel = channel
        if save:
            cadence.save(update_fields=['exclusive_channel', 'updated_at'])
    return cadence


def check_dispatch_allowed(
    prospect: Prospect,
    channel: str,
    *,
    is_cold_whatsapp_api: bool = False,
    now: datetime | None = None,
    config: OutboundAutomationConfig | None = None,
) -> tuple[bool, str]:
    """Portão único de segurança antes de qualquer disparo automático."""
    cfg = config or get_automation_config()

    if not cfg.global_enabled:
        return False, 'global_kill_switch_off'

    channel_flag = {
        'voice': cfg.voice_enabled,
        'whatsapp': cfg.whatsapp_enabled,
        'email': cfg.email_enabled,
    }.get(channel, False)
    if not channel_flag:
        return False, f'{channel}_kill_switch_off'

    if is_prospect_suppressed(prospect):
        return False, 'opt_out_suppressed'

    cadence = get_or_create_cadence(prospect)
    if cadence.state == 'stopped_opt_out':
        return False, 'cadence_stopped_opt_out'

    if not is_within_window(cfg, now=now):
        return False, 'outside_operational_window'

    cap = {
        'voice': cfg.daily_cap_voice,
        'whatsapp': cfg.daily_cap_whatsapp,
        'email': cfg.daily_cap_email,
    }.get(channel, 0)
    if daily_dispatch_count(channel, config=cfg, now=now) >= cap:
        return False, f'{channel}_daily_cap_reached'

    # Exclusividade ligação x abordagem fria pela API do WhatsApp
    if channel == 'voice' and cadence.exclusive_channel == 'whatsapp_api':
        return False, 'exclusivity_conflict_whatsapp_api'
    if channel == 'whatsapp' and is_cold_whatsapp_api and cadence.exclusive_channel == 'voice':
        return False, 'exclusivity_conflict_voice'

    # Padrão LGPD/Meta: WhatsApp automático somente com autorização registrada
    if channel == 'whatsapp' and cfg.whatsapp_require_opt_in and not cadence.whatsapp_opt_in_granted:
        return False, 'whatsapp_opt_in_required'

    return True, 'allowed'


@transaction.atomic
def record_whatsapp_opt_in(
    prospect: Prospect,
    *,
    channel: str,
    proof: str,
    granted_at: datetime | None = None,
    user=None,
) -> OutboundCadence:
    """Registra autorização explícita para contato no WhatsApp (canal, data, prova)."""
    if is_prospect_suppressed(prospect):
        raise OutboundRuleError('Lead está em opt-out/supressão e não pode receber autorização automática.')
    if not proof or not proof.strip():
        raise OutboundRuleError('A prova da autorização de WhatsApp é obrigatória.')
    valid_channels = {c[0] for c in OutboundCadence.OPT_IN_CHANNEL_CHOICES if c[0]}
    if channel not in valid_channels:
        raise OutboundRuleError(f"Canal de autorização inválido: '{channel}'.")

    ts = granted_at or timezone.now()
    cadence = get_or_create_cadence(prospect)
    cadence.whatsapp_opt_in_granted = True
    cadence.whatsapp_opt_in_channel = channel
    cadence.whatsapp_opt_in_at = ts
    cadence.whatsapp_opt_in_proof = proof.strip()[:1000]
    cadence.save(update_fields=[
        'whatsapp_opt_in_granted', 'whatsapp_opt_in_channel',
        'whatsapp_opt_in_at', 'whatsapp_opt_in_proof', 'updated_at',
    ])

    OutboundInteractionLog.objects.create(
        prospect=prospect,
        channel='whatsapp',
        direction='system',
        provider='crm',
        status='delivered',
        outcome='whatsapp_opt_in_recorded',
        payload_summary={'channel': channel, 'proof': cadence.whatsapp_opt_in_proof[:200]},
        created_by=user,
    )
    log_audit(
        user,
        'outbound_whatsapp_opt_in',
        'prospect',
        prospect.pk,
        details=f'WhatsApp opt-in registrado via {channel}',
        new_value={'channel': channel, 'granted_at': ts.isoformat()},
    )
    return cadence


@transaction.atomic
def trigger_universal_opt_out(
    prospect: Prospect,
    *,
    channel: str,
    reason: str = '',
    proof: str = '',
    user=None,
    now: datetime | None = None,
) -> OutboundCadence:
    """Opt-out universal em todos os canais, reaproveitando ProspectOptOutSuppression."""
    ts = now or timezone.now()
    prospect.opt_out_requested = True
    if not prospect.opt_out_at:
        prospect.opt_out_at = ts
    prospect.status = 'opt_out'
    prospect.save(update_fields=['opt_out_requested', 'opt_out_at', 'status', 'updated_at'])

    # Garante gravação imediata dos hashes na lista de supressão (sobrevive a DELETE)
    outbound.record_suppression(
        outbound.prospect_identity_keys(prospect),
        prospect_id=prospect.pk,
        origin='opt_out',
    )

    cadence = get_or_create_cadence(prospect)
    cadence.state = 'stopped_opt_out'
    cadence.whatsapp_opt_in_granted = False
    cadence.email_stopped_reason = 'opt_out'
    cadence.email_next_send_at = None
    cadence.save(update_fields=[
        'state', 'whatsapp_opt_in_granted', 'email_stopped_reason',
        'email_next_send_at', 'updated_at',
    ])

    OutboundInteractionLog.objects.create(
        prospect=prospect,
        channel=channel if channel in {'voice', 'whatsapp', 'email', 'meeting', 'system'} else 'system',
        direction='inbound',
        provider='crm',
        status='blocked',
        outcome='universal_opt_out',
        payload_summary={'reason': reason[:200], 'proof': proof[:200]},
        created_by=user,
    )
    log_audit(
        user,
        'outbound_universal_opt_out',
        'prospect',
        prospect.pk,
        details=f'Opt-out universal acionado via {channel}: {reason[:120]}',
    )
    return cadence


@transaction.atomic
def record_call_attempt(
    prospect: Prospect,
    *,
    outcome: str,
    duration_seconds: int = 0,
    summary: str = '',
    provider: str = 'simulated',
    external_id: str = '',
    whatsapp_opt_in: bool = False,
    whatsapp_opt_in_proof: str = '',
    user=None,
    now: datetime | None = None,
) -> OutboundInteractionLog:
    """Registra tentativa/resultado de ligação, atualiza last_contact_at automaticamente
    e aplica exclusividade, consentimento WhatsApp ou opt-out."""
    if outcome not in VALID_CALL_OUTCOMES:
        raise OutboundRuleError(f"Resultado de ligação inválido: '{outcome}'.")
    if is_prospect_suppressed(prospect):
        raise OutboundRuleError('Lead está em opt-out/supressão; não é permitido registrar nova tentativa.')

    ts = now or timezone.now()
    cadence = get_or_create_cadence(prospect)
    assign_exclusive_channel(cadence, 'voice', save=False)

    cadence.voice_attempts += 1
    cadence.last_voice_outcome = outcome
    if cadence.state in ('idle', 'queued', 'email_active'):
        cadence.state = 'voice_active'
    cadence.save(update_fields=['exclusive_channel', 'voice_attempts', 'last_voice_outcome', 'state', 'updated_at'])

    # Atualiza last_contact_at automaticamente e avança Base -> Em Prospecção
    update_fields = ['last_contact_at', 'updated_at']
    prospect.last_contact_at = ts
    if prospect.status == 'outbound_base':
        prospect.status = 'outbound_prospecting'
        update_fields.append('status')
    if not prospect.outbound_channel:
        prospect.outbound_channel = 'phone'
        update_fields.append('outbound_channel')
    prospect.save(update_fields=update_fields)

    log_status = {
        'answered': 'answered',
        'whatsapp_authorized': 'answered',
        'not_interested': 'answered',
        'callback_requested': 'answered',
        'opt_out': 'answered',
        'no_answer': 'no_answer',
        'voicemail': 'voicemail',
        'busy': 'busy',
        'invalid_number': 'failed',
    }[outcome]

    log_entry = OutboundInteractionLog.objects.create(
        prospect=prospect,
        channel='voice',
        direction='outbound',
        provider=provider,
        external_id=external_id,
        status=log_status,
        outcome=outcome,
        duration_seconds=max(0, int(duration_seconds or 0)),
        payload_summary={'summary': summary[:300]},
        created_by=user,
    )

    if outcome == 'opt_out':
        trigger_universal_opt_out(
            prospect,
            channel='voice',
            reason='Lead solicitou descadastro durante a ligação',
            proof=summary or external_id or 'call_attempt',
            user=user,
            now=ts,
        )
    elif whatsapp_opt_in or outcome == 'whatsapp_authorized':
        proof = whatsapp_opt_in_proof.strip() or summary.strip() or f'Autorizado na ligação ({external_id or log_entry.pk})'
        record_whatsapp_opt_in(
            prospect,
            channel='voice_call',
            proof=proof,
            granted_at=ts,
            user=user,
        )
        if cadence.state in ('idle', 'queued', 'voice_active'):
            cadence.refresh_from_db()
            cadence.state = 'whatsapp_active'
            cadence.save(update_fields=['state', 'updated_at'])

    return log_entry


def dispatch_voice_call(
    prospect: Prospect,
    *,
    script_variant: str = 'default',
    user=None,
    now: datetime | None = None,
) -> tuple[DispatchResult, OutboundInteractionLog]:
    """Dispara ligação via adaptador de voz respeitando todas as guardas."""
    cfg = get_automation_config()
    allowed, reason = check_dispatch_allowed(prospect, 'voice', now=now, config=cfg)
    if not allowed:
        log_entry = OutboundInteractionLog.objects.create(
            prospect=prospect,
            channel='voice',
            direction='outbound',
            provider=cfg.voice_provider,
            status='blocked',
            outcome=reason,
            error_message=f'Disparo de voz bloqueado: {reason}',
            created_by=user,
        )
        return DispatchResult(ok=False, provider=cfg.voice_provider, status='blocked', error=reason), log_entry

    cadence = get_or_create_cadence(prospect)
    assign_exclusive_channel(cadence, 'voice')
    adapter = get_voice_adapter(cfg.voice_provider)
    phone_e164 = outbound.phone_e164(prospect.contact_phone) if hasattr(outbound, 'phone_e164') else prospect.contact_phone
    result = adapter.start_call(
        phone_e164=phone_e164 or prospect.contact_phone,
        company_name=prospect.company_name,
        contact_name=prospect.contact_name,
        script_variant=script_variant,
    )
    ts = now or timezone.now()
    if result.ok:
        prospect.last_contact_at = ts
        update_fields = ['last_contact_at', 'updated_at']
        if prospect.status == 'outbound_base':
            prospect.status = 'outbound_prospecting'
            update_fields.append('status')
        prospect.save(update_fields=update_fields)
        if cadence.state in ('idle', 'queued', 'email_active'):
            cadence.state = 'voice_active'
            cadence.save(update_fields=['state', 'updated_at'])
    else:
        cadence.state = 'failed'
        cadence.last_error = result.error
        cadence.last_error_at = ts
        cadence.save(update_fields=['state', 'last_error', 'last_error_at', 'updated_at'])

    log_entry = OutboundInteractionLog.objects.create(
        prospect=prospect,
        channel='voice',
        direction='outbound',
        provider=result.provider,
        external_id=result.external_id,
        status=result.status if result.ok else 'failed',
        outcome='dispatched' if result.ok else 'provider_error',
        payload_summary=result.meta,
        error_message=result.error,
        created_by=user,
    )
    if now is not None:
        OutboundInteractionLog.objects.filter(pk=log_entry.pk).update(created_at=ts)
    return result, log_entry


def dispatch_whatsapp_message(
    prospect: Prospect,
    text: str,
    *,
    is_cold_api: bool = False,
    template_name: str = '',
    user=None,
    now: datetime | None = None,
) -> tuple[DispatchResult, OutboundInteractionLog]:
    """Envia mensagem WhatsApp via adaptador respeitando kill switch, opt-in, exclusividade, janela e teto."""
    cfg = get_automation_config()
    allowed, reason = check_dispatch_allowed(
        prospect, 'whatsapp', is_cold_whatsapp_api=is_cold_api, now=now, config=cfg,
    )
    if not allowed:
        log_entry = OutboundInteractionLog.objects.create(
            prospect=prospect,
            channel='whatsapp',
            direction='outbound',
            provider=cfg.whatsapp_provider,
            status='blocked',
            outcome=reason,
            error_message=f'Envio WhatsApp bloqueado: {reason}',
            created_by=user,
        )
        return DispatchResult(ok=False, provider=cfg.whatsapp_provider, status='blocked', error=reason), log_entry

    cadence = get_or_create_cadence(prospect)
    if is_cold_api:
        assign_exclusive_channel(cadence, 'whatsapp_api')

    adapter = get_whatsapp_adapter(cfg.whatsapp_provider)
    phone_e164 = outbound.phone_e164(prospect.contact_phone) if hasattr(outbound, 'phone_e164') else prospect.contact_phone
    result = adapter.send_message(
        phone_e164=phone_e164 or prospect.contact_phone,
        text=text,
        template_name=template_name,
    )
    ts = now or timezone.now()
    if result.ok:
        prospect.last_contact_at = ts
        update_fields = ['last_contact_at', 'updated_at']
        if prospect.status == 'outbound_base':
            prospect.status = 'outbound_prospecting'
            update_fields.append('status')
        prospect.save(update_fields=update_fields)
        if cadence.state in ('idle', 'queued', 'email_active'):
            cadence.state = 'whatsapp_active'
            cadence.save(update_fields=['state', 'updated_at'])
    else:
        cadence.state = 'failed'
        cadence.last_error = result.error
        cadence.last_error_at = ts
        cadence.save(update_fields=['state', 'last_error', 'last_error_at', 'updated_at'])

    log_entry = OutboundInteractionLog.objects.create(
        prospect=prospect,
        channel='whatsapp',
        direction='outbound',
        provider=result.provider,
        external_id=result.external_id,
        status=result.status if result.ok else 'failed',
        outcome='sent' if result.ok else 'provider_error',
        payload_summary={'preview': text[:160], 'template': template_name, 'is_cold_api': is_cold_api},
        error_message=result.error,
        created_by=user,
    )
    if now is not None:
        OutboundInteractionLog.objects.filter(pk=log_entry.pk).update(created_at=ts)
    return result, log_entry
