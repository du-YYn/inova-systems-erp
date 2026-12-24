"""Prospecção Fria Outbound — Fase 1: POST /prospects/outbound-ingest/.

Cobre (plano seção 4.3): criação, payload real do pipeline (fixture copiada
de output/prospects_enriched.json), idempotência (2ª ingestão = updated),
não regressão de status/campo manual, mescla do enrichment, dados mais
antigos, opt-out por CNPJ/e-mail/telefone, dry_run sem escrita, validação de
topo (400) e por item, duplicado no lote, DV inválido como aviso, RBAC
(viewer/partner/outro setor 403, anônimo 401), Bearer e campos ignorados.
"""
import copy
import json
from pathlib import Path

import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from core.models import AuditLog
from sales import outbound
from sales.models import Prospect, ProspectActivity

User = get_user_model()

INGEST_URL = '/api/v1/sales/prospects/outbound-ingest/'
FIXTURE = Path(__file__).parent / 'fixtures' / 'outbound_prospects_enriched.json'

RODOMACRO_CNPJ = '05.549.093/0001-80'   # DV inválido (exemplo do PDF)
VALID_CNPJ = '11.144.477/0001-67'


def _load_fixture():
    with open(FIXTURE, encoding='utf-8') as fh:
        return json.load(fh)


def _user(username, role, sectors=None):
    return User.objects.create_user(
        username=username, email=f'{username}@ingest.test',
        password='pass12345', role=role, sectors=sectors or [],
    )


def _client(user):
    c = APIClient()
    c.force_authenticate(user=user)
    return c


@pytest.fixture
def op_user(db):
    return _user('ing_op', 'operator', ['comercial'])


@pytest.fixture
def op_client(op_user):
    return _client(op_user)


@pytest.fixture
def payload():
    return _load_fixture()


def _post(client, prospects, dry_run=False):
    return client.post(INGEST_URL, {'prospects': prospects, 'dry_run': dry_run}, format='json')


def _item(**kw):
    base = {
        'company_name': 'Empresa Teste Ltda',
        'cnpj': VALID_CNPJ,
        'contact_name': 'Fulano',
        'contact_phone': '(11) 91234-5678',
        'source': 'receita_federal',
        'outbound_channel': 'phone',
        'enriched_at': '2026-12-20T10:00:00+00:00',
        'enrichment_data': {},
    }
    base.update(kw)
    return base


# ─── Caminho feliz ───────────────────────────────────────────────────────────

