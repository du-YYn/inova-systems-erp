"""Contratos de provedor (Port & Adapter) para Voz, WhatsApp Cloud API e E-mail Frio.

O provedor padrão é 'simulated': nenhuma chamada externa e nenhum lead contatado.
Um provedor real (providers.py) só é montado se estiver selecionado no painel E com
as variáveis de ambiente presentes; senão o adaptador 'não configurado' falha de forma
visível, citando o NOME das variáveis que faltam (nunca valores).
"""
from __future__ import annotations

import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass, field

CAMPAIGN_EMAIL_PROVIDERS = frozenset({'smartlead', 'instantly'})


@dataclass(frozen=True)
class DispatchResult:
    ok: bool
    provider: str
    external_id: str = ''
    status: str = 'sent'
    error: str = ''
    meta: dict = field(default_factory=dict)
    # Classificação da falha (ADR-009): tipo, se repetir é seguro e se o provedor
    # pode ter recebido (incerto => nunca reenviar automaticamente sem idempotência).
    error_kind: str = ''
    retry_safe: bool = False
    uncertain: bool = False


class VoiceProviderAdapter(ABC):
    provider_name: str = 'base'

    @abstractmethod
    def start_call(
        self,
        *,
        phone_e164: str,
        company_name: str,
        contact_name: str,
        script_variant: str = 'default',
        idempotency_key: str = '',
        prospect_id: int | None = None,
    ) -> DispatchResult:
        raise NotImplementedError


class WhatsAppProviderAdapter(ABC):
    provider_name: str = 'base'
    # A Meta só aceita texto livre até 24h depois da última mensagem do lead.
    enforces_service_window: bool = False

    @abstractmethod
    def send_message(
        self,
        *,
        phone_e164: str,
        text: str,
        template_name: str = '',
        variables: dict | list | None = None,
        language: str = '',
    ) -> DispatchResult:
        raise NotImplementedError


class EmailProviderAdapter(ABC):
    provider_name: str = 'base'
    # per_step: o ERP envia cada passo 0/1/4/8. campaign: a sequência roda no provedor
    # (Smartlead); o ERP inscreve o lead e propaga paradas.
    mode: str = 'per_step'

    @abstractmethod
    def send_email(self, *, to_email: str, subject: str, body: str, step: int, unsubscribe_url: str = '') -> DispatchResult:
        raise NotImplementedError

    def enroll_lead(self, *, email: str, first_name: str, last_name: str, company_name: str,
                    custom_fields: dict | None = None) -> DispatchResult:
        return DispatchResult(ok=False, provider=self.provider_name, status='failed',
                              error='Este provedor não trabalha com campanha.', error_kind='invalid_request')

    def stop_lead(self, *, email: str, reason: str) -> DispatchResult:
        return DispatchResult(ok=True, provider=self.provider_name, status='delivered', meta={'noop': True})


class SimulatedVoiceAdapter(VoiceProviderAdapter):
    provider_name = 'simulated'

    def start_call(self, *, phone_e164, company_name, contact_name, script_variant='default',
                   idempotency_key='', prospect_id=None) -> DispatchResult:
        if not phone_e164:
            return DispatchResult(ok=False, provider=self.provider_name, status='failed',
                                  error='Telefone ausente ou inválido.', error_kind='invalid_request')
        return DispatchResult(
            ok=True,
            provider=self.provider_name,
            external_id=f'sim-call-{uuid.uuid4().hex[:12]}',
            status='queued',
            meta={'phone': phone_e164, 'company': company_name, 'script_variant': script_variant},
        )


