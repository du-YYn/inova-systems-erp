"""Prospecção Outbound Fase 1 — rodada 1 de correções (revisões de segurança e código).

A  retirar opt-out só admin/manager + auditoria das transições
B  CSV respeita opt-out de OUTROS registros (telefone/e-mail)
C  backfill dos opt-out existentes (migration 0039)
D  viewer vê PII do outbound mascarada; inbound igual a hoje
E  teto de 4 MB no corpo da ingestão (413) e listas cortadas
F  contact_email ≤ 254; DatabaseError de um item vira erro do item
G  índice de opt-out leve (enrichment não-objeto não quebra)
H  listagem sem enrichment_data
I  telefone gravado em E.164
J  skipped_existing (ja_e_cliente / lead_inbound)
K  n8n não automatiza outbound nem quem tem opt-out
L  auditoria com ids, controle fora do texto, lock_timeout, taxas no settings, ordem do CSV
N  CORS expõe Content-Disposition
"""
import importlib
from datetime import timedelta

import pytest
from django.apps import apps as django_apps
from django.conf import settings as dj_settings
from django.contrib.auth import get_user_model
from django.db import DataError, migrations
from django.utils import timezone
from rest_framework.test import APIClient

from core.models import AuditLog
from sales import outbound
from sales.models import Customer, Prospect

User = get_user_model()

PROSPECTS_URL = '/api/v1/sales/prospects/'
INGEST_URL = f'{PROSPECTS_URL}outbound-ingest/'
CSV_URL = f'{PROSPECTS_URL}discador-csv/'
VALID_CNPJ = '11.144.477/0001-67'
VALID_CNPJ_2 = '11.222.333/0001-81'


def _user(username, role, sectors=None):
    return User.objects.create_user(
        username=username, email=f'{username}@r1.test',
        password='pass12345', role=role, sectors=sectors or [],
    )


def _client(user):
    c = APIClient()
    c.force_authenticate(user=user)
    return c


@pytest.fixture
def op_user(db):
    return _user('r1_op', 'operator', ['comercial'])


@pytest.fixture
def op_client(op_user):
    return _client(op_user)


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
    lines = [ln for ln in resp.content.decode('utf-8').split('\n') if ln][1:]
    return [ln.split(',')[2] for ln in lines]


# ─── A ───────────────────────────────────────────────────────────────────────

@pytest.mark.django_db
class TestOptOutRevocation:
    def test_operator_cannot_revoke(self, op_client, op_user):
        p = _out(op_user, opt_out_requested=True)
        r = op_client.patch(f'{PROSPECTS_URL}{p.id}/', {'opt_out_requested': False}, format='json')
        assert r.status_code == 400
        assert 'Só administradores e gerentes podem retirar o opt-out.' in str(r.data['opt_out_requested'])
        p.refresh_from_db()
        assert p.opt_out_requested is True and p.opt_out_at is not None

    @pytest.mark.parametrize('role,sectors', [('manager', ['comercial']), ('admin', [])])
    def test_admin_and_manager_can_revoke_and_it_is_audited(self, op_user, role, sectors):
        p = _out(op_user, opt_out_requested=True)
        c = _client(_user(f'r1_rev_{role}', role, sectors))
        r = c.patch(f'{PROSPECTS_URL}{p.id}/', {'opt_out_requested': False}, format='json')
        assert r.status_code == 200, r.data
        p.refresh_from_db()
        assert p.opt_out_requested is False and p.opt_out_at is None
        log = AuditLog.objects.get(action='prospect_opt_out_revoked', resource_id=str(p.id))
        assert log.old_value['opt_out_requested'] is True and log.old_value['opt_out_at']
        assert log.new_value == {'opt_out_requested': False, 'opt_out_at': None}

    def test_operator_can_set_and_it_is_audited(self, op_client, op_user):
        p = _out(op_user)
        r = op_client.patch(f'{PROSPECTS_URL}{p.id}/', {'opt_out_requested': True}, format='json')
        assert r.status_code == 200, r.data
        log = AuditLog.objects.get(action='prospect_opt_out_set', resource_id=str(p.id))
        assert log.old_value == {'opt_out_requested': False, 'opt_out_at': None}
        assert log.new_value['opt_out_requested'] is True and log.new_value['opt_out_at']

    def test_status_opt_out_is_audited_as_set(self, op_client, op_user):
        p = _out(op_user)
        r = op_client.patch(f'{PROSPECTS_URL}{p.id}/', {'status': 'opt_out'}, format='json')
        assert r.status_code == 200, r.data
        assert AuditLog.objects.filter(action='prospect_opt_out_set', resource_id=str(p.id)).count() == 1

    def test_operator_edits_other_field_of_opted_out_lead(self, op_client, op_user):
        p = _out(op_user, opt_out_requested=True)
        r = op_client.patch(f'{PROSPECTS_URL}{p.id}/', {'segment': 'X', 'opt_out_requested': True}, format='json')
        assert r.status_code == 200, r.data
        assert not AuditLog.objects.filter(action__startswith='prospect_opt_out').exists()


