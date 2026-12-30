"""Views REST da Prospecção Outbound — Fase 2."""
from __future__ import annotations

import hmac
import json
import logging

from django.conf import settings as django_settings
from django.db.models import Count
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import HasSectorAccess
from core.audit import log_audit
from sales.models import (
    OutboundCadence,
    OutboundInteractionLog,
    Prospect,
)
from .ai_qualifier import DEFAULT_WHATSAPP_SCRIPT, simulate_inbound_message
from .llm import llm_usage_today, resolve_llm
from .providers import provider_status
from .signatures import verify_meta_signature, verify_retell_signature, verify_standard_webhook
from .webhooks import process_retell_event, process_smartlead_event, process_whatsapp_payload
from .email_sequence import (
    enroll_email_sequence,
    process_due_email_steps,
    stop_email_sequence,
)
from .scheduler import (
    confirm_meeting_attendance,
    confirm_offered_slot,
    offer_meeting_slots,
    record_no_show,
    send_due_reminders,
)
from .serializers import (
    AISimulateInputSerializer,
    CallAttemptInputSerializer,
    ConfirmSlotInputSerializer,
    EmailEventInputSerializer,
    OutboundAutomationConfigSerializer,
    OutboundCadenceSerializer,
    OutboundInteractionLogSerializer,
    UniversalOptOutInputSerializer,
    WhatsAppOptInInputSerializer,
    WhatsAppSendInputSerializer,
)
from .state_machine import (
    OutboundRuleError,
    daily_dispatch_count,
    dispatch_voice_call,
    dispatch_whatsapp_message,
    get_automation_config,
    is_within_window,
    record_call_attempt,
    record_whatsapp_opt_in,
    trigger_universal_opt_out,
)

CommercialSectorAccess = HasSectorAccess('comercial')

logger = logging.getLogger('sales.outbound')

AUDITED_CONFIG_FIELDS = (
    'global_enabled', 'voice_enabled', 'whatsapp_enabled', 'email_enabled', 'whatsapp_require_opt_in',
    'ai_llm_enabled', 'voice_provider', 'whatsapp_provider', 'email_provider',
    'daily_cap_voice', 'daily_cap_whatsapp', 'daily_cap_email', 'window_start_hour', 'window_end_hour',
    'window_timezone', 'allow_weekends',
    # Entram no prompt da IA: mudança precisa ficar auditada.
    'ai_assistant_name', 'whatsapp_script_config',
)


def _llm_status(cfg) -> dict:
    """Estado da IA para o painel: nunca inclui a chave, só provedor/modelo e o motivo."""
    active = resolve_llm(cfg)
    configured = resolve_llm(cfg, require_panel_switch=False).adapter is not None
    s = active.settings
    return {
        'enabled_in_panel': bool(cfg.ai_llm_enabled),
        'configured': configured,
        'active': active.adapter is not None,
        'provider': s.provider,
        'model': s.model,
        'status_reason': active.reason,
        'usage_today': llm_usage_today(settings=s, tz_name=cfg.window_timezone),
    }


def _require_admin_or_manager(user):
    if getattr(user, 'role', None) not in ('admin', 'manager'):
        raise PermissionDenied('Apenas administradores ou gerentes podem alterar esta configuração.')


def _require_operator_or_above(user):
    if getattr(user, 'role', None) not in ('admin', 'manager', 'operator'):
        raise PermissionDenied('Perfil somente leitura não pode executar ações operacionais.')


class OutboundConfigView(APIView):
    permission_classes = [CommercialSectorAccess]

    def get(self, request):
        cfg = get_automation_config()
        data = OutboundAutomationConfigSerializer(cfg).data
        data['default_script'] = DEFAULT_WHATSAPP_SCRIPT
        data['within_window_now'] = is_within_window(cfg)
        return Response(data)

    def patch(self, request):
        _require_admin_or_manager(request.user)
        cfg = get_automation_config()
        old_snapshot = {field: getattr(cfg, field) for field in AUDITED_CONFIG_FIELDS}
        ser = OutboundAutomationConfigSerializer(cfg, data=request.data, partial=True)
        ser.is_valid(raise_exception=True)
        ser.save(updated_by=request.user)
        log_audit(
            request.user,
            'outbound_config_update',
            'outbound_automation_config',
            cfg.pk,
            details='Atualização de configuração da automação outbound Fase 2',
            old_value=old_snapshot,
            new_value={field: getattr(cfg, field) for field in AUDITED_CONFIG_FIELDS},
            request=request,
        )
        data = OutboundAutomationConfigSerializer(cfg).data
        data['default_script'] = DEFAULT_WHATSAPP_SCRIPT
        data['within_window_now'] = is_within_window(cfg)
        return Response(data)


