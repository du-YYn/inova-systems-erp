"""Prospecção Outbound Fase 1 — rodada 2: a supressão de opt-out sobrevive à
exclusão e à anonimização.

- ProspectOptOutSuppression: só hash SHA-256 de "<kind>:<valor normalizado>",
  sem FK (sobrevive ao DELETE), upsert idempotente;
- gravação no save() do prospect com opt-out e na anonimização do cliente;
- retirada do opt-out apaga só as linhas do próprio prospect;
- leitura na ingestão, no CSV do discador e nas automações do n8n;
- auditoria do DELETE; anonimização limpa enrichment_data/cnpj/website;
- baixos: máscara do viewer para todo prospect com enrichment, n8n sem
  enrichment_data, opt-out vindo do n8n auditado.
"""
import hashlib
import importlib
import re
from pathlib import Path

import pytest
from django.apps import apps as django_apps
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient

from core.models import AuditLog
from sales.models import Customer, Prospect, ProspectOptOutSuppression

User = get_user_model()

PROSPECTS_URL = '/api/v1/sales/prospects/'
INGEST_URL = f'{PROSPECTS_URL}outbound-ingest/'
CSV_URL = f'{PROSPECTS_URL}discador-csv/'
N8N_NEW = '/api/v1/sales/n8n/new-leads/'
N8N_FOLLOW = '/api/v1/sales/n8n/leads/follow-up/'
N8N_SEARCH = '/api/v1/sales/n8n/leads/search/'
VALID_CNPJ = '11.144.477/0001-67'
VALID_CNPJ_2 = '11.222.333/0001-81'


def _h(kind, value):
    return hashlib.sha256(f'{kind}:{value}'.encode()).hexdigest()


def _user(username, role, sectors=None):
    return User.objects.create_user(
        username=username, email=f'{username}@r2.test',
        password='pass12345', role=role, sectors=sectors or [],
    )


def _client(user):
    c = APIClient()
    c.force_authenticate(user=user)
    return c


@pytest.fixture
def op_user(db):
    return _user('r2_op', 'operator', ['comercial'])


@pytest.fixture
def op_client(op_user):
    return _client(op_user)


@pytest.fixture
def admin_client(db):
    return _client(_user('r2_admin', 'admin'))


@pytest.fixture
def n8n_client(settings, db):
    settings.N8N_API_KEY = 'test-n8n-key-r2'
    User.objects.get_or_create(username='n8n-bot', defaults={
        'email': 'n8n-bot@inovasystems.com.br', 'role': 'operator', 'is_active': True})
    c = APIClient()
    c.credentials(HTTP_X_API_KEY='test-n8n-key-r2')
    return c


def _out(user, **kw):
    data = {'company_name': 'Empresa', 'contact_name': 'Contato', 'source': 'receita_federal',
            'status': 'outbound_base', 'outbound_channel': 'phone', 'created_by': user}
    data.update(kw)
    return Prospect.objects.create(**data)


def _item(**kw):
    base = {'company_name': 'Empresa Teste Ltda', 'cnpj': VALID_CNPJ, 'contact_phone': '(11) 91234-5678',
            'enriched_at': '2026-12-20T10:00:00+00:00'}
    base.update(kw)
    return base


def _ingest(client, items, dry_run=False):
    return client.post(INGEST_URL, {'prospects': items, 'dry_run': dry_run}, format='json')


def _csv_names(resp):
    return [ln.split(',')[2] for ln in resp.content.decode('utf-8').split('\n') if ln][1:]


def _keys(prospect_id=None):
    qs = ProspectOptOutSuppression.objects.all()
    if prospect_id is not None:
        qs = qs.filter(prospect_id=prospect_id)
    return set(qs.values_list('kind', 'value_hash'))


# ─── Model / gravação ────────────────────────────────────────────────────────