# ─── B ───────────────────────────────────────────────────────────────────────

@pytest.mark.django_db
class TestCsvCrossOptOut:
    def test_phone_of_other_opted_out_record_excluded(self, op_client, op_user):
        Prospect.objects.create(company_name='Pediu Saída', contact_name='X', contact_phone='+55 11 91234-5678',
                                source='website', status='opt_out', created_by=op_user)
        _out(op_user, company_name='Mesmo Telefone', contact_phone='(11) 91234-5678')
        _out(op_user, company_name='Livre', contact_phone='(11) 95555-0000')
        assert _csv_names(op_client.get(CSV_URL)) == ['Livre']

    def test_phone_from_enrichment_of_opted_out_record(self, op_client, op_user):
        _out(op_user, company_name='Opt', opt_out_requested=True,
             enrichment_data={'contact': {'mobile': '(11) 91234-5678'}})
        _out(op_user, company_name='Mesmo Celular', contact_phone='11912345678')
        assert _csv_names(op_client.get(CSV_URL)) == []

    def test_email_of_other_opted_out_record_excluded(self, op_client, op_user):
        Prospect.objects.create(company_name='Pediu Saída', contact_name='X', contact_email='dono@x.com.br',
                                source='website', status='opt_out', created_by=op_user)
        _out(op_user, company_name='Mesmo Email', contact_phone='(11) 96666-0000',
             enrichment_data={'contact': {'email': 'DONO@x.com.br', 'email_status': 'domain_company'}})
        assert _csv_names(op_client.get(CSV_URL)) == []

    def test_discarded_email_does_not_exclude(self, op_client, op_user):
        Prospect.objects.create(company_name='Pediu Saída', contact_name='X', source='website', status='opt_out',
                                enrichment_data={'contact': {'email': 'fiscal@contabil.com.br',
                                                             'email_status': 'accounting_discarded'}},
                                created_by=op_user)
        _out(op_user, company_name='Cliente do Contador', contact_phone='(11) 96666-0001',
             enrichment_data={'contact': {'email': 'fiscal@contabil.com.br', 'email_status': 'accounting_discarded'}})
        assert _csv_names(op_client.get(CSV_URL)) == ['Cliente do Contador']

    def test_non_dict_enrichment_on_opt_out_does_not_break(self, op_client, op_user):
        Prospect.objects.create(company_name='Legado', contact_name='X', source='website', status='opt_out',
                                enrichment_data=['lista', 'antiga'], created_by=op_user)
        _out(op_user, company_name='Ok', contact_phone='(11) 96666-0002')
        assert _csv_names(op_client.get(CSV_URL)) == ['Ok']
        r = _ingest(op_client, [_item()])
        assert r.data['created'] == 1


# ─── C ───────────────────────────────────────────────────────────────────────

@pytest.mark.django_db
class TestOptOutBackfill:
    def test_backfill_sets_flag_and_date_without_touching_updated_at(self, op_user):
        p = Prospect.objects.create(company_name='Antigo', contact_name='X', source='website',
                                    status='opt_out', created_by=op_user)
        other = Prospect.objects.create(company_name='Normal', contact_name='Y', source='website',
                                        created_by=op_user)
        old = timezone.now() - timedelta(days=30)
        # simula registro gravado antes da 0038 (flag ainda False)
        Prospect.objects.filter(pk=p.pk).update(opt_out_requested=False, opt_out_at=None, updated_at=old)
        mig = importlib.import_module('sales.migrations.0039_prospect_opt_out_backfill')
        mig.backfill_opt_out(django_apps, None)
        p.refresh_from_db()
        other.refresh_from_db()
        assert p.opt_out_requested is True
        assert p.opt_out_at == old
        assert p.updated_at == old
        assert other.opt_out_requested is False and other.opt_out_at is None

    def test_backfill_keeps_existing_dates(self, op_user):
        when = timezone.now() - timedelta(days=5)
        p = Prospect.objects.create(company_name='Já', contact_name='X', source='website',
                                    status='opt_out', opt_out_requested=True, opt_out_at=when,
                                    created_by=op_user)
        mig = importlib.import_module('sales.migrations.0039_prospect_opt_out_backfill')
        mig.backfill_opt_out(django_apps, None)
        p.refresh_from_db()
        assert p.opt_out_at == when


