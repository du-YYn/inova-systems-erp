"""Prospecção Fria Outbound — Fase 1: model, serializer, filtros e helpers.

Cobre (plano seções 2, 3, 4.1, 4.2 e 4.6):
- Model: choices aditivos, status com 26 caracteres, defaults, constraint
  parcial de CNPJ, normalização do CNPJ no save() e sincronização de opt-out
  (inclusive com update_fields).
- Helpers de domínio (sales.outbound): CNPJ numérico/alfanumérico, telefone,
  higiene do texto do CSV.
- ProspectSerializer: campos novos, read-only, validação de CNPJ/UF/site e
  o campo calculado `funnel`.
- Filtros da listagem: funnel (padrão inbound), segment, city, cnpj,
  outbound_channel; detalhe/PATCH de lead outbound sem `funnel`.
- perform_update: status outbound de reunião viram temperatura quente.
"""
import pytest
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework.test import APIClient

from sales import outbound
from sales.models import Prospect

User = get_user_model()

PROSPECTS_URL = '/api/v1/sales/prospects/'

# DV válidos (algoritmo da Receita); o do Rodomacro (PDF) NÃO passa no DV.
VALID_CNPJ = '11.144.477/0001-67'
VALID_CNPJ_2 = '11.222.333/0001-81'
ALNUM_CNPJ = '12.ABC.345/01DE-35'
RODOMACRO_CNPJ = '05.549.093/0001-80'


# ─── Fixtures ────────────────────────────────────────────────────────────────

def _user(username, role, sectors=None):
    return User.objects.create_user(
        username=username, email=f'{username}@outbound.test',
        password='pass12345', role=role, sectors=sectors or [],
    )


def _client(user):
    c = APIClient()
    c.force_authenticate(user=user)
    return c


@pytest.fixture
def admin_user(db):
    return _user('ob_admin', 'admin')


@pytest.fixture
def admin_client(admin_user):
    return _client(admin_user)


def _prospect(user, **kw):
    data = {
        'company_name': 'Empresa X', 'contact_name': 'Contato',
        'source': 'website', 'status': 'new', 'created_by': user,
    }
    data.update(kw)
    return Prospect.objects.create(**data)


def _ids(resp):
    body = resp.data
    rows = body['results'] if isinstance(body, dict) and 'results' in body else body
    return {row['id'] for row in rows}


# ─── Model ───────────────────────────────────────────────────────────────────

class TestModelChoices:
    OLD_STATUSES = frozenset({
        'new', 'qualifying', 'qualified', 'meeting_invite', 'scheduled',
        'pre_meeting', 'meeting_1_done', 'tech_analysis', 'meeting_2_done',
        'proposal', 'won', 'data_collection', 'coleta_de_dados',
        'projeto_fechado', 'em_producao', 'disqualified', 'no_show',
        'follow_up', 'opt_out', 'meeting_done', 'production', 'concluded',
        'not_closed', 'lost',
    })
    OLD_SOURCES = frozenset({'website', 'referral', 'linkedin', 'event', 'cold_outreach', 'quiz', 'other'})

    def test_old_statuses_still_present(self):
        keys = {k for k, _ in Prospect.STATUS_CHOICES}
        assert self.OLD_STATUSES <= keys

    def test_outbound_statuses_added(self):
        keys = {k for k, _ in Prospect.STATUS_CHOICES}
        assert set(Prospect.OUTBOUND_STATUSES) == {
            'outbound_base', 'outbound_prospecting', 'outbound_in_conversation',
            'outbound_pre_qualified', 'outbound_meeting_scheduled',
            'outbound_meeting_confirmed',
        }
        assert set(Prospect.OUTBOUND_STATUSES) <= keys

    def test_sources_additive(self):
        keys = {k for k, _ in Prospect.SOURCE_CHOICES}
        assert self.OLD_SOURCES <= keys
        assert set(Prospect.OUTBOUND_SOURCES) == {'receita_federal', 'linkedin_outbound'}
        assert set(Prospect.OUTBOUND_SOURCES) <= keys

    def test_channel_choices(self):
        keys = {k for k, _ in Prospect.OUTBOUND_CHANNEL_CHOICES}
        assert keys == {'email', 'whatsapp', 'phone', 'social_selling', 'multi'}

    def test_status_max_length_fits_longest_choice(self):
        longest = max(len(k) for k, _ in Prospect.STATUS_CHOICES)
        assert longest == 26
        assert Prospect._meta.get_field('status').max_length >= longest