@pytest.mark.django_db
class TestIngestCreate:
    def test_real_pipeline_payload_creates_all(self, op_client, op_user, payload):
        r = _post(op_client, payload)
        assert r.status_code == 200, r.data
        assert r.data['dry_run'] is False
        assert r.data['total'] == 4
        assert r.data['created'] == 4
        assert r.data['updated'] == 0
        assert r.data['skipped_opt_out'] == 0
        assert r.data['errors'] == []
        # contagens inteiras (o pipeline faz int(data["created"]))
        for key in ('created', 'updated', 'skipped_opt_out', 'total'):
            assert isinstance(r.data[key], int)
        assert Prospect.objects.count() == 4

        rodo = Prospect.objects.get(cnpj=RODOMACRO_CNPJ)
        assert rodo.status == 'outbound_base'
        assert rodo.temperature == 'cold'
        assert rodo.source == 'receita_federal'
        assert rodo.created_by == op_user
        assert rodo.company_name == 'Rodomacro Transportes Rodoviários Ltda'
        assert rodo.contact_name == 'Hamilton Jacomino'
        assert rodo.segment == 'Transporte e logística'
        assert rodo.city == 'Ribeirão Preto' and rodo.state == 'SP'
        assert rodo.website == 'https://rodomacro.com.br'
        assert rodo.outbound_channel == 'phone'
        assert rodo.enriched_at is not None
        ed = rodo.enrichment_data
        assert set(ed.keys()) == {'company', 'contact', 'google_maps', 'linkedin', 'instagram'}
        assert ed['company']['share_capital'] == 500000.0
        assert ed['company']['opening_display'] == '23 anos (04/2003)'  # chave extra preservada
        assert ed['contact']['email_original'] == 'contato@rodomacro.com.br'
        assert ed['contact']['website'] == 'https://rodomacro.com.br'
        assert ed['google_maps']['rating'] == 4.7
        assert ed['google_maps']['reviews_count'] == 77
        assert ed['linkedin']['decision_makers'][0]['name'] == 'Hamilton Jacomino'
        assert len(ed['instagram']['bio_links']) == 3

        acts = ProspectActivity.objects.filter(prospect=rodo, activity_type='lead_created')
        assert acts.count() == 1
        assert acts.first().subject == 'Lead outbound importado — Rodomacro Transportes Rodoviários Ltda'

    def test_items_detail_and_dv_warning(self, op_client, payload):
        r = _post(op_client, payload)
        items = r.data['items']
        assert [i['index'] for i in items] == [0, 1, 2, 3]
        assert all(i['action'] == 'created' for i in items)
        assert all(isinstance(i['prospect_id'], int) for i in items)
        assert items[0]['cnpj'] == RODOMACRO_CNPJ
        assert 'cnpj_dv_invalido' in items[0]['warnings']
        # 11.222.333/0001-81 tem DV válido
        assert 'cnpj_dv_invalido' not in items[1]['warnings']

    def test_audit_logged_with_counts(self, op_client, payload):
        _post(op_client, payload)
        log = AuditLog.objects.get(action='prospect_outbound_ingest')
        assert log.resource_type == 'prospect'
        assert 'created=4' in log.details

    def test_accounting_email_is_not_derived(self, op_client, payload):
        """AgroSertão: e-mail de contabilidade descartado não vira contact_email."""
        item = payload[1]
        item['contact_email'] = ''
        item['enrichment_data']['contact']['email'] = 'fiscal@contabil.com.br'
        item['enrichment_data']['contact']['email_status'] = 'accounting_discarded'
        r = _post(op_client, [item])
        assert r.status_code == 200
        p = Prospect.objects.get(pk=r.data['items'][0]['prospect_id'])
        assert p.contact_email == ''

    def test_derivation_from_enrichment(self, op_client):
        item = {
            'company_name': 'Só Enrichment Ltda',
            'enrichment_data': {
                'company': {'cnpj': '11144477000167', 'segment': 'Metalúrgica',
                            'city': 'Franca', 'state': 'sp'},
                'contact': {'website': 'metal.com.br', 'email': 'Comercial@Metal.com.br',
                            'email_status': 'domain_company', 'mobile': '',
                            'landline': '(16) 3721-9000', 'partners': ['Sócio Um']},
                'google_maps': {'phone': '(16) 0000-0000'},
                'linkedin': {'decision_makers': []},
            },
        }
        r = _post(op_client, [item])
        assert r.status_code == 200, r.data
        assert r.data['created'] == 1, r.data
        p = Prospect.objects.get(pk=r.data['items'][0]['prospect_id'])
        assert p.cnpj == VALID_CNPJ
        assert p.segment == 'Metalúrgica' and p.city == 'Franca' and p.state == 'SP'
        assert p.website == 'https://metal.com.br'
        assert p.contact_email == 'comercial@metal.com.br' or p.contact_email == 'Comercial@Metal.com.br'
        assert p.contact_phone == '+551637219000'  # gravado em E.164 (item I)
        assert p.contact_name == 'Sócio Um'
        assert p.source == 'receita_federal'  # padrão

    def test_contact_name_falls_back_to_company(self, op_client):
        r = _post(op_client, [{'company_name': 'Sem Nome SA', 'cnpj': VALID_CNPJ}])
        p = Prospect.objects.get(pk=r.data['items'][0]['prospect_id'])
        assert p.contact_name == 'Sem Nome SA'

    def test_linkedin_outbound_source(self, op_client):
        r = _post(op_client, [_item(source='linkedin_outbound')])
        assert r.data['created'] == 1
        assert Prospect.objects.get().source == 'linkedin_outbound'

    def test_ignored_fields(self, op_client, op_user):
        other = _user('ing_other', 'operator', ['comercial'])
        r = _post(op_client, [_item(
            status='won', assigned_to=other.id, referred_by=other.id,
            opt_out_requested=True, temperature='hot', created_by=other.id,
        )])
        assert r.status_code == 200, r.data
        p = Prospect.objects.get()
        assert p.status == 'outbound_base'
        assert p.assigned_to is None
        assert p.referred_by is None
        assert p.opt_out_requested is False
        assert p.temperature == 'cold'
        assert p.created_by == op_user

    def test_no_dedup_key_creates_and_warns(self, op_client):
        r = _post(op_client, [{'company_name': 'Sem Chave', 'contact_phone': '(11) 3333-4444'}])
        assert r.data['created'] == 1
        assert 'sem_chave_de_deduplicacao' in r.data['items'][0]['warnings']

    def test_javascript_urls_become_blank(self, op_client):
        item = _item(enrichment_data={
            'google_maps': {'profile_url': 'javascript:alert(1)'},
            'linkedin': {'company_url': 'JaVaScRiPt:alert(1)',
                         'decision_makers': [{'name': 'X', 'role': 'Y', 'url': 'data:text/html,x'}]},
            'instagram': {'bio_links': [{'label': 'L', 'url': 'javascript:void(0)', 'display': 'd'}],
                          'owner_url': 'https://instagram.com/ok'},
            'contact': {'website': 'javascript:alert(1)'},
        })
        r = _post(op_client, [item])
        assert r.data['created'] == 1, r.data
        ed = Prospect.objects.get().enrichment_data
        assert ed['google_maps']['profile_url'] == ''
        assert ed['linkedin']['company_url'] == ''
        assert ed['linkedin']['decision_makers'][0]['url'] == ''
        assert ed['instagram']['bio_links'][0]['url'] == ''
        assert ed['instagram']['owner_url'] == 'https://instagram.com/ok'
        assert ed['contact']['website'] == ''

    def test_enrichment_canonical_blocks_and_types(self, op_client):
        item = _item(enrichment_data={
            'company': {'years_open': 'muitos', 'share_capital': 'abc'},
            'google_maps': {'rating': 'x', 'reviews_count': 12.0, 'has_website': 'talvez'},
            'contact': {'has_whatsapp': 'sim', 'partners': ['A', 7, None, ' B ']},
            'unknown_block': {'x': 1},
            'linkedin': 'não é objeto',
        })
        r = _post(op_client, [item])
        assert r.data['created'] == 1, r.data
        ed = Prospect.objects.get().enrichment_data
        assert set(ed.keys()) == {'company', 'contact', 'google_maps', 'linkedin', 'instagram'}
        assert ed['company']['years_open'] is None
        assert ed['company']['share_capital'] is None
        assert ed['google_maps']['rating'] is None
        assert ed['google_maps']['reviews_count'] == 12
        assert ed['google_maps']['has_website'] is None
        assert ed['contact']['has_whatsapp'] is None
        assert ed['contact']['partners'] == ['A', '7', 'B']
        assert ed['linkedin']['decision_makers'] == []
        assert ed['instagram']['handle'] == ''

    def test_extra_keys_only_scalars_and_text_or_url(self, op_client):
        item = _item(enrichment_data={
            'company': {'flag': True, 'n': 3, 'nada': None, 'obj': {'x': 1}, 'lst': [1],
                        'years_open': '23'},
            'google_maps': {'rating': '4,7'},
            'linkedin': {'partners_profile': 'javascript:alert(1)'},
            'instagram': {'owner_handle': '@dona'},
        })
        r = _post(op_client, [item])
        assert r.data['created'] == 1, r.data
        ed = Prospect.objects.get().enrichment_data
        assert ed['company']['flag'] is True and ed['company']['n'] == 3
        assert 'nada' in ed['company'] and ed['company']['nada'] is None
        assert 'obj' not in ed['company'] and 'lst' not in ed['company']
        assert ed['company']['years_open'] == 23
        assert ed['google_maps']['rating'] == 4.7
        assert ed['linkedin']['partners_profile'] == ''
        assert ed['instagram']['owner_handle'] == '@dona'

    def test_partners_profile_keeps_https_and_text(self):
        assert outbound.normalize_enrichment(
            {'linkedin': {'partners_profile': 'https://linkedin.com/in/socio'}}
        )['linkedin']['partners_profile'] == 'https://linkedin.com/in/socio'
        assert outbound.normalize_enrichment(
            {'linkedin': {'partners_profile': 'Sem perfil público'}}
        )['linkedin']['partners_profile'] == 'Sem perfil público'

    def test_future_enriched_at_is_clamped(self, op_client):
        r = _post(op_client, [_item(enriched_at='2999-01-01T00:00:00+00:00')])
        assert r.data['created'] == 1
        assert 'enriched_at_no_futuro_ajustado' in r.data['items'][0]['warnings']
        assert Prospect.objects.get().enriched_at.year < 2999

    def test_lists_capped_at_20(self, op_client):
        item = _item(enrichment_data={'contact': {'partners': [f'S{i}' for i in range(50)]}})
        _post(op_client, [item])
        assert len(Prospect.objects.get().enrichment_data['contact']['partners']) == 20