class SimulatedWhatsAppAdapter(WhatsAppProviderAdapter):
    provider_name = 'simulated'

    def send_message(self, *, phone_e164, text, template_name='', variables=None, language='') -> DispatchResult:
        if not phone_e164:
            return DispatchResult(ok=False, provider=self.provider_name, status='failed',
                                  error='Telefone WhatsApp ausente ou inválido.', error_kind='invalid_request')
        if not text and not template_name:
            return DispatchResult(ok=False, provider=self.provider_name, status='failed',
                                  error='Mensagem e template vazios.', error_kind='invalid_request')
        return DispatchResult(
            ok=True,
            provider=self.provider_name,
            external_id=f'sim-wamid-{uuid.uuid4().hex[:12]}',
            status='sent',
            meta={'phone': phone_e164, 'template': template_name, 'preview': (text or template_name)[:120]},
        )


class SimulatedEmailAdapter(EmailProviderAdapter):
    provider_name = 'simulated'

    def send_email(self, *, to_email, subject, body, step, unsubscribe_url='') -> DispatchResult:
        if not to_email or '@' not in to_email:
            return DispatchResult(ok=False, provider=self.provider_name, status='failed',
                                  error='E-mail destinatário inválido.', error_kind='invalid_request')
        return DispatchResult(
            ok=True,
            provider=self.provider_name,
            external_id=f'sim-mail-{uuid.uuid4().hex[:12]}',
            status='sent',
            meta={'to': to_email, 'subject': subject[:120], 'step': step, 'has_unsubscribe': bool(unsubscribe_url)},
        )


class UnconfiguredProviderAdapter:
    """Falha de forma explícita e visível quando um provedor real foi selecionado sem configuração."""

    enforces_service_window = False

    def __init__(self, provider_name: str, missing: list[str] | None = None):
        self.provider_name = provider_name
        self.missing = list(missing or [])
        self.mode = 'campaign' if provider_name in CAMPAIGN_EMAIL_PROVIDERS else 'per_step'

    def _err(self) -> DispatchResult:
        detail = f": faltam {', '.join(self.missing)}" if self.missing else ''
        return DispatchResult(
            ok=False,
            provider=self.provider_name,
            status='failed',
            error=f"Provedor '{self.provider_name}' sem configuração neste ambiente{detail}.",
            error_kind='not_configured',
        )

    def start_call(self, **kwargs) -> DispatchResult:
        return self._err()

    def send_message(self, **kwargs) -> DispatchResult:
        return self._err()

    def send_email(self, **kwargs) -> DispatchResult:
        return self._err()

    def enroll_lead(self, **kwargs) -> DispatchResult:
        return self._err()

    def stop_lead(self, **kwargs) -> DispatchResult:
        return self._err()


def get_voice_adapter(provider_name: str) -> VoiceProviderAdapter:
    if provider_name == 'simulated':
        return SimulatedVoiceAdapter()
    from .providers import RetellVoiceAdapter, missing_env  # import tardio: providers importa este módulo
    missing = missing_env(provider_name)
    if provider_name == 'twilio_retell' and not missing:
        return RetellVoiceAdapter.from_settings()
    return UnconfiguredProviderAdapter(provider_name, missing)  # type: ignore[return-value]


def get_whatsapp_adapter(provider_name: str) -> WhatsAppProviderAdapter:
    if provider_name == 'simulated':
        return SimulatedWhatsAppAdapter()
    from .providers import MetaCloudWhatsAppAdapter, missing_env
    missing = missing_env(provider_name)
    if provider_name == 'meta_cloud_api' and not missing:
        return MetaCloudWhatsAppAdapter.from_settings()
    return UnconfiguredProviderAdapter(provider_name, missing)  # type: ignore[return-value]


def get_email_adapter(provider_name: str) -> EmailProviderAdapter:
    if provider_name == 'simulated':
        return SimulatedEmailAdapter()
    from .providers import SmartleadEmailAdapter, missing_env
    missing = missing_env(provider_name)
    if provider_name == 'smartlead' and not missing:
        return SmartleadEmailAdapter.from_settings()
    return UnconfiguredProviderAdapter(provider_name, missing)  # type: ignore[return-value]
