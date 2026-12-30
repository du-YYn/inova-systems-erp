"""Testes TDD da Prospecção Outbound — Fase 2 (Domínio, Governança, Voz, WhatsApp, Agenda, E-mail e API)."""
from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth import get_user_model
from django.test import override_settings
from rest_framework.test import APIClient

User = get_user_model()

from sales.models import (
    OutboundAutomationConfig,
    OutboundCadence,
    Prospect,
    ProspectOptOutSuppression,
)
from sales.outbound_fase2.email_sequence import (
    EMAIL_SEQUENCE_OFFSETS_DAYS,
    enroll_email_sequence,
    process_due_email_steps,
    stop_email_sequence,
)
from sales.outbound_fase2.scheduler import (
    confirm_meeting_attendance,
    confirm_offered_slot,
    offer_meeting_slots,
    record_no_show,
    send_due_reminders,
)
from sales.outbound_fase2.state_machine import (
    ExclusivityViolationError,
    OutboundRuleError,
    assign_exclusive_channel,
    check_dispatch_allowed,
    dispatch_voice_call,
    get_automation_config,
    get_or_create_cadence,
    record_call_attempt,
    record_whatsapp_opt_in,
    transition_cadence,
    trigger_universal_opt_out,
)

BRT = ZoneInfo('America/Sao_Paulo')
BIZ_WEDNESDAY_11H = datetime(2027, 1, 6, 11, 0, tzinfo=BRT)
BIZ_WEDNESDAY_21H = datetime(2027, 1, 6, 21, 0, tzinfo=BRT)
SUNDAY_11H = datetime(2027, 1, 10, 11, 0, tzinfo=BRT)


def _get_test_user(username='f2_admin', role='admin'):
    u, _ = User.objects.get_or_create(
        username=username,
        defaults={'email': f'{username}@inova.local', 'role': role, 'sectors': ['comercial']},
    )
    if u.role != role or 'comercial' not in (u.sectors or []):
        u.role = role
        u.sectors = ['comercial']
        u.save()
    return u


def _make_prospect(**kwargs) -> Prospect:
    defaults = {
        'company_name': 'Metalúrgica Paulista Ltda',
        'contact_name': 'Carlos Mendes',
        'contact_email': 'carlos@metalurgicapaulista.com.br',
        'contact_phone': '+5516991234567',
        'source': 'receita_federal',
        'status': 'outbound_base',
        'segment': 'Metalúrgica',
        'city': 'Ribeirão Preto',
        'state': 'SP',
        'created_by': _get_test_user(),
    }
    defaults.update(kwargs)
    return Prospect.objects.create(**defaults)


def _enable_all_channels(**overrides) -> OutboundAutomationConfig:
    cfg = get_automation_config()
    cfg.global_enabled = True
    cfg.voice_enabled = True
    cfg.whatsapp_enabled = True
    cfg.email_enabled = True
    for k, v in overrides.items():
        setattr(cfg, k, v)
    cfg.save()
    return cfg


@pytest.mark.django_db
class TestKillSwitchesWindowAndCaps:
    def test_default_config_has_all_kill_switches_off_and_opt_in_required(self):
        cfg = get_automation_config()
        assert cfg.global_enabled is False
        assert cfg.voice_enabled is False
        assert cfg.whatsapp_enabled is False
        assert cfg.email_enabled is False
        assert cfg.whatsapp_require_opt_in is True
        assert cfg.voice_provider == 'simulated'
        assert cfg.whatsapp_provider == 'simulated'
        assert cfg.email_provider == 'simulated'

    def test_dispatch_blocked_when_global_or_channel_switch_off(self):
        p = _make_prospect()
        ok, reason = check_dispatch_allowed(p, 'voice', now=BIZ_WEDNESDAY_11H)
        assert not ok and reason == 'global_kill_switch_off'

        cfg = get_automation_config()
        cfg.global_enabled = True
        cfg.save()
        ok, reason = check_dispatch_allowed(p, 'voice', now=BIZ_WEDNESDAY_11H)
        assert not ok and reason == 'voice_kill_switch_off'

    def test_operational_window_blocks_night_and_weekends(self):
        p = _make_prospect()
        _enable_all_channels()

        ok_biz, _ = check_dispatch_allowed(p, 'voice', now=BIZ_WEDNESDAY_11H)
        assert ok_biz is True

        ok_night, reason_night = check_dispatch_allowed(p, 'voice', now=BIZ_WEDNESDAY_21H)
        assert not ok_night and reason_night == 'outside_operational_window'

        ok_sun, reason_sun = check_dispatch_allowed(p, 'voice', now=SUNDAY_11H)
        assert not ok_sun and reason_sun == 'outside_operational_window'

    def test_daily_cap_enforced_per_channel(self):
        p1 = _make_prospect(contact_email='a@a.com', contact_phone='+5516991111111')
        p2 = _make_prospect(contact_email='b@b.com', contact_phone='+5516992222222')
        _enable_all_channels(daily_cap_voice=1)

        res1, _ = dispatch_voice_call(p1, now=BIZ_WEDNESDAY_11H)
        assert res1.ok is True

        res2, log2 = dispatch_voice_call(p2, now=BIZ_WEDNESDAY_11H)
        assert res2.ok is False
        assert res2.error == 'voice_daily_cap_reached'
        assert log2.status == 'blocked'