@pytest.mark.django_db
class TestSuppressionWrite:
    def test_opt_out_save_writes_hashes_only(self, op_user):
        p = _out(op_user, cnpj=VALID_CNPJ, contact_email='Dono@Empresa.com.br', contact_phone='(11) 91234-5678',
                 status='opt_out', enrichment_data={'contact': {'mobile': '16 98168-0012',
                                                                'email': 'fiscal@contabil.com.br',
                                                                'email_status': 'accounting_discarded'}})
        assert _keys(p.id) == {
            ('cnpj', _h('cnpj', VALID_CNPJ)),
            ('email', _h('email', 'dono@empresa.com.br')),
            ('phone', _h('phone', '11912345678')),
            ('phone', _h('phone', '16981680012')),
        }
        assert set(ProspectOptOutSuppression.objects.values_list('origin', flat=True)) == {'opt_out'}
        dump = str(list(ProspectOptOutSuppression.objects.values()))
        for plain in ('dono@', 'empresa.com.br', '91234', '11144477', 'contabil'):
            assert plain not in dump

    def test_idempotent_upsert(self, op_user):
        p = _out(op_user, cnpj=VALID_CNPJ, opt_out_requested=True)
        p.segment = 'X'
        p.save()
        p.save(update_fields=['segment'])
        assert ProspectOptOutSuppression.objects.count() == 1

    def test_no_rows_without_opt_out(self, op_user):
        _out(op_user, cnpj=VALID_CNPJ, contact_email='a@b.com.br')
        assert ProspectOptOutSuppression.objects.count() == 0

    def test_n8n_status_opt_out_writes_and_audits(self, n8n_client, op_user):
        p = Prospect.objects.create(company_name='Inbound', contact_name='X', contact_phone='(11) 97777-0000',
                                    source='website', status='qualifying', created_by=op_user)
        r = n8n_client.patch(f'/api/v1/sales/n8n/leads/{p.id}/update/', {'status': 'opt_out'}, format='json')
        assert r.status_code == 200, r.data
        assert ('phone', _h('phone', '11977770000')) in _keys(p.id)
        log = AuditLog.objects.get(action='prospect_opt_out_set', resource_id=str(p.id))
        assert log.username_snapshot == 'n8n-bot'
        assert 'enrichment_data' not in r.data


# ─── Exclusão ────────────────────────────────────────────────────────────────

@pytest.mark.django_db
class TestDeleteKeepsSuppression:
    def test_deleted_opted_out_lead_is_not_recreated(self, admin_client, op_client, op_user):
        p = _out(op_user, cnpj=VALID_CNPJ, status='opt_out')
        assert admin_client.delete(f'{PROSPECTS_URL}{p.id}/').status_code == 204
        assert not Prospect.objects.filter(pk=p.pk).exists()
        assert _keys(p.id)  # sem FK: sobrevive
        r = _ingest(op_client, [_item()])
        assert r.data['created'] == 0 and r.data['skipped_opt_out'] == 1
        assert r.data['items'][0]['matched_by'] == 'cnpj'
        assert Prospect.objects.count() == 0

    def test_deleted_by_phone_still_blocks_ingest_and_csv(self, admin_client, op_client, op_user):
        p = _out(op_user, contact_phone='(11) 91234-5678', opt_out_requested=True)
        admin_client.delete(f'{PROSPECTS_URL}{p.id}/')
        r = _ingest(op_client, [_item(cnpj=VALID_CNPJ_2, contact_phone='+55 11 91234-5678')])
        assert r.data['skipped_opt_out'] == 1
        assert r.data['items'][0]['matched_by'] == 'phone'
        _out(op_user, company_name='Mesmo Tel', contact_phone='11912345678')
        _out(op_user, company_name='Livre', contact_phone='(11) 95555-0000')
        assert _csv_names(op_client.get(CSV_URL)) == ['Livre']

    def test_delete_is_audited(self, admin_client, op_user):
        p1 = _out(op_user, status='opt_out')
        p2 = _out(op_user, company_name='Normal')
        admin_client.delete(f'{PROSPECTS_URL}{p1.id}/')
        admin_client.delete(f'{PROSPECTS_URL}{p2.id}/')
        log1 = AuditLog.objects.get(action='prospect_deleted', resource_id=str(p1.id))
        log2 = AuditLog.objects.get(action='prospect_deleted', resource_id=str(p2.id))
        assert log1.old_value['opt_out_requested'] is True
        assert log2.old_value['opt_out_requested'] is False

    def test_delete_permission_unchanged(self, op_user):
        p = _out(op_user)
        viewer = _client(_user('r2_viewer_del', 'viewer'))
        assert viewer.delete(f'{PROSPECTS_URL}{p.id}/').status_code == 403
        assert Prospect.objects.filter(pk=p.pk).exists()