# Enrichment com chave extra (email_original) e bloco desconhecido.
_ENRICHED = {
    'contact': {'email': 'dono@empresa.com.br', 'email_original': 'fiscal@contabil.com.br',
                'mobile': '(16) 98168-0012', 'landline': '(16) 3626-4212', 'partners': ['Sócio']},
    'google_maps': {'phone': '(16) 3626-4212', 'rating': 4.7, 'extra_maps': 'x'},
    'company': {'segment': 'Seg', 'opening_display': '23 anos'},
    'bloco_estranho': {'a': 1},
}


# ─── D ───────────────────────────────────────────────────────────────────────

@pytest.mark.django_db
class TestViewerMasking:
    def test_outbound_pii_masked_for_viewer(self, op_user):
        p = _out(op_user, contact_email='dono@empresa.com.br', contact_phone='+5516981680012',
                 enrichment_data={'contact': {'email': 'dono@empresa.com.br', 'mobile': '(16) 98168-0012',
                                              'landline': '(16) 3626-4212', 'website': 'https://e.com'}})
        viewer = _client(_user('r1_viewer', 'viewer'))
        for r in (viewer.get(f'{PROSPECTS_URL}{p.id}/'),):
            assert r.status_code == 200
            assert r.data['contact_email'] != 'dono@empresa.com.br' and '*' in r.data['contact_email']
            assert '81680012' not in r.data['contact_phone'] and r.data['contact_phone'].endswith('0012')
            ct = r.data['enrichment_data']['contact']
            assert ct['email'] != 'dono@empresa.com.br' and '*' in ct['email']
            assert '*' in ct['mobile'] and '*' in ct['landline']
            assert ct['website'] == 'https://e.com'
        row = viewer.get(PROSPECTS_URL, {'funnel': 'outbound'}).data['results'][0]
        assert '*' in row['contact_email'] and '*' in row['contact_phone']
        p.refresh_from_db()
        assert p.contact_email == 'dono@empresa.com.br'  # só a resposta é mascarada

    def test_viewer_gets_allowlisted_enrichment_only(self, op_user):
        import copy as _copy
        p = _out(op_user, enrichment_data=_copy.deepcopy(_ENRICHED))
        r = _client(_user('r1_viewer_al', 'viewer')).get(f'{PROSPECTS_URL}{p.id}/')
        ed = r.data['enrichment_data']
        assert set(ed.keys()) == set(outbound.ENRICHMENT_SCHEMA.keys())
        assert 'email_original' not in ed['contact']
        assert 'extra_maps' not in ed['google_maps'] and 'opening_display' not in ed['company']
        assert 'fiscal@contabil.com.br' not in str(r.data)
        assert ed['google_maps']['phone'] != '(16) 3626-4212' and '*' in ed['google_maps']['phone']
        assert ed['google_maps']['rating'] == 4.7 and ed['contact']['partners'] == ['Sócio']
        p.refresh_from_db()
        assert p.enrichment_data == _ENRICHED  # objeto do model intacto

    @pytest.mark.parametrize('bad', [{}, {'contact': 'texto'}, {'contact': None}, ['lista']])
    def test_viewer_masking_with_missing_or_malformed_contact(self, op_user, bad):
        p = _out(op_user, enrichment_data=bad)
        r = _client(_user('r1_viewer_bad', 'viewer')).get(f'{PROSPECTS_URL}{p.id}/')
        assert r.status_code == 200
        assert r.data['enrichment_data']['contact'] == {}

    @pytest.mark.parametrize('role,sectors', [('admin', []), ('manager', ['comercial']), ('operator', ['comercial'])])
    def test_non_viewers_receive_everything(self, op_user, role, sectors):
        import copy as _copy
        p = _out(op_user, enrichment_data=_copy.deepcopy(_ENRICHED))
        r = _client(_user(f'r1_full_{role}', role, sectors)).get(f'{PROSPECTS_URL}{p.id}/')
        assert r.data['enrichment_data'] == _ENRICHED

    def test_inbound_unchanged_for_viewer(self, op_user):
        p = Prospect.objects.create(company_name='Inbound', contact_name='X', contact_email='lead@site.com',
                                    contact_phone='(11) 98888-7777', source='website', created_by=op_user)
        r = _client(_user('r1_viewer2', 'viewer')).get(f'{PROSPECTS_URL}{p.id}/')
        assert r.data['contact_email'] == 'lead@site.com'
        assert r.data['contact_phone'] == '(11) 98888-7777'

    def test_operator_sees_unmasked(self, op_client, op_user):
        p = _out(op_user, contact_email='dono@empresa.com.br')
        assert op_client.get(f'{PROSPECTS_URL}{p.id}/').data['contact_email'] == 'dono@empresa.com.br'


