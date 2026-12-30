"""Conectores HTTP reais: Meta WhatsApp Cloud API, Retell (voz) e Smartlead (e-mail frio).

ADR-008 (voz: Retell), ADR-009 (retentativa segura) e ADR-010 (webhooks). Regras:
- Chaves só por variável de ambiente; nenhuma mensagem de erro inclui URL, cabeçalho,
  corpo ou texto devolvido pelo provedor (a Smartlead exige a chave na query string).
- Timeout em todo pedido; falha classificada em "seguro repetir" x "incerto".
- Endereços base fixos no código (não configuráveis), para não abrir SSRF por ambiente.

Pendências de conferência na documentação oficial estão no ADR (WebFetch indisponível
na sessão que escreveu este módulo): ver docs/prospeccao-outbound-fase2.md.
"""
from __future__ import annotations

import re
from urllib.parse import urlencode

from django.conf import settings as django_settings

from .adapters import DispatchResult, EmailProviderAdapter, VoiceProviderAdapter, WhatsAppProviderAdapter
from .transport import (
    HttpResponse,
    HttpTransport,
    ProviderFailure,
    TransportError,
    classify_http_status,
    classify_transport_error,
    default_transport,
)

GRAPH_BASE = 'https://graph.facebook.com'
RETELL_BASE = 'https://api.retellai.com'
SMARTLEAD_BASE = 'https://server.smartlead.ai/api/v1'

_API_VERSION_RE = re.compile(r'^v\d{1,3}\.\d{1,2}$')
_PHONE_ID_RE = re.compile(r'^\d{5,30}$')
_E164_RE = re.compile(r'^\+\d{10,15}$')
_IDEMPOTENCY_RE = re.compile(r'^[A-Za-z0-9_\-]{5,255}$')
_CAMPAIGN_RE = re.compile(r'^\d{1,20}$')

PROVIDER_REQUIREMENTS: dict[str, tuple[str, ...]] = {
    'meta_cloud_api': (
        'WHATSAPP_CLOUD_API_VERSION', 'WHATSAPP_PHONE_NUMBER_ID', 'WHATSAPP_ACCESS_TOKEN',
        'WHATSAPP_WEBHOOK_SECRET', 'WHATSAPP_WEBHOOK_VERIFY_TOKEN',
    ),
    'twilio_retell': ('RETELL_API_KEY', 'RETELL_FROM_NUMBER'),
    'smartlead': ('SMARTLEAD_API_KEY', 'SMARTLEAD_CAMPAIGN_ID', 'SMARTLEAD_WEBHOOK_SECRET'),
}
_FORMAT_CHECKS = {
    'WHATSAPP_CLOUD_API_VERSION': _API_VERSION_RE,
    'WHATSAPP_PHONE_NUMBER_ID': _PHONE_ID_RE,
    'RETELL_FROM_NUMBER': _E164_RE,
    'SMARTLEAD_CAMPAIGN_ID': _CAMPAIGN_RE,
}
NOT_IMPLEMENTED = {
    'twilio_vapi': 'Vapi não implementado (ADR-008 escolheu Retell)',
    'instantly': 'Instantly não implementado (ADR-006 escolheu Smartlead)',
}


def _setting(name: str) -> str:
    return str(getattr(django_settings, name, '') or '').strip()


def _http_timeout() -> float:
    try:
        return float(getattr(django_settings, 'OUTBOUND_HTTP_TIMEOUT_SECONDS', 10.0) or 10.0)
    except (TypeError, ValueError):
        return 10.0


def missing_env(provider_name: str) -> list[str]:
    """Nomes das variáveis que faltam (ou com formato inválido) para o provedor real."""
    if provider_name == 'simulated':
        return []
    requirements = PROVIDER_REQUIREMENTS.get(provider_name)
    if requirements is None:
        return [NOT_IMPLEMENTED.get(provider_name, f"provedor '{provider_name}' não implementado")]
    missing = []
    for name in requirements:
        value = _setting(name)
        check = _FORMAT_CHECKS.get(name)
        if not value or (check is not None and not check.match(value)):
            missing.append(name)
    return missing