@pytest.mark.django_db
class TestModelPersistence:
    def test_long_status_persists(self, admin_user):
        p = _prospect(admin_user, status='outbound_meeting_confirmed')
        p.refresh_from_db()
        assert p.status == 'outbound_meeting_confirmed'

    def test_defaults_of_new_fields(self, admin_user):
        p = _prospect(admin_user)
        p.refresh_from_db()
        assert p.cnpj == ''
        assert p.segment == '' and p.city == '' and p.state == '' and p.website == ''
        assert p.outbound_channel == ''
        assert p.last_contact_at is None
        assert p.opt_out_requested is False
        assert p.opt_out_at is None
        assert p.enriched_at is None
        assert p.enrichment_data == {}

    def test_duplicate_cnpj_raises_integrity_error(self, admin_user):
        _prospect(admin_user, cnpj=VALID_CNPJ)
        with pytest.raises(IntegrityError), transaction.atomic():
            _prospect(admin_user, company_name='Outra', cnpj=VALID_CNPJ)

    def test_duplicate_cnpj_in_other_format_also_collides(self, admin_user):
        """save() normaliza; '11144477000167' colide com o formatado."""
        _prospect(admin_user, cnpj=VALID_CNPJ)
        with pytest.raises(IntegrityError), transaction.atomic():
            _prospect(admin_user, company_name='Outra', cnpj='11144477000167')

    def test_two_blank_cnpjs_are_fine(self, admin_user):
        _prospect(admin_user)
        _prospect(admin_user, company_name='Outra')
        assert Prospect.objects.filter(cnpj='').count() == 2

    def test_save_normalizes_cnpj(self, admin_user):
        p = _prospect(admin_user, cnpj='11144477000167')
        p.refresh_from_db()
        assert p.cnpj == VALID_CNPJ

    def test_save_normalizes_alphanumeric_lowercase(self, admin_user):
        p = _prospect(admin_user, cnpj='12abc34501de35')
        p.refresh_from_db()
        assert p.cnpj == ALNUM_CNPJ

    def test_save_keeps_malformed_cnpj_untouched(self, admin_user):
        p = _prospect(admin_user, cnpj='123')
        p.refresh_from_db()
        assert p.cnpj == '123'

    def test_status_opt_out_sets_flag_and_date(self, admin_user):
        p = _prospect(admin_user, status='opt_out')
        p.refresh_from_db()
        assert p.opt_out_requested is True
        assert p.opt_out_at is not None

    def test_flag_without_date_sets_date(self, admin_user):
        p = _prospect(admin_user, opt_out_requested=True)
        p.refresh_from_db()
        assert p.opt_out_at is not None
        assert p.status == 'new'  # flag não mexe no status

    def test_unchecking_flag_clears_date(self, admin_user):
        p = _prospect(admin_user, opt_out_requested=True)
        p.opt_out_requested = False
        p.save()
        p.refresh_from_db()
        assert p.opt_out_at is None

    def test_existing_opt_out_date_is_preserved(self, admin_user):
        when = timezone.now() - timezone.timedelta(days=10)
        p = _prospect(admin_user, opt_out_requested=True, opt_out_at=when)
        p.save()
        p.refresh_from_db()
        assert p.opt_out_at == when

    def test_update_fields_status_only_still_persists_opt_out(self, admin_user):
        """n8n grava status com update_fields: a flag/data entram junto."""
        p = _prospect(admin_user)
        p.status = 'opt_out'
        p.save(update_fields=['status', 'updated_at'])
        fresh = Prospect.objects.get(pk=p.pk)
        assert fresh.opt_out_requested is True
        assert fresh.opt_out_at is not None

    def test_update_fields_cnpj_normalized_persists(self, admin_user):
        p = _prospect(admin_user)
        p.cnpj = '11144477000167'
        p.save(update_fields=['cnpj'])
        assert Prospect.objects.get(pk=p.pk).cnpj == VALID_CNPJ

    def test_funnel_membership(self, admin_user):
        inbound = _prospect(admin_user, source='cold_outreach')
        by_source = _prospect(admin_user, source='receita_federal', status='won')
        by_status = _prospect(admin_user, source='website', status='outbound_prospecting')
        assert inbound.is_outbound is False
        assert by_source.is_outbound is True
        assert by_status.is_outbound is True
        out_ids = set(Prospect.objects.filter(Prospect.outbound_q()).values_list('id', flat=True))
        assert out_ids == {by_source.id, by_status.id}