# ─── E ───────────────────────────────────────────────────────────────────────

@pytest.mark.django_db
class TestBodyCap:
    def test_declared_body_over_4mb_is_413_without_parsing(self, op_client):
        r = op_client.post(INGEST_URL, {'prospects': [_item()]}, format='json',
                           CONTENT_LENGTH=str(4 * 1024 * 1024 + 1))
        assert r.status_code == 413
        assert Prospect.objects.count() == 0

    def test_body_at_limit_is_accepted(self, op_client):
        r = op_client.post(INGEST_URL, {'prospects': [_item()]}, format='json')
        assert r.status_code == 200

    def test_huge_lists_are_cut(self):
        ed = outbound.normalize_enrichment({
            'contact': {'partners': ['S'] * 100000},
            'linkedin': {'decision_makers': [{'name': 'N'}] * 100000},
        })
        assert len(ed['contact']['partners']) == 20
        assert len(ed['linkedin']['decision_makers']) == 20


# ─── F ───────────────────────────────────────────────────────────────────────

@pytest.mark.django_db
class TestItemDbErrors:
    def test_email_over_254_is_item_error(self, op_client):
        email = 'a' * 64 + '@' + ('b' * 60 + '.') * 4 + 'com'
        assert len(email) > 254
        r = _ingest(op_client, [_item(contact_email=email)])
        assert r.status_code == 200
        assert 'contact_email' in r.data['errors'][0]['errors']

    def test_database_error_of_one_item_does_not_fail_batch(self, op_client, monkeypatch):
        real = outbound._create_prospect

        def flaky(data, user):
            if data['company_name'] == 'Quebra':
                raise DataError('value too long')
            return real(data, user)

        monkeypatch.setattr(outbound, '_create_prospect', flaky)
        r = _ingest(op_client, [_item(company_name='Quebra'), _item(company_name='Boa', cnpj=VALID_CNPJ_2)])
        assert r.status_code == 200, r.data
        assert r.data['created'] == 1
        assert r.data['errors'][0]['index'] == 0
        assert r.data['items'][0] == {'index': 0, 'action': 'error'}
        assert list(Prospect.objects.values_list('company_name', flat=True)) == ['Boa']


# ─── H ───────────────────────────────────────────────────────────────────────

@pytest.mark.django_db
class TestListWithoutEnrichment:
    def test_list_omits_enrichment_detail_keeps_it(self, op_client, op_user):
        p = _out(op_user, enrichment_data={'company': {'segment': 'X'}})
        row = op_client.get(PROSPECTS_URL, {'funnel': 'outbound'}).data['results'][0]
        assert 'enrichment_data' not in row
        assert row['funnel'] == 'outbound' and 'cnpj' in row
        assert op_client.get(f'{PROSPECTS_URL}{p.id}/').data['enrichment_data'] == {'company': {'segment': 'X'}}


# ─── I ───────────────────────────────────────────────────────────────────────

@pytest.mark.django_db
class TestPhoneE164:
    def test_ingest_stores_e164(self, op_client):
        r = _ingest(op_client, [_item(contact_phone='(16) 98168-0012')])
        assert Prospect.objects.get(pk=r.data['items'][0]['prospect_id']).contact_phone == '+5516981680012'

    def test_derived_phone_also_e164(self, op_client):
        r = _ingest(op_client, [_item(contact_phone='', enrichment_data={'contact': {'landline': '(16) 3626-4212'}})])
        assert Prospect.objects.get(pk=r.data['items'][0]['prospect_id']).contact_phone == '+551636264212'

    def test_non_normalizable_phone_kept(self, op_client):
        r = _ingest(op_client, [_item(contact_phone='ramal 1234')])
        assert Prospect.objects.get(pk=r.data['items'][0]['prospect_id']).contact_phone == 'ramal 1234'

    def test_filled_phone_on_update_is_e164(self, op_client):
        _ingest(op_client, [_item(contact_phone='')])
        _ingest(op_client, [_item(contact_phone='16 98168 0012')])
        assert Prospect.objects.get().contact_phone == '+5516981680012'


