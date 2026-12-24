"""Prospecção Fria Outbound — Fase 1: GET discador-csv e outbound-facets.

Cobre (plano seções 4.4 e 4.5): cabeçalho exato, linha do Rodomacro, E.164,
exclusão de opt-out (status e flag), sem telefone, telefone repetido, canal
whatsapp/email fora por padrão, filtros (status, segment, city, canal), só o
funil outbound, higiene de vírgula/ponto e vírgula/aspas/fórmula, RBAC LGPD
(viewer/partner/outro setor 403), auditoria e facets (contagens, só outbound).
"""
import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient

from core.models import AuditLog
from sales.models import Prospect

User = get_user_model()

CSV_URL = '/api/v1/sales/prospects/discador-csv/'
FACETS_URL = '/api/v1/sales/prospects/outbound-facets/'
HEADER = 'nome,telefone,empresa,cidade,segmento,cnpj'


def _user(username, role, sectors=None):
    return User.objects.create_user(
        username=username, email=f'{username}@disc.test',
        password='pass12345', role=role, sectors=sectors or [],
    )


def _client(user):
    c = APIClient()
    c.force_authenticate(user=user)
    return c


@pytest.fixture
def op_user(db):
    return _user('disc_op', 'operator', ['comercial'])


@pytest.fixture
def op_client(op_user):
    return _client(op_user)


def _out(user, **kw):
    data = {
        'company_name': 'Empresa', 'contact_name': 'Contato', 'source': 'receita_federal',
        'status': 'outbound_base', 'outbound_channel': 'phone', 'created_by': user,
    }
    data.update(kw)
    return Prospect.objects.create(**data)


def _lines(resp):
    body = b''.join(resp.streaming_content) if getattr(resp, 'streaming', False) else resp.content
    text = body.decode('utf-8')
    return [ln for ln in text.split('\n') if ln]