# ─── Retirada ────────────────────────────────────────────────────────────────

@pytest.mark.django_db
class TestRevocation:
    def test_revoke_deletes_only_own_rows(self, op_user, op_client):
        mgr = _client(_user('r2_mgr', 'manager', ['comercial']))
        a = _out(op_user, company_name='A', contact_email='dono@x.com.br', opt_out_requested=True)
        b = _out(op_user, company_name='B', contact_email='dono@x.com.br', opt_out_requested=True)
        r = mgr.patch(f'{PROSPECTS_URL}{a.id}/', {'opt_out_requested': False}, format='json')
        assert r.status_code == 200, r.data
        assert _keys(a.id) == set()
        assert _keys(b.id) == {('email', _h('email', 'dono@x.com.br'))}
        r = _ingest(op_client, [_item(cnpj='', contact_email='dono@x.com.br', contact_phone='')])
        assert r.data['skipped_opt_out'] == 1

    def test_revoked_lead_can_be_updated_again(self, op_user, op_client):
        p = _out(op_user, cnpj=VALID_CNPJ, opt_out_requested=True, segment='')
        mgr = _client(_user('r2_mgr2', 'manager', ['comercial']))
        mgr.patch(f'{PROSPECTS_URL}{p.id}/', {'opt_out_requested': False}, format='json')
        assert ProspectOptOutSuppression.objects.count() == 0
        r = _ingest(op_client, [_item(segment='Seg')])
        assert r.data['updated'] == 1, r.data

    def test_revoke_keeps_anonymize_rows(self, op_user):
        p = _out(op_user, cnpj=VALID_CNPJ, opt_out_requested=True)
        ProspectOptOutSuppression.objects.create(kind='cnpj', value_hash=_h('cnpj', VALID_CNPJ),
                                                 prospect_id=p.id, origin='anonymize')
        p.opt_out_requested = False
        p.save()
        assert list(ProspectOptOutSuppression.objects.values_list('origin', flat=True)) == ['anonymize']


# ─── Anonimização ────────────────────────────────────────────────────────────

@pytest.mark.django_db
class TestAnonymize:
    def test_anonymize_clears_new_fields_and_suppresses(self, admin_client, op_client, op_user):
        cust = Customer.objects.create(company_name='Cliente', document=VALID_CNPJ_2,
                                       email='cliente@x.com.br', created_by=op_user)
        p = _out(op_user, customer=cust, cnpj=VALID_CNPJ, website='https://x.com.br',
                 contact_email='lead@x.com.br', contact_phone='(11) 91234-5678',
                 enrichment_data={'contact': {'mobile': '(16) 98168-0012'}})
        r = admin_client.post(f'/api/v1/sales/customers/{cust.id}/anonymize/', {'confirm': 'ANONIMIZAR'},
                              format='json')
        assert r.status_code == 200, r.data
        p.refresh_from_db()
        assert p.enrichment_data == {} and p.cnpj == '' and p.website == ''
        rows = set(ProspectOptOutSuppression.objects.filter(origin='anonymize').values_list('kind', 'value_hash'))
        assert ('cnpj', _h('cnpj', VALID_CNPJ)) in rows
        assert ('phone', _h('phone', '16981680012')) in rows
        assert ('email', _h('email', 'lead@x.com.br')) in rows
        assert ('cnpj', _h('cnpj', VALID_CNPJ_2)) in rows      # documento do cliente
        assert ('email', _h('email', 'cliente@x.com.br')) in rows
        # a próxima ingestão não recria o lead nem o cliente
        r = _ingest(op_client, [_item(), _item(cnpj=VALID_CNPJ_2, contact_phone='')])
        assert r.data['created'] == 0 and r.data['skipped_opt_out'] == 2, r.data