# ─── Idempotência / atualização ──────────────────────────────────────────────

@pytest.mark.django_db
class TestIngestUpdate:
    def test_second_ingest_is_updated_not_duplicated(self, op_client, payload):
        _post(op_client, payload)
        r = _post(op_client, payload)
        assert r.status_code == 200
        assert r.data['created'] == 0
        assert r.data['updated'] == 4
        assert Prospect.objects.count() == 4
        assert all(i['action'] == 'updated' for i in r.data['items'])
        assert all(i['changed'] is False for i in r.data['items'])
        assert ProspectActivity.objects.filter(activity_type='lead_created').count() == 4

    def test_update_does_not_regress_status_nor_overwrite_manual(self, op_client, payload):
        _post(op_client, payload)
        rodo = Prospect.objects.get(cnpj=RODOMACRO_CNPJ)
        rodo.status = 'outbound_meeting_scheduled'
        rodo.temperature = 'hot'
        rodo.contact_name = 'Nome Editado à Mão'
        rodo.company_name = 'Rodomacro (editado)'
        rodo.segment = ''  # vazio: deve ser preenchido de novo
        rodo.save()
        r = _post(op_client, payload)
        item = r.data['items'][0]
        assert item['action'] == 'updated'
        assert item['changed'] is True
        assert item['fields_filled'] == ['segment']
        rodo.refresh_from_db()
        assert rodo.status == 'outbound_meeting_scheduled'
        assert rodo.temperature == 'hot'
        assert rodo.contact_name == 'Nome Editado à Mão'
        assert rodo.company_name == 'Rodomacro (editado)'
        assert rodo.segment == 'Transporte e logística'

    def test_merge_enrichment_without_erasing(self, op_client):
        first = _item(enrichment_data={
            'google_maps': {'rating': 4.5, 'category': 'Fábrica'},
            'contact': {'landline': '(11) 3333-4444'},
        })
        _post(op_client, [first])
        second = _item(enriched_at='2026-12-22T10:00:00+00:00', enrichment_data={
            'google_maps': {'rating': 4.8, 'category': ''},
            'contact': {'landline': '', 'mobile': '(11) 98888-7777', 'has_whatsapp': False},
        })
        r = _post(op_client, [second])
        assert r.data['items'][0]['changed'] is True
        p = Prospect.objects.get()
        gm = p.enrichment_data['google_maps']
        ct = p.enrichment_data['contact']
        assert gm['rating'] == 4.8            # novo sobrescreve
        assert gm['category'] == 'Fábrica'     # vazio não apaga
        assert ct['landline'] == '(11) 3333-4444'
        assert ct['mobile'] == '(11) 98888-7777'
        assert ct['has_whatsapp'] is False
        assert p.enriched_at.isoformat().startswith('2026-12-22')

    def test_older_data_does_not_touch_enrichment(self, op_client):
        _post(op_client, [_item(enriched_at='2026-12-22T10:00:00+00:00',
                                enrichment_data={'google_maps': {'rating': 4.8}})])
        r = _post(op_client, [_item(enriched_at='2026-12-01T10:00:00+00:00',
                                    enrichment_data={'google_maps': {'rating': 1.0}})])
        item = r.data['items'][0]
        assert item['action'] == 'updated'
        assert 'dados_mais_antigos_que_os_do_crm' in item['warnings']
        p = Prospect.objects.get()
        assert p.enrichment_data['google_maps']['rating'] == 4.8
        assert p.enriched_at.isoformat().startswith('2026-12-22')

    def test_email_is_key_when_no_cnpj(self, op_client):
        _post(op_client, [_item(cnpj='', contact_email='Dono@Empresa.com.br')])
        r = _post(op_client, [_item(cnpj='', contact_email='dono@empresa.com.br', segment='Novo')])
        assert r.data['updated'] == 1, r.data
        assert Prospect.objects.count() == 1
        assert Prospect.objects.get().segment == 'Novo'

    def test_inbound_lead_with_same_email_is_not_duplicated_nor_touched(self, op_client, op_user):
        """Item com CNPJ cujo e-mail é de um lead inbound: pulado (lead_inbound)."""
        p = Prospect.objects.create(company_name='Antigo', contact_name='X', contact_email='a@b.com.br',
                                    source='website', created_by=op_user)
        r = _post(op_client, [_item(contact_email='a@b.com.br')])
        assert r.data['created'] == 0
        assert r.data['skipped_existing'] == 1
        assert r.data['items'][0]['reason'] == 'lead_inbound'
        assert r.data['items'][0]['prospect_id'] == p.id
        assert Prospect.objects.count() == 1


