"""Automação agendada: envio com janela de 24h, deduplicação, retentativa segura,
lembretes, sequência de e-mail (por passo e campanha Smartlead), tarefas e trava.

Transporte HTTP sempre simulado (sem rede). Nenhum lead real é contatado.
"""
from __future__ import annotations

import threading
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import override_settings

from sales.models import OutboundCadence, OutboundInteractionLog, Prospect
from sales.outbound_fase2 import transport as transport_module
from sales.outbound_fase2.adapters import DispatchResult, SimulatedEmailAdapter
from sales.outbound_fase2.ai_qualifier import evaluate_inbound_message
from sales.outbound_fase2.automation import (
    run_email_sequence,
    run_meeting_reminders,
    run_safe_retries,
    send_automated_whatsapp,
)
from sales.outbound_fase2.email_sequence import claim_email_step, enroll_email_sequence, process_due_email_steps
from sales.outbound_fase2.locks import advisory_lock
from sales.outbound_fase2.scheduler import confirm_offered_slot, offer_meeting_slots, send_due_reminders
from sales.outbound_fase2.state_machine import (
    dispatch_whatsapp_message,
    get_automation_config,
    get_or_create_cadence,
    record_whatsapp_opt_in,
    trigger_universal_opt_out,
)
from sales.outbound_fase2.tasks import process_email_sequence, retry_safe_failures, send_meeting_reminders
from sales.outbound_fase2.transport import TransportError

from .outbound_fakes import FakeTransport, json_response

User = get_user_model()
BRT = ZoneInfo('America/Sao_Paulo')
WED_11H = datetime(2027, 1, 6, 11, 0, tzinfo=BRT)

META_ENV = dict(
    WHATSAPP_CLOUD_API_VERSION='v26.0', WHATSAPP_PHONE_NUMBER_ID='1234567890',
    WHATSAPP_ACCESS_TOKEN='EAAG-falso', WHATSAPP_WEBHOOK_SECRET='app-secret', WHATSAPP_WEBHOOK_VERIFY_TOKEN='verify',
)
SMARTLEAD_ENV = dict(
    SMARTLEAD_API_KEY='sl-falsa', SMARTLEAD_CAMPAIGN_ID='777',
    SMARTLEAD_WEBHOOK_SECRET='whsec_MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=',
)


def _owner():
    u, _ = User.objects.get_or_create(
        username='f2_auto_owner', defaults={'email': 'f2_auto@inova.local', 'role': 'admin', 'sectors': ['comercial']},
    )
    return u


def _lead(phone='+5516991230000', email='lead@empresa-teste.com.br') -> Prospect:
    return Prospect.objects.create(
        company_name='Empresa Teste Ltda', contact_name='Paula Souza', contact_email=email, contact_phone=phone,
        source='receita_federal', status='outbound_prospecting', segment='Indústria', city='Franca', state='SP',
        created_by=_owner(),
    )


def _enable(**overrides):
    cfg = get_automation_config()
    cfg.global_enabled = True
    cfg.voice_enabled = True
    cfg.whatsapp_enabled = True
    cfg.email_enabled = True
    for k, v in overrides.items():
        setattr(cfg, k, v)
    cfg.save()
    return cfg


@pytest.fixture
def fake_transport(monkeypatch):
    fake = FakeTransport()
    monkeypatch.setattr(transport_module, '_default_transport', fake)
    return fake


@pytest.fixture
def meta_env(settings):
    for key, value in META_ENV.items():
        setattr(settings, key, value)


@pytest.fixture
def smartlead_env(settings):
    for key, value in SMARTLEAD_ENV.items():
        setattr(settings, key, value)


def _meta_ok(wamid='wamid.OK'):
    return json_response(200, {'messages': [{'id': wamid, 'message_status': 'accepted'}]})


def _opted_in_lead_with_open_window(now=WED_11H):
    p = _lead()
    record_whatsapp_opt_in(p, channel='landing_page', proof='Checkbox LP #1')
    cad = get_or_create_cadence(p)
    cad.whatsapp_last_inbound_at = now - timedelta(hours=1)
    cad.save()
    return p


# ─── Envio WhatsApp (Meta) ───────────────────────────────────────────────────