# ─── n8n ─────────────────────────────────────────────────────────────────────

@pytest.mark.django_db
class TestN8NSuppression:
    def test_new_leads_skip_suppressed_identifier(self, n8n_client, admin_client, op_user):
        gone = _out(op_user, contact_phone='(11) 91234-5678', status='opt_out')
        admin_client.delete(f'{PROSPECTS_URL}{gone.id}/')
        Prospect.objects.create(company_name='Mesmo Tel', contact_name='X', contact_phone='11912345678',
                                source='website', status='new', created_by=op_user)
        keep = Prospect.objects.create(company_name='Livre', contact_name='X', contact_phone='11955550000',
                                       source='website', status='new', created_by=op_user)
        r = n8n_client.get(N8N_NEW)
        assert [lead['id'] for lead in r.data['leads']] == [keep.id]
        assert all('enrichment_data' not in lead for lead in r.data['leads'])

    def test_new_leads_cursor_ignores_filtered_rows(self, n8n_client, op_user, settings):
        from sales import n8n_views
        settings.N8N_API_KEY = 'test-n8n-key-r2'
        _out(op_user, source='website', contact_email='x@y.com.br', status='opt_out')
        for i in range(3):
            Prospect.objects.create(company_name=f'L{i}', contact_name='X', contact_email='x@y.com.br' if i == 0 else '',
                                    source='website', status='new', created_by=op_user)
        old = n8n_views.NewLeadsView.PAGE_SIZE
        n8n_views.NewLeadsView.PAGE_SIZE = 2
        try:
            r = n8n_client.get(N8N_NEW)
        finally:
            n8n_views.NewLeadsView.PAGE_SIZE = old
        assert [lead['company_name'] for lead in r.data['leads']] == ['L1']
        assert 'next_cursor' in r.data

    def test_follow_up_skips_suppressed(self, n8n_client, op_user):
        _out(op_user, contact_email='saiu@x.com.br', status='opt_out')
        Prospect.objects.create(company_name='Mesmo Email', contact_name='X', contact_email='SAIU@x.com.br',
                                source='website', status='no_show', created_by=op_user)
        keep = Prospect.objects.create(company_name='Livre', contact_name='X', source='website',
                                       status='no_show', created_by=op_user)
        r = n8n_client.get(N8N_FOLLOW)
        assert [lead['id'] for lead in r.data['leads']] == [keep.id]
        assert all('enrichment_data' not in lead for lead in r.data['leads'])

    def test_search_has_no_enrichment(self, n8n_client, op_user):
        _out(op_user, contact_phone='+5516981680012', enrichment_data={'contact': {'email': 'a@b.com'}})
        r = n8n_client.get(N8N_SEARCH, {'phone': '16981680012'})
        assert r.data['count'] == 1
        assert 'enrichment_data' not in r.data['leads'][0]


# ─── Viewer ──────────────────────────────────────────────────────────────────

@pytest.mark.django_db
class TestViewerMaskAnyEnrichment:
    def test_inbound_with_enrichment_is_masked(self, op_user, op_client):
        p = _out(op_user, contact_email='dono@empresa.com.br', contact_phone='+5516981680012',
                 enrichment_data={'contact': {'mobile': '(16) 98168-0012'}})
        op_client.patch(f'{PROSPECTS_URL}{p.id}/', {'source': 'website', 'status': 'qualifying'}, format='json')
        p.refresh_from_db()
        assert p.is_outbound is False
        viewer = _client(_user('r2_viewer', 'viewer'))
        r = viewer.get(f'{PROSPECTS_URL}{p.id}/')
        assert '*' in r.data['contact_email'] and '*' in r.data['enrichment_data']['contact']['mobile']
        row = viewer.get(PROSPECTS_URL).data['results'][0]
        assert row['id'] == p.id and '*' in row['contact_email'] and '*' in row['contact_phone']

    def test_inbound_without_enrichment_unchanged(self, op_user):
        p = Prospect.objects.create(company_name='Inbound', contact_name='X', contact_email='lead@site.com',
                                    contact_phone='(11) 98888-7777', source='website', created_by=op_user)
        viewer = _client(_user('r2_viewer2', 'viewer'))
        assert viewer.get(f'{PROSPECTS_URL}{p.id}/').data['contact_email'] == 'lead@site.com'
        assert viewer.get(PROSPECTS_URL).data['results'][0]['contact_phone'] == '(11) 98888-7777'