# ─── Helpers de domínio ──────────────────────────────────────────────────────

class TestCnpjHelpers:
    @pytest.mark.parametrize('raw,expected', [
        ('11.144.477/0001-67', VALID_CNPJ),
        ('11144477000167', VALID_CNPJ),
        (' 11 144 477 0001 67 ', VALID_CNPJ),
        ('12abc34501de35', ALNUM_CNPJ),
        ('', ''),
        (None, ''),
    ])
    def test_canonical(self, raw, expected):
        assert outbound.canonical_cnpj(raw) == expected

    @pytest.mark.parametrize('raw', ['123', '1114447700016', '111444770001677', '12ABC34501DEXX', 'ABCDEFGHIJKLMN'])
    def test_canonical_malformed_is_none(self, raw):
        assert outbound.canonical_cnpj(raw) is None

    def test_dv_numeric(self):
        assert outbound.cnpj_dv_ok(VALID_CNPJ) is True
        assert outbound.cnpj_dv_ok(VALID_CNPJ_2) is True
        assert outbound.cnpj_dv_ok(RODOMACRO_CNPJ) is False

    def test_dv_alphanumeric(self):
        assert outbound.cnpj_dv_ok(ALNUM_CNPJ) is True
        assert outbound.cnpj_dv_ok('12.ABC.345/01DE-36') is False

    def test_dv_rejects_repeated_digits(self):
        assert outbound.cnpj_dv_ok('00.000.000/0000-00') is False
        assert outbound.cnpj_dv_ok('11.111.111/1111-11') is False


class TestPhoneHelpers:
    @pytest.mark.parametrize('raw,expected', [
        ('(16) 98168-0012', '16981680012'),
        ('+55 16 98168-0012', '16981680012'),
        ('5516981680012', '16981680012'),
        ('016 3626-4212', '1636264212'),
        ('(16) 3626-4212', '1636264212'),
        ('98168-0012', ''),       # sem DDD
        ('', ''),
        (None, ''),
        ('abc', ''),
        ('123456789012345', ''),  # longo demais
    ])
    def test_normalize(self, raw, expected):
        assert outbound.normalize_phone(raw) == expected

    def test_e164(self):
        assert outbound.phone_e164('(16) 98168-0012') == '+5516981680012'
        assert outbound.phone_e164('16 3626 4212') == '+551636264212'
        assert outbound.phone_e164('123') == ''


class TestCsvHygiene:
    @pytest.mark.parametrize('raw,expected', [
        ('Silva, Souza; e "Cia"', 'Silva Souza e Cia'),
        ('linha1\r\nlinha2\tfim', 'linha1 linha2 fim'),
        ('=HYPERLINK("x")', 'HYPERLINK( x )'),
        ('+-@=cmd', 'cmd'),
        ('  - traço ', 'traço'),
        ('Ana-Maria', 'Ana-Maria'),
        ('', ''),
        (None, ''),
    ])
    def test_clean(self, raw, expected):
        assert outbound.csv_clean(raw) == expected


# ─── Serializer (via API) ────────────────────────────────────────────────────

NEW_FIELDS = (
    'cnpj', 'segment', 'city', 'state', 'website', 'outbound_channel',
    'last_contact_at', 'opt_out_requested', 'opt_out_at', 'enriched_at',
    'enrichment_data', 'funnel',
)