def provider_status(provider_name: str) -> dict:
    missing = missing_env(provider_name)
    return {'provider': provider_name, 'ready': not missing, 'missing': missing}


# ─── Comum ───────────────────────────────────────────────────────────────────


def _failure_result(provider: str, failure: ProviderFailure) -> DispatchResult:
    meta = {}
    if failure.http_status:
        meta['http_status'] = failure.http_status
    if failure.provider_code:
        meta['provider_code'] = failure.provider_code
    return DispatchResult(
        ok=False,
        provider=provider,
        status='uncertain' if failure.uncertain else 'failed',
        error=failure.message,
        meta=meta,
        error_kind=failure.kind,
        retry_safe=failure.retry_safe,
        uncertain=failure.uncertain,
    )


def _invalid_input(provider: str, message: str) -> DispatchResult:
    return DispatchResult(ok=False, provider=provider, status='failed', error=message, error_kind='invalid_request')


class _HttpClient:
    provider_name = 'base'
    label = 'Provedor'

    def __init__(self, transport: HttpTransport | None, timeout: float | None):
        self.transport = transport
        self.timeout = timeout if timeout is not None else _http_timeout()

    def _send(self, method: str, url: str, *, headers: dict, body, idempotent: bool):
        """(resposta, None) ou (None, DispatchResult de falha)."""
        transport = self.transport or default_transport()
        try:
            return transport.request(method, url, headers=headers, json_body=body, timeout=self.timeout), None
        except TransportError as exc:
            failure = classify_transport_error(exc, idempotent=idempotent)
            return None, _failure_result(self.provider_name, ProviderFailure(
                kind=failure.kind, message=f'{self.label}: {failure.message}',
                retry_safe=failure.retry_safe, uncertain=failure.uncertain,
            ))

    def _http_failure(self, resp: HttpResponse, *, idempotent: bool, code: str = '') -> DispatchResult:
        kind, retry_safe, uncertain = classify_http_status(resp.status, idempotent=idempotent)
        suffix = f' (código {code})' if code else ''
        return _failure_result(self.provider_name, ProviderFailure(
            kind=kind, message=f'{self.label} respondeu HTTP {resp.status}{suffix}.',
            retry_safe=retry_safe, uncertain=uncertain, http_status=resp.status, provider_code=code,
        ))


def _as_dict(resp: HttpResponse) -> dict:
    data = resp.json()
    return data if isinstance(data, dict) else {}


def _count(value) -> int:
    if isinstance(value, (list, tuple)):
        return len(value)
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


# ─── WhatsApp Cloud API (Meta) ───────────────────────────────────────────────

# código -> (tipo, seguro repetir, mensagem). Tratar pelo código, não pelo status HTTP.
META_ERRORS = {
    131047: ('outside_24h_window', False, 'Fora da janela de 24 horas: só modelo (template) aprovado pode ser enviado.'),
    130429: ('rate_limited', True, 'Limite de envio da Meta atingido; nova tentativa mais tarde.'),
    131056: ('rate_limited', True, 'Muitas mensagens para o mesmo número em pouco tempo.'),
    80007: ('rate_limited', True, 'Limite de uso da conta WhatsApp atingido.'),
    131048: ('rate_limited', False, 'Limite por spam da Meta: pare os envios e revise a qualidade do número.'),
    131049: ('rate_limited', False, 'Limite de marketing para este usuário; aguarde 24 horas antes de tentar.'),
    131016: ('unavailable', True, 'Serviço da Meta indisponível no momento.'),
    190: ('auth', False, 'Token de acesso da Meta inválido ou expirado.'),
    131026: ('invalid_request', False, 'Mensagem não entregável para este número.'),
    133010: ('not_configured', False, 'Número da empresa não registrado na Cloud API.'),
    100: ('invalid_request', False, 'Parâmetro inválido no pedido à Meta.'),
}
# Erro genérico: o envio pode ter ocorrido -> incerto, sem reenvio.
META_UNCERTAIN_CODES = frozenset({131000})