@pytest.mark.django_db
@pytest.mark.usefixtures('meta_env')
class TestWhatsAppDispatchWithMeta:
    def test_free_text_outside_24h_window_is_blocked_before_calling_meta(self, fake_transport):
        p = _lead()
        record_whatsapp_opt_in(p, channel='landing_page', proof='Checkbox LP #1')
        _enable(whatsapp_provider='meta_cloud_api')
        res, log = dispatch_whatsapp_message(p, 'Oi!', now=WED_11H)
        assert res.ok is False and res.error == 'whatsapp_24h_window_closed'
        assert log.status == 'blocked' and log.outcome == 'whatsapp_24h_window_closed'
        assert fake_transport.calls == []

    def test_free_text_inside_window_is_sent(self, fake_transport):
        p = _opted_in_lead_with_open_window()
        _enable(whatsapp_provider='meta_cloud_api')
        fake_transport.queue(_meta_ok('wamid.123'))
        res, log = dispatch_whatsapp_message(p, 'Oi!', now=WED_11H)
        assert res.ok and log.external_id == 'wamid.123' and log.status == 'sent'

    def test_template_is_allowed_outside_window(self, fake_transport):
        p = _lead()
        record_whatsapp_opt_in(p, channel='landing_page', proof='Checkbox LP #1')
        _enable(whatsapp_provider='meta_cloud_api')
        fake_transport.queue(_meta_ok())
        res, _ = dispatch_whatsapp_message(p, '', template_name='abordagem_inicial',
                                           template_variables={'nome': 'Paula'}, now=WED_11H)
        assert res.ok
        assert fake_transport.calls[0]['json']['type'] == 'template'

    def test_timeout_after_send_is_uncertain_not_retried_and_keeps_meeting_state(self, fake_transport):
        p = _opted_in_lead_with_open_window()
        _enable(whatsapp_provider='meta_cloud_api')
        offer_meeting_slots(p, now=WED_11H)
        confirm_offered_slot(p, 1, now=WED_11H)
        fake_transport.queue(TransportError('read', 'timeout', 'Tempo esgotado aguardando a resposta do provedor.'))
        res, log = dispatch_whatsapp_message(p, 'Lembrete', purpose='reminder_d1', dedupe_key='k1', now=WED_11H)
        assert res.uncertain is True
        assert (log.status, log.error_kind, log.next_retry_at) == ('uncertain', 'timeout', None)
        assert get_or_create_cadence(p).state == 'meeting_scheduled'

    def test_connect_failure_of_automated_message_schedules_safe_retry(self, fake_transport):
        p = _opted_in_lead_with_open_window()
        _enable(whatsapp_provider='meta_cloud_api')
        fake_transport.queue(TransportError('connect', 'network', 'Não foi possível conectar no provedor.'))
        _, log = dispatch_whatsapp_message(p, 'Resposta', purpose='ai_reply', dedupe_key='ai_reply:wamid.in1', now=WED_11H)
        assert log.status == 'failed' and log.attempt == 1
        assert log.next_retry_at == WED_11H + timedelta(minutes=5)
        assert log.payload_summary['text'] == 'Resposta'

    def test_manual_send_is_never_auto_retried(self, fake_transport):
        p = _opted_in_lead_with_open_window()
        _enable(whatsapp_provider='meta_cloud_api')
        fake_transport.queue(TransportError('connect', 'network', 'Não foi possível conectar no provedor.'))
        _, log = dispatch_whatsapp_message(p, 'Mensagem do operador', now=WED_11H)
        assert log.status == 'failed' and log.next_retry_at is None

    @override_settings(WHATSAPP_ACCESS_TOKEN='')
    def test_selected_real_provider_without_env_fails_visibly(self, fake_transport):
        p = _opted_in_lead_with_open_window()
        _enable(whatsapp_provider='meta_cloud_api')
        res, log = dispatch_whatsapp_message(p, 'Oi', now=WED_11H)
        assert res.ok is False
        assert log.outcome == 'provider_not_configured' and log.error_kind == 'not_configured'
        assert 'WHATSAPP_ACCESS_TOKEN' in log.error_message
        assert fake_transport.calls == []