@pytest.mark.django_db
class TestSerializer:
    def test_new_fields_exposed_and_funnel(self, admin_client, admin_user):
        p = _prospect(admin_user, source='receita_federal', status='outbound_base',
                      cnpj=VALID_CNPJ, enrichment_data={'company': {'segment': 'X'}})
        r = admin_client.get(f'{PROSPECTS_URL}{p.id}/')
        assert r.status_code == 200, r.data
        for field in NEW_FIELDS:
            assert field in r.data, field
        assert r.data['funnel'] == 'outbound'
        assert r.data['cnpj'] == VALID_CNPJ
        assert r.data['enrichment_data'] == {'company': {'segment': 'X'}}

    def test_funnel_inbound(self, admin_client, admin_user):
        p = _prospect(admin_user, source='cold_outreach')
        r = admin_client.get(f'{PROSPECTS_URL}{p.id}/')
        assert r.data['funnel'] == 'inbound'

    def test_read_only_fields_ignored_on_patch(self, admin_client, admin_user):
        p = _prospect(admin_user, enrichment_data={'company': {'segment': 'Original'}})
        r = admin_client.patch(f'{PROSPECTS_URL}{p.id}/', {
            'enrichment_data': {'hack': True},
            'enriched_at': '2020-01-01T00:00:00Z',
            'opt_out_at': '2020-01-01T00:00:00Z',
            'funnel': 'outbound',
        }, format='json')
        assert r.status_code == 200, r.data
        p.refresh_from_db()
        assert p.enrichment_data == {'company': {'segment': 'Original'}}
        assert p.enriched_at is None
        assert p.opt_out_at is None

    def test_create_with_valid_cnpj_formats_it(self, admin_client):
        r = admin_client.post(PROSPECTS_URL, {
            'company_name': 'Nova', 'contact_name': 'C', 'source': 'receita_federal',
            'status': 'outbound_base', 'cnpj': '11144477000167', 'state': 'sp',
            'website': 'empresa.com.br', 'outbound_channel': 'phone',
            'segment': 'Metalúrgica', 'city': 'Franca',
        }, format='json')
        assert r.status_code == 201, r.data
        assert r.data['cnpj'] == VALID_CNPJ
        assert r.data['state'] == 'SP'
        assert r.data['website'] == 'https://empresa.com.br'
        assert r.data['funnel'] == 'outbound'

    def test_create_alphanumeric_cnpj(self, admin_client):
        r = admin_client.post(PROSPECTS_URL, {
            'company_name': 'Alfa', 'contact_name': 'C', 'cnpj': '12abc34501de35',
        }, format='json')
        assert r.status_code == 201, r.data
        assert r.data['cnpj'] == ALNUM_CNPJ

    @pytest.mark.parametrize('bad', ['123', '11.144.477/0001-68', '00000000000000', '12ABC34501DEXX'])
    def test_invalid_cnpj_400(self, admin_client, bad):
        r = admin_client.post(PROSPECTS_URL, {
            'company_name': 'Ruim', 'contact_name': 'C', 'cnpj': bad,
        }, format='json')
        assert r.status_code == 400
        assert 'cnpj' in r.data

    def test_duplicate_cnpj_400_friendly(self, admin_client, admin_user):
        _prospect(admin_user, cnpj=VALID_CNPJ)
        r = admin_client.post(PROSPECTS_URL, {
            'company_name': 'Dup', 'contact_name': 'C', 'cnpj': '11144477000167',
        }, format='json')
        assert r.status_code == 400
        assert 'Já existe um prospect com este CNPJ.' in str(r.data['cnpj'])

    def test_patch_same_cnpj_on_itself_ok(self, admin_client, admin_user):
        p = _prospect(admin_user, cnpj=VALID_CNPJ)
        r = admin_client.patch(f'{PROSPECTS_URL}{p.id}/', {'cnpj': VALID_CNPJ}, format='json')
        assert r.status_code == 200, r.data

    def test_patch_other_field_keeps_invalid_dv_cnpj(self, admin_client, admin_user):
        """DV inválido gravado pela ingestão não trava edição de outro campo."""
        p = _prospect(admin_user, cnpj=RODOMACRO_CNPJ, source='receita_federal')
        r = admin_client.patch(f'{PROSPECTS_URL}{p.id}/', {
            'cnpj': RODOMACRO_CNPJ, 'segment': 'Transporte',
        }, format='json')
        assert r.status_code == 200, r.data
        p.refresh_from_db()
        assert p.segment == 'Transporte'

    def test_patch_new_cnpj_with_invalid_dv_400(self, admin_client, admin_user):
        p = _prospect(admin_user, cnpj=VALID_CNPJ)
        r = admin_client.patch(f'{PROSPECTS_URL}{p.id}/', {'cnpj': RODOMACRO_CNPJ}, format='json')
        assert r.status_code == 400
        assert 'cnpj' in r.data

    def test_blank_cnpj_allowed(self, admin_client, admin_user):
        p = _prospect(admin_user, cnpj=VALID_CNPJ)
        r = admin_client.patch(f'{PROSPECTS_URL}{p.id}/', {'cnpj': ''}, format='json')
        assert r.status_code == 200, r.data
        p.refresh_from_db()
        assert p.cnpj == ''

    @pytest.mark.parametrize('bad', ['São Paulo', 'S1', 'X'])
    def test_invalid_state_400(self, admin_client, bad):
        r = admin_client.post(PROSPECTS_URL, {
            'company_name': 'UF', 'contact_name': 'C', 'state': bad,
        }, format='json')
        assert r.status_code == 400
        assert 'state' in r.data

    @pytest.mark.parametrize('bad', ['javascript:alert(1)', 'ftp://x.com', 'not a url'])
    def test_invalid_website_400(self, admin_client, bad):
        r = admin_client.post(PROSPECTS_URL, {
            'company_name': 'Site', 'contact_name': 'C', 'website': bad,
        }, format='json')
        assert r.status_code == 400
        assert 'website' in r.data

    def test_invalid_channel_400(self, admin_client):
        r = admin_client.post(PROSPECTS_URL, {
            'company_name': 'Canal', 'contact_name': 'C', 'outbound_channel': 'pombo',
        }, format='json')
        assert r.status_code == 400
        assert 'outbound_channel' in r.data

    def test_opt_out_checkbox_sets_date(self, admin_client, admin_user):
        p = _prospect(admin_user)
        r = admin_client.patch(f'{PROSPECTS_URL}{p.id}/', {'opt_out_requested': True}, format='json')
        assert r.status_code == 200, r.data
        assert r.data['opt_out_requested'] is True
        assert r.data['opt_out_at'] is not None


