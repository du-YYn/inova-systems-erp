"""Views REST da Prospecção Outbound — Fase 2."""
from __future__ import annotations

import hashlib
import hmac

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
from sales import outbound
from sales.models import (
    OutboundCadence,
    OutboundInteractionLog,
    Prospect,
)
from .ai_qualifier import DEFAULT_WHATSAPP_SCRIPT, evaluate_inbound_message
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
        old_snapshot = {
            'global_enabled': cfg.global_enabled,
            'voice_enabled': cfg.voice_enabled,
            'whatsapp_enabled': cfg.whatsapp_enabled,
            'email_enabled': cfg.email_enabled,
            'whatsapp_require_opt_in': cfg.whatsapp_require_opt_in,
        }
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
            new_value={
                'global_enabled': cfg.global_enabled,
                'voice_enabled': cfg.voice_enabled,
                'whatsapp_enabled': cfg.whatsapp_enabled,
                'email_enabled': cfg.email_enabled,
                'whatsapp_require_opt_in': cfg.whatsapp_require_opt_in,
            },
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
            status__in=['failed', 'blocked'],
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
            'blocked_count': OutboundInteractionLog.objects.filter(status='blocked').count(),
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
        result = evaluate_inbound_message(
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


class WhatsAppWebhookView(APIView):
    """Webhook compatível com Meta WhatsApp Cloud API (verificação GET + eventos POST HMAC-SHA256)."""
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        mode = request.query_params.get('hub.mode')
        token = request.query_params.get('hub.verify_token')
        challenge = request.query_params.get('hub.challenge', '')
        expected = getattr(django_settings, 'WHATSAPP_WEBHOOK_VERIFY_TOKEN', '')
        if mode == 'subscribe' and expected and hmac.compare_digest(str(token or ''), str(expected)):
            return HttpResponse(challenge, content_type='text/plain', status=200)
        return Response({'detail': 'Verificação inválida.'}, status=status.HTTP_403_FORBIDDEN)

    def post(self, request):
        secret = getattr(django_settings, 'WHATSAPP_WEBHOOK_SECRET', '')
        if secret:
            sig_header = request.META.get('HTTP_X_HUB_SIGNATURE_256', '')
            expected = 'sha256=' + hmac.new(secret.encode(), request.body, hashlib.sha256).hexdigest()
            if not sig_header or not hmac.compare_digest(sig_header, expected):
                return Response({'detail': 'Assinatura HMAC inválida.'}, status=status.HTTP_403_FORBIDDEN)

        payload = request.data if isinstance(request.data, dict) else {}
        processed = []
        for entry in payload.get('entry', []) or []:
            for change in entry.get('changes', []) or []:
                value = change.get('value') or {}
                for msg in value.get('messages', []) or []:
                    from_phone = outbound.normalize_phone(msg.get('from', ''))
                    if not from_phone:
                        continue
                    # Localiza prospect outbound pelo telefone normalizado
                    prospect = None
                    for candidate in Prospect.objects.filter(Prospect.outbound_q()).only('id', 'contact_phone', 'company_name', 'contact_name', 'status'):
                        if outbound.normalize_phone(candidate.contact_phone) == from_phone:
                            prospect = candidate
                            break
                    if not prospect:
                        continue
                    msg_type = 'audio' if msg.get('type') == 'audio' else 'text'
                    text = ((msg.get('text') or {}).get('body') or '') if msg_type == 'text' else ''
                    ai_res = evaluate_inbound_message(prospect, text=text, message_type=msg_type)
                    dispatched = False
                    if ai_res.reply_text and not ai_res.opt_out_triggered:
                        res, _ = dispatch_whatsapp_message(prospect, ai_res.reply_text, is_cold_api=False)
                        dispatched = res.ok
                    processed.append({
                        'prospect_id': prospect.pk,
                        'intent': ai_res.intent,
                        'action': ai_res.action,
                        'dispatched': dispatched,
                    })

        return Response({'ok': True, 'processed': processed}, status=status.HTTP_200_OK)