@pytest.mark.django_db
class TestAutomatedSendDedupe:
    def test_same_logical_message_is_sent_only_once(self):
        p = _opted_in_lead_with_open_window()
        _enable()
        res1, log1 = send_automated_whatsapp(p, purpose='ai_reply', dedupe_key='ai_reply:X', text='Oi', now=WED_11H)
        res2, log2 = send_automated_whatsapp(p, purpose='ai_reply', dedupe_key='ai_reply:X', text='Oi', now=WED_11H)
        assert res1.ok and log1 is not None
        assert res2 is None and log2 is None
        assert OutboundInteractionLog.objects.filter(dedupe_key='ai_reply:X', direction='outbound').count() == 1

    def test_transient_block_does_not_prevent_a_later_attempt(self):
        p = _opted_in_lead_with_open_window()
        _enable()
        night = WED_11H.replace(hour=21)
        res1, log1 = send_automated_whatsapp(p, purpose='reminder_d1', dedupe_key='rem:1', text='Oi', now=night)
        assert res1.ok is False and log1.outcome == 'outside_operational_window'
        res2, _ = send_automated_whatsapp(p, purpose='reminder_d1', dedupe_key='rem:1', text='Oi', now=WED_11H)
        assert res2.ok is True


# ─── Lembretes ───────────────────────────────────────────────────────────────


def _scheduled_lead(now=WED_11H):
    p = _lead()
    record_whatsapp_opt_in(p, channel='landing_page', proof='Checkbox LP #1')
    offer_meeting_slots(p, now=now)
    confirm_offered_slot(p, 2, now=now)  # quinta 07/01 15:00
    p.refresh_from_db()
    return p


@pytest.mark.django_db
@pytest.mark.usefixtures('meta_env')
class TestRemindersWithServiceWindow:
    def test_closed_window_uses_approved_template_with_variables(self, fake_transport):
        p = _scheduled_lead()
        _enable(whatsapp_provider='meta_cloud_api', whatsapp_script_config={'reminder_d1_template': 'lembrete_vespera'})
        fake_transport.queue(_meta_ok('wamid.REM'))
        t_d1 = WED_11H.replace(hour=15)  # 24h antes
        assert send_due_reminders(p, now=t_d1) == ['reminder_d1']
        body = fake_transport.calls[0]['json']
        assert body['type'] == 'template' and body['template']['name'] == 'lembrete_vespera'
        names = [prm['parameter_name'] for prm in body['template']['components'][0]['parameters']]
        assert names == ['nome', 'data_hora']

    def test_closed_window_without_template_is_blocked_once_and_not_spammed(self, fake_transport):
        p = _scheduled_lead()
        _enable(whatsapp_provider='meta_cloud_api')
        t_d1 = WED_11H.replace(hour=15)
        assert send_due_reminders(p, now=t_d1) == []
        assert send_due_reminders(p, now=t_d1 + timedelta(minutes=15)) == []
        blocked = OutboundInteractionLog.objects.filter(outcome='whatsapp_24h_window_closed')
        assert blocked.count() == 1
        assert fake_transport.calls == []


# ─── E-mail ──────────────────────────────────────────────────────────────────


class _FailingEmail(SimulatedEmailAdapter):
    def __init__(self, *, retry_safe: bool, uncertain: bool):
        self._retry_safe, self._uncertain = retry_safe, uncertain

    def send_email(self, **kwargs):
        return DispatchResult(ok=False, provider='simulated', status='uncertain' if self._uncertain else 'failed',
                              error='falha simulada', error_kind='timeout' if self._uncertain else 'network',
                              retry_safe=self._retry_safe, uncertain=self._uncertain)