# ─── Filtros (D2) ────────────────────────────────────────────────────────────

@pytest.mark.django_db
class TestFunnelFilters:
    @pytest.fixture
    def leads(self, admin_user):
        return {
            'inbound': _prospect(admin_user, company_name='Inbound Web'),
            'cold': _prospect(admin_user, company_name='Cold Antigo', source='cold_outreach'),
            'rfb': _prospect(admin_user, company_name='RFB', source='receita_federal',
                             status='outbound_base', segment='Metalúrgica', city='Franca',
                             state='SP', cnpj=VALID_CNPJ, outbound_channel='phone'),
            'li': _prospect(admin_user, company_name='LinkedIn Out', source='linkedin_outbound',
                            status='won', segment='Estética', city='Ribeirão Preto',
                            outbound_channel='whatsapp'),
            'by_status': _prospect(admin_user, company_name='Status Out', source='website',
                                   status='outbound_prospecting', cnpj=VALID_CNPJ_2),
        }

    def test_default_is_inbound(self, admin_client, leads):
        r = admin_client.get(PROSPECTS_URL)
        assert r.status_code == 200
        assert _ids(r) == {leads['inbound'].id, leads['cold'].id}

    def test_funnel_inbound(self, admin_client, leads):
        r = admin_client.get(PROSPECTS_URL, {'funnel': 'inbound'})
        assert _ids(r) == {leads['inbound'].id, leads['cold'].id}

    def test_funnel_outbound(self, admin_client, leads):
        r = admin_client.get(PROSPECTS_URL, {'funnel': 'outbound'})
        assert _ids(r) == {leads['rfb'].id, leads['li'].id, leads['by_status'].id}

    def test_funnel_all(self, admin_client, leads):
        r = admin_client.get(PROSPECTS_URL, {'funnel': 'all'})
        assert _ids(r) == {p.id for p in leads.values()}

    def test_funnel_invalid_400(self, admin_client, leads):
        r = admin_client.get(PROSPECTS_URL, {'funnel': 'xpto'})
        assert r.status_code == 400
        assert 'funnel' in r.data

    def test_segment_iexact(self, admin_client, leads):
        r = admin_client.get(PROSPECTS_URL, {'funnel': 'outbound', 'segment': 'metalúrgica'})
        assert _ids(r) == {leads['rfb'].id}

    def test_city_iexact(self, admin_client, leads):
        r = admin_client.get(PROSPECTS_URL, {'funnel': 'outbound', 'city': 'ribeirão preto'})
        assert _ids(r) == {leads['li'].id}

    def test_cnpj_formatted_and_digits(self, admin_client, leads):
        r1 = admin_client.get(PROSPECTS_URL, {'funnel': 'all', 'cnpj': VALID_CNPJ})
        r2 = admin_client.get(PROSPECTS_URL, {'funnel': 'all', 'cnpj': '11144477000167'})
        assert _ids(r1) == {leads['rfb'].id}
        assert _ids(r2) == {leads['rfb'].id}

    def test_cnpj_partial_icontains(self, admin_client, leads):
        r = admin_client.get(PROSPECTS_URL, {'funnel': 'all', 'cnpj': '11.222'})
        assert _ids(r) == {leads['by_status'].id}

    def test_outbound_channel(self, admin_client, leads):
        r = admin_client.get(PROSPECTS_URL, {'funnel': 'outbound', 'outbound_channel': 'whatsapp'})
        assert _ids(r) == {leads['li'].id}

    def test_status_filter_still_works(self, admin_client, leads):
        r = admin_client.get(PROSPECTS_URL, {'funnel': 'outbound', 'status': 'won'})
        assert _ids(r) == {leads['li'].id}

    def test_detail_of_outbound_without_funnel(self, admin_client, leads):
        r = admin_client.get(f"{PROSPECTS_URL}{leads['rfb'].id}/")
        assert r.status_code == 200

    def test_patch_outbound_without_funnel(self, admin_client, leads):
        r = admin_client.patch(f"{PROSPECTS_URL}{leads['rfb'].id}/",
                               {'status': 'outbound_prospecting'}, format='json')
        assert r.status_code == 200, r.data
        leads['rfb'].refresh_from_db()
        assert leads['rfb'].status == 'outbound_prospecting'

    def test_pipeline_default_inbound(self, admin_client, leads):
        r = admin_client.get(f'{PROSPECTS_URL}pipeline/')
        assert r.status_code == 200
        counts = {row['status']: row['count'] for row in r.data}
        assert counts['new'] == 2
        assert counts['won'] == 0  # o 'won' outbound não entra no padrão
        assert 'outbound_base' not in counts

    def test_pipeline_outbound(self, admin_client, leads):
        r = admin_client.get(f'{PROSPECTS_URL}pipeline/', {'funnel': 'outbound'})
        counts = {row['status']: row['count'] for row in r.data}
        assert counts['outbound_base'] == 1
        assert counts['outbound_prospecting'] == 1
        assert counts['won'] == 1
        assert 'new' not in counts

    def test_pipeline_invalid_funnel_400(self, admin_client, leads):
        r = admin_client.get(f'{PROSPECTS_URL}pipeline/', {'funnel': 'nope'})
        assert r.status_code == 400