@pytest.mark.django_db
class TestExclusivityOptInOptOutAndCalls:
    def test_exclusivity_voice_vs_cold_whatsapp_api(self):
        p = _make_prospect()
        _enable_all_channels(whatsapp_require_opt_in=False)

        cad = get_or_create_cadence(p)
        assign_exclusive_channel(cad, 'voice')

        with pytest.raises(ExclusivityViolationError):
            assign_exclusive_channel(cad, 'whatsapp_api')

        ok, reason = check_dispatch_allowed(p, 'whatsapp', is_cold_whatsapp_api=True, now=BIZ_WEDNESDAY_11H)
        assert not ok and reason == 'exclusivity_conflict_voice'

    def test_whatsapp_api_blocks_voice_calls(self):
        p = _make_prospect()
        _enable_all_channels()
        cad = get_or_create_cadence(p)
        assign_exclusive_channel(cad, 'whatsapp_api')

        ok, reason = check_dispatch_allowed(p, 'voice', now=BIZ_WEDNESDAY_11H)
        assert not ok and reason == 'exclusivity_conflict_whatsapp_api'

    def test_whatsapp_requires_opt_in_by_default_and_allows_after_proof(self):
        p = _make_prospect()
        _enable_all_channels(whatsapp_require_opt_in=True)

        ok, reason = check_dispatch_allowed(p, 'whatsapp', now=BIZ_WEDNESDAY_11H)
        assert not ok and reason == 'whatsapp_opt_in_required'

        record_whatsapp_opt_in(p, channel='voice_call', proof='Lead disse sim aos 01:12 da ligação')
        ok2, reason2 = check_dispatch_allowed(p, 'whatsapp', now=BIZ_WEDNESDAY_11H)
        assert ok2 is True and reason2 == 'allowed'

    def test_call_attempt_updates_last_contact_at_and_records_opt_in(self):
        p = _make_prospect()
        assert p.last_contact_at is None

        log = record_call_attempt(
            p,
            outcome='whatsapp_authorized',
            duration_seconds=95,
            summary='Conversa ótima, autorizou seguir no WhatsApp',
            whatsapp_opt_in=True,
            whatsapp_opt_in_proof='Autorização verbal na chamada #42',
            now=BIZ_WEDNESDAY_11H,
        )
        p.refresh_from_db()
        cad = p.outbound_cadence

        assert log.status == 'answered'
        assert p.last_contact_at == BIZ_WEDNESDAY_11H
        assert p.status == 'outbound_prospecting'
        assert cad.exclusive_channel == 'voice'
        assert cad.voice_attempts == 1
        assert cad.whatsapp_opt_in_granted is True
        assert cad.whatsapp_opt_in_channel == 'voice_call'
        assert 'Autorização verbal' in cad.whatsapp_opt_in_proof

    def test_universal_opt_out_reuses_suppression_table_and_blocks_all_channels(self):
        p = _make_prospect()
        _enable_all_channels(whatsapp_require_opt_in=False)
        enroll_email_sequence(p, now=BIZ_WEDNESDAY_11H)

        trigger_universal_opt_out(p, channel='voice', reason='Pediu remoção', now=BIZ_WEDNESDAY_11H)
        p.refresh_from_db()
        cad = p.outbound_cadence

        assert p.opt_out_requested is True
        assert p.status == 'opt_out'
        assert cad.state == 'stopped_opt_out'
        assert cad.email_stopped_reason == 'opt_out'
        assert cad.whatsapp_opt_in_granted is False
        assert ProspectOptOutSuppression.objects.filter(prospect_id=p.pk).exists()

        for ch in ('voice', 'whatsapp', 'email'):
            ok, reason = check_dispatch_allowed(p, ch, now=BIZ_WEDNESDAY_11H)
            assert not ok and reason == 'opt_out_suppressed'

    def test_state_machine_rejects_invalid_transition(self):
        p = _make_prospect()
        cad = get_or_create_cadence(p)
        transition_cadence(cad, 'stopped_opt_out')
        with pytest.raises(OutboundRuleError):
            transition_cadence(cad, 'voice_active')