@pytest.mark.django_db
class TestEmailRetriesAndClaims:
    def test_retry_safe_failure_backs_off_and_is_visible(self, monkeypatch):
        p = _lead()
        _enable()
        enroll_email_sequence(p, now=WED_11H)
        monkeypatch.setattr('sales.outbound_fase2.email_sequence.get_email_adapter',
                            lambda name: _FailingEmail(retry_safe=True, uncertain=False))
        stats = process_due_email_steps(now=WED_11H)
        cad = OutboundCadence.objects.get(prospect=p)
        assert stats['failed'] == 1
        assert cad.email_attempts == 1 and cad.email_step == 0
        assert cad.email_next_send_at == WED_11H + timedelta(minutes=15)
        log = OutboundInteractionLog.objects.get(channel='email', status='failed')
        assert log.next_retry_at == WED_11H + timedelta(minutes=15)

    def test_uncertain_failure_holds_the_step_and_never_resends(self, monkeypatch):
        p = _lead()
        _enable()
        enroll_email_sequence(p, now=WED_11H)
        monkeypatch.setattr('sales.outbound_fase2.email_sequence.get_email_adapter',
                            lambda name: _FailingEmail(retry_safe=False, uncertain=True))
        process_due_email_steps(now=WED_11H)
        cad = OutboundCadence.objects.get(prospect=p)
        assert cad.email_next_send_at is None and cad.email_stopped_reason == ''
        assert 'incerto' in cad.last_error.lower()
        assert OutboundInteractionLog.objects.filter(channel='email', status='uncertain').count() == 1
        assert process_due_email_steps(now=WED_11H + timedelta(hours=1))['processed'] == 0

    def test_reminder_claim_lets_only_one_caller_send(self):
        from sales.outbound_fase2.scheduler import claim_reminder

        p = _scheduled_lead()
        cad = get_or_create_cadence(p)
        assert claim_reminder(cad.pk, 'reminder_d1', WED_11H) is True
        assert claim_reminder(cad.pk, 'reminder_d1', WED_11H) is False
        assert claim_reminder(cad.pk, 'reminder_d0', WED_11H) is True

    def test_claim_refuses_a_step_already_taken_by_another_worker(self):
        p = _lead()
        enroll_email_sequence(p, now=WED_11H)
        cad = OutboundCadence.objects.get(prospect=p)
        stale = OutboundCadence.objects.get(prospect=p)
        assert claim_email_step(cad) is True
        assert claim_email_step(stale) is False


@pytest.mark.django_db
@pytest.mark.usefixtures('smartlead_env')
class TestSmartleadCampaignMode:
    def test_enrollment_goes_to_the_campaign_and_stops_erp_side_sending(self, fake_transport):
        p = _lead()
        _enable(email_provider='smartlead')
        enroll_email_sequence(p, now=WED_11H)
        fake_transport.queue(json_response(200, {'ok': True, 'upload_count': 1}))
        stats = run_email_sequence(now=WED_11H)
        cad = OutboundCadence.objects.get(prospect=p)
        assert stats['enrolled'] == 1
        assert cad.email_enrolled_at == WED_11H and cad.email_next_send_at is None
        assert cad.email_provider_ref == '777'
        assert OutboundInteractionLog.objects.filter(outcome='email_enrolled').exists()

    @pytest.mark.parametrize('trigger,path', [
        ('whatsapp_reply', '/campaigns/777/leads/555/pause'),
        ('opt_out', '/leads/555/unsubscribe'),  # descadastro vale para todas as campanhas
    ])
    def test_erp_side_stop_is_propagated_to_smartlead(self, fake_transport, trigger, path):
        p = _lead()
        _enable(email_provider='smartlead')
        enroll_email_sequence(p, now=WED_11H)
        fake_transport.queue(json_response(200, {'ok': True, 'upload_count': 1}))
        run_email_sequence(now=WED_11H)

        if trigger == 'whatsapp_reply':
            evaluate_inbound_message(p, text='Oi, pode falar', now=WED_11H)
        else:
            trigger_universal_opt_out(p, channel='whatsapp', reason='teste', now=WED_11H)
        cad = OutboundCadence.objects.get(prospect=p)
        assert cad.email_stopped_reason in ('replied', 'opt_out')

        fake_transport.queue(json_response(200, {'id': 555}))
        fake_transport.queue(json_response(200, {'ok': True}))
        stats = run_email_sequence(now=WED_11H + timedelta(minutes=15))
        cad.refresh_from_db()
        assert stats['stops_synced'] == 1
        assert cad.email_provider_stop_synced_at is not None
        assert fake_transport.calls[-1]['url'].split('?')[0].endswith(path)

    def test_opt_out_after_an_already_synced_pause_is_still_propagated(self, fake_transport):
        p = _lead()
        _enable(email_provider='smartlead')
        enroll_email_sequence(p, now=WED_11H)
        fake_transport.queue(json_response(200, {'ok': True, 'upload_count': 1}))
        run_email_sequence(now=WED_11H)
        evaluate_inbound_message(p, text='Oi, pode falar', now=WED_11H)  # resposta -> pausa
        fake_transport.queue(json_response(200, {'id': 555}))
        fake_transport.queue(json_response(200, {'ok': True}))
        run_email_sequence(now=WED_11H + timedelta(minutes=15))
        assert OutboundCadence.objects.get(prospect=p).email_provider_stop_synced_at is not None

        trigger_universal_opt_out(p, channel='whatsapp', reason='pediu para parar', now=WED_11H + timedelta(minutes=20))
        assert OutboundCadence.objects.get(prospect=p).email_provider_stop_synced_at is None

        fake_transport.queue(json_response(200, {'id': 555}))
        fake_transport.queue(json_response(200, {'ok': True}))
        stats = run_email_sequence(now=WED_11H + timedelta(minutes=30))
        assert stats['stops_synced'] == 1
        assert fake_transport.calls[-1]['url'].split('?')[0].endswith('/leads/555/unsubscribe')


