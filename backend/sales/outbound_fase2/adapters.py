"""Contratos de provedor (Port & Adapter) para Voz, WhatsApp Cloud API e E-mail Frio.

Em desenvolvimento, testes e staging o provedor padrão é 'simulated' — nenhuma
chamada externa real é feita e nenhum lead é contatado.
"""
from __future__ import annotations

import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass, field


@dataclass(frozen=True)
class DispatchResult:
    ok: bool
    provider: str
    external_id: str = ''
    status: str = 'sent'
    error: str = ''
    meta: dict = field(default_factory=dict)


class VoiceProviderAdapter(ABC):
    provider_name: str = 'base'

    @abstractmethod
    def start_call(self, *, phone_e164: str, company_name: str, contact_name: str, script_variant: str = 'default') -> DispatchResult:
        raise NotImplementedError


class WhatsAppProviderAdapter(ABC):
    provider_name: str = 'base'

    @abstractmethod
    def send_message(self, *, phone_e164: str, text: str, template_name: str = '', variables: dict | None = None) -> DispatchResult:
        raise NotImplementedError


class EmailProviderAdapter(ABC):
    provider_name: str = 'base'

    @abstractmethod
    def send_email(self, *, to_email: str, subject: str, body: str, step: int, unsubscribe_url: str = '') -> DispatchResult:
        raise NotImplementedError


class SimulatedVoiceAdapter(VoiceProviderAdapter):
    provider_name = 'simulated'

    def start_call(self, *, phone_e164: str, company_name: str, contact_name: str, script_variant: str = 'default') -> DispatchResult:
        if not phone_e164:
            return DispatchResult(ok=False, provider=self.provider_name, status='failed', error='Telefone ausente ou inválido.')
        return DispatchResult(
            ok=True,
            provider=self.provider_name,
            external_id=f'sim-call-{uuid.uuid4().hex[:12]}',
            status='queued',
            meta={'phone': phone_e164, 'company': company_name, 'script_variant': script_variant},
        )


class SimulatedWhatsAppAdapter(WhatsAppProviderAdapter):
    provider_name = 'simulated'

    def send_message(self, *, phone_e164: str, text: str, template_name: str = '', variables: dict | None = None) -> DispatchResult:
        if not phone_e164:
            return DispatchResult(ok=False, provider=self.provider_name, status='failed', error='Telefone WhatsApp ausente ou inválido.')
        if not text and not template_name:
            return DispatchResult(ok=False, provider=self.provider_name, status='failed', error='Mensagem e template vazios.')
        return DispatchResult(
            ok=True,
            provider=self.provider_name,
            external_id=f'sim-wamid-{uuid.uuid4().hex[:12]}',
            status='sent',
            meta={'phone': phone_e164, 'template': template_name, 'preview': (text or template_name)[:120]},
        )


class SimulatedEmailAdapter(EmailProviderAdapter):
    provider_name = 'simulated'

    def send_email(self, *, to_email: str, subject: str, body: str, step: int, unsubscribe_url: str = '') -> DispatchResult:
        if not to_email or '@' not in to_email:
            return DispatchResult(ok=False, provider=self.provider_name, status='failed', error='E-mail destinatário inválido.')
        return DispatchResult(
            ok=True,
            provider=self.provider_name,
            external_id=f'sim-mail-{uuid.uuid4().hex[:12]}',
            status='sent',
            meta={'to': to_email, 'subject': subject[:120], 'step': step, 'has_unsubscribe': bool(unsubscribe_url)},
        )


class UnconfiguredProviderAdapter:
    """Falha de forma explícita e visível quando um provedor real foi selecionado sem credenciais."""

    def __init__(self, provider_name: str):
        self.provider_name = provider_name

    def _err(self) -> DispatchResult:
        return DispatchResult(
            ok=False,
            provider=self.provider_name,
            status='failed',
            error=f"Provedor '{self.provider_name}' ainda não está contratado/configurado neste ambiente.",
        )

    def start_call(self, **kwargs) -> DispatchResult:
        return self._err()

    def send_message(self, **kwargs) -> DispatchResult:
        return self._err()

    def send_email(self, **kwargs) -> DispatchResult:
        return self._err()


def get_voice_adapter(provider_name: str) -> VoiceProviderAdapter:
    if provider_name == 'simulated':
        return SimulatedVoiceAdapter()
    return UnconfiguredProviderAdapter(provider_name)  # type: ignore[return-value]


def get_whatsapp_adapter(provider_name: str) -> WhatsAppProviderAdapter:
    if provider_name == 'simulated':
        return SimulatedWhatsAppAdapter()
    return UnconfiguredProviderAdapter(provider_name)  # type: ignore[return-value]


def get_email_adapter(provider_name: str) -> EmailProviderAdapter:
    if provider_name == 'simulated':
        return SimulatedEmailAdapter()
    return UnconfiguredProviderAdapter(provider_name)  # type: ignore[return-value]
