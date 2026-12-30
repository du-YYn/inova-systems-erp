"""Transporte HTTP mínimo (biblioteca padrão) com classificação segura de falhas.

O pedido passa por três fases e cada uma diz se o provedor pode ter recebido algo:

- ``connect`` (DNS, TCP, TLS): nada foi enviado. Repetir é seguro.
- ``send``: a conexão caiu enquanto o corpo saía. O provedor pode ter recebido.
- ``read``: o pedido saiu inteiro e a resposta não chegou (tempo esgotado, conexão
  derrubada). O provedor pode ter processado.

Regra de retentativa (ADR-009): só se repete automaticamente o que com certeza não
chegou, ou o que o provedor deduplica (chave de idempotência). O resto vira
"resultado incerto", fica visível no painel e não é reenviado.

Nenhuma mensagem de erro inclui URL, cabeçalhos ou corpo: a Smartlead exige a chave
na query string e as exceções do socket podem citar o endereço.
"""
from __future__ import annotations

import http.client
import json
import ssl
from dataclasses import dataclass, field
from urllib.parse import urlsplit

MAX_RESPONSE_BYTES = 1_000_000

# Tipos de erro mostrados no painel (rótulos em português no frontend).
ERROR_KINDS = frozenset({
    'network', 'timeout', 'auth', 'rate_limited', 'invalid_request', 'server_error',
    'unavailable', 'invalid_response', 'not_configured', 'outside_24h_window',
})


class TransportError(Exception):
    """Falha de transporte. ``phase``: connect | send | read. ``kind``: network | timeout | tls | protocol."""

    def __init__(self, phase: str, kind: str, message: str):
        super().__init__(message)
        self.phase = phase
        self.kind = kind

    @property
    def request_may_have_reached_provider(self) -> bool:
        return self.phase != 'connect'


@dataclass(frozen=True)
class HttpResponse:
    status: int
    body: bytes = b''
    headers: dict = field(default_factory=dict)

    def json(self):
        """Corpo como JSON, ou None se não for JSON válido."""
        try:
            return json.loads(self.body.decode('utf-8') or 'null')
        except (UnicodeDecodeError, ValueError):
            return None


class HttpTransport:
    """Contrato do transporte. Os testes injetam um dublê; produção usa StdlibHttpTransport."""

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict | None = None,
        json_body=None,
        timeout: float = 10.0,
    ) -> HttpResponse:
        raise NotImplementedError


class StdlibHttpTransport(HttpTransport):
    """HTTPS com ``http.client``: sem dependência nova e com as fases separadas."""

    user_agent = 'inova-erp-outbound/1.0'

    def request(self, method, url, *, headers=None, json_body=None, timeout=10.0):
        parts = urlsplit(url)
        if parts.scheme != 'https' or not parts.hostname:
            raise TransportError('connect', 'protocol', 'Somente HTTPS é permitido para provedores externos.')
        path = parts.path or '/'
        if parts.query:
            path = f'{path}?{parts.query}'

        body = None
        request_headers = {'Accept': 'application/json', 'User-Agent': self.user_agent}
        if json_body is not None:
            body = json.dumps(json_body, ensure_ascii=False).encode('utf-8')
            request_headers['Content-Type'] = 'application/json'
        request_headers.update(headers or {})

        conn = http.client.HTTPSConnection(
            parts.hostname, parts.port or 443, timeout=timeout, context=ssl.create_default_context(),
        )
        try:
            try:
                conn.connect()
            except ssl.SSLError:
                raise TransportError('connect', 'tls', 'Falha de TLS ao conectar no provedor.') from None
            except TimeoutError:
                raise TransportError('connect', 'timeout', 'Tempo esgotado ao conectar no provedor.') from None
            except OSError:
                raise TransportError('connect', 'network', 'Não foi possível conectar no provedor.') from None

            try:
                conn.request(method, path, body=body, headers=request_headers)
            except TimeoutError:
                raise TransportError('send', 'timeout', 'Tempo esgotado enviando o pedido ao provedor.') from None
            except OSError:
                raise TransportError('send', 'network', 'Conexão interrompida durante o envio ao provedor.') from None

            try:
                resp = conn.getresponse()
                data = resp.read(MAX_RESPONSE_BYTES)
            except TimeoutError:
                raise TransportError('read', 'timeout', 'Tempo esgotado aguardando a resposta do provedor.') from None
            except (OSError, http.client.HTTPException):
                raise TransportError('read', 'network', 'Conexão interrompida antes da resposta do provedor.') from None

            headers_out = {str(k).lower(): v for k, v in resp.getheaders()}
            return HttpResponse(status=int(resp.status), body=data or b'', headers=headers_out)
        finally:
            try:
                conn.close()
            except OSError:  # pragma: no cover - fechar socket quebrado não muda o resultado
                pass


@dataclass(frozen=True)
class ProviderFailure:
    kind: str
    message: str
    retry_safe: bool
    uncertain: bool
    http_status: int | None = None
    provider_code: str = ''


def classify_transport_error(exc: TransportError, *, idempotent: bool) -> ProviderFailure:
    """Falha de transporte -> decisão de retentativa."""
    kind = 'timeout' if exc.kind == 'timeout' else 'network'
    if not exc.request_may_have_reached_provider:
        return ProviderFailure(kind=kind, message=str(exc), retry_safe=True, uncertain=False)
    return ProviderFailure(kind=kind, message=str(exc), retry_safe=idempotent, uncertain=True)


def classify_http_status(status: int, *, idempotent: bool) -> tuple[str, bool, bool]:
    """Status HTTP de erro -> (tipo, seguro_repetir, incerto).

    429/503/408: o provedor recusou sem processar -> repetir depois é seguro.
    500/502/504: o provedor pode ter processado -> incerto; só repete com idempotência.
    401/403 e demais 4xx: erro de credencial ou de pedido -> não adianta repetir.
    """
    if status in (401, 403):
        return 'auth', False, False
    if status == 429:
        return 'rate_limited', True, False
    if status == 408:
        return 'timeout', True, False
    if status == 503:
        return 'unavailable', True, False
    if status >= 500:
        return 'server_error', idempotent, True
    if 400 <= status < 500:
        return 'invalid_request', False, False
    return 'invalid_response', False, True


_default_transport: HttpTransport | None = None


def default_transport() -> HttpTransport:
    global _default_transport
    if _default_transport is None:
        _default_transport = StdlibHttpTransport()
    return _default_transport