class OutboundOpsDashboardView(APIView):
    """Visão operacional da Fase 2: interruptores, tetos, cadências, handoffs e falhas visíveis."""
    permission_classes = [CommercialSectorAccess]

    def get(self, request):
        cfg = get_automation_config()
        now = timezone.now()
        state_counts = dict(
            OutboundCadence.objects.values_list('state').annotate(c=Count('id')).values_list('state', 'c')
        )
        recent_failures = OutboundInteractionLog.objects.select_related('prospect').filter(
            status__in=['failed', 'blocked', 'uncertain'],
        )[:20]
        handoff_queue = OutboundCadence.objects.select_related('prospect').filter(
            state='handoff_human',
        ).order_by('-handoff_at', '-updated_at')[:20]
        recent_cadences = OutboundCadence.objects.select_related('prospect').order_by('-updated_at')[:25]
        recent_logs = OutboundInteractionLog.objects.select_related('prospect')[:25]

        return Response({
            'config': OutboundAutomationConfigSerializer(cfg).data,
            'within_window_now': is_within_window(cfg, now=now),
            'usage_today': {
                'voice': {'used': daily_dispatch_count('voice', config=cfg, now=now), 'cap': cfg.daily_cap_voice},
                'whatsapp': {'used': daily_dispatch_count('whatsapp', config=cfg, now=now), 'cap': cfg.daily_cap_whatsapp},
                'email': {'used': daily_dispatch_count('email', config=cfg, now=now), 'cap': cfg.daily_cap_email},
            },
            'cadence_by_state': state_counts,
            'failures_count': OutboundInteractionLog.objects.filter(status='failed').count(),
            'uncertain_count': OutboundInteractionLog.objects.filter(status='uncertain').count(),
            'blocked_count': OutboundInteractionLog.objects.filter(status='blocked').count(),
            'llm': _llm_status(cfg),
            'providers_status': {
                'voice': provider_status(cfg.voice_provider),
                'whatsapp': provider_status(cfg.whatsapp_provider),
                'email': provider_status(cfg.email_provider),
            },
            'handoff_count': OutboundCadence.objects.filter(state='handoff_human').count(),
            'recent_failures': OutboundInteractionLogSerializer(recent_failures, many=True).data,
            'handoff_queue': OutboundCadenceSerializer(handoff_queue, many=True).data,
            'recent_cadences': OutboundCadenceSerializer(recent_cadences, many=True).data,
            'recent_logs': OutboundInteractionLogSerializer(recent_logs, many=True).data,
        })


class ProspectCallAttemptView(APIView):
    permission_classes = [CommercialSectorAccess]

    def post(self, request, prospect_id: int):
        _require_operator_or_above(request.user)
        prospect = get_object_or_404(Prospect, pk=prospect_id)
        ser = CallAttemptInputSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        try:
            log_entry = record_call_attempt(prospect, user=request.user, **ser.validated_data)
        except OutboundRuleError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_409_CONFLICT)
        return Response(OutboundInteractionLogSerializer(log_entry).data, status=status.HTTP_201_CREATED)


class ProspectVoiceDispatchView(APIView):
    permission_classes = [CommercialSectorAccess]

    def post(self, request, prospect_id: int):
        _require_operator_or_above(request.user)
        prospect = get_object_or_404(Prospect, pk=prospect_id)
        script_variant = str(request.data.get('script_variant') or 'default')[:40]
        res, log_entry = dispatch_voice_call(prospect, script_variant=script_variant, user=request.user)
        http_status = status.HTTP_201_CREATED if res.ok else status.HTTP_409_CONFLICT
        return Response({
            'ok': res.ok,
            'error': res.error,
            'log': OutboundInteractionLogSerializer(log_entry).data,
        }, status=http_status)


class ProspectWhatsAppOptInView(APIView):
    permission_classes = [CommercialSectorAccess]

    def post(self, request, prospect_id: int):
        _require_operator_or_above(request.user)
        prospect = get_object_or_404(Prospect, pk=prospect_id)
        ser = WhatsAppOptInInputSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        try:
            cadence = record_whatsapp_opt_in(prospect, user=request.user, **ser.validated_data)
        except OutboundRuleError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_409_CONFLICT)
        return Response(OutboundCadenceSerializer(cadence).data, status=status.HTTP_200_OK)


class ProspectUniversalOptOutView(APIView):
    permission_classes = [CommercialSectorAccess]

    def post(self, request, prospect_id: int):
        _require_operator_or_above(request.user)
        prospect = get_object_or_404(Prospect, pk=prospect_id)
        ser = UniversalOptOutInputSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        cadence = trigger_universal_opt_out(prospect, user=request.user, **ser.validated_data)
        return Response(OutboundCadenceSerializer(cadence).data, status=status.HTTP_200_OK)