# ─── J ───────────────────────────────────────────────────────────────────────

@pytest.mark.django_db
class TestSkippedExisting:
    @pytest.mark.parametrize('document', [VALID_CNPJ, '11144477000167'])
    def test_customer_by_document(self, op_client, op_user, document):
        c = Customer.objects.create(company_name='Cliente', document=document, created_by=op_user)
        r = _ingest(op_client, [_item()])
        assert r.status_code == 200
        assert r.data['skipped_existing'] == 1 and r.data['created'] == 0
        item = r.data['items'][0]
        assert item['action'] == 'skipped_existing'
        assert item['reason'] == 'ja_e_cliente'
        assert item['customer_id'] == c.id
        assert Prospect.objects.count() == 0

    def test_customer_by_email(self, op_client, op_user):
        Customer.objects.create(company_name='Cliente', email='dono@cliente.com.br', created_by=op_user)
        r = _ingest(op_client, [_item(cnpj='', contact_email='Dono@Cliente.com.br')])
        assert r.data['items'][0]['reason'] == 'ja_e_cliente'

    def test_inbound_lead_by_cnpj_is_never_touched(self, op_client, op_user):
        p = Prospect.objects.create(company_name='Inbound', contact_name='X', cnpj=VALID_CNPJ, source='website',
                                    status='qualified', created_by=op_user)
        before = (p.updated_at, p.segment, p.enrichment_data, p.status)
        r = _ingest(op_client, [_item(segment='Novo', enrichment_data={'company': {'segment': 'Novo'}})])
        item = r.data['items'][0]
        assert item['action'] == 'skipped_existing' and item['reason'] == 'lead_inbound'
        assert item['prospect_id'] == p.id
        p.refresh_from_db()
        assert (p.updated_at, p.segment, p.enrichment_data, p.status) == before

    def test_inbound_lead_by_email(self, op_client, op_user):
        Prospect.objects.create(company_name='Inbound', contact_name='X', contact_email='a@b.com.br',
                                source='website', created_by=op_user)
        r = _ingest(op_client, [_item(contact_email='A@b.com.br')])
        assert r.data['skipped_existing'] == 1
        assert r.data['items'][0]['reason'] == 'lead_inbound'
        assert Prospect.objects.count() == 1

    def test_opt_out_wins_over_customer(self, op_client, op_user):
        Customer.objects.create(company_name='Cliente', document=VALID_CNPJ, created_by=op_user)
        _out(op_user, cnpj=VALID_CNPJ, status='opt_out')
        r = _ingest(op_client, [_item()])
        assert r.data['skipped_opt_out'] == 1 and r.data['skipped_existing'] == 0

    def test_outbound_existing_still_updated(self, op_client, op_user):
        _out(op_user, cnpj=VALID_CNPJ, segment='')
        r = _ingest(op_client, [_item(segment='Seg')])
        assert r.data['updated'] == 1 and r.data['skipped_existing'] == 0

    def test_counts_always_present_and_int(self, op_client):
        r = _ingest(op_client, [_item()], dry_run=True)
        assert isinstance(r.data['skipped_existing'], int)

    def test_race_with_inbound_lead_on_create_is_skipped(self, op_client, op_user, monkeypatch):
        Prospect.objects.create(company_name='Inbound', contact_name='X', cnpj=VALID_CNPJ, source='website',
                                created_by=op_user)
        monkeypatch.setattr(outbound, '_existing_by_keys', lambda cnpjs, emails: ({}, {}))
        r = _ingest(op_client, [_item(segment='Novo')])
        assert r.status_code == 200, r.data
        assert r.data['items'][0]['action'] == 'skipped_existing'
        assert Prospect.objects.get().segment == ''


# ─── K ───────────────────────────────────────────────────────────────────────

@pytest.fixture
def n8n_client(settings, db):
    settings.N8N_API_KEY = 'test-n8n-key-r1'
    User.objects.get_or_create(username='n8n-bot', defaults={
        'email': 'n8n-bot@inovasystems.com.br', 'role': 'operator', 'is_active': True})
    c = APIClient()
    c.credentials(HTTP_X_API_KEY='test-n8n-key-r1')
    return c


