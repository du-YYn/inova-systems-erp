"""Camada de modelo de linguagem: adaptadores HTTP (transporte simulado), resolução e orçamento.

Nenhum teste chama modelo real nem abre rede.
"""
from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest
from django.test import override_settings

from sales.models import OutboundLLMUsageDay
from sales.outbound_fase2.llm import (
    AnthropicMessagesAdapter,
    GeminiGenerateContentAdapter,
    LLMError,
    LLMSettings,
    OpenAIChatAdapter,
    llm_usage_today,
    reserve_llm_budget,
    resolve_llm,
    settle_llm_budget,
)
from sales.outbound_fase2.state_machine import get_automation_config
from sales.outbound_fase2.transport import TransportError

from .outbound_fakes import FakeTransport, json_response

API_KEY = 'sk-teste-nao-real-0001'
BRT = ZoneInfo('America/Sao_Paulo')
MESSAGES = [
    {'role': 'user', 'content': 'Oi, quem fala?'},
    {'role': 'assistant', 'content': 'Sou a assistente virtual da Inova.'},
    {'role': 'user', 'content': 'Usamos planilha.'},
]

LLM_ENV = dict(
    OUTBOUND_LLM_PROVIDER='anthropic',
    OUTBOUND_LLM_MODEL='claude-haiku-5-5',
    OUTBOUND_LLM_API_KEY=API_KEY,
)


def _settings(**overrides) -> LLMSettings:
    base = dict(
        provider='anthropic', model='m', api_key=API_KEY, timeout_seconds=7.5, max_output_tokens=300,
        daily_token_budget=10_000, daily_call_limit=10, history_turns=12, max_reply_chars=600, reasoning_effort='',
    )
    base.update(overrides)
    return LLMSettings(**base)


class TestAnthropicAdapter:
    def test_builds_messages_request_and_parses_text_and_usage(self):
        transport = FakeTransport([json_response(200, {
            'model': 'claude-haiku-5-5',
            'content': [{'type': 'text', 'text': '{"intent": "greeting"}'}],
            'stop_reason': 'end_turn',
            'usage': {'input_tokens': 321, 'output_tokens': 45},
        })])
        adapter = AnthropicMessagesAdapter(model='claude-haiku-5-5', api_key=API_KEY, transport=transport, timeout=7.5)
        resp = adapter.complete(system='REGRAS', messages=MESSAGES, max_output_tokens=300)

        call = transport.calls[0]
        assert call['method'] == 'POST'
        assert call['url'] == 'https://api.anthropic.com/v1/messages'
        assert call['headers']['x-api-key'] == API_KEY
        assert call['headers']['anthropic-version'] == '2023-06-01'
        assert call['timeout'] == 7.5
        assert call['json']['model'] == 'claude-haiku-5-5'
        assert call['json']['max_tokens'] == 300
        assert call['json']['system'] == 'REGRAS'
        assert call['json']['messages'] == MESSAGES
        assert resp.text == '{"intent": "greeting"}'
        assert (resp.input_tokens, resp.output_tokens) == (321, 45)
        assert resp.provider == 'anthropic'

    def test_ignores_non_text_blocks(self):
        transport = FakeTransport([json_response(200, {
            'content': [{'type': 'thinking', 'thinking': 'x'}, {'type': 'text', 'text': 'A'}, {'type': 'text', 'text': 'B'}],
            'usage': {'input_tokens': 1, 'output_tokens': 1},
        })])
        resp = AnthropicMessagesAdapter(model='m', api_key=API_KEY, transport=transport).complete(
            system='s', messages=MESSAGES, max_output_tokens=10,
        )
        assert resp.text == 'AB'