class MetaCloudWhatsAppAdapter(_HttpClient, WhatsAppProviderAdapter):
    provider_name = 'meta_cloud_api'
    label = 'WhatsApp (Meta)'
    enforces_service_window = True

    def __init__(self, *, access_token: str, phone_number_id: str, api_version: str,
                 transport: HttpTransport | None = None, timeout: float | None = None,
                 default_language: str = 'pt_BR'):
        super().__init__(transport, timeout)
        self._token = access_token
        self.phone_number_id = phone_number_id
        self.api_version = api_version
        self.default_language = default_language or 'pt_BR'

    @classmethod
    def from_settings(cls, transport: HttpTransport | None = None) -> MetaCloudWhatsAppAdapter:
        return cls(
            access_token=_setting('WHATSAPP_ACCESS_TOKEN'),
            phone_number_id=_setting('WHATSAPP_PHONE_NUMBER_ID'),
            api_version=_setting('WHATSAPP_CLOUD_API_VERSION'),
            transport=transport,
            default_language=_setting('WHATSAPP_TEMPLATE_LANGUAGE') or 'pt_BR',
        )

    @staticmethod
    def _template_parameters(variables) -> list[dict]:
        if isinstance(variables, dict):
            return [{'type': 'text', 'parameter_name': str(k), 'text': str(v)} for k, v in variables.items()]
        if isinstance(variables, (list, tuple)):
            return [{'type': 'text', 'text': str(v)} for v in variables]
        return []

    def send_message(self, *, phone_e164, text, template_name='', variables=None, language='') -> DispatchResult:
        to = re.sub(r'\D', '', phone_e164 or '')
        if len(to) < 10:
            return _invalid_input(self.provider_name, 'Telefone WhatsApp ausente ou inválido.')
        if template_name:
            template = {'name': template_name, 'language': {'code': language or self.default_language}}
            params = self._template_parameters(variables)
            if params:
                template['components'] = [{'type': 'body', 'parameters': params}]
            body = {'messaging_product': 'whatsapp', 'recipient_type': 'individual', 'to': to,
                    'type': 'template', 'template': template}
        else:
            if not (text or '').strip():
                return _invalid_input(self.provider_name, 'Mensagem vazia.')
            body = {'messaging_product': 'whatsapp', 'recipient_type': 'individual', 'to': to,
                    'type': 'text', 'text': {'preview_url': False, 'body': text[:4096]}}

        url = f'{GRAPH_BASE}/{self.api_version}/{self.phone_number_id}/messages'
        resp, failure = self._send('POST', url, headers={'Authorization': f'Bearer {self._token}'},
                                   body=body, idempotent=False)
        if failure:
            return failure
        data = _as_dict(resp)
        if 200 <= resp.status < 300:
            messages = data.get('messages') if isinstance(data.get('messages'), list) else []
            msg_id = messages[0].get('id', '') if messages and isinstance(messages[0], dict) else ''
            if not msg_id:
                return _failure_result(self.provider_name, ProviderFailure(
                    kind='invalid_response', message='WhatsApp (Meta) aceitou o pedido sem devolver o id da mensagem.',
                    retry_safe=False, uncertain=True, http_status=resp.status,
                ))
            return DispatchResult(
                ok=True, provider=self.provider_name, external_id=str(msg_id)[:120], status='sent',
                meta={'message_status': messages[0].get('message_status', ''), 'template': template_name},
            )

        error = data.get('error') if isinstance(data.get('error'), dict) else {}
        try:
            code = int(error.get('code'))
        except (TypeError, ValueError):
            code = None
        if code in META_ERRORS:
            kind, retry_safe, message = META_ERRORS[code]
            return _failure_result(self.provider_name, ProviderFailure(
                kind=kind, message=f'WhatsApp (Meta): {message} (código {code})',
                retry_safe=retry_safe, uncertain=False, http_status=resp.status, provider_code=str(code),
            ))
        if code is not None and 132000 <= code <= 132999:
            return _failure_result(self.provider_name, ProviderFailure(
                kind='invalid_request', message=f'WhatsApp (Meta): problema no modelo (template) (código {code}).',
                retry_safe=False, uncertain=False, http_status=resp.status, provider_code=str(code),
            ))
        if code in META_UNCERTAIN_CODES:
            return _failure_result(self.provider_name, ProviderFailure(
                kind='server_error', message=f'WhatsApp (Meta): erro genérico; o envio pode ter ocorrido (código {code}).',
                retry_safe=False, uncertain=True, http_status=resp.status, provider_code=str(code),
            ))
        return self._http_failure(resp, idempotent=False, code=str(code) if code is not None else '')


