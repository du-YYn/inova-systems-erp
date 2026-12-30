"""Conectores HTTP reais (Meta WhatsApp Cloud API, Retell, Smartlead) com transporte simulado.

Sem rede: o transporte é um dublê. Verifica montagem do pedido, leitura da resposta,
classificação de erro (seguro repetir x incerto) e que nenhuma chave vaza.
"""
from __future__ import annotations

import pytest
from django.test import override_settings

from sales.outbound_fase2 import transport as transport_module
from sales.outbound_fase2.adapters import (
    SimulatedEmailAdapter,
    SimulatedVoiceAdapter,
    SimulatedWhatsAppAdapter,
    UnconfiguredProviderAdapter,
    get_email_adapter,
    get_voice_adapter,
    get_whatsapp_adapter,
)
from sales.outbound_fase2.providers import (
    MetaCloudWhatsAppAdapter,
    RetellVoiceAdapter,
    SmartleadEmailAdapter,
    provider_status,
)
from sales.outbound_fase2.transport import HttpResponse, TransportError

from .outbound_fakes import FakeTransport, json_response

META_TOKEN = 'EAAG-token-falso-123'
RETELL_KEY = 'key_retell_falsa_456'
SMARTLEAD_KEY = 'sl_chave_falsa_789'

META_ENV = dict(
    WHATSAPP_CLOUD_API_VERSION='v26.0', WHATSAPP_PHONE_NUMBER_ID='1234567890',
    WHATSAPP_ACCESS_TOKEN=META_TOKEN, WHATSAPP_WEBHOOK_SECRET='app-secret', WHATSAPP_WEBHOOK_VERIFY_TOKEN='verify',
)
RETELL_ENV = dict(RETELL_API_KEY=RETELL_KEY, RETELL_FROM_NUMBER='+551130000000', RETELL_AGENT_ID='agent_abc')
SMARTLEAD_ENV = dict(
    SMARTLEAD_API_KEY=SMARTLEAD_KEY, SMARTLEAD_CAMPAIGN_ID='777',
    SMARTLEAD_WEBHOOK_SECRET='whsec_MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=',
)


def _meta(transport) -> MetaCloudWhatsAppAdapter:
    return MetaCloudWhatsAppAdapter(
        access_token=META_TOKEN, phone_number_id='1234567890', api_version='v26.0', transport=transport,
    )


def _meta_error(code: int, status: int = 400) -> HttpResponse:
    return json_response(status, {'error': {'message': f'falha {META_TOKEN}', 'type': 'OAuthException', 'code': code}})