@pytest.mark.django_db
class TestN8NExclusions:
    def test_new_leads_exclude_outbound_and_opt_out(self, n8n_client, op_user):
        keep = Prospect.objects.create(company_name='Inbound', contact_name='X', source='website',
                                       status='new', created_by=op_user)
        Prospect.objects.create(company_name='Out', contact_name='X', source='receita_federal',
                                status='new', created_by=op_user)
        Prospect.objects.create(company_name='Flag', contact_name='X', source='website', status='new',
                                opt_out_requested=True, created_by=op_user)
        r = n8n_client.get('/api/v1/sales/n8n/new-leads/')
        assert r.status_code == 200
        assert [lead['id'] for lead in r.data['leads']] == [keep.id]

    def test_follow_up_excludes_outbound_and_opt_out(self, n8n_client, op_user):
        keep = Prospect.objects.create(company_name='Inbound', contact_name='X', source='website',
                                       status='no_show', created_by=op_user)
        Prospect.objects.create(company_name='Out', contact_name='X', source='linkedin_outbound',
                                status='no_show', created_by=op_user)
        Prospect.objects.create(company_name='Flag', contact_name='X', source='website', status='no_show',
                                opt_out_requested=True, created_by=op_user)
        r = n8n_client.get('/api/v1/sales/n8n/leads/follow-up/')
        assert r.status_code == 200
        assert [lead['id'] for lead in r.data['leads']] == [keep.id]

    def test_search_still_finds_outbound_by_phone(self, n8n_client, op_client):
        _ingest(op_client, [_item(contact_phone='(16) 98168-0012')])
        r = n8n_client.get('/api/v1/sales/n8n/leads/search/', {'phone': '16981680012'})
        assert r.data['count'] == 1


# ─── L ───────────────────────────────────────────────────────────────────────

@pytest.mark.django_db
class TestMinor:
    def test_audit_has_ids(self, op_client, op_user):
        existing = _out(op_user, cnpj=VALID_CNPJ_2)
        r = _ingest(op_client, [_item(), _item(cnpj=VALID_CNPJ_2)])
        log = AuditLog.objects.get(action='prospect_outbound_ingest')
        assert log.new_value['created_ids'] == [r.data['items'][0]['prospect_id']]
        assert log.new_value['updated_ids'] == [existing.id]

    def test_control_chars_removed(self):
        ed = outbound.normalize_enrichment({
            'instagram': {'bio': 'Linha\x00 um\x07\nLinha dois', 'handle': '@a\tb\x1b'},
            'company': {'extra_key': 'x\x00y'},
        })
        assert ed['instagram']['bio'] == 'Linha um\nLinha dois'
        assert ed['instagram']['handle'] == '@a b'
        assert ed['company']['extra_key'] == 'xy'

    def test_0038_starts_with_lock_timeout(self):
        mig = importlib.import_module('sales.migrations.0038_prospect_outbound_fase1')
        first = mig.Migration.operations[0]
        assert isinstance(first, migrations.RunSQL)
        assert 'lock_timeout' in first.sql

    def test_throttle_rates_in_settings(self):
        rates = dj_settings.REST_FRAMEWORK['DEFAULT_THROTTLE_RATES']
        assert rates['outbound_ingest'] == '120/hour'
        assert rates['discador_export'] == '60/hour'

    def test_csv_order_by_explicit_created_at(self, op_client, op_user):
        newer = _out(op_user, company_name='Criada Depois', contact_phone='(11) 97000-0001')
        older = _out(op_user, company_name='Criada Antes', contact_phone='(11) 97000-0002')
        now = timezone.now()
        Prospect.objects.filter(pk=newer.pk).update(created_at=now)
        Prospect.objects.filter(pk=older.pk).update(created_at=now - timedelta(days=3))
        assert _csv_names(op_client.get(CSV_URL)) == ['Criada Antes', 'Criada Depois']


# ─── N ───────────────────────────────────────────────────────────────────────

@pytest.mark.django_db
class TestCorsExposeHeaders:
    def test_content_disposition_exposed(self, op_client):
        origin = dj_settings.CORS_ALLOWED_ORIGINS[0]
        r = op_client.get(CSV_URL, HTTP_ORIGIN=origin)
        assert r.status_code == 200
        assert 'content-disposition' in r['Access-Control-Expose-Headers'].lower()