# ─── Opt-out (D3) ────────────────────────────────────────────────────────────

@pytest.mark.django_db
class TestIngestOptOut:
    def _opt(self, user, **kw):
        data = {'company_name': 'Opt Out Co', 'contact_name': 'X', 'source': 'receita_federal',
                'status': 'opt_out', 'created_by': user}
        data.update(kw)
        return Prospect.objects.create(**data)

    def test_skip_by_cnpj(self, op_client, op_user):
        p = self._opt(op_user, cnpj=VALID_CNPJ)
        r = _post(op_client, [_item()])
        assert r.data['skipped_opt_out'] == 1
        item = r.data['items'][0]
        assert item['action'] == 'skipped_opt_out'
        assert item['prospect_id'] == p.id
        assert item['matched_by'] == 'cnpj'
        assert Prospect.objects.count() == 1

    def test_skip_by_email_case_insensitive(self, op_client, op_user):
        self._opt(op_user, contact_email='lgpd@empresa.com.br')
        r = _post(op_client, [_item(cnpj='', contact_email='LGPD@Empresa.com.br', contact_phone='')])
        assert r.data['skipped_opt_out'] == 1
        assert r.data['items'][0]['matched_by'] == 'email'

    def test_skip_by_phone_even_with_cnpj_and_other_format(self, op_client, op_user):
        self._opt(op_user, contact_phone='+55 (11) 91234-5678', opt_out_requested=True, status='follow_up')
        r = _post(op_client, [_item(contact_phone='11912345678')])
        assert r.data['skipped_opt_out'] == 1
        assert r.data['items'][0]['matched_by'] == 'phone'

    def test_skip_by_phone_from_enrichment(self, op_client, op_user):
        self._opt(op_user, enrichment_data={'contact': {'mobile': '(16) 98168-0012'}})
        r = _post(op_client, [_item(contact_phone='', enrichment_data={
            'contact': {'landline': '', 'mobile': '16 98168 0012'}})])
        assert r.data['skipped_opt_out'] == 1

    def test_existing_opt_out_record_is_not_touched(self, op_client, op_user):
        p = self._opt(op_user, cnpj=VALID_CNPJ, segment='')
        before = (p.updated_at, p.segment, p.enrichment_data)
        _post(op_client, [_item(segment='Novo', enrichment_data={'company': {'segment': 'Novo'}})])
        p.refresh_from_db()
        assert (p.updated_at, p.segment, p.enrichment_data) == before
        assert p.status == 'opt_out'

    def test_discarded_accounting_email_does_not_match(self, op_client, op_user):
        """E-mail de contabilidade (descartado) é de muitas empresas: não casa opt-out."""
        self._opt(op_user, cnpj='11.222.333/0001-81', enrichment_data={
            'contact': {'email': 'fiscal@contabil.com.br', 'email_status': 'accounting_discarded'}})
        r = _post(op_client, [_item(contact_phone='', enrichment_data={
            'contact': {'email': 'fiscal@contabil.com.br', 'email_status': 'accounting_discarded'}})])
        assert r.data['created'] == 1, r.data
        assert r.data['skipped_opt_out'] == 0

    def test_non_opt_out_with_same_phone_not_skipped(self, op_client, op_user):
        Prospect.objects.create(company_name='Normal', contact_name='X', contact_phone='(11) 91234-5678',
                                source='website', created_by=op_user)
        r = _post(op_client, [_item()])
        assert r.data['created'] == 1