# ─── Voz IA (Retell, com número Twilio importado) ────────────────────────────


class RetellVoiceAdapter(_HttpClient, VoiceProviderAdapter):
    provider_name = 'twilio_retell'
    label = 'Retell'

    def __init__(self, *, api_key: str, from_number: str, agent_id: str = '',
                 transport: HttpTransport | None = None, timeout: float | None = None):
        super().__init__(transport, timeout)
        self._api_key = api_key
        self.from_number = from_number
        self.agent_id = agent_id

    @classmethod
    def from_settings(cls, transport: HttpTransport | None = None) -> RetellVoiceAdapter:
        return cls(
            api_key=_setting('RETELL_API_KEY'),
            from_number=_setting('RETELL_FROM_NUMBER'),
            agent_id=_setting('RETELL_AGENT_ID'),
            transport=transport,
        )

    def start_call(self, *, phone_e164, company_name, contact_name, script_variant='default',
                   idempotency_key='', prospect_id=None) -> DispatchResult:
        if not _E164_RE.match(phone_e164 or ''):
            return _invalid_input(self.provider_name, 'Telefone ausente ou fora do formato E.164.')
        if idempotency_key and not _IDEMPOTENCY_RE.match(idempotency_key):
            return _invalid_input(self.provider_name, 'Chave de idempotência inválida (5 a 255 letras, números, _ ou -).')
        metadata = {'script_variant': script_variant or 'default'}
        if prospect_id is not None:
            metadata = {'prospect_id': str(prospect_id), **metadata}
        body = {
            'from_number': self.from_number,
            'to_number': phone_e164,
            'metadata': metadata,
            'retell_llm_dynamic_variables': {
                'company_name': str(company_name or ''),
                'contact_name': str(contact_name or ''),
            },
        }
        if self.agent_id:
            body['override_agent_id'] = self.agent_id
        if idempotency_key:
            body['idempotency_key'] = idempotency_key
        idempotent = bool(idempotency_key)

        resp, failure = self._send('POST', f'{RETELL_BASE}/v2/create-phone-call',
                                   headers={'Authorization': f'Bearer {self._api_key}'},
                                   body=body, idempotent=idempotent)
        if failure:
            return failure
        if 200 <= resp.status < 300:
            data = _as_dict(resp)
            call_id = str(data.get('call_id') or '')[:120]
            if not call_id:
                return _failure_result(self.provider_name, ProviderFailure(
                    kind='invalid_response', message='Retell aceitou o pedido sem devolver o call_id.',
                    retry_safe=idempotent, uncertain=True, http_status=resp.status,
                ))
            return DispatchResult(ok=True, provider=self.provider_name, external_id=call_id, status='queued',
                                  meta={'call_status': str(data.get('call_status') or '')})
        return self._http_failure(resp, idempotent=idempotent)


# ─── E-mail frio (Smartlead) ─────────────────────────────────────────────────