@pytest.mark.django_db
class TestDiscadorCsv:
    def test_header_and_rodomacro_line(self, op_client, op_user):
        _out(op_user, company_name='Rodomacro Transportes Rodoviários Ltda',
             contact_name='Hamilton Jacomino', contact_phone='(16) 98168-0012',
             city='Ribeirão Preto', state='SP', segment='Transporte e logística',
             cnpj='05.549.093/0001-80')
        r = op_client.get(CSV_URL)
        assert r.status_code == 200
        assert r['Content-Type'] == 'text/csv; charset=utf-8'
        cd = r['Content-Disposition']
        assert cd.startswith('attachment; filename="discador-outbound-') and cd.endswith('.csv"')
        assert not r.content.startswith(b'\xef\xbb\xbf')  # sem BOM
        lines = _lines(r)
        assert lines[0] == HEADER
        assert lines[1] == ('Hamilton Jacomino,+5516981680012,Rodomacro Transportes Rodoviários Ltda,'
                            'Ribeirão Preto - SP,Transporte e logística,05.549.093/0001-80')
        assert len(lines) == 2

    def test_phone_fallback_chain_and_city_without_uf(self, op_client, op_user):
        _out(op_user, contact_name='', company_name='Só Empresa', contact_phone='',
             city='Franca', enrichment_data={'contact': {'mobile': '', 'landline': '(16) 3721-9000'}})
        _out(op_user, company_name='Maps', contact_phone='',
             enrichment_data={'google_maps': {'phone': '(17) 3333-2222'}})
        lines = _lines(op_client.get(CSV_URL))
        assert lines[1] == 'Só Empresa,+551637219000,Só Empresa,Franca,,'
        assert lines[2].split(',')[1] == '+551733332222'

    def test_excludes_opt_out_status_and_flag(self, op_client, op_user):
        _out(op_user, company_name='Ok', contact_phone='(11) 91111-1111')
        _out(op_user, company_name='OptStatus', contact_phone='(11) 92222-2222', status='opt_out')
        _out(op_user, company_name='OptFlag', contact_phone='(11) 93333-3333', opt_out_requested=True)
        # mesmo pedindo explicitamente opt_out no filtro
        r_all = op_client.get(CSV_URL, {'status': 'opt_out,outbound_base'})
        assert r_all.status_code == 200
        for resp in (op_client.get(CSV_URL), r_all):
            body = '\n'.join(_lines(resp))
            assert 'Ok' in body
            assert 'OptStatus' not in body and 'OptFlag' not in body

    def test_without_valid_phone_excluded(self, op_client, op_user):
        _out(op_user, company_name='SemTel', contact_phone='')
        _out(op_user, company_name='TelCurto', contact_phone='9999-0000')
        assert _lines(op_client.get(CSV_URL)) == [HEADER]

    def test_repeated_phone_keeps_first(self, op_client, op_user):
        _out(op_user, company_name='Primeira', contact_phone='(11) 91234-5678')
        _out(op_user, company_name='Segunda', contact_phone='+55 11 91234-5678')
        lines = _lines(op_client.get(CSV_URL))
        assert len(lines) == 2
        assert 'Primeira' in lines[1]

    def test_default_channel_rule(self, op_client, op_user):
        _out(op_user, company_name='Phone', contact_phone='(11) 91000-0001', outbound_channel='phone')
        _out(op_user, company_name='Multi', contact_phone='(11) 91000-0002', outbound_channel='multi')
        _out(op_user, company_name='Vazio', contact_phone='(11) 91000-0003', outbound_channel='')
        _out(op_user, company_name='Zap', contact_phone='(11) 91000-0004', outbound_channel='whatsapp')
        _out(op_user, company_name='Mail', contact_phone='(11) 91000-0005', outbound_channel='email')
        names = {ln.split(',')[2] for ln in _lines(op_client.get(CSV_URL))[1:]}
        assert names == {'Phone', 'Multi', 'Vazio'}
        zap = _lines(op_client.get(CSV_URL, {'outbound_channel': 'whatsapp'}))
        assert [ln.split(',')[2] for ln in zap[1:]] == ['Zap']

    def test_default_statuses_and_status_filter(self, op_client, op_user):
        _out(op_user, company_name='Base', contact_phone='(11) 92000-0001')
        _out(op_user, company_name='NoShow', contact_phone='(11) 92000-0002', status='no_show')
        _out(op_user, company_name='Ganho', contact_phone='(11) 92000-0003', status='won')
        _out(op_user, company_name='Conversa', contact_phone='(11) 92000-0004',
             status='outbound_in_conversation')
        default = {ln.split(',')[2] for ln in _lines(op_client.get(CSV_URL))[1:]}
        assert default == {'Base', 'NoShow', 'Conversa'}
        only = _lines(op_client.get(CSV_URL, {'status': 'won, no_show'}))
        assert {ln.split(',')[2] for ln in only[1:]} == {'Ganho', 'NoShow'}

    def test_invalid_status_or_channel_400(self, op_client):
        assert op_client.get(CSV_URL, {'status': 'xpto'}).status_code == 400
        assert op_client.get(CSV_URL, {'outbound_channel': 'pombo'}).status_code == 400

    def test_segment_and_city_filters(self, op_client, op_user):
        _out(op_user, company_name='A', contact_phone='(11) 93000-0001', segment='Metalúrgica', city='Franca')
        _out(op_user, company_name='B', contact_phone='(11) 93000-0002', segment='Estética', city='Franca')
        _out(op_user, company_name='C', contact_phone='(11) 93000-0003', segment='Metalúrgica', city='Batatais')
        seg = _lines(op_client.get(CSV_URL, {'segment': 'metalúrgica'}))
        assert {ln.split(',')[2] for ln in seg[1:]} == {'A', 'C'}
        both = _lines(op_client.get(CSV_URL, {'segment': 'Metalúrgica', 'city': 'FRANCA'}))
        assert [ln.split(',')[2] for ln in both[1:]] == ['A']

    def test_inbound_never_exported(self, op_client, op_user):
        Prospect.objects.create(company_name='Inbound', contact_name='X', contact_phone='(11) 94000-0001',
                                source='website', status='no_show', created_by=op_user)
        Prospect.objects.create(company_name='Cold', contact_name='X', contact_phone='(11) 94000-0002',
                                source='cold_outreach', status='follow_up', created_by=op_user)
        assert _lines(op_client.get(CSV_URL)) == [HEADER]

    def test_text_hygiene(self, op_client, op_user):
        _out(op_user, contact_name='=cmd|"/c calc"!A1', company_name='Silva, Souza; "Cia"\nLtda',
             contact_phone='(11) 95000-0001', city='São Paulo', state='SP', segment='+Varejo\tGeral')
        lines = _lines(op_client.get(CSV_URL))
        assert len(lines) == 2
        cols = lines[1].split(',')
        assert len(cols) == 6
        assert ';' not in lines[1] and '"' not in lines[1] and '\t' not in lines[1]
        assert cols[0] == 'cmd| /c calc !A1'
        assert cols[2] == 'Silva Souza Cia Ltda'
        assert cols[4] == 'Varejo Geral'

    def test_order_created_at_ascending(self, op_client, op_user):
        _out(op_user, company_name='Antiga', contact_phone='(11) 96000-0001')
        _out(op_user, company_name='Nova', contact_phone='(11) 96000-0002')
        lines = _lines(op_client.get(CSV_URL))
        assert [ln.split(',')[2] for ln in lines[1:]] == ['Antiga', 'Nova']

    def test_audit(self, op_client, op_user):
        _out(op_user, company_name='A', contact_phone='(11) 97000-0001')
        op_client.get(CSV_URL, {'segment': 'X'})
        op_client.get(CSV_URL)
        logs = AuditLog.objects.filter(action='prospect_discador_export').order_by('id')
        assert logs.count() == 2
        assert 'rows=0' in logs[0].details and 'segment=X' in logs[0].details
        assert 'rows=1' in logs[1].details

    @pytest.mark.parametrize('role,sectors', [
        ('viewer', []), ('partner', []), ('operator', ['financeiro']),
    ])
    def test_forbidden(self, role, sectors):
        c = _client(_user(f'disc_{role}_{"_".join(sectors) or "none"}', role, sectors))
        assert c.get(CSV_URL).status_code == 403

    def test_admin_allowed(self, db):
        assert _client(_user('disc_admin', 'admin')).get(CSV_URL).status_code == 200

    def test_anonymous_401(self, db):
        assert APIClient().get(CSV_URL).status_code == 401