# ─── dry_run ────────────────────────────────────────────────────────────────

@pytest.mark.django_db
class TestIngestDryRun:
    def test_dry_run_writes_nothing(self, op_client, op_user, payload):
        before = (Prospect.objects.count(), ProspectActivity.objects.count(), AuditLog.objects.count())
        r = _post(op_client, payload, dry_run=True)
        assert r.status_code == 200
        assert r.data['dry_run'] is True
        assert r.data['created'] == 4
        assert all(i['prospect_id'] is None for i in r.data['items'])
        after = (Prospect.objects.count(), ProspectActivity.objects.count(), AuditLog.objects.count())
        assert before == after

    def test_dry_run_update_preview(self, op_client, payload):
        _post(op_client, payload)
        rodo = Prospect.objects.get(cnpj=RODOMACRO_CNPJ)
        rodo.segment = ''
        rodo.save()
        audit_before = AuditLog.objects.count()
        r = _post(op_client, payload, dry_run=True)
        assert r.data['updated'] == 4
        assert r.data['items'][0]['fields_filled'] == ['segment']
        rodo.refresh_from_db()
        assert rodo.segment == ''
        assert AuditLog.objects.count() == audit_before


# ─── Validação ───────────────────────────────────────────────────────────────

@pytest.mark.django_db
class TestIngestValidation:
    @pytest.mark.parametrize('body', [
        {},
        {'prospects': 'nope'},
        {'prospects': []},
        {'prospects': [1, 2]},
        {'prospects': [{'company_name': 'A'}], 'dry_run': 'talvez'},
    ])
    def test_top_level_400(self, op_client, body):
        r = op_client.post(INGEST_URL, body, format='json')
        assert r.status_code == 400, r.data
        assert Prospect.objects.count() == 0

    def test_top_level_not_object_400(self, op_client):
        r = op_client.post(INGEST_URL, [{'company_name': 'A'}], format='json')
        assert r.status_code == 400

    def test_more_than_200_400(self, op_client):
        items = [{'company_name': f'E{i}'} for i in range(201)]
        r = op_client.post(INGEST_URL, {'prospects': items}, format='json')
        assert r.status_code == 400
        assert 'prospects' in r.data

    def test_exactly_200_ok(self, op_client):
        items = [{'company_name': f'E{i}', 'contact_email': f'e{i}@x.com.br'} for i in range(200)]
        r = op_client.post(INGEST_URL, {'prospects': items, 'dry_run': True}, format='json')
        assert r.status_code == 200
        assert r.data['created'] == 200

    @pytest.mark.parametrize('bad,field', [
        ({'company_name': ''}, 'company_name'),
        ({'company_name': 'x' * 201}, 'company_name'),
        ({'cnpj': '123'}, 'cnpj'),
        ({'source': 'website'}, 'source'),
        ({'source': 'cold_outreach'}, 'source'),
        ({'contact_email': 'não-é-email'}, 'contact_email'),
        ({'contact_phone': '1' * 21}, 'contact_phone'),
        ({'enrichment_data': ['lista']}, 'enrichment_data'),
        ({'enrichment_data': 'texto'}, 'enrichment_data'),
        ({'outbound_channel': 'pombo'}, 'outbound_channel'),
        ({'state': 'São Paulo'}, 'state'),
        ({'website': 'javascript:alert(1)'}, 'website'),
        ({'enriched_at': 'ontem'}, 'enriched_at'),
    ])
    def test_item_errors_do_not_block_others(self, op_client, bad, field):
        good = _item(cnpj='', contact_email='ok@empresa.com.br')
        wrong = _item(**bad)
        if field != 'cnpj':
            wrong['cnpj'] = '11.222.333/0001-81'
        r = _post(op_client, [wrong, good])
        assert r.status_code == 200, r.data
        assert r.data['created'] == 1
        assert len(r.data['errors']) == 1
        err = r.data['errors'][0]
        assert err['index'] == 0
        assert field in err['errors'], err
        assert r.data['items'][0] == {'index': 0, 'action': 'error'}
        assert r.data['items'][1]['action'] == 'created'

    def test_missing_company_name(self, op_client):
        r = _post(op_client, [{'cnpj': VALID_CNPJ}])
        assert r.data['created'] == 0
        assert 'company_name' in r.data['errors'][0]['errors']

    def test_enrichment_over_32kb(self, op_client):
        big = {
            'linkedin': {'decision_makers': [
                {'name': 'N' * 400, 'role': 'R' * 400, 'url': 'https://x.com/' + 'u' * 400}
                for _ in range(20)
            ]},
            'instagram': {'bio_links': [
                {'label': 'L' * 400, 'url': 'https://x.com/' + 'b' * 400, 'display': 'D' * 400}
                for _ in range(20)
            ]},
        }
        r = _post(op_client, [_item(enrichment_data=big)])
        assert r.data['created'] == 0
        assert 'enrichment_data' in r.data['errors'][0]['errors']

    def test_duplicate_in_batch(self, op_client):
        r = _post(op_client, [_item(), _item(cnpj='11144477000167')])
        assert r.data['created'] == 1
        assert r.data['errors'][0]['index'] == 1
        assert 'duplicado no lote (item 0)' in json.dumps(r.data['errors'][0]['errors'], ensure_ascii=False)
        assert Prospect.objects.count() == 1

    def test_duplicate_email_in_batch(self, op_client):
        r = _post(op_client, [_item(cnpj='', contact_email='a@x.com.br'),
                              _item(cnpj='', contact_email='A@X.com.br')])
        assert r.data['created'] == 1
        assert r.data['errors'][0]['index'] == 1

    def test_error_entry_carries_identifiers(self, op_client):
        r = _post(op_client, [_item(contact_email='ruim')])
        err = r.data['errors'][0]
        assert err['cnpj'] == VALID_CNPJ
        assert err['company_name'] == 'Empresa Teste Ltda'