class SmartleadEmailAdapter(_HttpClient, EmailProviderAdapter):
    provider_name = 'smartlead'
    label = 'Smartlead'
    mode = 'campaign'

    def __init__(self, *, api_key: str, campaign_id: str, transport: HttpTransport | None = None,
                 timeout: float | None = None):
        super().__init__(transport, timeout)
        self._api_key = api_key
        self.campaign_id = campaign_id

    @classmethod
    def from_settings(cls, transport: HttpTransport | None = None) -> SmartleadEmailAdapter:
        return cls(api_key=_setting('SMARTLEAD_API_KEY'), campaign_id=_setting('SMARTLEAD_CAMPAIGN_ID'),
                   transport=transport)

    def _url(self, path: str, **params) -> str:
        # A chave vai na query string (exigência da Smartlead): esta URL NUNCA é registrada.
        return f'{SMARTLEAD_BASE}{path}?{urlencode({"api_key": self._api_key, **params})}'

    def send_email(self, *, to_email, subject, body, step, unsubscribe_url='') -> DispatchResult:
        return _invalid_input(self.provider_name, 'Na Smartlead a sequência roda na campanha; o ERP só inscreve o lead.')

    def enroll_lead(self, *, email, first_name, last_name, company_name, custom_fields=None) -> DispatchResult:
        if not email or '@' not in email:
            return _invalid_input(self.provider_name, 'E-mail do lead ausente ou inválido.')
        lead = {
            'email': email,
            'first_name': first_name or '',
            'last_name': last_name or '',
            'company_name': company_name or '',
        }
        if custom_fields:
            lead['custom_fields'] = {str(k)[:50]: str(v)[:200] for k, v in custom_fields.items()}
        payload = {
            'lead_list': [lead],
            'settings': {
                'ignore_global_block_list': False,
                'ignore_unsubscribe_list': False,
                'ignore_duplicate_leads_in_other_campaign': False,
            },
        }
        # A campanha deduplica por e-mail (already_added_to_campaign): repetir é seguro.
        resp, failure = self._send('POST', self._url(f'/campaigns/{self.campaign_id}/leads'),
                                   headers={}, body=payload, idempotent=True)
        if failure:
            return failure
        if not 200 <= resp.status < 300:
            return self._http_failure(resp, idempotent=True)
        data = _as_dict(resp)
        uploaded = _count(data.get('upload_count'))
        already = _count(data.get('already_added_to_campaign'))
        if uploaded >= 1 or already >= 1:
            return DispatchResult(
                ok=True, provider=self.provider_name, external_id=f'smartlead-campaign-{self.campaign_id}',
                status='queued', meta={'campaign_id': self.campaign_id, 'upload_count': uploaded, 'already_added': already},
            )
        refused = {k: _count(data.get(k)) for k in (
            'block_count', 'unsubscribed_leads', 'invalid_email_count', 'bounce_count', 'duplicate_count',
        )}
        return DispatchResult(
            ok=False, provider=self.provider_name, status='failed',
            error='A Smartlead recusou o lead (bloqueado, descadastrado, inválido ou duplicado em outra campanha).',
            meta=refused, error_kind='invalid_request',
        )

    def stop_lead(self, *, email, reason) -> DispatchResult:
        """Pausa (resposta, agendamento, cadastro) ou descadastra (opt-out) o lead na campanha."""
        resp, failure = self._send('GET', self._url('/leads/', email=email), headers={}, body=None, idempotent=True)
        if failure:
            return failure
        if resp.status == 404:
            return DispatchResult(ok=True, provider=self.provider_name, status='delivered', meta={'lead_not_found': True})
        if not 200 <= resp.status < 300:
            return self._http_failure(resp, idempotent=True)
        data = resp.json()
        if data is None or data == [] or data == {}:
            return DispatchResult(ok=True, provider=self.provider_name, status='delivered', meta={'lead_not_found': True})
        if isinstance(data, list):
            data = data[0] if isinstance(data[0], dict) else {}
        lead_id = str(data.get('id') or '') if isinstance(data, dict) else ''
        if not lead_id.isdigit():
            # Formato inesperado: a parada NÃO pode ser dada como feita (descadastro é LGPD).
            return _failure_result(self.provider_name, ProviderFailure(
                kind='invalid_response', message='Smartlead respondeu num formato inesperado ao buscar o lead; '
                'parada não confirmada.', retry_safe=True, uncertain=True, http_status=resp.status,
            ))
        # Descadastro vale para todas as campanhas; resposta/agendamento só pausam nesta campanha.
        action = 'unsubscribe' if reason == 'opt_out' else 'pause'
        path = f'/leads/{lead_id}/unsubscribe' if action == 'unsubscribe' else (
            f'/campaigns/{self.campaign_id}/leads/{lead_id}/pause'
        )
        resp2, failure2 = self._send('POST', self._url(path), headers={}, body={}, idempotent=True)
        if failure2:
            return failure2
        if not 200 <= resp2.status < 300:
            return self._http_failure(resp2, idempotent=True)
        return DispatchResult(ok=True, provider=self.provider_name, status='delivered',
                              meta={'lead_id': lead_id, 'action': action})
