"""Camada de modelo de linguagem da assistente do WhatsApp (ADR-007).

- ``LLMAdapter``: contrato único; Anthropic Messages, OpenAI Chat Completions e
  Google Gemini generateContent por HTTP (biblioteca padrão, sem SDK).
- Provedor, modelo, chave, timeout e tetos vêm das variáveis de ambiente
  (``OUTBOUND_LLM_*``); a chave nunca vai para banco, log ou mensagem de erro.
- O modelo só é usado com o interruptor ``ai_llm_enabled`` ligado no painel E a
  configuração completa; senão ``resolve_llm`` devolve o motivo e a conversa segue
  pelas regras fixas (reserva).
- Orçamento diário: chamadas e tokens com reserva atômica antes de cada chamada.
"""
from __future__ import annotations

import math
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import date, datetime
from zoneinfo import ZoneInfo

from django.conf import settings as django_settings
from django.db import transaction
from django.utils import timezone

from sales.models import OutboundLLMUsageDay

from .transport import HttpResponse, HttpTransport, TransportError, default_transport

SUPPORTED_PROVIDERS = ('anthropic', 'openai', 'gemini')
PROVIDER_LABELS = {'anthropic': 'Anthropic', 'openai': 'OpenAI', 'gemini': 'Google Gemini'}
ANTHROPIC_VERSION = '2023-06-01'
DEFAULT_TZ = 'America/Sao_Paulo'

_SAFE_CODE_RE = re.compile(r'^[A-Za-z_]{1,60}$')
_GEMINI_MODEL_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._\-]{0,99}$')


@dataclass(frozen=True)
class LLMSettings:
    provider: str
    model: str
    api_key: str = field(repr=False)
    timeout_seconds: float = 10.0
    max_output_tokens: int = 400
    daily_token_budget: int = 300_000
    daily_call_limit: int = 400
    history_turns: int = 12
    max_reply_chars: int = 600
    reasoning_effort: str = ''

    @classmethod
    def from_settings(cls) -> LLMSettings:
        s = django_settings
        return cls(
            provider=str(getattr(s, 'OUTBOUND_LLM_PROVIDER', '') or '').strip().lower(),
            model=str(getattr(s, 'OUTBOUND_LLM_MODEL', '') or '').strip(),
            api_key=str(getattr(s, 'OUTBOUND_LLM_API_KEY', '') or '').strip(),
            timeout_seconds=float(getattr(s, 'OUTBOUND_LLM_TIMEOUT_SECONDS', 10.0) or 10.0),
            max_output_tokens=int(getattr(s, 'OUTBOUND_LLM_MAX_OUTPUT_TOKENS', 400) or 400),
            daily_token_budget=int(getattr(s, 'OUTBOUND_LLM_DAILY_TOKEN_BUDGET', 300_000) or 0),
            daily_call_limit=int(getattr(s, 'OUTBOUND_LLM_DAILY_CALL_LIMIT', 400) or 0),
            history_turns=int(getattr(s, 'OUTBOUND_LLM_HISTORY_TURNS', 12) or 12),
            max_reply_chars=int(getattr(s, 'OUTBOUND_LLM_MAX_REPLY_CHARS', 600) or 600),
            reasoning_effort=str(getattr(s, 'OUTBOUND_LLM_REASONING_EFFORT', '') or '').strip().lower(),
        )


@dataclass(frozen=True)
class LLMResponse:
    text: str
    input_tokens: int
    output_tokens: int
    provider: str
    model: str
    finish_reason: str = ''


class LLMError(Exception):
    """Falha ao obter resposta do modelo. ``kind``: timeout | network | auth | rate_limited |
    http_error | invalid_response. A mensagem é em português e nunca contém a chave."""

    def __init__(self, kind: str, message: str, *, http_status: int | None = None, tokens_maybe_spent: bool = False):
        super().__init__(message)
        self.kind = kind
        self.http_status = http_status
        self.tokens_maybe_spent = tokens_maybe_spent


class LLMAdapter(ABC):
    provider_name = 'base'

    def __init__(
        self,
        *,
        model: str,
        api_key: str,
        transport: HttpTransport | None = None,
        timeout: float = 10.0,
        reasoning_effort: str = '',
    ):
        self.model = model
        self._api_key = api_key
        self.transport = transport
        self.timeout = timeout
        self.reasoning_effort = reasoning_effort

    def __repr__(self) -> str:  # nunca expõe a chave
        return f'<{type(self).__name__} provider={self.provider_name} model={self.model}>'

    @abstractmethod
    def complete(self, *, system: str, messages: list[dict], max_output_tokens: int) -> LLMResponse:
        """Gera a próxima resposta. ``messages``: [{'role': 'user'|'assistant', 'content': str}]."""
        raise NotImplementedError