class TestMetaWhatsApp:
    def test_sends_text_with_bearer_and_digits_only_recipient(self):
        t = FakeTransport([json_response(200, {
            'messaging_product': 'whatsapp', 'contacts': [{'wa_id': '5516991234567'}],
            'messages': [{'id': 'wamid.ABC', 'message_status': 'accepted'}],
        })])
        res = _meta(t).send_message(phone_e164='+5516991234567', text='Olá!')
        call = t.calls[0]
        assert call['url'] == 'https://graph.facebook.com/v26.0/1234567890/messages'
        assert call['headers']['Authorization'] == f'Bearer {META_TOKEN}'
        assert call['json'] == {
            'messaging_product': 'whatsapp', 'recipient_type': 'individual', 'to': '5516991234567',
            'type': 'text', 'text': {'preview_url': False, 'body': 'Olá!'},
        }
        assert res.ok and res.external_id == 'wamid.ABC' and res.status == 'sent'

    def test_sends_template_with_named_parameters_and_default_language(self):
        t = FakeTransport([json_response(200, {'messages': [{'id': 'wamid.T1'}]})])
        res = _meta(t).send_message(
            phone_e164='+5516991234567', text='', template_name='lembrete_reuniao',
            variables={'nome': 'Carlos', 'data_hora': '07/01 às 10:00'},
        )
        template = t.calls[0]['json']['template']
        assert t.calls[0]['json']['type'] == 'template'
        assert template['name'] == 'lembrete_reuniao'
        assert template['language'] == {'code': 'pt_BR'}
        assert template['components'] == [{'type': 'body', 'parameters': [
            {'type': 'text', 'parameter_name': 'nome', 'text': 'Carlos'},
            {'type': 'text', 'parameter_name': 'data_hora', 'text': '07/01 às 10:00'},
        ]}]
        assert res.ok

    def test_template_with_positional_parameters(self):
        t = FakeTransport([json_response(200, {'messages': [{'id': 'wamid.T2'}]})])
        _meta(t).send_message(phone_e164='+5516991234567', text='', template_name='abordagem', variables=['Ana', 'Rodomacro'])
        params = t.calls[0]['json']['template']['components'][0]['parameters']
        assert params == [{'type': 'text', 'text': 'Ana'}, {'type': 'text', 'text': 'Rodomacro'}]

    @pytest.mark.parametrize('code,kind,retry_safe', [
        (131047, 'outside_24h_window', False),
        (130429, 'rate_limited', True),
        (131056, 'rate_limited', True),
        (131048, 'rate_limited', False),
        (131016, 'unavailable', True),
        (190, 'auth', False),
        (131026, 'invalid_request', False),
        (132001, 'invalid_request', False),
        (133010, 'not_configured', False),
    ])
    def test_meta_error_codes_are_classified(self, code, kind, retry_safe):
        res = _meta(FakeTransport([_meta_error(code)])).send_message(phone_e164='+5516991234567', text='oi')
        assert res.ok is False
        assert res.error_kind == kind
        assert res.retry_safe is retry_safe
        assert res.uncertain is False
        assert META_TOKEN not in res.error

    def test_generic_server_error_is_uncertain_and_not_retried(self):
        res = _meta(FakeTransport([json_response(500, {})])).send_message(phone_e164='+5516991234567', text='oi')
        assert (res.ok, res.error_kind, res.uncertain, res.retry_safe, res.status) == (
            False, 'server_error', True, False, 'uncertain',
        )

    def test_timeout_after_sending_is_uncertain_and_never_retried(self):
        t = FakeTransport([TransportError('read', 'timeout', 'Tempo esgotado aguardando a resposta do provedor.')])
        res = _meta(t).send_message(phone_e164='+5516991234567', text='oi')
        assert res.uncertain is True and res.retry_safe is False and res.status == 'uncertain'

    def test_connect_failure_is_safe_to_retry(self):
        t = FakeTransport([TransportError('connect', 'network', 'Não foi possível conectar no provedor.')])
        res = _meta(t).send_message(phone_e164='+5516991234567', text='oi')
        assert res.retry_safe is True and res.uncertain is False and res.status == 'failed'

    def test_success_without_message_id_is_uncertain(self):
        res = _meta(FakeTransport([json_response(200, {'messages': []})])).send_message(phone_e164='+5516991234567', text='oi')
        assert res.ok is False and res.uncertain is True and res.error_kind == 'invalid_response'

    def test_missing_phone_fails_without_calling_provider(self):
        t = FakeTransport()
        res = _meta(t).send_message(phone_e164='', text='oi')
        assert res.ok is False and t.calls == []

    def test_meta_adapter_enforces_service_window(self):
        assert MetaCloudWhatsAppAdapter.enforces_service_window is True
        assert SimulatedWhatsAppAdapter.enforces_service_window is False


class TestRetellVoice:
    def _adapter(self, transport):
        return RetellVoiceAdapter(api_key=RETELL_KEY, from_number='+551130000000', agent_id='agent_abc', transport=transport)

    def test_create_phone_call_request_and_response(self):
        t = FakeTransport([json_response(201, {'call_id': 'call_123', 'call_status': 'registered'})])
        res = self._adapter(t).start_call(
            phone_e164='+5516991234567', company_name='Metalúrgica', contact_name='Carlos',
            idempotency_key='inova-voice-p42-n1', prospect_id=42,
        )
        call = t.calls[0]
        assert call['url'] == 'https://api.retellai.com/v2/create-phone-call'
        assert call['headers']['Authorization'] == f'Bearer {RETELL_KEY}'
        body = call['json']
        assert body['from_number'] == '+551130000000'
        assert body['to_number'] == '+5516991234567'
        assert body['override_agent_id'] == 'agent_abc'
        assert body['idempotency_key'] == 'inova-voice-p42-n1'
        assert body['metadata'] == {'prospect_id': '42', 'script_variant': 'default'}
        assert body['retell_llm_dynamic_variables'] == {'company_name': 'Metalúrgica', 'contact_name': 'Carlos'}
        assert res.ok and res.external_id == 'call_123' and res.status == 'queued'

    def test_timeout_with_idempotency_key_is_uncertain_but_safe_to_retry(self):
        t = FakeTransport([TransportError('read', 'timeout', 'Tempo esgotado aguardando a resposta do provedor.')])
        res = self._adapter(t).start_call(
            phone_e164='+5516991234567', company_name='X', contact_name='Y', idempotency_key='inova-voice-p1-n1',
        )
        assert res.uncertain is True and res.retry_safe is True

    def test_server_error_without_idempotency_key_is_not_retried(self):
        res = self._adapter(FakeTransport([json_response(500, {})])).start_call(
            phone_e164='+5516991234567', company_name='X', contact_name='Y',
        )
        assert res.uncertain is True and res.retry_safe is False

    @pytest.mark.parametrize('bad_key', ['abc', 'chave com espaço', 'x' * 256])
    def test_invalid_idempotency_key_is_refused_before_calling(self, bad_key):
        t = FakeTransport()
        res = self._adapter(t).start_call(phone_e164='+5516991234567', company_name='X', contact_name='Y', idempotency_key=bad_key)
        assert res.ok is False and t.calls == []

    def test_errors_never_echo_the_key(self):
        res = self._adapter(FakeTransport([json_response(401, {'error_message': f'bad key {RETELL_KEY}'})])).start_call(
            phone_e164='+5516991234567', company_name='X', contact_name='Y',
        )
        assert res.error_kind == 'auth'
        assert RETELL_KEY not in res.error