@pytest.mark.django_db
class TestOutboundFacets:
    def test_counts_only_outbound(self, op_client, op_user):
        _out(op_user, segment='Metalúrgica', city='Franca', state='SP', outbound_channel='phone')
        _out(op_user, segment='Metalúrgica', city='Franca', state='SP', outbound_channel='whatsapp')
        _out(op_user, segment='Estética', city='Ribeirão Preto', state='SP', outbound_channel='')
        _out(op_user, source='website', status='outbound_prospecting', segment='Estética', city='Franca',
             state='SP', outbound_channel='phone')
        Prospect.objects.create(company_name='Inbound', contact_name='X', source='website',
                                segment='Inbound Seg', city='Inbound City', outbound_channel='email',
                                created_by=op_user)
        r = op_client.get(FACETS_URL)
        assert r.status_code == 200
        assert r.data['total'] == 4
        segs = {s['value']: s['count'] for s in r.data['segments']}
        assert segs == {'Metalúrgica': 2, 'Estética': 2}
        cities = {(c['value'], c['state']): c['count'] for c in r.data['cities']}
        assert cities == {('Franca', 'SP'): 3, ('Ribeirão Preto', 'SP'): 1}
        chans = {c['value']: (c['label'], c['count']) for c in r.data['channels']}
        assert chans == {'phone': ('Telefone', 2), 'whatsapp': ('WhatsApp', 1)}

    def test_empty(self, op_client):
        r = op_client.get(FACETS_URL)
        assert r.data == {'total': 0, 'segments': [], 'cities': [], 'channels': []}

    def test_viewer_can_read(self, db):
        assert _client(_user('fac_viewer', 'viewer')).get(FACETS_URL).status_code == 200

    def test_partner_forbidden(self, db):
        assert _client(_user('fac_partner', 'partner')).get(FACETS_URL).status_code == 403