@pytest.mark.django_db
class TestSchedulingAndReminders:
    def test_offer_two_slots_confirm_reminders_and_no_show_recovery(self):
        p = _make_prospect()
        _enable_all_channels()
        record_whatsapp_opt_in(p, channel='landing_page', proof='Checkbox LP #99')

        slots = offer_meeting_slots(p, now=BIZ_WEDNESDAY_11H)
        assert len(slots) == 2
        assert OutboundCadence.objects.get(prospect=p).state == 'meeting_offered'

        confirm_offered_slot(p, 1, now=BIZ_WEDNESDAY_11H)
        p.refresh_from_db()
        assert p.status == 'outbound_meeting_scheduled'
        assert p.meeting_scheduled_at is not None

        # Lembrete D-1 (20h antes, dentro da janela comercial)
        t_d1 = p.meeting_scheduled_at - timedelta(hours=20)
        # Garante horário comercial (14h BRT no dia anterior)
        t_d1_biz = t_d1.astimezone(BRT).replace(hour=14, minute=0)
        sent_d1 = send_due_reminders(p, now=t_d1_biz)
        assert sent_d1 == ['reminder_d1']
        # Idempotência
        assert send_due_reminders(p, now=t_d1_biz) == []

        # Lembrete D-0 (1h antes = 09h BRT)
        t_d0_biz = p.meeting_scheduled_at - timedelta(hours=1)
        sent_d0 = send_due_reminders(p, now=t_d0_biz)
        assert sent_d0 == ['reminder_d0']

        confirm_meeting_attendance(p)
        p.refresh_from_db()
        assert p.status == 'outbound_meeting_confirmed'

        # Simula no-show e recuperação com 2 novos horários
        rec_slots = record_no_show(p, now=p.meeting_scheduled_at + timedelta(hours=1))
        p.refresh_from_db()
        assert p.status == 'no_show'
        assert p.outbound_cadence.state == 'no_show_recovery'
        assert len(rec_slots) == 2


@pytest.mark.django_db
class TestEmailSequence0148:
    def test_sequence_runs_days_0_1_4_8_and_completes(self):
        assert EMAIL_SEQUENCE_OFFSETS_DAYS == (0, 1, 4, 8)
        p = _make_prospect()
        _enable_all_channels()
        enroll_email_sequence(p, now=BIZ_WEDNESDAY_11H)

        # Dia 0
        s0 = process_due_email_steps(now=BIZ_WEDNESDAY_11H)
        assert s0['sent'] == 1
        cad = OutboundCadence.objects.get(prospect=p)
        assert cad.email_step == 1
        assert cad.email_next_send_at == BIZ_WEDNESDAY_11H + timedelta(days=1)

        # Dia 1
        t1 = BIZ_WEDNESDAY_11H + timedelta(days=1)
        s1 = process_due_email_steps(now=t1)
        assert s1['sent'] == 1
        cad.refresh_from_db()
        assert cad.email_step == 2
        assert cad.email_next_send_at == t1 + timedelta(days=3)

        # Dia 4 (pula fim de semana -> segunda 11/01 11h)
        t4 = datetime(2027, 1, 11, 11, 0, tzinfo=BRT)
        s2 = process_due_email_steps(now=t4)
        assert s2['sent'] == 1
        cad.refresh_from_db()
        assert cad.email_step == 3
        assert cad.email_next_send_at == t4 + timedelta(days=4)

        # Dia 8 (sexta 15/01 11h)
        t8 = datetime(2027, 1, 15, 11, 0, tzinfo=BRT)
        s3 = process_due_email_steps(now=t8)
        assert s3['sent'] == 1
        cad.refresh_from_db()
        assert cad.email_step == 4
        assert cad.email_stopped_reason == 'completed'
        assert cad.email_next_send_at is None

    @pytest.mark.parametrize('reason', ['replied', 'landing_signup', 'opt_out'])
    def test_sequence_stops_on_reply_signup_or_opt_out(self, reason):
        p = _make_prospect()
        _enable_all_channels()
        enroll_email_sequence(p, now=BIZ_WEDNESDAY_11H)

        stop_email_sequence(p, reason=reason, now=BIZ_WEDNESDAY_11H)
        s = process_due_email_steps(now=BIZ_WEDNESDAY_11H)
        assert s['sent'] == 0
        cad = OutboundCadence.objects.get(prospect=p)
        assert cad.email_stopped_reason == reason