# ─── Backfill 0040 ───────────────────────────────────────────────────────────

@pytest.mark.django_db
class TestBackfill0040:
    def test_backfill_from_existing_opt_outs(self, op_user):
        p = _out(op_user, cnpj=VALID_CNPJ, contact_email='a@b.com.br')
        other = _out(op_user, cnpj=VALID_CNPJ_2)
        # opt-out gravado sem passar pelo save() (como os registros anteriores à 0040)
        Prospect.objects.filter(pk=p.pk).update(status='opt_out', opt_out_requested=True)
        assert ProspectOptOutSuppression.objects.count() == 0
        mig = importlib.import_module('sales.migrations.0040_prospect_opt_out_suppression')
        mig.backfill_suppressions(django_apps, None)
        mig.backfill_suppressions(django_apps, None)  # idempotente
        rows = set(ProspectOptOutSuppression.objects.values_list('kind', 'value_hash', 'prospect_id', 'origin'))
        assert rows == {
            ('cnpj', _h('cnpj', VALID_CNPJ), p.id, 'backfill'),
            ('email', _h('email', 'a@b.com.br'), p.id, 'backfill'),
        }
        assert not ProspectOptOutSuppression.objects.filter(prospect_id=other.id).exists()


# ─── Rodada 3 ────────────────────────────────────────────────────────────────

N8N_EMAIL = '/api/v1/sales/n8n/send-email/'


@pytest.mark.django_db
class TestSendEmailRespectsOptOut:
    def _send(self, client, to):
        return client.post(N8N_EMAIL, {'to': to, 'subject': 'Oi', 'body': '<p>x</p>'}, format='json')

    def test_suppressed_email_after_delete_is_409(self, n8n_client, admin_client, op_user, mailoutbox):
        p = _out(op_user, contact_email='saiu@x.com.br', status='opt_out')
        admin_client.delete(f'{PROSPECTS_URL}{p.id}/')
        r = self._send(n8n_client, ' SAIU@x.com.br ')
        assert r.status_code == 409
        assert 'saiu' not in str(r.data).lower()
        assert len(mailoutbox) == 0
        assert AuditLog.objects.filter(action='email_blocked_opt_out').count() == 1

    @pytest.mark.parametrize('kw', [
        {'status': 'opt_out', 'contact_email': 'lgpd@x.com.br'},
        {'opt_out_requested': True, 'status': 'follow_up', 'contact_email': 'LGPD@x.com.br'},
        {'status': 'opt_out', 'enrichment_data': {'contact': {'email': 'lgpd@x.com.br',
                                                             'email_status': 'domain_company'}}},
    ])
    def test_active_opt_out_is_409(self, n8n_client, op_user, mailoutbox, kw):
        # opt-out gravado sem save() (sem linha de supressão): cai no 2º filtro
        p = _out(op_user)
        Prospect.objects.filter(pk=p.pk).update(**kw)
        r = self._send(n8n_client, 'lgpd@x.com.br')
        assert r.status_code == 409
        assert len(mailoutbox) == 0

    def test_discarded_enrichment_email_does_not_block(self, n8n_client, op_user, mailoutbox):
        p = _out(op_user)
        Prospect.objects.filter(pk=p.pk).update(status='opt_out', enrichment_data={
            'contact': {'email': 'fiscal@contabil.com.br', 'email_status': 'accounting_discarded'}})
        assert self._send(n8n_client, 'fiscal@contabil.com.br').status_code == 200
        assert len(mailoutbox) == 1

    def test_normal_email_is_sent(self, n8n_client, op_user, mailoutbox):
        _out(op_user, contact_email='saiu@x.com.br', status='opt_out')
        r = self._send(n8n_client, 'cliente@normal.com.br')
        assert r.status_code == 200
        assert len(mailoutbox) == 1
        assert not AuditLog.objects.filter(action='email_blocked_opt_out').exists()

    def test_one_suppressed_among_many_blocks(self, n8n_client, op_user, mailoutbox):
        _out(op_user, contact_email='saiu@x.com.br', status='opt_out')
        r = self._send(n8n_client, 'ok@a.com.br, saiu@x.com.br')
        assert r.status_code == 409
        assert len(mailoutbox) == 0