class TestOpenAIAdapter:
    def test_builds_chat_completions_request_with_json_mode(self):
        transport = FakeTransport([json_response(200, {
            'model': 'gpt-6-luna',
            'choices': [{'message': {'role': 'assistant', 'content': '{"ok": 1}'}, 'finish_reason': 'stop'}],
            'usage': {'prompt_tokens': 200, 'completion_tokens': 30},
        })])
        adapter = OpenAIChatAdapter(model='gpt-6-luna', api_key=API_KEY, transport=transport)
        resp = adapter.complete(system='REGRAS', messages=MESSAGES, max_output_tokens=250)

        call = transport.calls[0]
        assert call['url'] == 'https://api.openai.com/v1/chat/completions'
        assert call['headers']['Authorization'] == f'Bearer {API_KEY}'
        body = call['json']
        assert body['messages'][0] == {'role': 'system', 'content': 'REGRAS'}
        assert body['messages'][1:] == MESSAGES
        assert body['max_completion_tokens'] == 250
        assert 'max_tokens' not in body
        assert body['response_format'] == {'type': 'json_object'}
        assert 'reasoning_effort' not in body
        assert resp.text == '{"ok": 1}'
        assert (resp.input_tokens, resp.output_tokens) == (200, 30)

    def test_reasoning_effort_is_sent_only_when_configured(self):
        transport = FakeTransport([json_response(200, {
            'choices': [{'message': {'content': '{}'}, 'finish_reason': 'stop'}],
            'usage': {'prompt_tokens': 1, 'completion_tokens': 1},
        })])
        OpenAIChatAdapter(model='m', api_key=API_KEY, transport=transport, reasoning_effort='low').complete(
            system='s', messages=MESSAGES, max_output_tokens=10,
        )
        assert transport.calls[0]['json']['reasoning_effort'] == 'low'

    def test_refusal_without_content_is_invalid_response(self):
        transport = FakeTransport([json_response(200, {
            'choices': [{'message': {'content': None, 'refusal': 'não posso'}, 'finish_reason': 'stop'}],
            'usage': {'prompt_tokens': 5, 'completion_tokens': 2},
        })])
        with pytest.raises(LLMError) as err:
            OpenAIChatAdapter(model='m', api_key=API_KEY, transport=transport).complete(
                system='s', messages=MESSAGES, max_output_tokens=10,
            )
        assert err.value.kind == 'invalid_response'


class TestGeminiAdapter:
    def test_builds_generate_content_request_with_key_in_header_not_url(self):
        transport = FakeTransport([json_response(200, {
            'candidates': [{
                'content': {'role': 'model', 'parts': [{'text': 'pensando', 'thought': True}, {'text': '{"a": 1}'}]},
                'finishReason': 'STOP',
            }],
            'usageMetadata': {'promptTokenCount': 400, 'candidatesTokenCount': 50, 'thoughtsTokenCount': 20},
        })])
        adapter = GeminiGenerateContentAdapter(model='gemini-3.1-flash-lite', api_key=API_KEY, transport=transport)
        resp = adapter.complete(system='REGRAS', messages=MESSAGES, max_output_tokens=200)

        call = transport.calls[0]
        assert call['url'] == (
            'https://generativelanguage.googleapis.com/v1beta/models/gemini-3.1-flash-lite:generateContent'
        )
        assert API_KEY not in call['url']
        assert call['headers']['x-goog-api-key'] == API_KEY
        body = call['json']
        assert body['systemInstruction'] == {'parts': [{'text': 'REGRAS'}]}
        assert [c['role'] for c in body['contents']] == ['user', 'model', 'user']
        assert body['contents'][0]['parts'] == [{'text': 'Oi, quem fala?'}]
        assert body['generationConfig']['maxOutputTokens'] == 200
        assert body['generationConfig']['responseMimeType'] == 'application/json'
        assert resp.text == '{"a": 1}'
        assert (resp.input_tokens, resp.output_tokens) == (400, 70)

    def test_strips_models_prefix(self):
        adapter = GeminiGenerateContentAdapter(model='models/gemini-x', api_key=API_KEY, transport=FakeTransport())
        assert adapter.model == 'gemini-x'

    @pytest.mark.parametrize('bad', ['gemini/../x', 'gemini?key=1', 'a b', ''])
    def test_rejects_model_names_that_could_change_the_url(self, bad):
        with pytest.raises(ValueError):
            GeminiGenerateContentAdapter(model=bad, api_key=API_KEY, transport=FakeTransport())