# ─── Retentativas seguras ────────────────────────────────────────────────────


@pytest.mark.django_db
@pytest.mark.usefixtures('meta_env')
class TestSafeRetries:
    def _failed_ai_reply(self, fake_transport, p):
        _enable(whatsapp_provider='meta_cloud_api')
        fake_transport.queue(TransportError('connect', 'network', 'Não foi possível conectar no provedor.'))
        _, log = send_automated_whatsapp(p, purpose='ai_reply', dedupe_key='ai_reply:wamid.IN', text='Resposta', now=WED_11H)
        return log

    def test_retry_resends_the_same_text_with_next_attempt(self, fake_transport):
        p = _opted_in_lead_with_open_window()
        failed = self._failed_ai_reply(fake_transport, p)
        fake_transport.queue(_meta_ok('wamid.RETRY'))
        stats = run_safe_retries(now=failed.next_retry_at)
        failed.refresh_from_db()
        retry = OutboundInteractionLog.objects.get(external_id='wamid.RETRY')
        assert stats['resent'] == 1
        assert failed.next_retry_at is None
        assert retry.attempt == 2 and retry.dedupe_key == 'ai_reply:wamid.IN'
        assert fake_transport.calls[-1]['json']['text']['body'] == 'Resposta'

    def test_retry_is_cancelled_when_a_newer_message_arrived(self, fake_transport):
        p = _opted_in_lead_with_open_window()
        failed = self._failed_ai_reply(fake_transport, p)
        cad = get_or_create_cadence(p)
        cad.whatsapp_last_inbound_at = WED_11H + timedelta(minutes=2)
        cad.save()
        stats = run_safe_retries(now=failed.next_retry_at)
        assert stats['cancelled'] == 1 and stats['resent'] == 0
        assert len(fake_transport.calls) == 1

    def test_uncertain_results_are_never_retried(self, fake_transport):
        p = _opted_in_lead_with_open_window()
        _enable(whatsapp_provider='meta_cloud_api')
        fake_transport.queue(TransportError('read', 'timeout', 'Tempo esgotado aguardando a resposta do provedor.'))
        send_automated_whatsapp(p, purpose='ai_reply', dedupe_key='ai_reply:U', text='Resposta', now=WED_11H)
        assert run_safe_retries(now=WED_11H + timedelta(hours=1))['resent'] == 0
        assert len(fake_transport.calls) == 1

    def test_third_failed_attempt_stops_retrying(self, fake_transport):
        p = _opted_in_lead_with_open_window()
        failed = self._failed_ai_reply(fake_transport, p)
        fake_transport.queue(TransportError('connect', 'network', 'x'))
        run_safe_retries(now=failed.next_retry_at)
        second = OutboundInteractionLog.objects.get(dedupe_key='ai_reply:wamid.IN', attempt=2)
        assert second.next_retry_at == failed.next_retry_at + timedelta(minutes=30)
        fake_transport.queue(TransportError('connect', 'network', 'x'))
        run_safe_retries(now=second.next_retry_at)
        third = OutboundInteractionLog.objects.get(dedupe_key='ai_reply:wamid.IN', attempt=3)
        assert third.status == 'failed' and third.next_retry_at is None

    def test_kill_switch_off_keeps_retry_pending(self, fake_transport):
        p = _opted_in_lead_with_open_window()
        failed = self._failed_ai_reply(fake_transport, p)
        cfg = get_automation_config()
        cfg.global_enabled = False
        cfg.save()
        stats = run_safe_retries(now=failed.next_retry_at)
        failed.refresh_from_db()
        assert stats['skipped'] == 'global_kill_switch_off'
        assert failed.next_retry_at is not None


