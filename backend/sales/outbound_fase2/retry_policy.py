"""Política de retentativa segura (ADR-009).

Só se repete automaticamente:
- mensagem automática (resposta da IA e lembretes), nunca envio manual do operador;
- quando a falha garante que nada chegou ao provedor (conexão recusada, 429, 503) ou o
  provedor deduplica (chave de idempotência);
- no máximo 3 tentativas, com espera de 5 e 30 minutos.
Resultado incerto (tempo esgotado depois do envio) nunca é reenviado: fica visível.
"""
from __future__ import annotations

from datetime import datetime, timedelta

MAX_AUTOMATED_ATTEMPTS = 3
RETRY_BACKOFF_MINUTES = {1: 5, 2: 30}
AUTO_RETRY_PURPOSES = frozenset({'ai_reply', 'reminder_d1', 'reminder_d0'})

# Status que contam como "já tratado" para a mesma chave lógica (dedupe).
SENT_OR_UNKNOWN = ('queued', 'sent', 'delivered', 'read', 'uncertain')
HANDLED_STATUSES = (*SENT_OR_UNKNOWN, 'failed')

# Bloqueios passageiros: a próxima rodada pode tentar de novo.
TRANSIENT_BLOCKS = frozenset({
    'global_kill_switch_off', 'voice_kill_switch_off', 'whatsapp_kill_switch_off', 'email_kill_switch_off',
    'outside_operational_window', 'voice_daily_cap_reached', 'whatsapp_daily_cap_reached',
    'email_daily_cap_reached',
})
# Bloqueio persistente (ex.: janela de 24h fechada sem modelo aprovado) não se repete
# a cada rodada: espera este intervalo antes de registrar de novo.
PERSISTENT_BLOCK_QUIET_HOURS = 2


def next_retry_time(attempt: int, ts: datetime, *, retry_safe: bool, purpose: str) -> datetime | None:
    if not retry_safe or purpose not in AUTO_RETRY_PURPOSES or attempt >= MAX_AUTOMATED_ATTEMPTS:
        return None
    minutes = RETRY_BACKOFF_MINUTES.get(attempt)
    return ts + timedelta(minutes=minutes) if minutes else None
