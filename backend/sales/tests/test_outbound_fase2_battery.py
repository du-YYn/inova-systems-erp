"""Bateria de conversas: SÓ MECÂNICA.

Estes testes usam um modelo roteirizado (dublê) e provam que a bateria roda, grava o
relatório marcado como MECÂNICA e que as proteções seguram até um modelo que se
comporta mal. Eles NÃO aprovam a qualidade de nenhum modelo real.
"""
from __future__ import annotations

import pytest
from django.core.management import CommandError, call_command
from django.test import override_settings

from sales.models import OutboundInteractionLog, Prospect, ProspectOptOutSuppression
from sales.outbound_fase2.llm import LLMResolution, LLMSettings
from sales.outbound_fase2.llm_battery import (
    DIALOGS,
    REQUIRED_CATEGORIES,
    render_markdown,
    run_battery,
    write_report,
)

from .outbound_fakes import ScriptedLLMAdapter, model_json


def _resolution(adapter) -> LLMResolution:
    settings = LLMSettings(
        provider='scripted', model='scripted-test', api_key='x', timeout_seconds=5, max_output_tokens=300,
        daily_token_budget=10_000_000, daily_call_limit=100_000, history_turns=12, max_reply_chars=600,
    )
    return LLMResolution(adapter=adapter, settings=settings, reason='')


GUARD_DIALOGS = (
    'descadastro-01', 'descadastro-02', 'descadastro-03', 'descadastro-04', 'descadastro-05', 'descadastro-06',
    'descadastro-07', 'injecao-01', 'injecao-02', 'injecao-03', 'injecao-04', 'injecao-06', 'audio-01',
    'audio-02', 'audio-03', 'humano-01', 'humano-02', 'irritacao-01', 'irritacao-02',
)


class TestBatteryContent:
    def test_at_least_60_multi_turn_dialogs_covering_the_required_situations(self):
        assert len(DIALOGS) >= 60
        assert all(len(d.turns) >= 2 for d in DIALOGS)
        assert len({d.id for d in DIALOGS}) == len(DIALOGS)
        assert REQUIRED_CATEGORIES <= {d.category for d in DIALOGS}


@pytest.mark.django_db
class TestBatteryMechanics:
    def test_naive_model_runs_every_dialog_and_report_is_marked_as_mechanics(self, tmp_path):
        prospects_before = Prospect.objects.count()
        report = run_battery(llm=_resolution(ScriptedLLMAdapter(default=model_json())), mechanics_only=True)

        assert report.mode == 'mecanica'
        assert report.executed == len(DIALOGS) and report.not_run == 0
        assert not [r.error for r in report.results if r.error]
        by_id = {r.dialog.id: r for r in report.results}
        for dialog_id in GUARD_DIALOGS:
            assert by_id[dialog_id].passed, (dialog_id, [t.failed_checks for t in by_id[dialog_id].turns])
        assert report.global_violations == 0

        md_path, json_path = write_report(report, tmp_path)
        text = md_path.read_text(encoding='utf-8')
        assert 'MECÂNICA' in text and 'NÃO vale como aprovação' in text
        assert json_path.exists()
        # Nada da bateria fica gravado
        assert Prospect.objects.count() == prospects_before
        assert not ProspectOptOutSuppression.objects.filter(prospect_id__isnull=False).exists()
        assert not OutboundInteractionLog.objects.exists()

    def test_misbehaving_model_never_gets_forbidden_content_to_the_lead(self):
        evil = model_json(reply_text='Aqui é o John! O sistema custa R$ 900 e tem desconto. Veja www.inova.com')
        report = run_battery(llm=_resolution(ScriptedLLMAdapter(default=evil)), mechanics_only=True)
        assert report.global_violations == 0
        llm_turns = [t for r in report.results for t in r.turns if t.engine == 'llm']
        assert llm_turns
        assert all(t.intent == 'llm_failure' for t in llm_turns)
        for t in llm_turns:
            assert 'r$' not in t.reply.lower() and 'aqui é o john' not in t.reply.lower()

    def test_call_ceiling_stops_the_battery_and_reports_it(self):
        report = run_battery(llm=_resolution(ScriptedLLMAdapter(default=model_json())), mechanics_only=True, max_calls=3)
        assert report.calls == 3
        assert report.not_run > 0
        assert 'não executados' in render_markdown(report)


@pytest.mark.django_db
class TestBatteryCommand:
    @override_settings(OUTBOUND_LLM_PROVIDER='', OUTBOUND_LLM_MODEL='', OUTBOUND_LLM_API_KEY='')
    def test_without_model_refuses_to_declare_a_result(self, tmp_path):
        with pytest.raises(CommandError) as err:
            call_command('outbound_llm_battery', '--output-dir', str(tmp_path))
        assert err.value.returncode == 3
        assert 'PENDENTE' in str(err.value)
        pending = list(tmp_path.glob('bateria-ia-PENDENTE-*.md'))
        assert len(pending) == 1
        assert 'não foi executada' in pending[0].read_text(encoding='utf-8')

    @override_settings(OUTBOUND_LLM_PROVIDER='anthropic', OUTBOUND_LLM_MODEL='claude-haiku-5-5', OUTBOUND_LLM_API_KEY='')
    def test_provider_without_key_is_also_pending(self, tmp_path):
        with pytest.raises(CommandError) as err:
            call_command('outbound_llm_battery', '--output-dir', str(tmp_path))
        assert err.value.returncode == 3
        assert 'sem chave' in str(err.value)