class _HttpLLMAdapter(LLMAdapter):
    """Base dos provedores HTTP: monta o pedido, trata erro e delega a leitura."""

    def build_request(self, system: str, messages: list[dict], max_output_tokens: int) -> tuple[str, dict, dict]:
        raise NotImplementedError

    def parse_response(self, data: dict) -> LLMResponse:
        raise NotImplementedError

    @property
    def label(self) -> str:
        return PROVIDER_LABELS.get(self.provider_name, self.provider_name)

    def complete(self, *, system, messages, max_output_tokens):
        url, headers, body = self.build_request(system, messages, max_output_tokens)
        transport = self.transport or default_transport()
        try:
            resp = transport.request('POST', url, headers=headers, json_body=body, timeout=self.timeout)
        except TransportError as exc:
            kind = 'timeout' if exc.kind == 'timeout' else 'network'
            raise LLMError(
                kind, f'{self.label}: {exc}', tokens_maybe_spent=exc.request_may_have_reached_provider,
            ) from None
        if not 200 <= resp.status < 300:
            raise self._http_error(resp)
        data = resp.json()
        if not isinstance(data, dict):
            raise LLMError(
                'invalid_response', f'{self.label}: resposta sem JSON válido.',
                http_status=resp.status, tokens_maybe_spent=True,
            )
        return self.parse_response(data)

    def _http_error(self, resp: HttpResponse) -> LLMError:
        status = resp.status
        if status in (401, 403):
            kind = 'auth'
        elif status == 429:
            kind = 'rate_limited'
        else:
            kind = 'http_error'
        code = ''
        data = resp.json()
        if isinstance(data, dict) and isinstance(data.get('error'), dict):
            err = data['error']
            for candidate in (err.get('type'), err.get('status'), err.get('code')):
                if isinstance(candidate, str) and _SAFE_CODE_RE.match(candidate):
                    code = candidate
                    break
        suffix = f' ({code})' if code else ''
        return LLMError(
            kind, f'{self.label} respondeu HTTP {status}{suffix}.',
            http_status=status, tokens_maybe_spent=status >= 500,
        )

    def _invalid(self, message: str) -> LLMError:
        return LLMError('invalid_response', f'{self.label}: {message}', tokens_maybe_spent=True)


class AnthropicMessagesAdapter(_HttpLLMAdapter):
    provider_name = 'anthropic'
    url = 'https://api.anthropic.com/v1/messages'

    def build_request(self, system, messages, max_output_tokens):
        headers = {'x-api-key': self._api_key, 'anthropic-version': ANTHROPIC_VERSION}
        body = {
            'model': self.model,
            'max_tokens': int(max_output_tokens),
            'system': system,
            'messages': [{'role': m['role'], 'content': m['content']} for m in messages],
        }
        return self.url, headers, body

    def parse_response(self, data):
        blocks = data.get('content') or []
        text = ''.join(
            b.get('text', '') for b in blocks
            if isinstance(b, dict) and b.get('type') == 'text' and isinstance(b.get('text'), str)
        )
        if not text.strip():
            raise self._invalid('resposta sem texto.')
        usage = data.get('usage') if isinstance(data.get('usage'), dict) else {}
        input_tokens = sum(int(usage.get(k) or 0) for k in (
            'input_tokens', 'cache_creation_input_tokens', 'cache_read_input_tokens',
        ))
        return LLMResponse(
            text=text,
            input_tokens=input_tokens,
            output_tokens=int(usage.get('output_tokens') or 0),
            provider=self.provider_name,
            model=str(data.get('model') or self.model),
            finish_reason=str(data.get('stop_reason') or ''),
        )


class OpenAIChatAdapter(_HttpLLMAdapter):
    provider_name = 'openai'
    url = 'https://api.openai.com/v1/chat/completions'

    def build_request(self, system, messages, max_output_tokens):
        headers = {'Authorization': f'Bearer {self._api_key}'}
        body = {
            'model': self.model,
            'messages': [{'role': 'system', 'content': system}]
                        + [{'role': m['role'], 'content': m['content']} for m in messages],
            'max_completion_tokens': int(max_output_tokens),
            'response_format': {'type': 'json_object'},
        }
        if self.reasoning_effort:
            body['reasoning_effort'] = self.reasoning_effort
        return self.url, headers, body

    def parse_response(self, data):
        choices = data.get('choices') or []
        first = choices[0] if choices and isinstance(choices[0], dict) else {}
        message = first.get('message') if isinstance(first.get('message'), dict) else {}
        content = message.get('content')
        if not isinstance(content, str) or not content.strip():
            reason = 'o modelo recusou responder.' if message.get('refusal') else 'resposta sem texto.'
            raise self._invalid(reason)
        usage = data.get('usage') if isinstance(data.get('usage'), dict) else {}
        return LLMResponse(
            text=content,
            input_tokens=int(usage.get('prompt_tokens') or 0),
            output_tokens=int(usage.get('completion_tokens') or 0),
            provider=self.provider_name,
            model=str(data.get('model') or self.model),
            finish_reason=str(first.get('finish_reason') or ''),
        )