class TestMigration0040Hygiene:
    def test_backfill_does_not_import_domain_module(self):
        src = (Path(__file__).resolve().parents[1] / 'migrations' / '0040_prospect_opt_out_suppression.py').read_text()
        imports = [ln.strip() for ln in src.splitlines() if re.match(r'^\s*(from|import)\s', ln)]
        assert imports, src[:200]
        assert not [ln for ln in imports if 'sales' in ln], imports

    @pytest.mark.parametrize('kind,raw', [
        ('cnpj', '11144477000167'), ('cnpj', '12abc34501de35'),
        ('email', ' Dono@Empresa.com.br '), ('phone', '+55 (16) 98168-0012'), ('phone', '016 3626-4212'),
    ])
    def test_frozen_normalization_matches_runtime(self, kind, raw):
        from sales import outbound
        mig = importlib.import_module('sales.migrations.0040_prospect_opt_out_suppression')
        args = {'cnpj': (raw, [], []), 'email': ('', [raw], []), 'phone': ('', [], [raw])}[kind]
        assert mig._identity_keys(*args) == outbound.identity_keys(*args)


@pytest.mark.django_db
class TestSuppressionQueryUsesKind:
    def test_hits_filter_by_kind_and_hash(self, op_user):
        from sales import outbound
        # mesmo hash gravado com outro kind não pode casar
        ProspectOptOutSuppression.objects.create(kind='phone', value_hash=_h('email', 'a@b.com'),
                                                 prospect_id=1, origin='opt_out')
        assert outbound.suppression_hits({('email', 'a@b.com')}) == {}
        ProspectOptOutSuppression.objects.create(kind='email', value_hash=_h('email', 'a@b.com'),
                                                 prospect_id=2, origin='opt_out')
        assert outbound.suppression_hits({('email', 'a@b.com')}) == {('email', 'a@b.com'): 2}


# ─── Rodada 4 ────────────────────────────────────────────────────────────────

class TestOldMobileNinthDigit:
    @pytest.mark.parametrize('raw,expected', [
        ('(16) 8168-0012', '16981680012'),     # celular antigo: ganha o 9
        ('(16) 98168-0012', '16981680012'),
        ('+55 16 6168-0012', '16961680012'),
        ('5516 7168 0012', '16971680012'),
        ('(16) 9168-0012', '16991680012'),
        ('(16) 3626-4212', '1636264212'),      # fixo (2–5) não muda
        ('(11) 2345-6789', '1123456789'),
        ('(11) 5555-0000', '1155550000'),
    ])
    def test_normalize(self, raw, expected):
        from sales import outbound
        assert outbound.normalize_phone(raw) == expected

    def test_e164(self):
        from sales import outbound
        assert outbound.phone_e164('(16) 8168-0012') == '+5516981680012'

    def test_frozen_copy_in_0040_matches(self):
        from sales import outbound
        mig = importlib.import_module('sales.migrations.0040_prospect_opt_out_suppression')
        for raw in ('(16) 8168-0012', '(16) 98168-0012', '(16) 3626-4212', '+55 16 6168-0012'):
            assert mig._normalize_phone(raw) == outbound.normalize_phone(raw)


