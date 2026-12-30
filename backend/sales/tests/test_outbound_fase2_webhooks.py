"""Webhooks reais (Meta WhatsApp, Retell, Smartlead) e acréscimos da API do painel.

Assinatura obrigatória, idempotência por id de evento, status de entrega da Meta,
resultado de ligação da Retell e eventos da Smartlead. Sem rede, sem modelo real.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework.test import APIClient

from sales.models import (
    OutboundCadence,
    OutboundInteractionLog,
    OutboundWebhookReceipt,
    Prospect,
    ProspectOptOutSuppression,
)
from sales.outbound_fase2.email_sequence import enroll_email_sequence
from sales.outbound_fase2.state_machine import get_automation_config, get_or_create_cadence, record_whatsapp_opt_in

User = get_user_model()

WA_URL = '/api/v1/sales/outbound/whatsapp-webhook/'
RETELL_URL = '/api/v1/sales/outbound/retell-webhook/'
SMARTLEAD_URL = '/api/v1/sales/outbound/smartlead-webhook/'
APP_SECRET = 'app-secret-teste'
RETELL_KEY = 'key_retell_teste'
SL_KEY_BYTES = b'0123456789abcdef0123456789abcdef'
SL_SECRET = 'whsec_' + base64.b64encode(SL_KEY_BYTES).decode()


@pytest.fixture
def webhook_env(settings):
    settings.WHATSAPP_WEBHOOK_SECRET = APP_SECRET
    settings.WHATSAPP_WEBHOOK_VERIFY_TOKEN = 'verify-teste'
    settings.RETELL_API_KEY = RETELL_KEY
    settings.SMARTLEAD_WEBHOOK_SECRET = SL_SECRET


def _owner():
    u, _ = User.objects.get_or_create(
        username='f2_wh_owner', defaults={'email': 'f2_wh@inova.local', 'role': 'admin', 'sectors': ['comercial']},
    )
    return u


def _lead(phone='+5516991239999', email='contato@lead-webhook.com.br') -> Prospect:
    return Prospect.objects.create(
        company_name='Lead Webhook Ltda', contact_name='Rita Alves', contact_email=email, contact_phone=phone,
        source='receita_federal', status='outbound_prospecting', segment='Comércio', city='Franca', state='SP',
        created_by=_owner(),
    )


def _enable_replies(prospect):
    """Automação ligada o dia todo e lead com autorização: a assistente pode responder."""
    record_whatsapp_opt_in(prospect, channel='landing_page', proof='LP #7')
    cfg = get_automation_config()
    cfg.global_enabled = cfg.whatsapp_enabled = cfg.allow_weekends = True
    cfg.window_start_hour, cfg.window_end_hour = 0, 24
    cfg.save()


def _post_meta(client, payload, secret=APP_SECRET):
    raw = json.dumps(payload).encode()
    sig = 'sha256=' + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return client.post(WA_URL, data=raw, content_type='application/json', HTTP_X_HUB_SIGNATURE_256=sig)


def _wa_message(msg_id, from_phone='5516991239999', *, text=None, mtype='text', ts=None, extra=None):
    msg = {'id': msg_id, 'from': from_phone, 'timestamp': str(int(ts or time.time())), 'type': mtype}
    if mtype == 'text':
        msg['text'] = {'body': text or ''}
    if extra:
        msg.update(extra)
    return {'entry': [{'changes': [{'value': {'messages': [msg]}}]}]}


def _wa_status(wamid, status, errors=None):
    st = {'id': wamid, 'status': status, 'timestamp': str(int(time.time())), 'recipient_id': '5516991239999'}
    if errors:
        st['errors'] = errors
    return {'entry': [{'changes': [{'value': {'statuses': [st]}}]}]}


@pytest.mark.django_db
@pytest.mark.usefixtures('webhook_env')
class TestWhatsAppWebhook:
    def test_post_is_refused_when_secret_is_not_configured(self, settings):
        settings.WHATSAPP_WEBHOOK_SECRET = ''
        _lead()
        resp = _post_meta(APIClient(), _wa_message('wamid.NOSECRET', text='oi'), secret='qualquer')
        assert resp.status_code == 503
        assert not OutboundInteractionLog.objects.filter(direction='inbound').exists()

    def test_missing_signature_is_rejected(self):
        resp = APIClient().post(WA_URL, data=json.dumps({'entry': []}), content_type='application/json')
        assert resp.status_code == 403

    def test_invalid_json_with_valid_signature_is_bad_request(self):
        raw = b'{nao-json'
        sig = 'sha256=' + hmac.new(APP_SECRET.encode(), raw, hashlib.sha256).hexdigest()
        resp = APIClient().post(WA_URL, data=raw, content_type='application/json', HTTP_X_HUB_SIGNATURE_256=sig)
        assert resp.status_code == 400

    def test_same_message_id_is_processed_only_once(self):
        _lead()
        client = APIClient()
        first = _post_meta(client, _wa_message('wamid.DUP', text='Oi, pode falar'))
        second = _post_meta(client, _wa_message('wamid.DUP', text='Oi, pode falar'))
        assert first.status_code == second.status_code == 200
        assert len(first.data['processed']) == 1
        assert second.data['processed'] == [] and second.data['duplicates'] == 1
        assert OutboundInteractionLog.objects.filter(direction='inbound', channel='whatsapp').count() == 1

    def test_unknown_number_is_ignored_and_recorded(self):
        resp = _post_meta(APIClient(), _wa_message('wamid.UNK', from_phone='5511900000000', text='oi'))
        assert resp.status_code == 200 and resp.data['ignored'] == 1
        assert OutboundWebhookReceipt.objects.get(event_id='msg:wamid.UNK').status == 'ignored'

    def test_media_message_is_handed_off(self):
        p = _lead()
        _enable_replies(p)
        resp = _post_meta(APIClient(), _wa_message('wamid.IMG', mtype='image', extra={'image': {'id': 'm1'}}))
        assert resp.data['processed'][0]['intent'] == 'media_received'
        assert get_or_create_cadence(p).state == 'handoff_human'

    def test_button_reply_uses_the_button_text(self):
        _enable_replies(_lead())
        resp = _post_meta(APIClient(), _wa_message('wamid.BTN', mtype='button', extra={'button': {'text': 'Pode falar'}}))
        assert resp.data['processed'][0]['intent'] == 'qualify_stage_1'

    def test_no_reply_is_generated_when_automation_cannot_send(self):
        p = _lead()  # interruptores desligados (padrão) e sem autorização
        resp = _post_meta(APIClient(), _wa_message('wamid.OFF', text='Oi, pode falar'))
        item = resp.data['processed'][0]
        assert (item['intent'], item['dispatched']) == ('reply_not_allowed', False)
        cad = get_or_create_cadence(p)
        assert [t['role'] for t in cad.ai_context['turns']] == ['user']
        assert cad.ai_stage == 0
        assert not OutboundInteractionLog.objects.filter(direction='outbound').exists()
        # descadastro continua valendo mesmo sem permissão de resposta
        _post_meta(APIClient(), _wa_message('wamid.OFF2', text='me tira dessa lista'))
        p.refresh_from_db()
        assert p.opt_out_requested is True

    def test_service_window_starts_at_the_message_time(self):
        p = _lead()
        sent_at = int(time.time()) - 3600
        _post_meta(APIClient(), _wa_message('wamid.WIN', text='Oi', ts=sent_at))
        last = get_or_create_cadence(p).whatsapp_last_inbound_at
        assert abs(last.timestamp() - sent_at) < 2

    def test_ai_reply_is_sent_once_with_the_message_dedupe_key(self):
        p = _lead()
        _enable_replies(p)
        client = APIClient()
        resp = _post_meta(client, _wa_message('wamid.AI1', text='Oi, pode falar'))
        assert resp.data['processed'][0]['dispatched'] is True
        _post_meta(client, _wa_message('wamid.AI1', text='Oi, pode falar'))
        outs = OutboundInteractionLog.objects.filter(direction='outbound', channel='whatsapp', dedupe_key='ai_reply:wamid.AI1')
        assert outs.count() == 1

    def test_delivery_status_updates_log_and_never_regresses(self):
        p = _lead()
        log = OutboundInteractionLog.objects.create(
            prospect=p, channel='whatsapp', direction='outbound', provider='meta_cloud_api',
            external_id='wamid.S1', status='sent', outcome='sent',
        )
        client = APIClient()
        _post_meta(client, _wa_status('wamid.S1', 'delivered'))
        log.refresh_from_db()
        assert log.status == 'delivered'
        _post_meta(client, _wa_status('wamid.S1', 'read'))
        _post_meta(client, _wa_status('wamid.S1', 'delivered'))
        _post_meta(client, _wa_status('wamid.S1', 'failed', errors=[{'code': 131026, 'title': 'Message undeliverable'}]))
        log.refresh_from_db()
        assert log.status == 'read'

    def test_message_is_still_processed_when_the_task_queue_is_down(self, monkeypatch):
        from sales.outbound_fase2.tasks import process_whatsapp_message

        def queue_down(*args, **kwargs):
            raise OSError('fila indisponível')

        monkeypatch.setattr(process_whatsapp_message, 'delay', queue_down)
        _enable_replies(_lead())
        resp = _post_meta(APIClient(), _wa_message('wamid.Q1', text='Oi, pode falar'))
        assert resp.status_code == 200
        assert resp.data['processed'][0]['intent'] == 'qualify_stage_1'

    def test_non_ascii_signature_or_token_is_rejected_without_server_error(self):
        client = APIClient()
        raw = json.dumps({'entry': []}).encode()
        bad = client.post(WA_URL, data=raw, content_type='application/json', HTTP_X_HUB_SIGNATURE_256='sha256=' + 'é' * 64)
        assert bad.status_code == 403
        verify = client.get(WA_URL, {'hub.mode': 'subscribe', 'hub.verify_token': 'tokén', 'hub.challenge': 'x'})
        assert verify.status_code == 403

    def test_message_for_another_business_number_is_ignored(self, settings):
        settings.WHATSAPP_PHONE_NUMBER_ID = '111111111111'
        _lead()
        payload = _wa_message('wamid.OTHER', text='Oi, pode falar')
        payload['entry'][0]['changes'][0]['value']['metadata'] = {'phone_number_id': '999999999999'}
        resp = _post_meta(APIClient(), payload)
        assert resp.data['processed'] == [] and resp.data['ignored'] == 1
        assert not OutboundInteractionLog.objects.filter(direction='inbound').exists()

    def test_failed_status_is_recorded_with_reason(self):
        p = _lead()
        log = OutboundInteractionLog.objects.create(
            prospect=p, channel='whatsapp', direction='outbound', provider='meta_cloud_api',
            external_id='wamid.F1', status='sent', outcome='sent',
        )
        _post_meta(APIClient(), _wa_status('wamid.F1', 'failed', errors=[{'code': 131026, 'title': 'Message undeliverable'}]))
        log.refresh_from_db()
        assert log.status == 'failed'
        assert '131026' in log.error_message and log.error_kind == 'invalid_request'


def _retell_post(client, payload, *, key=RETELL_KEY, ts_ms=None):
    raw = json.dumps(payload).encode()
    ts = str(ts_ms if ts_ms is not None else int(time.time() * 1000))
    digest = hmac.new(key.encode(), raw + ts.encode(), hashlib.sha256).hexdigest()
    return client.post(RETELL_URL, data=raw, content_type='application/json', HTTP_X_RETELL_SIGNATURE=f'v={ts},d={digest}')


def _dispatch_log(p, call_id='call_1'):
    return OutboundInteractionLog.objects.create(
        prospect=p, channel='voice', direction='outbound', provider='twilio_retell',
        external_id=call_id, status='queued', outcome='dispatched',
    )


@pytest.mark.django_db
@pytest.mark.usefixtures('webhook_env')
class TestRetellWebhook:
    def test_refused_without_api_key(self, settings):
        settings.RETELL_API_KEY = ''
        resp = _retell_post(APIClient(), {'event': 'call_ended', 'call': {'call_id': 'x'}}, key='qualquer')
        assert resp.status_code == 503

    def test_bad_or_replayed_signature_is_rejected(self):
        client = APIClient()
        assert _retell_post(client, {'event': 'call_ended', 'call': {'call_id': 'x'}}, key='errada').status_code == 403
        old = int((time.time() - 600) * 1000)
        assert _retell_post(client, {'event': 'call_ended', 'call': {'call_id': 'x'}}, ts_ms=old).status_code == 403

    def test_call_ended_updates_the_dispatch_log_without_double_counting(self):
        p = _lead()
        log = _dispatch_log(p)
        resp = _retell_post(APIClient(), {'event': 'call_ended', 'call': {
            'call_id': 'call_1', 'disconnection_reason': 'dial_no_answer', 'duration_ms': 0,
            'metadata': {'prospect_id': str(p.pk)},
        }})
        assert resp.status_code == 200
        log.refresh_from_db()
        assert (log.status, log.outcome) == ('no_answer', 'no_answer')
        assert OutboundInteractionLog.objects.filter(channel='voice', direction='outbound').count() == 1
        assert OutboundCadence.objects.get(prospect=p).voice_attempts == 1

    def test_answered_call_records_duration(self):
        p = _lead()
        log = _dispatch_log(p, 'call_2')
        _retell_post(APIClient(), {'event': 'call_ended', 'call': {
            'call_id': 'call_2', 'disconnection_reason': 'user_hangup', 'duration_ms': 95_000,
        }})
        log.refresh_from_db()
        assert (log.status, log.duration_seconds) == ('answered', 95)

    def test_duplicate_event_is_processed_once(self):
        p = _lead()
        _dispatch_log(p, 'call_3')
        payload = {'event': 'call_ended', 'call': {'call_id': 'call_3', 'disconnection_reason': 'dial_busy'}}
        client = APIClient()
        _retell_post(client, payload)
        second = _retell_post(client, payload)
        assert second.data['status'] == 'duplicate'
        assert OutboundCadence.objects.get(prospect=p).voice_attempts == 1

    def test_analysis_with_opt_out_triggers_universal_opt_out(self):
        p = _lead()
        _dispatch_log(p, 'call_4')
        _retell_post(APIClient(), {'event': 'call_analyzed', 'call': {
            'call_id': 'call_4', 'call_analysis': {'call_summary': 'Pediu para não ligar mais',
                                                    'custom_analysis_data': {'opt_out': True}},
        }})
        p.refresh_from_db()
        assert p.opt_out_requested is True
        assert ProspectOptOutSuppression.objects.filter(prospect_id=p.pk).exists()

    def test_analysis_with_whatsapp_authorization_records_opt_in(self):
        p = _lead()
        _dispatch_log(p, 'call_5')
        _retell_post(APIClient(), {'event': 'call_analyzed', 'call': {
            'call_id': 'call_5', 'call_analysis': {'call_summary': 'Aceitou seguir no WhatsApp',
                                                    'custom_analysis_data': {'whatsapp_authorized': 'true'}},
        }})
        cad = get_or_create_cadence(p)
        assert cad.whatsapp_opt_in_granted is True and cad.whatsapp_opt_in_channel == 'voice_call'
        assert 'call_5' in cad.whatsapp_opt_in_proof

    def test_call_not_dispatched_by_the_erp_is_ignored(self):
        _lead()
        resp = _retell_post(APIClient(), {'event': 'call_ended', 'call': {'call_id': 'call_estranho'}})
        assert resp.data['status'] == 'ignored'


def _smartlead_post(client, payload, *, msg_id='msg_1', key=SL_KEY_BYTES, ts=None):
    raw = json.dumps(payload).encode()
    stamp = str(ts if ts is not None else int(time.time()))
    sig = base64.b64encode(hmac.new(key, f'{msg_id}.{stamp}.'.encode() + raw, hashlib.sha256).digest()).decode()
    return client.post(SMARTLEAD_URL, data=raw, content_type='application/json',
                       HTTP_WEBHOOK_ID=msg_id, HTTP_WEBHOOK_TIMESTAMP=stamp, HTTP_WEBHOOK_SIGNATURE=f'v1,{sig}')


def _enrolled_lead():
    p = _lead()
    enroll_email_sequence(p)
    cad = get_or_create_cadence(p)
    cad.email_enrolled_at = timezone.now()
    cad.email_next_send_at = None
    cad.email_provider_ref = '777'
    cad.save()
    return p


@pytest.mark.django_db
@pytest.mark.usefixtures('webhook_env')
class TestSmartleadWebhook:
    def test_refused_without_secret(self, settings):
        settings.SMARTLEAD_WEBHOOK_SECRET = ''
        assert _smartlead_post(APIClient(), {'event_type': 'EMAIL_SENT'}).status_code == 503

    def test_non_ascii_signature_is_rejected_without_server_error(self):
        raw = json.dumps({'event_type': 'EMAIL_SENT'}).encode()
        resp = APIClient().post(SMARTLEAD_URL, data=raw, content_type='application/json', HTTP_WEBHOOK_ID='m1',
                                HTTP_WEBHOOK_TIMESTAMP=str(int(time.time())), HTTP_WEBHOOK_SIGNATURE='v1,ççç')
        assert resp.status_code == 403

    def test_bad_signature_or_old_timestamp_is_rejected(self):
        client = APIClient()
        assert _smartlead_post(client, {'event_type': 'EMAIL_SENT'}, key=b'outra-chave-qualquer-0000000000').status_code == 403
        assert _smartlead_post(client, {'event_type': 'EMAIL_SENT'}, ts=int(time.time()) - 600).status_code == 403

    def test_email_sent_advances_step(self):
        p = _enrolled_lead()
        resp = _smartlead_post(APIClient(), {
            'event_type': 'EMAIL_SENT', 'to_email': p.contact_email, 'campaign_id': 777, 'sequence_number': 2,
        })
        assert resp.status_code == 200
        assert get_or_create_cadence(p).email_step == 2
        assert OutboundInteractionLog.objects.filter(outcome='email_step_2', provider='smartlead').exists()

    def test_plain_reply_stops_sequence_already_stopped_at_provider(self):
        p = _enrolled_lead()
        _smartlead_post(APIClient(), {
            'event_type': 'EMAIL_REPLY', 'to_email': p.contact_email, 'reply_body': 'Podemos conversar semana que vem.',
        })
        cad = get_or_create_cadence(p)
        assert cad.email_stopped_reason == 'replied'
        assert cad.email_provider_stop_synced_at is not None

    def test_reply_asking_to_be_removed_is_universal_opt_out_and_must_be_propagated(self):
        p = _enrolled_lead()
        _smartlead_post(APIClient(), {
            'event_type': 'EMAIL_REPLY', 'to_email': p.contact_email, 'reply_body': 'Por favor me remova da lista.',
        })
        p.refresh_from_db()
        cad = get_or_create_cadence(p)
        assert p.opt_out_requested is True
        assert cad.email_stopped_reason == 'opt_out'
        assert cad.email_provider_stop_synced_at is None

    def test_unsubscribe_event_uses_lead_email_field(self):
        p = _enrolled_lead()
        _smartlead_post(APIClient(), {'event_type': 'LEAD_UNSUBSCRIBED', 'lead_email': p.contact_email})
        p.refresh_from_db()
        assert p.opt_out_requested is True
        assert get_or_create_cadence(p).email_provider_stop_synced_at is not None

    def test_bounce_stops_sequence(self):
        p = _enrolled_lead()
        _smartlead_post(APIClient(), {'event_type': 'EMAIL_BOUNCE', 'to_email': p.contact_email})
        assert get_or_create_cadence(p).email_stopped_reason == 'bounced'

    def test_duplicate_webhook_id_is_processed_once(self):
        p = _enrolled_lead()
        client = APIClient()
        payload = {'event_type': 'EMAIL_SENT', 'to_email': p.contact_email, 'sequence_number': 1}
        _smartlead_post(client, payload, msg_id='msg_dup')
        second = _smartlead_post(client, payload, msg_id='msg_dup')
        assert second.data['status'] == 'duplicate'
        assert OutboundInteractionLog.objects.filter(outcome='email_step_1').count() == 1

    def test_unknown_lead_is_ignored(self):
        resp = _smartlead_post(APIClient(), {'event_type': 'EMAIL_SENT', 'to_email': 'ninguem@x.com.br'})
        assert resp.data['status'] == 'ignored'


def _user(username, role):
    u, _ = User.objects.get_or_create(
        username=username, defaults={'email': f'{username}@inova.local', 'role': role, 'sectors': ['comercial']},
    )
    return u


@pytest.mark.django_db
class TestOpsPanelApi:
    def test_dashboard_exposes_llm_providers_and_uncertain_counts(self):
        client = APIClient()
        client.force_authenticate(user=_user('f2_api_admin', 'admin'))
        p = _lead()
        OutboundInteractionLog.objects.create(
            prospect=p, channel='whatsapp', direction='outbound', status='uncertain', outcome='provider_error',
            error_kind='timeout', error_message='Tempo esgotado',
        )
        data = client.get('/api/v1/sales/outbound/ops-dashboard/').data
        assert data['uncertain_count'] == 1
        assert data['config']['ai_llm_enabled'] is False
        assert data['llm']['active'] is False and data['llm']['status_reason'] == 'llm_disabled'
        assert set(data['llm']['usage_today']) == {'calls', 'call_limit', 'tokens', 'token_budget', 'failures', 'budget_blocks'}
        assert data['providers_status']['whatsapp'] == {'provider': 'simulated', 'ready': True, 'missing': []}
        failure = next(f for f in data['recent_failures'] if f['status'] == 'uncertain')
        assert failure['error_kind'] == 'timeout' and 'next_retry_at' in failure and failure['attempt'] == 1

    def test_manager_can_switch_llm_and_it_is_audited(self):
        from core.models import AuditLog

        client = APIClient()
        client.force_authenticate(user=_user('f2_api_manager', 'manager'))
        resp = client.patch('/api/v1/sales/outbound/config/', {'ai_llm_enabled': True}, format='json')
        assert resp.status_code == 200 and resp.data['ai_llm_enabled'] is True
        entry = AuditLog.objects.filter(action='outbound_config_update').latest('id')
        assert 'ai_llm_enabled' in json.dumps(entry.new_value)

    @pytest.mark.parametrize('field,value', [
        ('voice_provider', 'smartlead'), ('email_provider', 'twilio_vapi'), ('whatsapp_provider', 'twilio_retell'),
        ('voice_provider', 'twilio_vapi'), ('email_provider', 'instantly'),
    ])
    def test_provider_must_match_the_channel_and_be_implemented(self, field, value):
        client = APIClient()
        client.force_authenticate(user=_user('f2_api_admin2', 'admin'))
        resp = client.patch('/api/v1/sales/outbound/config/', {field: value}, format='json')
        assert resp.status_code == 400

    def test_simulator_does_not_change_the_real_lead(self):
        client = APIClient()
        client.force_authenticate(user=_user('f2_api_op2', 'operator'))
        p = _lead()
        resp = client.post(f'/api/v1/sales/outbound/prospects/{p.pk}/ai-simulate/',
                           {'text': 'me tira dessa lista'}, format='json')
        assert resp.status_code == 200
        assert resp.data['intent'] == 'opt_out' and resp.data['meta']['simulated'] is True
        p.refresh_from_db()
        assert p.opt_out_requested is False
        assert not ProspectOptOutSuppression.objects.filter(prospect_id=p.pk).exists()
        cadence = OutboundCadence.objects.filter(prospect=p).first()
        assert cadence is None or not (cadence.ai_context or {}).get('turns')

    def test_simulator_model_usage_still_counts_toward_the_daily_budget(self, monkeypatch):
        from sales.models import OutboundLLMUsageDay
        from sales.outbound_fase2.llm import LLMResolution, LLMSettings

        from .outbound_fakes import ScriptedLLMAdapter, model_json

        adapter = ScriptedLLMAdapter(default=model_json(), input_tokens=150, output_tokens=40)
        llm_settings = LLMSettings(provider='scripted', model='scripted-test', api_key='x')
        monkeypatch.setattr('sales.outbound_fase2.ai_qualifier.resolve_llm',
                            lambda cfg, **kwargs: LLMResolution(adapter, llm_settings, ''))
        client = APIClient()
        client.force_authenticate(user=_user('f2_api_op3', 'operator'))
        p = _lead()
        resp = client.post(f'/api/v1/sales/outbound/prospects/{p.pk}/ai-simulate/',
                           {'text': 'Usamos planilha'}, format='json')
        assert resp.data['meta']['engine'] == 'llm'
        usage = OutboundLLMUsageDay.objects.get()
        assert (usage.calls, usage.input_tokens, usage.output_tokens, usage.reserved_tokens) == (1, 150, 40, 0)

    def test_simulator_reports_engine_and_accepts_media(self):
        client = APIClient()
        client.force_authenticate(user=_user('f2_api_op', 'operator'))
        p = _lead()
        resp = client.post(f'/api/v1/sales/outbound/prospects/{p.pk}/ai-simulate/',
                           {'text': '', 'message_type': 'media'}, format='json')
        assert resp.status_code == 200
        assert resp.data['intent'] == 'media_received'
        assert resp.data['meta']['engine'] == 'deterministic'
        assert resp.data['meta']['fallback_reason'] == 'llm_disabled'
        # o simulador não abre a janela de 24h da Meta
        assert get_or_create_cadence(p).whatsapp_last_inbound_at is None