# ─── Concorrência ────────────────────────────────────────────────────────────

@pytest.mark.django_db
class TestIngestConcurrency:
    def test_integrity_error_on_create_becomes_update(self, op_client, op_user, monkeypatch):
        """Outro processo gravou o mesmo CNPJ depois do planejamento: o INSERT
        bate na constraint, o item relê o registro e vira `updated`."""
        Prospect.objects.create(company_name='Concorrente', contact_name='X',
                                cnpj=VALID_CNPJ, source='receita_federal',
                                status='outbound_base', created_by=op_user)
        # O planejamento "não viu" o registro (gravado depois da leitura).
        monkeypatch.setattr(outbound, '_existing_by_keys', lambda cnpjs, emails: ({}, {}))
        r = _post(op_client, [_item(segment='Seg')])
        assert r.status_code == 200, r.data
        assert r.data['created'] == 0
        assert r.data['updated'] == 1
        assert r.data['items'][0]['action'] == 'updated'
        assert Prospect.objects.count() == 1
        assert Prospect.objects.get().segment == 'Seg'
        assert ProspectActivity.objects.filter(activity_type='lead_created').count() == 0


    def test_became_opt_out_after_planning_is_skipped(self, op_client, op_user, monkeypatch):
        """Opt-out gravado depois do planejamento: a linha travada é relida e o
        item é pulado, sem tocar no registro."""
        p = Prospect.objects.create(company_name='Virou Opt-out', contact_name='X', cnpj=VALID_CNPJ,
                                    source='receita_federal', status='opt_out', created_by=op_user)
        empty = {'cnpj': {}, 'email': {}, 'phone': {}}
        monkeypatch.setattr(outbound, 'opt_out_index', lambda: empty)
        before = (p.updated_at, p.segment)
        r = _post(op_client, [_item(segment='Novo')])
        assert r.status_code == 200, r.data
        assert r.data['skipped_opt_out'] == 1 and r.data['updated'] == 0
        assert r.data['items'][0]['matched_by'] == 'cnpj'
        p.refresh_from_db()
        assert (p.updated_at, p.segment) == before