class TestSmartleadEmail:
    def _adapter(self, transport):
        return SmartleadEmailAdapter(api_key=SMARTLEAD_KEY, campaign_id='777', transport=transport)

    def test_enroll_lead_uses_campaign_endpoint_and_respects_block_lists(self):
        t = FakeTransport([json_response(200, {'ok': True, 'upload_count': 1, 'total_leads': 1})])
        res = self._adapter(t).enroll_lead(
            email='carlos@metalurgica.com.br', first_name='Carlos', last_name='Mendes', company_name='Metalúrgica',
            custom_fields={'segmento': 'Metalúrgica'},
        )
        call = t.calls[0]
        assert call['method'] == 'POST'
        assert call['url'] == f'https://server.smartlead.ai/api/v1/campaigns/777/leads?api_key={SMARTLEAD_KEY}'
        assert call['json']['lead_list'] == [{
            'email': 'carlos@metalurgica.com.br', 'first_name': 'Carlos', 'last_name': 'Mendes',
            'company_name': 'Metalúrgica', 'custom_fields': {'segmento': 'Metalúrgica'},
        }]
        assert call['json']['settings'] == {
            'ignore_global_block_list': False, 'ignore_unsubscribe_list': False,
            'ignore_duplicate_leads_in_other_campaign': False,
        }
        assert res.ok and res.meta['campaign_id'] == '777'

    def test_lead_already_in_campaign_counts_as_enrolled(self):
        t = FakeTransport([json_response(200, {'ok': True, 'upload_count': 0, 'already_added_to_campaign': 1})])
        assert self._adapter(t).enroll_lead(email='a@b.com.br', first_name='A', last_name='', company_name='B').ok

    def test_blocked_or_unsubscribed_lead_is_refused(self):
        t = FakeTransport([json_response(200, {'ok': True, 'upload_count': 0, 'block_count': 1})])
        res = self._adapter(t).enroll_lead(email='a@b.com.br', first_name='A', last_name='', company_name='B')
        assert res.ok is False and res.error_kind == 'invalid_request' and res.retry_safe is False

    def test_enrollment_timeout_is_retry_safe_because_campaign_deduplicates_by_email(self):
        t = FakeTransport([TransportError('read', 'timeout', 'Tempo esgotado aguardando a resposta do provedor.')])
        res = self._adapter(t).enroll_lead(email='a@b.com.br', first_name='A', last_name='', company_name='B')
        assert res.uncertain is True and res.retry_safe is True

    def test_api_key_in_query_never_appears_in_errors(self):
        for item in (json_response(500, {'message': f'erro {SMARTLEAD_KEY}'}), TransportError('connect', 'network', 'x')):
            res = self._adapter(FakeTransport([item])).enroll_lead(email='a@b.com.br', first_name='A', last_name='', company_name='B')
            assert SMARTLEAD_KEY not in res.error
            assert 'api_key' not in res.error

    @pytest.mark.parametrize('reason,path', [
        ('opt_out', '/leads/9876/unsubscribe'),
        ('replied', '/campaigns/777/leads/9876/pause'),
        ('scheduled', '/campaigns/777/leads/9876/pause'),
    ])
    def test_stop_lead_finds_the_lead_and_pauses_or_unsubscribes(self, reason, path):
        t = FakeTransport([json_response(200, {'id': 9876, 'email': 'a@b.com.br'}), json_response(200, {'ok': True})])
        res = self._adapter(t).stop_lead(email='a@b.com.br', reason=reason)
        assert t.calls[0]['method'] == 'GET'
        assert t.calls[0]['url'].startswith('https://server.smartlead.ai/api/v1/leads/?')
        assert 'email=a%40b.com.br' in t.calls[0]['url']
        assert t.calls[1]['url'].startswith(f'https://server.smartlead.ai/api/v1{path}?')
        assert res.ok

    @pytest.mark.parametrize('item', [json_response(404, {'message': 'not found'}), json_response(200, None)])
    def test_stop_lead_unknown_to_provider_has_nothing_to_stop(self, item):
        res = self._adapter(FakeTransport([item])).stop_lead(email='a@b.com.br', reason='opt_out')
        assert res.ok is True and res.meta.get('lead_not_found') is True

    def test_stop_lead_with_unexpected_answer_is_not_treated_as_done(self):
        t = FakeTransport([json_response(200, {'message': 'formato novo'})])
        res = self._adapter(t).stop_lead(email='a@b.com.br', reason='opt_out')
        assert res.ok is False and res.uncertain is True and res.error_kind == 'invalid_response'