@pytest.mark.django_db
class TestFase2RestApiAndWebhook:
    def test_config_rbac_and_ops_dashboard_shows_failures(self):
        api_client = APIClient()
        admin_user = _get_test_user('f2_adm', 'admin')
        regular_user = _get_test_user('f2_viewer', 'viewer')
        # Viewer / operator sem permissão manager não pode alterar config
        regular_user.role = 'viewer'
        regular_user.sectors = ['comercial']
        regular_user.save()
        api_client.force_authenticate(user=regular_user)

        resp_get = api_client.get('/api/v1/sales/outbound/config/')
        assert resp_get.status_code == 200
        assert resp_get.data['global_enabled'] is False

        resp_patch_denied = api_client.patch('/api/v1/sales/outbound/config/', {'global_enabled': True}, format='json')
        assert resp_patch_denied.status_code == 403

        # Admin consegue alterar e ver falhas visíveis no ops-dashboard
        api_client.force_authenticate(user=admin_user)
        p = _make_prospect()
        # Disparo bloqueado com kill switch desligado aparece nas falhas/bloqueios visíveis
        resp_blocked = api_client.post(f'/api/v1/sales/outbound/prospects/{p.pk}/whatsapp-send/', {'text': 'oi'}, format='json')
        assert resp_blocked.status_code == 409

        dash = api_client.get('/api/v1/sales/outbound/ops-dashboard/')
        assert dash.status_code == 200
        assert dash.data['blocked_count'] >= 1
        assert len(dash.data['recent_failures']) >= 1

    @override_settings(WHATSAPP_WEBHOOK_VERIFY_TOKEN='verify-123', WHATSAPP_WEBHOOK_SECRET='hmac-secret-xyz')
    def test_whatsapp_webhook_verify_and_hmac_signature(self):
        api_client = APIClient()
        # GET verify
        ok_get = api_client.get('/api/v1/sales/outbound/whatsapp-webhook/', {
            'hub.mode': 'subscribe',
            'hub.verify_token': 'verify-123',
            'hub.challenge': 'CHALLENGE_OK',
        })
        assert ok_get.status_code == 200
        assert ok_get.content.decode() == 'CHALLENGE_OK'

        bad_get = api_client.get('/api/v1/sales/outbound/whatsapp-webhook/', {
            'hub.mode': 'subscribe',
            'hub.verify_token': 'wrong',
            'hub.challenge': 'NO',
        })
        assert bad_get.status_code == 403

        # POST com assinatura inválida -> 403
        p = _make_prospect(contact_phone='+5516998887766')
        body = json.dumps({
            'entry': [{
                'changes': [{
                    'value': {
                        'messages': [{'from': '5516998887766', 'type': 'text', 'text': {'body': 'Pode parar de mandar'}}]
                    }
                }]
            }]
        }).encode()
        bad_post = api_client.post(
            '/api/v1/sales/outbound/whatsapp-webhook/',
            data=body,
            content_type='application/json',
            HTTP_X_HUB_SIGNATURE_256='sha256=invalida',
        )
        assert bad_post.status_code == 403

        # POST com assinatura válida -> processa opt-out universal
        sig = 'sha256=' + hmac.new(b'hmac-secret-xyz', body, hashlib.sha256).hexdigest()
        ok_post = api_client.post(
            '/api/v1/sales/outbound/whatsapp-webhook/',
            data=body,
            content_type='application/json',
            HTTP_X_HUB_SIGNATURE_256=sig,
        )
        assert ok_post.status_code == 200
        assert ok_post.data['processed'][0]['intent'] == 'opt_out'
        p.refresh_from_db()
        assert p.opt_out_requested is True