@pytest.mark.django_db
class TestOldMobileMatching:
    def test_opt_out_index_matches_both_spellings(self, op_client, op_user):
        _out(op_user, contact_phone='(16) 8168-0012', status='opt_out')
        r = _ingest(op_client, [_item(contact_phone='(16) 98168-0012')])
        assert r.data['skipped_opt_out'] == 1 and r.data['items'][0]['matched_by'] == 'phone'

    def test_suppression_matches_both_spellings(self, op_client, admin_client, op_user):
        p = _out(op_user, contact_phone='(16) 98168-0012', status='opt_out')
        admin_client.delete(f'{PROSPECTS_URL}{p.id}/')
        r = _ingest(op_client, [_item(contact_phone='16 8168-0012')])
        assert r.data['skipped_opt_out'] == 1

    def test_ingest_and_csv_use_ninth_digit(self, op_client, op_user):
        r = _ingest(op_client, [_item(contact_phone='(16) 8168-0012', outbound_channel='phone')])
        assert Prospect.objects.get(pk=r.data['items'][0]['prospect_id']).contact_phone == '+5516981680012'
        _out(op_user, company_name='Legado', contact_phone='(17) 9777-8899')
        _out(op_user, company_name='Fixo', contact_phone='(16) 3626-4212')
        lines = [ln for ln in op_client.get(CSV_URL).content.decode('utf-8').split('\n') if ln][1:]
        phones = {ln.split(',')[2]: ln.split(',')[1] for ln in lines}
        assert phones['Empresa Teste Ltda'] == '+5516981680012'
        assert phones['Legado'] == '+5517997778899'
        assert phones['Fixo'] == '+551636264212'

    def test_csv_dedupes_both_spellings(self, op_client, op_user):
        _out(op_user, company_name='Primeira', contact_phone='(16) 8168-0012')
        _out(op_user, company_name='Segunda', contact_phone='(16) 98168-0012')
        assert _csv_names(op_client.get(CSV_URL)) == ['Primeira']

    def test_n8n_new_leads_skip_suppressed_old_spelling(self, n8n_client, admin_client, op_user):
        gone = _out(op_user, contact_phone='(16) 98168-0012', status='opt_out')
        admin_client.delete(f'{PROSPECTS_URL}{gone.id}/')
        Prospect.objects.create(company_name='Antigo', contact_name='X', contact_phone='1681680012',
                                source='website', status='new', created_by=op_user)
        assert n8n_client.get(N8N_NEW).data['leads'] == []


@pytest.mark.django_db
class TestSendEmailAddressParsing:
    def _send(self, client, to):
        return client.post(N8N_EMAIL, {'to': to, 'subject': 'Oi', 'body': '<p>x</p>'}, format='json')

    @pytest.fixture
    def opted(self, op_user):
        return _out(op_user, contact_email='saiu@x.com.br', status='opt_out')

    @pytest.mark.parametrize('to', [
        'Fulano <SAIU@X.com.br>',
        '"Silva, Fulano" <saiu@x.com.br>',
        'ok@a.com.br, Fulano <saiu@x.com.br>',
        'ok@a.com.br; Saiu <Saiu@x.com.br>',
    ])
    def test_display_names_and_lists_are_blocked(self, n8n_client, opted, mailoutbox, to):
        r = self._send(n8n_client, to)
        assert r.status_code == 409
        assert len(mailoutbox) == 0

    @pytest.mark.parametrize('to', ['<<<', 'Fulano <>', 'sem-arroba', 'a@b.com, ,,'])
    def test_unparseable_is_blocked(self, n8n_client, db, mailoutbox, to):
        r = self._send(n8n_client, to)
        assert r.status_code == 409
        assert len(mailoutbox) == 0

    def test_display_name_normal_is_sent(self, n8n_client, opted, mailoutbox):
        r = self._send(n8n_client, 'Cliente Bom <cliente@normal.com.br>; Outro <outro@normal.com.br>')
        assert r.status_code == 200
        assert len(mailoutbox) == 1