class TestProviderSelection:
    def test_simulated_is_the_default_and_always_ready(self):
        assert isinstance(get_voice_adapter('simulated'), SimulatedVoiceAdapter)
        assert isinstance(get_whatsapp_adapter('simulated'), SimulatedWhatsAppAdapter)
        assert isinstance(get_email_adapter('simulated'), SimulatedEmailAdapter)
        assert provider_status('simulated') == {'provider': 'simulated', 'ready': True, 'missing': []}

    @override_settings(WHATSAPP_CLOUD_API_VERSION='', WHATSAPP_PHONE_NUMBER_ID='', WHATSAPP_ACCESS_TOKEN='',
                       WHATSAPP_WEBHOOK_SECRET='', WHATSAPP_WEBHOOK_VERIFY_TOKEN='')
    def test_real_provider_without_env_fails_visibly_naming_the_variables(self):
        adapter = get_whatsapp_adapter('meta_cloud_api')
        assert isinstance(adapter, UnconfiguredProviderAdapter)
        res = adapter.send_message(phone_e164='+5516991234567', text='oi')
        assert res.ok is False and res.error_kind == 'not_configured'
        assert 'WHATSAPP_ACCESS_TOKEN' in res.error
        status = provider_status('meta_cloud_api')
        assert status['ready'] is False
        assert set(status['missing']) == {
            'WHATSAPP_CLOUD_API_VERSION', 'WHATSAPP_PHONE_NUMBER_ID', 'WHATSAPP_ACCESS_TOKEN',
            'WHATSAPP_WEBHOOK_SECRET', 'WHATSAPP_WEBHOOK_VERIFY_TOKEN',
        }

    @override_settings(**{**META_ENV, 'WHATSAPP_CLOUD_API_VERSION': '26'})
    def test_malformed_api_version_is_not_ready(self):
        assert provider_status('meta_cloud_api')['ready'] is False
        assert 'WHATSAPP_CLOUD_API_VERSION' in provider_status('meta_cloud_api')['missing']

    def test_real_providers_with_env_are_built(self, monkeypatch):
        monkeypatch.setattr(transport_module, '_default_transport', FakeTransport())
        with override_settings(**META_ENV, **RETELL_ENV, **SMARTLEAD_ENV):
            assert isinstance(get_whatsapp_adapter('meta_cloud_api'), MetaCloudWhatsAppAdapter)
            assert isinstance(get_voice_adapter('twilio_retell'), RetellVoiceAdapter)
            assert isinstance(get_email_adapter('smartlead'), SmartleadEmailAdapter)
            for name in ('meta_cloud_api', 'twilio_retell', 'smartlead'):
                assert provider_status(name)['ready'] is True

    @pytest.mark.parametrize('name', ['twilio_vapi', 'instantly', 'qualquer'])
    def test_unimplemented_providers_fail_visibly(self, name):
        status = provider_status(name)
        assert status['ready'] is False
        assert status['missing']
        res = get_voice_adapter(name).start_call(phone_e164='+5516991234567', company_name='X', contact_name='Y')
        assert res.ok is False and res.error_kind == 'not_configured'
