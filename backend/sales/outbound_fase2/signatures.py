"""Verificação de assinatura dos webhooks (Meta WhatsApp, Retell e Standard Webhooks/Smartlead).

Todas as funções devolvem False quando falta segredo, cabeçalho ou quando o formato
não confere: quem chama recusa a requisição. Comparação sempre em tempo constante.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import re
import time
from collections.abc import Mapping

DEFAULT_TOLERANCE_SECONDS = 300  # 5 minutos (Retell documenta; Standard Webhooks deixa a critério)

_RETELL_RE = re.compile(r'^v=(\d{10,16}),d=([0-9a-fA-F]{64})$')


def verify_meta_signature(raw_body: bytes, header_value: str | None, app_secret: str) -> bool:
    """X-Hub-Signature-256 = 'sha256=' + HMAC-SHA256(corpo bruto, App Secret) em hexadecimal."""
    if not app_secret or not header_value:
        return False
    header_value = header_value.strip()
    if not header_value.startswith('sha256=') or len(header_value) != len('sha256=') + 64:
        return False
    expected = 'sha256=' + hmac.new(app_secret.encode('utf-8'), raw_body, hashlib.sha256).hexdigest()
    # Em bytes: cabeçalho com texto não ASCII não pode levantar TypeError (erro 500).
    return hmac.compare_digest(header_value.lower().encode('utf-8'), expected.encode('ascii'))


def verify_retell_signature(
    raw_body: bytes,
    header_value: str | None,
    api_key: str,
    *,
    now: float | None = None,
    tolerance_seconds: int = DEFAULT_TOLERANCE_SECONDS,
) -> bool:
    """X-Retell-Signature = 'v={timestamp_ms},d={hex}', HMAC-SHA256(corpo bruto + timestamp, API key).

    Rejeita timestamp fora da tolerância (passado ou futuro) contra repetição.
    """
    if not api_key or not header_value:
        return False
    match = _RETELL_RE.match(header_value.strip())
    if not match:
        return False
    ts_raw, digest = match.group(1), match.group(2).lower()
    now_ms = int((time.time() if now is None else now) * 1000)
    if abs(now_ms - int(ts_raw)) > tolerance_seconds * 1000:
        return False
    expected = hmac.new(api_key.encode('utf-8'), raw_body + ts_raw.encode('ascii'), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, digest)


def _standard_webhooks_key(secret: str) -> bytes | None:
    raw = secret.removeprefix('whsec_')
    try:
        key = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError):
        return None
    return key or None


def verify_standard_webhook(
    raw_body: bytes,
    headers: Mapping,
    secret: str,
    *,
    now: float | None = None,
    tolerance_seconds: int = DEFAULT_TOLERANCE_SECONDS,
) -> bool:
    """Standard Webhooks: assinatura = base64(HMAC-SHA256(chave, f'{id}.{timestamp}.{corpo}')).

    Chave = parte do segredo depois de 'whsec_', decodificada de base64. O cabeçalho
    webhook-signature traz uma lista separada por espaço de 'v1,<base64>' (várias
    durante a rotação de segredo): basta uma conferir.
    """
    if not secret:
        return False
    msg_id = (headers.get('webhook-id') or '').strip()
    timestamp = (headers.get('webhook-timestamp') or '').strip()
    signature_header = (headers.get('webhook-signature') or '').strip()
    if not (msg_id and timestamp and signature_header) or not timestamp.isdigit():
        return False
    current = time.time() if now is None else now
    if abs(int(current) - int(timestamp)) > tolerance_seconds:
        return False
    key = _standard_webhooks_key(secret)
    if key is None:
        return False
    signed = f'{msg_id}.{timestamp}.'.encode() + raw_body
    expected = base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode('ascii')
    for candidate in signature_header.split():
        version, _, value = candidate.partition(',')
        if version == 'v1' and value and hmac.compare_digest(value.encode('utf-8'), expected.encode('ascii')):
            return True
    return False
