"""Serializers DRF da Prospecção Outbound — Fase 2."""
from __future__ import annotations

from rest_framework import serializers

from sales.models import (
    OutboundAutomationConfig,
    OutboundCadence,
    OutboundInteractionLog,
)
from .state_machine import VALID_CALL_OUTCOMES


class OutboundAutomationConfigSerializer(serializers.ModelSerializer):
    updated_by_name = serializers.SerializerMethodField()

    class Meta:
        model = OutboundAutomationConfig
        fields = [
            'id',
            'global_enabled',
            'voice_enabled',
            'whatsapp_enabled',
            'email_enabled',
            'whatsapp_require_opt_in',
            'daily_cap_voice',
            'daily_cap_whatsapp',
            'daily_cap_email',
            'window_start_hour',
            'window_end_hour',
            'window_timezone',
            'allow_weekends',
            'voice_provider',
            'whatsapp_provider',
            'email_provider',
            'ai_assistant_name',
            'whatsapp_script_config',
            'ai_llm_enabled',
            'updated_by_name',
            'updated_at',
        ]
        read_only_fields = ['id', 'updated_by_name', 'updated_at']

    # Provedor precisa ser do canal certo e estar implementado (Vapi/Instantly não estão: ADR-008/006).
    CHANNEL_PROVIDERS = {
        'voice_provider': ('simulated', 'twilio_retell'),
        'whatsapp_provider': ('simulated', 'meta_cloud_api'),
        'email_provider': ('simulated', 'smartlead'),
    }

    def get_updated_by_name(self, obj):
        if not obj.updated_by:
            return ''
        return obj.updated_by.get_full_name() or obj.updated_by.username

    def validate(self, attrs):
        for field, allowed in self.CHANNEL_PROVIDERS.items():
            if field in attrs and attrs[field] not in allowed:
                raise serializers.ValidationError({
                    field: f"Provedor indisponível para este canal. Opções: {', '.join(allowed)}.",
                })
        start = attrs.get('window_start_hour', getattr(self.instance, 'window_start_hour', 9))
        end = attrs.get('window_end_hour', getattr(self.instance, 'window_end_hour', 18))
        if start >= end or start > 23 or end > 24:
            raise serializers.ValidationError({
                'window_end_hour': 'A hora final da janela deve ser maior que a inicial (0-24).',
            })
        return attrs


class OutboundCadenceSerializer(serializers.ModelSerializer):
    company_name = serializers.CharField(source='prospect.company_name', read_only=True)
    contact_name = serializers.CharField(source='prospect.contact_name', read_only=True)
    prospect_status = serializers.CharField(source='prospect.status', read_only=True)
    last_contact_at = serializers.DateTimeField(source='prospect.last_contact_at', read_only=True)
    opt_out_requested = serializers.BooleanField(source='prospect.opt_out_requested', read_only=True)

    class Meta:
        model = OutboundCadence
        fields = [
            'id', 'prospect_id', 'company_name', 'contact_name', 'prospect_status',
            'last_contact_at', 'opt_out_requested',
            'state', 'exclusive_channel',
            'whatsapp_opt_in_granted', 'whatsapp_opt_in_channel', 'whatsapp_opt_in_at', 'whatsapp_opt_in_proof',
            'voice_attempts', 'last_voice_outcome',
            'ai_stage', 'offered_slots', 'reminder_d1_sent_at', 'reminder_d0_sent_at',
            'email_step', 'email_next_send_at', 'email_stopped_reason',
            'handoff_reason', 'handoff_at', 'last_error', 'last_error_at',
            'updated_at',
        ]
        read_only_fields = fields


class OutboundInteractionLogSerializer(serializers.ModelSerializer):
    company_name = serializers.CharField(source='prospect.company_name', read_only=True)

    class Meta:
        model = OutboundInteractionLog
        fields = [
            'id', 'prospect_id', 'company_name', 'channel', 'direction',
            'provider', 'external_id', 'status', 'outcome', 'duration_seconds',
            'payload_summary', 'error_message', 'error_kind', 'attempt', 'next_retry_at', 'created_at',
        ]
        read_only_fields = fields


class CallAttemptInputSerializer(serializers.Serializer):
    outcome = serializers.ChoiceField(choices=sorted(VALID_CALL_OUTCOMES))
    duration_seconds = serializers.IntegerField(min_value=0, max_value=7200, default=0)
    summary = serializers.CharField(max_length=500, required=False, allow_blank=True, default='')
    provider = serializers.CharField(max_length=40, required=False, default='simulated')
    external_id = serializers.CharField(max_length=120, required=False, allow_blank=True, default='')
    whatsapp_opt_in = serializers.BooleanField(required=False, default=False)
    whatsapp_opt_in_proof = serializers.CharField(max_length=500, required=False, allow_blank=True, default='')


class WhatsAppOptInInputSerializer(serializers.Serializer):
    channel = serializers.ChoiceField(
        choices=[c[0] for c in OutboundCadence.OPT_IN_CHANNEL_CHOICES if c[0]],
    )
    proof = serializers.CharField(max_length=1000, min_length=3)


class UniversalOptOutInputSerializer(serializers.Serializer):
    channel = serializers.ChoiceField(choices=['voice', 'whatsapp', 'email', 'system'], default='system')
    reason = serializers.CharField(max_length=300, required=False, allow_blank=True, default='')
    proof = serializers.CharField(max_length=300, required=False, allow_blank=True, default='')


class WhatsAppSendInputSerializer(serializers.Serializer):
    text = serializers.CharField(max_length=2000, required=False, allow_blank=True, default='')
    template_name = serializers.CharField(max_length=120, required=False, allow_blank=True, default='')
    is_cold_api = serializers.BooleanField(required=False, default=False)


class AISimulateInputSerializer(serializers.Serializer):
    text = serializers.CharField(max_length=2000, required=False, allow_blank=True, default='')
    message_type = serializers.ChoiceField(choices=['text', 'audio', 'media'], default='text')


class ConfirmSlotInputSerializer(serializers.Serializer):
    slot_index = serializers.IntegerField(min_value=1, max_value=2)


class EmailEventInputSerializer(serializers.Serializer):
    reason = serializers.ChoiceField(choices=['replied', 'landing_signup', 'scheduled', 'opt_out', 'bounced'])