class ProspectWhatsAppSendView(APIView):
    permission_classes = [CommercialSectorAccess]

    def post(self, request, prospect_id: int):
        _require_operator_or_above(request.user)
        prospect = get_object_or_404(Prospect, pk=prospect_id)
        ser = WhatsAppSendInputSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        res, log_entry = dispatch_whatsapp_message(prospect, user=request.user, **ser.validated_data)
        http_status = status.HTTP_201_CREATED if res.ok else status.HTTP_409_CONFLICT
        return Response({
            'ok': res.ok,
            'error': res.error,
            'log': OutboundInteractionLogSerializer(log_entry).data,
        }, status=http_status)


class ProspectAISimulateView(APIView):
    """Simulador local da IA de pré-qualificação (sem envio externo)."""
    permission_classes = [CommercialSectorAccess]

    def post(self, request, prospect_id: int):
        _require_operator_or_above(request.user)
        prospect = get_object_or_404(Prospect, pk=prospect_id)
        ser = AISimulateInputSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        # Sem efeito no lead real (transação desfeita); o uso do modelo conta no teto diário.
        result = simulate_inbound_message(
            prospect,
            text=ser.validated_data['text'],
            message_type=ser.validated_data['message_type'],
            user=request.user,
        )
        return Response({
            'intent': result.intent,
            'reply_text': result.reply_text,
            'action': result.action,
            'handoff_human': result.handoff_human,
            'opt_out_triggered': result.opt_out_triggered,
            'meeting_scheduled': result.meeting_scheduled,
            'meta': result.meta,
        })


class ProspectOfferSlotsView(APIView):
    permission_classes = [CommercialSectorAccess]

    def post(self, request, prospect_id: int):
        _require_operator_or_above(request.user)
        prospect = get_object_or_404(Prospect, pk=prospect_id)
        try:
            slots = offer_meeting_slots(prospect, user=request.user)
        except OutboundRuleError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_409_CONFLICT)
        return Response({'slots': slots}, status=status.HTTP_200_OK)


class ProspectConfirmSlotView(APIView):
    permission_classes = [CommercialSectorAccess]

    def post(self, request, prospect_id: int):
        _require_operator_or_above(request.user)
        prospect = get_object_or_404(Prospect, pk=prospect_id)
        ser = ConfirmSlotInputSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        try:
            slot = confirm_offered_slot(prospect, ser.validated_data['slot_index'], user=request.user)
        except OutboundRuleError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({'slot': slot}, status=status.HTTP_200_OK)


class ProspectConfirmAttendanceView(APIView):
    permission_classes = [CommercialSectorAccess]

    def post(self, request, prospect_id: int):
        _require_operator_or_above(request.user)
        prospect = get_object_or_404(Prospect, pk=prospect_id)
        cadence = confirm_meeting_attendance(prospect, user=request.user)
        return Response(OutboundCadenceSerializer(cadence).data)


class ProspectNoShowView(APIView):
    permission_classes = [CommercialSectorAccess]

    def post(self, request, prospect_id: int):
        _require_operator_or_above(request.user)
        prospect = get_object_or_404(Prospect, pk=prospect_id)
        slots = record_no_show(prospect, user=request.user)
        return Response({'recovery_slots': slots})


class ProspectRemindersView(APIView):
    permission_classes = [CommercialSectorAccess]

    def post(self, request, prospect_id: int):
        _require_operator_or_above(request.user)
        prospect = get_object_or_404(Prospect, pk=prospect_id)
        sent = send_due_reminders(prospect, user=request.user)
        return Response({'sent': sent})


class ProspectEmailEnrollView(APIView):
    permission_classes = [CommercialSectorAccess]

    def post(self, request, prospect_id: int):
        _require_operator_or_above(request.user)
        prospect = get_object_or_404(Prospect, pk=prospect_id)
        cadence = enroll_email_sequence(prospect)
        return Response(OutboundCadenceSerializer(cadence).data)


class ProspectEmailEventView(APIView):
    permission_classes = [CommercialSectorAccess]

    def post(self, request, prospect_id: int):
        _require_operator_or_above(request.user)
        prospect = get_object_or_404(Prospect, pk=prospect_id)
        ser = EmailEventInputSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        cadence = stop_email_sequence(prospect, reason=ser.validated_data['reason'], user=request.user)
        return Response(OutboundCadenceSerializer(cadence).data)