class GeminiGenerateContentAdapter(_HttpLLMAdapter):
    provider_name = 'gemini'
    base_url = 'https://generativelanguage.googleapis.com/v1beta/models'

    def __init__(self, *, model: str, **kwargs):
        clean = (model or '').strip()
        clean = clean.removeprefix('models/')
        if not _GEMINI_MODEL_RE.match(clean):
            raise ValueError('Nome de modelo Gemini inválido.')
        super().__init__(model=clean, **kwargs)

    def build_request(self, system, messages, max_output_tokens):
        # Chave no cabeçalho x-goog-api-key: nunca na URL (não aparece em log de proxy).
        headers = {'x-goog-api-key': self._api_key}
        body = {
            'systemInstruction': {'parts': [{'text': system}]},
            'contents': [
                {'role': 'model' if m['role'] == 'assistant' else 'user', 'parts': [{'text': m['content']}]}
                for m in messages
            ],
            'generationConfig': {
                'maxOutputTokens': int(max_output_tokens),
                'responseMimeType': 'application/json',
            },
        }
        return f'{self.base_url}/{self.model}:generateContent', headers, body

    def parse_response(self, data):
        candidates = data.get('candidates') or []
        first = candidates[0] if candidates and isinstance(candidates[0], dict) else {}
        content = first.get('content') if isinstance(first.get('content'), dict) else {}
        parts = content.get('parts') or []
        text = ''.join(
            p.get('text', '') for p in parts
            if isinstance(p, dict) and not p.get('thought') and isinstance(p.get('text'), str)
        )
        if not text.strip():
            raise self._invalid('resposta sem texto (bloqueada ou vazia).')
        usage = data.get('usageMetadata') if isinstance(data.get('usageMetadata'), dict) else {}
        return LLMResponse(
            text=text,
            input_tokens=int(usage.get('promptTokenCount') or 0),
            output_tokens=int(usage.get('candidatesTokenCount') or 0) + int(usage.get('thoughtsTokenCount') or 0),
            provider=self.provider_name,
            model=str(data.get('modelVersion') or self.model),
            finish_reason=str(first.get('finishReason') or ''),
        )


class CallCeilingReached(Exception):
    """Teto de chamadas de uma execução avulsa (bateria) atingido."""


class UsageCountingAdapter(LLMAdapter):
    """Envolve outro adaptador e conta chamadas, tokens e falhas (simulador e bateria rodam
    dentro de transação desfeita; o uso real é registrado depois, fora dela)."""

    def __init__(self, inner: LLMAdapter, max_calls: int | None = None):
        super().__init__(model=inner.model, api_key='', transport=None, timeout=inner.timeout)
        self.inner = inner
        self.provider_name = inner.provider_name
        self.max_calls = max_calls
        self.calls = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.failures = 0

    def complete(self, *, system, messages, max_output_tokens) -> LLMResponse:
        if self.max_calls is not None and self.calls >= self.max_calls:
            raise CallCeilingReached()
        self.calls += 1
        try:
            resp = self.inner.complete(system=system, messages=messages, max_output_tokens=max_output_tokens)
        except LLMError:
            self.failures += 1
            raise
        self.input_tokens += resp.input_tokens
        self.output_tokens += resp.output_tokens
        return resp


_ADAPTERS = {
    'anthropic': AnthropicMessagesAdapter,
    'openai': OpenAIChatAdapter,
    'gemini': GeminiGenerateContentAdapter,
}


def build_adapter(settings: LLMSettings, transport: HttpTransport | None = None) -> LLMAdapter:
    cls = _ADAPTERS[settings.provider]
    return cls(
        model=settings.model,
        api_key=settings.api_key,
        transport=transport,
        timeout=settings.timeout_seconds,
        reasoning_effort=settings.reasoning_effort if settings.provider == 'openai' else '',
    )


@dataclass(frozen=True)
class LLMResolution:
    adapter: LLMAdapter | None
    settings: LLMSettings
    reason: str  # '' quando o modelo está ativo; senão o motivo da reserva