# ─── Tarefas Celery e trava ──────────────────────────────────────────────────


@pytest.mark.django_db
class TestCeleryTasksAndLock:
    def test_tasks_do_nothing_with_default_switches_off(self):
        _lead()
        before = OutboundInteractionLog.objects.count()
        assert send_meeting_reminders()['skipped'] == 'global_kill_switch_off'
        assert process_email_sequence()['sending']['skipped'] == 'global_kill_switch_off'
        assert retry_safe_failures()['skipped'] == 'global_kill_switch_off'
        assert OutboundInteractionLog.objects.count() == before

    def test_publishing_does_not_contact_loaded_outbound_batch(self):
        """Publicar a Fase 2 não inicia contato com o lote já carregado.

        200 empresas no funil outbound, sem cadência ativada. Com a configuração
        padrão (interruptores desligados, provedores simulados), as tarefas
        agendadas não criam cadência, não registram envio e não alteram o lote.
        """
        owner = _owner()
        Prospect.objects.bulk_create([
            Prospect(
                company_name=f'Lote carregado {i:03d}',
                contact_name='Contato',
                contact_email=f'lote{i:03d}@empresa-teste.com.br',
                contact_phone=f'+5516991{i:06d}',
                source='receita_federal',
                status='outbound_base',
                created_by=owner,
            )
            for i in range(200)
        ])
        cfg = get_automation_config()
        assert cfg.global_enabled is False
        assert cfg.voice_enabled is False
        assert cfg.whatsapp_enabled is False
        assert cfg.email_enabled is False
        assert cfg.ai_llm_enabled is False
        assert cfg.whatsapp_require_opt_in is True
        assert cfg.voice_provider == 'simulated'
        assert cfg.whatsapp_provider == 'simulated'
        assert cfg.email_provider == 'simulated'

        batch = Prospect.objects.filter(company_name__startswith='Lote carregado ')
        assert batch.count() == 200
        before_logs = OutboundInteractionLog.objects.count()
        before_cadences = OutboundCadence.objects.count()
        statuses = list(batch.order_by('id').values_list('id', 'status'))

        assert send_meeting_reminders()['skipped'] == 'global_kill_switch_off'
        email = process_email_sequence()
        assert email['sending']['skipped'] == 'global_kill_switch_off'
        assert email['enrolled'] == 0
        assert email['sent'] == 0
        assert retry_safe_failures()['skipped'] == 'global_kill_switch_off'

        assert OutboundInteractionLog.objects.count() == before_logs
        assert OutboundCadence.objects.count() == before_cadences
        assert OutboundCadence.objects.filter(prospect__in=batch).count() == 0
        assert list(batch.order_by('id').values_list('id', 'status')) == statuses

    def test_channel_switch_and_window_are_respected(self):
        _enable(whatsapp_enabled=False)
        assert run_meeting_reminders(now=WED_11H)['skipped'] == 'whatsapp_kill_switch_off'
        _enable()
        assert run_meeting_reminders(now=WED_11H.replace(hour=22))['skipped'] == 'outside_operational_window'

    @pytest.mark.django_db(transaction=True)
    def test_second_worker_skips_while_the_lock_is_held(self):
        holding = threading.Event()
        release = threading.Event()

        def hold():
            try:
                with advisory_lock('sales.outbound.send_meeting_reminders') as acquired:
                    assert acquired
                    holding.set()
                    release.wait(10)
            finally:
                connection.close()

        worker = threading.Thread(target=hold)
        worker.start()
        try:
            assert holding.wait(10)
            assert send_meeting_reminders() == {'skipped': 'locked'}
        finally:
            release.set()
            worker.join(10)
        with advisory_lock('sales.outbound.send_meeting_reminders') as acquired:
            assert acquired is True

    def test_beat_schedule_registers_the_three_tasks(self):
        import sales.tasks  # noqa: F401 - registra as tarefas no app
        from config.celery import app

        names = {entry['task'] for entry in settings.CELERY_BEAT_SCHEDULE.values()}
        for task in ('sales.outbound.send_meeting_reminders', 'sales.outbound.process_email_sequence',
                     'sales.outbound.retry_safe_failures'):
            assert task in names
            assert task in app.tasks