class EmailSequenceTickView(APIView):
    permission_classes = [CommercialSectorAccess]

    def post(self, request):
        _require_operator_or_above(request.user)
        stats = process_due_email_steps(user=request.user)
        return Response(stats)


def _parse_json_body(request):
    """Corpo bruto -> dict (a assinatura já foi conferida sobre estes mesmos bytes)."""
    try:
        data = json.loads(request.body.decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _webhook_not_configured(setting_name: str, provider_label: str) -> Response:
    # O nome da variável vai só para o log do servidor (quem chama não precisa saber).
    logger.error('Webhook %s recusado: %s não configurado.', provider_label, setting_name)
    return Response(
        {'detail': 'Webhook não configurado neste servidor; requisição recusada.'},
        status=status.HTTP_503_SERVICE_UNAVAILABLE,
    )


class WhatsAppWebhookView(APIView):
    """Webhook da Meta WhatsApp Cloud API (ADR-010).

    GET: verificação (hub.mode / hub.verify_token / hub.challenge).
    POST: assinatura X-Hub-Signature-256 OBRIGATÓRIA (HMAC-SHA256 do corpo bruto com o
    App Secret); sem segredo configurado, recusa. Mensagens e status são idempotentes
    pelo id (recibo único).
    """
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = []  # assinatura conferida antes de qualquer trabalho; a Meta não pode ser limitada

    def get(self, request):
        mode = request.query_params.get('hub.mode')
        token = request.query_params.get('hub.verify_token')
        challenge = request.query_params.get('hub.challenge', '')
        expected = getattr(django_settings, 'WHATSAPP_WEBHOOK_VERIFY_TOKEN', '')
        # Comparação em bytes: texto não ASCII no token não pode virar erro 500.
        if mode == 'subscribe' and expected and hmac.compare_digest(
            str(token or '').encode('utf-8'), str(expected).encode('utf-8'),
        ):
            return HttpResponse(challenge, content_type='text/plain', status=200)
        return Response({'detail': 'Verificação inválida.'}, status=status.HTTP_403_FORBIDDEN)

    def post(self, request):
        secret = getattr(django_settings, 'WHATSAPP_WEBHOOK_SECRET', '')
        if not secret:
            return _webhook_not_configured('WHATSAPP_WEBHOOK_SECRET', 'do WhatsApp')
        if not verify_meta_signature(request.body, request.META.get('HTTP_X_HUB_SIGNATURE_256', ''), secret):
            return Response({'detail': 'Assinatura HMAC inválida.'}, status=status.HTTP_403_FORBIDDEN)
        payload = _parse_json_body(request)
        if payload is None:
            return Response({'detail': 'Corpo JSON inválido.'}, status=status.HTTP_400_BAD_REQUEST)
        result = process_whatsapp_payload(payload)
        return Response({'ok': True, **result}, status=status.HTTP_200_OK)


class RetellWebhookView(APIView):
    """Webhook da Retell (voz): X-Retell-Signature obrigatória, com proteção contra repetição."""
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = []

    def post(self, request):
        api_key = getattr(django_settings, 'RETELL_API_KEY', '')
        if not api_key:
            return _webhook_not_configured('RETELL_API_KEY', 'da Retell')
        if not verify_retell_signature(request.body, request.META.get('HTTP_X_RETELL_SIGNATURE', ''), api_key):
            return Response({'detail': 'Assinatura inválida ou expirada.'}, status=status.HTTP_403_FORBIDDEN)
        payload = _parse_json_body(request)
        if payload is None:
            return Response({'detail': 'Corpo JSON inválido.'}, status=status.HTTP_400_BAD_REQUEST)
        return Response(process_retell_event(payload), status=status.HTTP_200_OK)


class SmartleadWebhookView(APIView):
    """Webhook da Smartlead (e-mail): assinatura Standard Webhooks obrigatória (segredo whsec_)."""
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = []

    def post(self, request):
        secret = getattr(django_settings, 'SMARTLEAD_WEBHOOK_SECRET', '')
        if not secret:
            return _webhook_not_configured('SMARTLEAD_WEBHOOK_SECRET', 'da Smartlead')
        if not verify_standard_webhook(request.body, request.headers, secret):
            return Response({'detail': 'Assinatura inválida ou expirada.'}, status=status.HTTP_403_FORBIDDEN)
        payload = _parse_json_body(request)
        if payload is None:
            return Response({'detail': 'Corpo JSON inválido.'}, status=status.HTTP_400_BAD_REQUEST)
        event_id = request.headers.get('webhook-id', '')
        return Response(process_smartlead_event(payload, event_id=f'id:{event_id}'), status=status.HTTP_200_OK)