def resolve_llm(config, *, require_panel_switch: bool = True, transport: HttpTransport | None = None) -> LLMResolution:
    """Decide se a conversa usa o modelo ou as regras fixas, e por quê."""
    s = LLMSettings.from_settings()
    if require_panel_switch and not getattr(config, 'ai_llm_enabled', False):
        return LLMResolution(None, s, 'llm_disabled')
    if not s.provider:
        return LLMResolution(None, s, 'llm_not_configured')
    if s.provider not in SUPPORTED_PROVIDERS:
        return LLMResolution(None, s, 'llm_unknown_provider')
    if not s.api_key:
        return LLMResolution(None, s, 'llm_missing_key')
    if not s.model:
        return LLMResolution(None, s, 'llm_missing_model')
    try:
        adapter = build_adapter(s, transport)
    except ValueError:
        return LLMResolution(None, s, 'llm_invalid_model')
    return LLMResolution(adapter, s, '')


# ─── Orçamento diário ────────────────────────────────────────────────────────


@dataclass(frozen=True)
class LLMReservation:
    day: date
    estimated_tokens: int


def estimate_tokens(system: str, messages: list[dict], max_output_tokens: int) -> int:
    """Estimativa conservadora (3 caracteres por token) + teto de saída."""
    chars = len(system or '') + sum(len(m.get('content') or '') for m in messages)
    return math.ceil(chars / 3) + int(max_output_tokens)


def _usage_day(now: datetime | None, tz_name: str) -> date:
    current = now or timezone.now()
    return current.astimezone(ZoneInfo(tz_name or DEFAULT_TZ)).date()


def reserve_llm_budget(
    *,
    estimated_tokens: int,
    settings: LLMSettings,
    now: datetime | None = None,
    tz_name: str = DEFAULT_TZ,
) -> LLMReservation | None:
    """Reserva 1 chamada + tokens estimados. None = teto estourado (registrado em budget_blocks)."""
    day = _usage_day(now, tz_name)
    with transaction.atomic():
        row, _ = OutboundLLMUsageDay.objects.select_for_update().get_or_create(day=day)
        used = row.input_tokens + row.output_tokens + row.reserved_tokens
        if row.calls >= settings.daily_call_limit or used + estimated_tokens > settings.daily_token_budget:
            row.budget_blocks += 1
            row.save(update_fields=['budget_blocks', 'updated_at'])
            return None
        row.calls += 1
        row.reserved_tokens += estimated_tokens
        row.save(update_fields=['calls', 'reserved_tokens', 'updated_at'])
    return LLMReservation(day=day, estimated_tokens=estimated_tokens)


def settle_llm_budget(
    reservation: LLMReservation,
    *,
    input_tokens: int,
    output_tokens: int,
    failed: bool = False,
) -> None:
    """Libera a reserva e registra o consumo real (ou estimado, em falha que pode ter cobrado)."""
    with transaction.atomic():
        row = OutboundLLMUsageDay.objects.select_for_update().get(day=reservation.day)
        row.reserved_tokens = max(0, row.reserved_tokens - reservation.estimated_tokens)
        row.input_tokens += max(0, int(input_tokens or 0))
        row.output_tokens += max(0, int(output_tokens or 0))
        if failed:
            row.failures += 1
        row.save(update_fields=['reserved_tokens', 'input_tokens', 'output_tokens', 'failures', 'updated_at'])


def record_llm_usage(
    *,
    calls: int,
    input_tokens: int,
    output_tokens: int,
    failures: int = 0,
    now: datetime | None = None,
    tz_name: str = DEFAULT_TZ,
) -> None:
    """Soma uso já ocorrido (ex.: simulador, cuja transação foi desfeita) ao dia de hoje."""
    if not calls:
        return
    with transaction.atomic():
        row, _ = OutboundLLMUsageDay.objects.select_for_update().get_or_create(day=_usage_day(now, tz_name))
        row.calls += int(calls)
        row.input_tokens += max(0, int(input_tokens))
        row.output_tokens += max(0, int(output_tokens))
        row.failures += max(0, int(failures))
        row.save(update_fields=['calls', 'input_tokens', 'output_tokens', 'failures', 'updated_at'])


def llm_usage_today(*, settings: LLMSettings, now: datetime | None = None, tz_name: str = DEFAULT_TZ) -> dict:
    row = OutboundLLMUsageDay.objects.filter(day=_usage_day(now, tz_name)).first()
    return {
        'calls': row.calls if row else 0,
        'call_limit': settings.daily_call_limit,
        'tokens': (row.input_tokens + row.output_tokens) if row else 0,
        'token_budget': settings.daily_token_budget,
        'failures': row.failures if row else 0,
        'budget_blocks': row.budget_blocks if row else 0,
    }
