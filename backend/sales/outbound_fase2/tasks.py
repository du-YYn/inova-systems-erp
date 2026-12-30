"""Tarefas Celery beat da prospecção outbound (ADR-009).

Agendadas em CELERY_BEAT_SCHEDULE (config/settings.py) e registradas pelo import em
``sales/tasks.py`` (o autodiscover do Celery só procura ``<app>.tasks``).

Cada tarefa: trava ``pg_try_advisory_lock`` (uma rodada por vez; quem não pega a trava
pula) + pré-checagem de interruptores/janela/teto dentro de automation.py. Com a
configuração padrão (tudo desligado), não fazem nada.
"""
from __future__ import annotations

import logging
from datetime import datetime

from celery import shared_task

from .automation import run_email_sequence, run_meeting_reminders, run_safe_retries
from .locks import advisory_lock

logger = logging.getLogger('sales.outbound')

REMINDERS_TASK = 'sales.outbound.send_meeting_reminders'
EMAIL_TASK = 'sales.outbound.process_email_sequence'
RETRIES_TASK = 'sales.outbound.retry_safe_failures'


def _run_locked(name: str, runner) -> dict:
    with advisory_lock(name) as acquired:
        if not acquired:
            logger.info('Tarefa %s ignorada: outra execução está em andamento.', name)
            return {'skipped': 'locked'}
        return runner()


@shared_task(name=REMINDERS_TASK)
def send_meeting_reminders() -> dict:
    """Lembretes anti no-show (véspera e dia)."""
    return _run_locked(REMINDERS_TASK, run_meeting_reminders)


@shared_task(name=EMAIL_TASK)
def process_email_sequence() -> dict:
    """Sequência de e-mail 0/1/4/8 (ou inscrição na campanha) e propagação de paradas."""
    return _run_locked(EMAIL_TASK, run_email_sequence)


@shared_task(name=RETRIES_TASK)
def retry_safe_failures() -> dict:
    """Reenvio de mensagens automáticas cuja falha garantiu que nada chegou ao provedor."""
    return _run_locked(RETRIES_TASK, run_safe_retries)


@shared_task(name='sales.outbound.process_whatsapp_message')
def process_whatsapp_message(receipt_id: int, message: dict, received_at: str) -> dict:
    """Mensagem recebida pelo webhook da Meta (recibo já gravado): avalia e responde fora da
    requisição HTTP. Não tem trava global: o recibo único já impede processar duas vezes."""
    from .webhooks import handle_whatsapp_message  # webhooks importa este módulo

    return handle_whatsapp_message(receipt_id, message, datetime.fromisoformat(received_at))