class TestAdapterErrors:
    @pytest.mark.parametrize('status,kind', [
        (401, 'auth'), (403, 'auth'), (429, 'rate_limited'), (500, 'http_error'),
        (529, 'http_error'), (400, 'http_error'), (404, 'http_error'),
    ])
    def test_http_errors_are_classified_and_never_echo_the_key(self, status, kind):
        transport = FakeTransport([json_response(status, {
            'error': {'type': 'x', 'message': f'Incorrect API key provided: {API_KEY}'},
        })])
        with pytest.raises(LLMError) as err:
            AnthropicMessagesAdapter(model='m', api_key=API_KEY, transport=transport).complete(
                system='s', messages=MESSAGES, max_output_tokens=10,
            )
        assert err.value.kind == kind
        assert err.value.http_status == status
        assert API_KEY not in str(err.value)

    def test_read_timeout_is_timeout_and_may_have_spent_tokens(self):
        transport = FakeTransport([TransportError('read', 'timeout', 'Tempo esgotado aguardando a resposta do provedor.')])
        with pytest.raises(LLMError) as err:
            OpenAIChatAdapter(model='m', api_key=API_KEY, transport=transport).complete(
                system='s', messages=MESSAGES, max_output_tokens=10,
            )
        assert err.value.kind == 'timeout'
        assert err.value.tokens_maybe_spent is True

    def test_connect_failure_is_network_and_spent_nothing(self):
        transport = FakeTransport([TransportError('connect', 'network', 'Não foi possível conectar no provedor.')])
        with pytest.raises(LLMError) as err:
            GeminiGenerateContentAdapter(model='g', api_key=API_KEY, transport=transport).complete(
                system='s', messages=MESSAGES, max_output_tokens=10,
            )
        assert err.value.kind == 'network'
        assert err.value.tokens_maybe_spent is False

    def test_success_status_with_garbage_body_is_invalid_response(self):
        from sales.outbound_fase2.transport import HttpResponse
        transport = FakeTransport([HttpResponse(status=200, body=b'<html>erro</html>')])
        with pytest.raises(LLMError) as err:
            AnthropicMessagesAdapter(model='m', api_key=API_KEY, transport=transport).complete(
                system='s', messages=MESSAGES, max_output_tokens=10,
            )
        assert err.value.kind == 'invalid_response'


@pytest.mark.django_db
class TestResolveLLM:
    def test_panel_switch_off_by_default_uses_deterministic_fallback(self):
        with override_settings(**LLM_ENV):
            res = resolve_llm(get_automation_config())
        assert res.adapter is None
        assert res.reason == 'llm_disabled'

    @pytest.mark.parametrize('env,reason', [
        ({'OUTBOUND_LLM_PROVIDER': ''}, 'llm_not_configured'),
        ({'OUTBOUND_LLM_PROVIDER': 'mistral'}, 'llm_unknown_provider'),
        ({'OUTBOUND_LLM_API_KEY': ''}, 'llm_missing_key'),
        ({'OUTBOUND_LLM_MODEL': ''}, 'llm_missing_model'),
    ])
    def test_missing_configuration_is_reported_with_a_reason(self, env, reason):
        cfg = get_automation_config()
        cfg.ai_llm_enabled = True
        cfg.save()
        with override_settings(**{**LLM_ENV, **env}):
            res = resolve_llm(cfg)
        assert res.adapter is None
        assert res.reason == reason

    @pytest.mark.parametrize('provider,cls', [
        ('anthropic', AnthropicMessagesAdapter),
        ('openai', OpenAIChatAdapter),
        ('gemini', GeminiGenerateContentAdapter),
    ])
    def test_complete_configuration_builds_the_selected_adapter(self, provider, cls):
        cfg = get_automation_config()
        cfg.ai_llm_enabled = True
        cfg.save()
        with override_settings(**{**LLM_ENV, 'OUTBOUND_LLM_PROVIDER': provider, 'OUTBOUND_LLM_TIMEOUT_SECONDS': 4}):
            res = resolve_llm(cfg)
        assert isinstance(res.adapter, cls)
        assert res.reason == ''
        assert res.settings.timeout_seconds == 4

    def test_battery_can_ignore_the_panel_switch(self):
        with override_settings(**LLM_ENV):
            res = resolve_llm(get_automation_config(), require_panel_switch=False)
        assert isinstance(res.adapter, AnthropicMessagesAdapter)

    def test_settings_repr_never_shows_the_key(self):
        with override_settings(**LLM_ENV):
            s = LLMSettings.from_settings()
        assert API_KEY not in repr(s)