# ─── Auth / RBAC ─────────────────────────────────────────────────────────────

@pytest.mark.django_db
class TestIngestAuth:
    def test_anonymous_401(self, payload):
        r = APIClient().post(INGEST_URL, {'prospects': payload}, format='json')
        assert r.status_code == 401

    @pytest.mark.parametrize('role,sectors', [
        ('viewer', []),
        ('partner', []),
        ('operator', ['financeiro']),
        ('manager', ['juridico']),
        ('operator', []),  # sem setor: escrita fail-closed
    ])
    def test_forbidden_roles(self, role, sectors, payload):
        c = _client(_user(f'ing_{role}_{"_".join(sectors) or "none"}', role, sectors))
        r = _post(c, payload)
        assert r.status_code == 403
        assert Prospect.objects.count() == 0

    def test_admin_and_commercial_manager_allowed(self, payload):
        for i, (role, sectors) in enumerate([('admin', []), ('manager', ['comercial'])]):
            c = _client(_user(f'ing_ok{i}', role, sectors))
            r = _post(c, copy.deepcopy(payload), dry_run=True)
            assert r.status_code == 200, (role, r.data)

    def test_bearer_token_works(self, op_user, payload):
        token = RefreshToken.for_user(op_user).access_token
        c = APIClient()
        r = c.post(INGEST_URL, {'prospects': payload, 'dry_run': False}, format='json',
                   HTTP_AUTHORIZATION=f'Bearer {token}')
        assert r.status_code == 200, r.data
        assert r.data['created'] == 4

    def test_get_not_allowed(self, op_client):
        assert op_client.get(INGEST_URL).status_code == 405
