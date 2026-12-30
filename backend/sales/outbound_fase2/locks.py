"""Trava de concorrência das tarefas agendadas.

PostgreSQL: ``pg_try_advisory_lock`` na sessão (não bloqueia; quem não pega a trava pula
a rodada). Se o processo morrer, o PostgreSQL solta a trava ao encerrar a sessão.
Outros bancos (dev): ``cache.add`` com validade, como reserva.
"""
from __future__ import annotations

import hashlib
from contextlib import contextmanager

from django.core.cache import cache
from django.db import connection


def lock_key(name: str) -> int:
    """Chave bigint estável a partir do nome da tarefa."""
    return int.from_bytes(hashlib.sha256(name.encode('utf-8')).digest()[:8], 'big', signed=True)


@contextmanager
def advisory_lock(name: str, *, ttl_seconds: int = 1800):
    """Entrega True se esta execução obteve a trava; False se outra já está rodando."""
    if connection.vendor == 'postgresql':
        key = lock_key(name)
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_try_advisory_lock(%s)', [key])
            acquired = bool(cursor.fetchone()[0])
        try:
            yield acquired
        finally:
            if acquired:
                with connection.cursor() as cursor:
                    cursor.execute('SELECT pg_advisory_unlock(%s)', [key])
        return

    cache_key = f'outbound-lock:{name}'
    acquired = bool(cache.add(cache_key, '1', timeout=ttl_seconds))
    try:
        yield acquired
    finally:
        if acquired:
            cache.delete(cache_key)