@pytest.mark.django_db
class TestDailyBudget:
    NOW = datetime(2027, 1, 6, 11, 0, tzinfo=BRT)

    def test_reserve_and_settle_record_calls_and_tokens(self):
        s = _settings()
        res = reserve_llm_budget(estimated_tokens=800, settings=s, now=self.NOW)
        assert res is not None
        row = OutboundLLMUsageDay.objects.get(day=date(2027, 1, 6))
        assert (row.calls, row.reserved_tokens) == (1, 800)

        settle_llm_budget(res, input_tokens=500, output_tokens=120)
        row.refresh_from_db()
        assert (row.reserved_tokens, row.input_tokens, row.output_tokens, row.failures) == (0, 500, 120, 0)

    def test_call_limit_blocks_and_is_counted(self):
        s = _settings(daily_call_limit=1)
        assert reserve_llm_budget(estimated_tokens=10, settings=s, now=self.NOW) is not None
        assert reserve_llm_budget(estimated_tokens=10, settings=s, now=self.NOW) is None
        row = OutboundLLMUsageDay.objects.get(day=date(2027, 1, 6))
        assert row.calls == 1
        assert row.budget_blocks == 1

    def test_token_budget_counts_in_flight_reservations(self):
        s = _settings(daily_token_budget=1000)
        assert reserve_llm_budget(estimated_tokens=600, settings=s, now=self.NOW) is not None
        assert reserve_llm_budget(estimated_tokens=600, settings=s, now=self.NOW) is None

    def test_failed_call_counts_failure_and_spent_tokens(self):
        s = _settings()
        res = reserve_llm_budget(estimated_tokens=300, settings=s, now=self.NOW)
        settle_llm_budget(res, input_tokens=250, output_tokens=0, failed=True)
        row = OutboundLLMUsageDay.objects.get(day=date(2027, 1, 6))
        assert (row.failures, row.input_tokens, row.reserved_tokens) == (1, 250, 0)

    def test_day_uses_sao_paulo_date(self):
        late_night_utc = datetime(2027, 1, 7, 1, 30, tzinfo=ZoneInfo('UTC'))  # 22h30 de 06/01 em Brasília
        reserve_llm_budget(estimated_tokens=10, settings=_settings(), now=late_night_utc)
        assert OutboundLLMUsageDay.objects.filter(day=date(2027, 1, 6)).exists()

    def test_usage_today_summary(self):
        s = _settings(daily_call_limit=5, daily_token_budget=2000)
        res = reserve_llm_budget(estimated_tokens=100, settings=s, now=self.NOW)
        settle_llm_budget(res, input_tokens=70, output_tokens=30)
        usage = llm_usage_today(settings=s, now=self.NOW)
        assert usage == {
            'calls': 1, 'call_limit': 5, 'tokens': 100, 'token_budget': 2000,
            'failures': 0, 'budget_blocks': 0,
        }