# ─── perform_update ──────────────────────────────────────────────────────────

@pytest.mark.django_db
class TestHotStatuses:
    @pytest.mark.parametrize('target', ['outbound_meeting_scheduled', 'outbound_meeting_confirmed'])
    def test_meeting_statuses_turn_hot(self, admin_client, admin_user, target):
        p = _prospect(admin_user, source='receita_federal', status='outbound_pre_qualified',
                      temperature='cold')
        r = admin_client.patch(f'{PROSPECTS_URL}{p.id}/', {'status': target}, format='json')
        assert r.status_code == 200, r.data
        p.refresh_from_db()
        assert p.temperature == 'hot'

    def test_other_outbound_status_keeps_temperature(self, admin_client, admin_user):
        p = _prospect(admin_user, source='receita_federal', status='outbound_base',
                      temperature='cold')
        r = admin_client.patch(f'{PROSPECTS_URL}{p.id}/', {'status': 'outbound_in_conversation'}, format='json')
        assert r.status_code == 200
        p.refresh_from_db()
        assert p.temperature == 'cold'

    def test_free_transition_to_outbound_status(self, admin_client, admin_user):
        p = _prospect(admin_user, status='new')
        r = admin_client.patch(f'{PROSPECTS_URL}{p.id}/', {'status': 'outbound_meeting_confirmed'}, format='json')
        assert r.status_code == 200, r.data
