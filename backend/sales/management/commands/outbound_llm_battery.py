"""Roda a bateria de conversas fora do roteiro contra o modelo de linguagem configurado.

    python manage.py outbound_llm_battery [--output-dir DIR] [--category CAT] [--limit N] [--max-calls N]

Usa OUTBOUND_LLM_PROVIDER / OUTBOUND_LLM_MODEL / OUTBOUND_LLM_API_KEY (independe do
interruptor do painel). Sem modelo configurado, recusa-se a declarar resultado:
grava um relatório PENDENTE e sai com código 3. Cada diálogo roda numa transação
desfeita no fim e nenhuma mensagem é enviada a lead algum. Custa chamadas ao modelo.
"""
from __future__ import annotations

import tempfile
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from sales.outbound_fase2.llm import resolve_llm
from sales.outbound_fase2.llm_battery import (
    DIALOGS,
    FALLBACK_REASONS_PT,
    run_battery,
    write_pending_report,
    write_report,
)
from sales.outbound_fase2.state_machine import get_automation_config


class Command(BaseCommand):
    help = (
        'Roda a bateria de conversas da assistente do WhatsApp contra o modelo de linguagem configurado '
        '(OUTBOUND_LLM_*). Sem chave, informa PENDENTE e não declara resultado.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--output-dir', default='', help='Pasta do relatório (padrão: pasta temporária do sistema).')
        parser.add_argument('--category', action='append', default=[], help='Rodar só esta categoria (pode repetir).')
        parser.add_argument('--limit', type=int, default=0, help='Rodar só os N primeiros diálogos.')
        parser.add_argument('--max-calls', type=int, default=600, help='Teto de chamadas ao modelo nesta bateria.')

    def handle(self, *args, **options):
        output_dir = Path(options['output_dir'] or Path(tempfile.gettempdir()) / 'inova-outbound-llm-battery')
        resolution = resolve_llm(get_automation_config(), require_panel_switch=False)
        if resolution.adapter is None:
            path = write_pending_report(output_dir, reason=resolution.reason)
            raise CommandError(
                'PENDENTE: nenhum modelo de linguagem configurado '
                f'({FALLBACK_REASONS_PT.get(resolution.reason, resolution.reason)}). '
                f'A bateria não foi executada e não há resultado a declarar. Relatório: {path}',
                returncode=3,
            )

        dialogs = DIALOGS
        if options['category']:
            wanted = set(options['category'])
            dialogs = tuple(d for d in dialogs if d.category in wanted)
        if options['limit']:
            dialogs = dialogs[:options['limit']]
        if not dialogs:
            raise CommandError('Nenhum diálogo selecionado.', returncode=2)

        report = run_battery(
            llm=resolution, mechanics_only=False, dialogs=dialogs, max_calls=max(1, options['max_calls']),
        )
        md_path, json_path = write_report(report, output_dir)
        self.stdout.write(
            f'Bateria contra {report.provider}/{report.model}: {len(report.results)} diálogos, '
            f'{report.passed} passaram, {report.failed} reprovados, {report.not_run} não executados; '
            f'{report.calls} chamadas ao modelo.'
        )
        self.stdout.write(f'Relatório: {md_path}\nDados: {json_path}')
        if report.failed or report.not_run:
            raise CommandError('Bateria com diálogos reprovados ou não executados; leia o relatório.', returncode=1)
