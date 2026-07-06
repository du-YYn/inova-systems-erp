"""Proposta em 2 momentos — Planejado × Realizado (Parte 1 Comercial).

B1 — fundação (spec 2026-07-04 + arquitetura v3 §1/§3):
  - Campos novos: Proposal.table_value / discount_margin_pct / inclusions /
    closed_value_at; ProposalPaymentPlan.one_time_mode / one_time_entry_amount /
    split_start_pct / final_on_delivery / card_interest_mode / card_fee_pct.
  - Migration 0038 ADITIVA pura (só AddField com defaults seguros).
  - Serializers expõem os campos (write no create/update, semânticas D2) +
    propriedades derivadas floor_value/discount_pct (read-only).
  - R3: PATCH {'status': 'approved'|'converted'} → 400 (só as actions mudam).
  - R4: tabela/margem fora do draft só por gestor; toda mudança emite
    AuditLog proposal_margin_changed.
  - R8: total_value / payment_plan.one_time_amount / plan_type fora do draft em
    proposta COM tabela só por gestor; toda mudança efetiva (qualquer proposta)
    emite AuditLog proposal_value_changed.

Spec: docs/superpowers/specs/2026-07-04-proposta-planejado-realizado-design.md
Arquitetura: docs/superpowers/plans/2026-07-04-proposta-parte1-arquitetura.md
"""
import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from core.models import AuditLog
from finance.models import ClientCost
from sales.models import (
    Customer, Prospect, Proposal, ProposalPaymentPlan,
)

User = get_user_model()

PROPOSALS_URL = '/api/v1/sales/proposals/'

DEFAULT_INCLUSIONS = [
    {'name': 'Servidor', 'status': 'incluso'},
    {'name': 'Domínio', 'status': 'cliente_paga'},
    {'name': 'Suporte', 'status': 'incluso'},
    {'name': 'Treinamento', 'status': 'nao_tem'},
]


# ─── Fixtures ────────────────────────────────────────────────────────────────

@pytest.fixture
def admin_user(db):
    return User.objects.create_user(
        username='admin_ppr', email='admin@ppr.com',
        password='admin_pass_123', role='admin',
    )


@pytest.fixture
def manager_user(db):
    return User.objects.create_user(
        username='manager_ppr', email='manager@ppr.com',
        password='manager_pass_123', role='manager',
        sectors=['comercial'],  # RBAC por setor no Comercial
    )


@pytest.fixture
def operator_user(db):
    return User.objects.create_user(
        username='operator_ppr', email='operator@ppr.com',
        password='operator_pass_123', role='operator',
        sectors=['comercial'],  # RBAC por setor no Comercial
    )


@pytest.fixture
def operator2_user(db):
    """Segundo operator — contorna o guard S7B.3 (self-approval) nos cenários
    de ataque do B2 (um cria, o outro aprova)."""
    return User.objects.create_user(
        username='operator2_ppr', email='operator2@ppr.com',
        password='operator2_pass_123', role='operator',
        sectors=['comercial'],
    )


@pytest.fixture
def admin_client(admin_user):
    client = APIClient()
    client.force_authenticate(user=admin_user)
    return client


@pytest.fixture
def manager_client(manager_user):
    client = APIClient()
    client.force_authenticate(user=manager_user)
    return client


@pytest.fixture
def operator_client(operator_user):
    client = APIClient()
    client.force_authenticate(user=operator_user)
    return client


@pytest.fixture
def operator2_client(operator2_user):
    client = APIClient()
    client.force_authenticate(user=operator2_user)
    return client


@pytest.fixture
def customer(admin_user):
    return Customer.objects.create(
        company_name='Planejado Realizado LTDA',
        email='cliente@ppr.com',
        created_by=admin_user,
    )


@pytest.fixture
def prospect(admin_user, customer):
    return Prospect.objects.create(
        customer=customer,
        company_name='Planejado Realizado LTDA',
        contact_name='Contato PPR',
        contact_email='contato@ppr.com',
        source='website',
        status='proposal',
        created_by=admin_user,
    )


def make_proposal(prospect, user, plan_type=None, status='sent',
                  table_value=None, discount_margin_pct=Decimal('0'),
                  total_value=Decimal('10000'), **plan_kwargs):
    proposal = Proposal.objects.create(
        prospect=prospect,
        number=f'P-{uuid.uuid4().hex[:12]}',  # <= 20 chars (Proposal.number)
        title='Proposta Planejado x Realizado',
        proposal_type='software_dev',
        billing_type='fixed',
        total_value=total_value,
        table_value=table_value,
        discount_margin_pct=discount_margin_pct,
        status=status,
        valid_until=date.today() + timedelta(days=30),
        created_by=user,
    )
    if plan_type is not None:
        defaults = dict(
            proposal=proposal,
            plan_type=plan_type,
            one_time_amount=total_value,
            one_time_method='pix',
            one_time_installments=1,
            recurring_amount=Decimal('0'),
        )
        defaults.update(plan_kwargs)
        ProposalPaymentPlan.objects.create(**defaults)
    return proposal


def _payload(prospect, **overrides):
    data = {
        'prospect': prospect.id,
        'title': 'Proposta ERP',
        'proposal_type': 'software_dev',
    }
    data.update(overrides)
    return data


def _dec(value):
    return Decimal(str(value))


def _approve_url(proposal):
    return f'{PROPOSALS_URL}{proposal.id}/approve/'


# ─── Criação (planejado) ─────────────────────────────────────────────────────

@pytest.mark.django_db
class TestCriacaoPlanejado:
    def test_create_with_table_margin_inclusions_persists(
        self, admin_client, prospect,
    ):
        payload = _payload(
            prospect,
            table_value='57000.00',
            discount_margin_pct='10.00',
            inclusions=DEFAULT_INCLUSIONS,
            payment_plan={
                'plan_type': 'one_time',
                'one_time_amount': '57000.00',
                'one_time_method': 'pix',
            },
        )
        r = admin_client.post(PROPOSALS_URL, payload, format='json')
        assert r.status_code == status.HTTP_201_CREATED, r.data
        assert _dec(r.data['table_value']) == Decimal('57000.00')
        assert _dec(r.data['discount_margin_pct']) == Decimal('10.00')
        assert r.data['inclusions'] == DEFAULT_INCLUSIONS
        # Piso = 57000 × (1 − 10/100) = 51300.00
        assert _dec(r.data['floor_value']) == Decimal('51300.00')
        # Sem fechamento registrado -> discount_pct null
        assert r.data['discount_pct'] is None
        assert r.data['closed_value_at'] is None

        proposal = Proposal.objects.get(id=r.data['id'])
        assert proposal.table_value == Decimal('57000.00')
        assert proposal.discount_margin_pct == Decimal('10.00')
        assert proposal.inclusions == DEFAULT_INCLUSIONS
        assert proposal.closed_value_at is None

    def test_floor_value_reflects_margin(self, admin_client, prospect):
        payload = _payload(
            prospect, table_value='50000.00', discount_margin_pct='20',
        )
        r = admin_client.post(PROPOSALS_URL, payload, format='json')
        assert r.status_code == status.HTTP_201_CREATED, r.data
        assert _dec(r.data['floor_value']) == Decimal('40000.00')

    @pytest.mark.parametrize('bad_inclusions', [
        [{'status': 'incluso'}],                          # sem name
        [{'name': '', 'status': 'incluso'}],              # name vazio
        [{'name': 'X' * 121, 'status': 'incluso'}],       # name > 120 chars
        ['servidor'],                                      # item não-dict
        [{'name': 'Servidor', 'status': 'gratis'}],       # status inválido
    ])
    def test_inclusions_invalid_item_400(
        self, admin_client, prospect, bad_inclusions,
    ):
        payload = _payload(
            prospect, table_value='10000.00', inclusions=bad_inclusions,
        )
        r = admin_client.post(PROPOSALS_URL, payload, format='json')
        assert r.status_code == status.HTTP_400_BAD_REQUEST, r.data

    @pytest.mark.parametrize('bad_margin', ['-1', '100.01'])
    def test_discount_margin_out_of_range_400(
        self, admin_client, prospect, bad_margin,
    ):
        payload = _payload(
            prospect, table_value='10000.00', discount_margin_pct=bad_margin,
        )
        r = admin_client.post(PROPOSALS_URL, payload, format='json')
        assert r.status_code == status.HTTP_400_BAD_REQUEST, r.data

    @pytest.mark.parametrize('bad_table', ['0', '-10'])
    def test_table_value_not_positive_400(
        self, admin_client, prospect, bad_table,
    ):
        payload = _payload(prospect, table_value=bad_table)
        r = admin_client.post(PROPOSALS_URL, payload, format='json')
        assert r.status_code == status.HTTP_400_BAD_REQUEST, r.data

    def test_so_mensal_sem_tabela_ok(self, admin_client, prospect):
        """Só Mensal não tem tabela/margem (D2) — cria sem table_value."""
        payload = _payload(prospect, payment_plan={
            'plan_type': 'recurring_only',
            'recurring_amount': '3500.00',
            'recurring_method': 'boleto',
            'recurring_duration_months': 12,
        })
        r = admin_client.post(PROPOSALS_URL, payload, format='json')
        assert r.status_code == status.HTTP_201_CREATED, r.data
        assert r.data['table_value'] is None
        assert r.data['floor_value'] is None
        assert r.data['discount_pct'] is None

    def test_read_only_derived_fields_ignored_on_input(
        self, admin_client, prospect,
    ):
        """closed_value_at/floor_value/discount_pct são de sistema (read-only):
        vindos no payload, são IGNORADOS — nunca gravados pelo create."""
        payload = _payload(
            prospect,
            table_value='10000.00',
            closed_value_at='2026-01-01T00:00:00Z',
            floor_value='1.00',
            discount_pct='99.99',
        )
        r = admin_client.post(PROPOSALS_URL, payload, format='json')
        assert r.status_code == status.HTTP_201_CREATED, r.data
        proposal = Proposal.objects.get(id=r.data['id'])
        assert proposal.closed_value_at is None
        assert r.data['closed_value_at'] is None
        # floor_value é derivado da tabela/margem reais, não do payload
        assert _dec(r.data['floor_value']) == Decimal('10000.00')
        assert r.data['discount_pct'] is None


# ─── ProposalPaymentPlan — modos do pagamento Único (D5) ─────────────────────

@pytest.mark.django_db
class TestPaymentPlanModos:
    def _create(self, client, prospect, plan_overrides=None, **payload_overrides):
        plan = {
            'plan_type': 'one_time',
            'one_time_amount': '57000.00',
            'one_time_method': 'pix',
            'one_time_installments': 4,
        }
        plan.update(plan_overrides or {})
        payload = _payload(
            prospect, table_value='57000.00', payment_plan=plan,
            **payload_overrides,
        )
        return client.post(PROPOSALS_URL, payload, format='json')

    def test_entrada_parcelas_fields_persist(self, admin_client, prospect):
        r = self._create(admin_client, prospect, {
            'one_time_mode': 'entrada_parcelas',
            'one_time_entry_amount': '20000.00',
        })
        assert r.status_code == status.HTTP_201_CREATED, r.data
        plan = ProposalPaymentPlan.objects.get(proposal_id=r.data['id'])
        assert plan.one_time_mode == 'entrada_parcelas'
        assert plan.one_time_entry_amount == Decimal('20000.00')
        assert plan.final_on_delivery is False
        assert r.data['payment_plan']['one_time_mode'] == 'entrada_parcelas'
        assert _dec(r.data['payment_plan']['one_time_entry_amount']) == (
            Decimal('20000.00')
        )

    def test_metade_entrega_seta_final_on_delivery(
        self, admin_client, prospect,
    ):
        """one_time_mode=metade_entrega -> final_on_delivery=True automático
        (a parcela final vence no gatilho da entrega — fase Financeiro consome)."""
        r = self._create(admin_client, prospect, {
            'one_time_mode': 'metade_entrega',
            'split_start_pct': '50',
        })
        assert r.status_code == status.HTTP_201_CREATED, r.data
        plan = ProposalPaymentPlan.objects.get(proposal_id=r.data['id'])
        assert plan.one_time_mode == 'metade_entrega'
        assert plan.split_start_pct == Decimal('50')
        assert plan.final_on_delivery is True

    def test_cartao_com_juros_persist(self, admin_client, prospect):
        r = self._create(admin_client, prospect, {
            'one_time_mode': 'cartao',
            'one_time_method': 'credit_card',
            'card_interest_mode': 'com',
            'card_fee_pct': '3.49',
        })
        assert r.status_code == status.HTTP_201_CREATED, r.data
        plan = ProposalPaymentPlan.objects.get(proposal_id=r.data['id'])
        assert plan.card_interest_mode == 'com'
        assert plan.card_fee_pct == Decimal('3.49')

    def test_modo_invalido_400(self, admin_client, prospect):
        r = self._create(admin_client, prospect, {
            'one_time_mode': 'parcelado_magico',
        })
        assert r.status_code == status.HTTP_400_BAD_REQUEST, r.data

    @pytest.mark.parametrize('entry', ['57000.00', '60000.00'])
    def test_entrada_maior_ou_igual_total_400(
        self, admin_client, prospect, entry,
    ):
        r = self._create(admin_client, prospect, {
            'one_time_mode': 'entrada_parcelas',
            'one_time_entry_amount': entry,
        })
        assert r.status_code == status.HTTP_400_BAD_REQUEST, r.data

    @pytest.mark.parametrize('split', ['0', '101'])
    def test_split_start_pct_fora_do_range_400(
        self, admin_client, prospect, split,
    ):
        r = self._create(admin_client, prospect, {
            'one_time_mode': 'metade_entrega',
            'split_start_pct': split,
        })
        assert r.status_code == status.HTTP_400_BAD_REQUEST, r.data


# ─── Semântica por forma (D2) ────────────────────────────────────────────────

@pytest.mark.django_db
class TestSemanticaPorForma:
    def test_unico_total_value_igual_one_time(self, admin_client, prospect):
        payload = _payload(
            prospect, table_value='57000.00', discount_margin_pct='10',
            payment_plan={
                'plan_type': 'one_time',
                'one_time_amount': '57000.00',
                'one_time_method': 'pix',
            },
        )
        r = admin_client.post(PROPOSALS_URL, payload, format='json')
        assert r.status_code == status.HTTP_201_CREATED, r.data
        assert _dec(r.data['total_value']) == Decimal('57000.00')
        plan = ProposalPaymentPlan.objects.get(proposal_id=r.data['id'])
        assert plan.one_time_amount == Decimal('57000.00')

    def test_setup_mais_mensal_tabela_do_setup_mensalidade_intacta(
        self, admin_client, prospect,
    ):
        """Setup+Mensal: table_value é a tabela do SETUP; a mensalidade fica
        em recurring_amount SEM desconto (D2) e fora do total_value."""
        payload = _payload(
            prospect, table_value='20000.00', discount_margin_pct='10',
            payment_plan={
                'plan_type': 'setup_plus_recurring',
                'one_time_amount': '20000.00',
                'one_time_method': 'pix',
                'recurring_amount': '5000.00',
                'recurring_method': 'boleto',
                'recurring_duration_months': 12,
            },
        )
        r = admin_client.post(PROPOSALS_URL, payload, format='json')
        assert r.status_code == status.HTTP_201_CREATED, r.data
        assert _dec(r.data['total_value']) == Decimal('20000.00')
        assert _dec(r.data['floor_value']) == Decimal('18000.00')
        plan = ProposalPaymentPlan.objects.get(proposal_id=r.data['id'])
        assert plan.recurring_amount == Decimal('5000.00')

    def test_so_mensal_total_zero(self, admin_client, prospect):
        payload = _payload(prospect, payment_plan={
            'plan_type': 'recurring_only',
            'recurring_amount': '3500.00',
            'recurring_method': 'boleto',
        })
        r = admin_client.post(PROPOSALS_URL, payload, format='json')
        assert r.status_code == status.HTTP_201_CREATED, r.data
        assert _dec(r.data['total_value']) == Decimal('0')


# ─── Propriedades derivadas: floor_value / closed_value / discount_pct ───────

@pytest.mark.django_db
class TestDerivedProperties:
    def test_floor_value_property(self, prospect, admin_user):
        p = make_proposal(
            prospect, admin_user,
            table_value=Decimal('57000'), discount_margin_pct=Decimal('10'),
        )
        assert p.floor_value == Decimal('51300.00')

    def test_floor_value_none_sem_tabela(self, prospect, admin_user):
        p = make_proposal(prospect, admin_user)
        assert p.floor_value is None

    def test_discount_pct_57k_para_38k(self, prospect, admin_user):
        """Caso Barter: tabela 57k, fechado 38k -> 33.33% de desconto."""
        p = make_proposal(
            prospect, admin_user, plan_type='one_time',
            table_value=Decimal('57000'), total_value=Decimal('38000'),
        )
        p.closed_value_at = timezone.now()
        p.save(update_fields=['closed_value_at'])
        assert p.discount_pct == Decimal('33.33')

    def test_discount_pct_negativo_fechou_acima(self, prospect, admin_user):
        p = make_proposal(
            prospect, admin_user, plan_type='one_time',
            table_value=Decimal('57000'), total_value=Decimal('60000'),
        )
        p.closed_value_at = timezone.now()
        p.save(update_fields=['closed_value_at'])
        assert p.discount_pct == Decimal('-5.26')

    def test_discount_pct_null_pre_fechamento(self, prospect, admin_user):
        p = make_proposal(
            prospect, admin_user, plan_type='one_time',
            table_value=Decimal('57000'), total_value=Decimal('38000'),
        )
        assert p.closed_value_at is None
        assert p.discount_pct is None

    def test_discount_pct_null_sem_tabela(self, prospect, admin_user):
        p = make_proposal(prospect, admin_user, plan_type='one_time')
        p.closed_value_at = timezone.now()
        p.save(update_fields=['closed_value_at'])
        assert p.discount_pct is None

    def test_discount_pct_null_recurring_only(self, prospect, admin_user):
        """Só Mensal: closed_value é None (sem componente one-time) ->
        discount_pct None mesmo com fechamento registrado."""
        p = make_proposal(
            prospect, admin_user, plan_type='recurring_only',
            table_value=Decimal('10000'), total_value=Decimal('0'),
            one_time_amount=Decimal('0'),
            recurring_amount=Decimal('3500'),
        )
        p.closed_value_at = timezone.now()
        p.save(update_fields=['closed_value_at'])
        assert p.closed_value is None
        assert p.discount_pct is None

    def test_closed_value_e_total_para_one_time(self, prospect, admin_user):
        p = make_proposal(
            prospect, admin_user, plan_type='one_time',
            table_value=Decimal('57000'), total_value=Decimal('38000'),
        )
        assert p.closed_value == Decimal('38000')


# ─── R3 · Guard de transição de status via PATCH ─────────────────────────────

@pytest.mark.django_db
class TestStatusTransitionGuardR3:
    @pytest.mark.parametrize('client_fixture', [
        'operator_client', 'manager_client', 'admin_client',
    ])
    @pytest.mark.parametrize('target', ['approved', 'converted'])
    def test_patch_para_approved_converted_400_qualquer_role(
        self, request, prospect, admin_user, client_fixture, target,
    ):
        client = request.getfixturevalue(client_fixture)
        p = make_proposal(prospect, admin_user, plan_type='one_time')
        r = client.patch(
            f'{PROPOSALS_URL}{p.id}/', {'status': target}, format='json',
        )
        assert r.status_code == status.HTTP_400_BAD_REQUEST, r.data
        p.refresh_from_db()
        assert p.status == 'sent'

    def test_patch_para_negotiation_200(self, admin_client, prospect, admin_user):
        p = make_proposal(prospect, admin_user, plan_type='one_time')
        r = admin_client.patch(
            f'{PROPOSALS_URL}{p.id}/', {'status': 'negotiation'}, format='json',
        )
        assert r.status_code == status.HTTP_200_OK, r.data
        p.refresh_from_db()
        assert p.status == 'negotiation'


# ─── R4 · Governança de tabela/margem ────────────────────────────────────────

@pytest.mark.django_db
class TestMargemGovernanceR4:
    def test_operator_patch_margem_em_draft_200_com_audit(
        self, operator_client, prospect, admin_user,
    ):
        p = make_proposal(
            prospect, admin_user, status='draft',
            table_value=Decimal('10000'), discount_margin_pct=Decimal('10'),
        )
        r = operator_client.patch(
            f'{PROPOSALS_URL}{p.id}/',
            {'discount_margin_pct': '25'}, format='json',
        )
        assert r.status_code == status.HTTP_200_OK, r.data
        p.refresh_from_db()
        assert p.discount_margin_pct == Decimal('25')
        entry = AuditLog.objects.filter(
            action='proposal_margin_changed', resource_id=str(p.id),
        ).first()
        assert entry is not None
        assert _dec(entry.old_value['discount_margin_pct']) == Decimal('10')
        assert _dec(entry.new_value['discount_margin_pct']) == Decimal('25')

    @pytest.mark.parametrize('field,value', [
        ('discount_margin_pct', '50'),
        ('table_value', '5000.00'),
    ])
    def test_operator_patch_tabela_margem_em_sent_400(
        self, operator_client, prospect, admin_user, field, value,
    ):
        p = make_proposal(
            prospect, admin_user, status='sent',
            table_value=Decimal('10000'), discount_margin_pct=Decimal('10'),
        )
        r = operator_client.patch(
            f'{PROPOSALS_URL}{p.id}/', {field: value}, format='json',
        )
        assert r.status_code == status.HTTP_400_BAD_REQUEST, r.data
        p.refresh_from_db()
        assert p.table_value == Decimal('10000')
        assert p.discount_margin_pct == Decimal('10')

    def test_manager_patch_margem_em_sent_200_com_audit(
        self, manager_client, prospect, admin_user,
    ):
        p = make_proposal(
            prospect, admin_user, status='sent',
            table_value=Decimal('10000'), discount_margin_pct=Decimal('10'),
        )
        r = manager_client.patch(
            f'{PROPOSALS_URL}{p.id}/',
            {'discount_margin_pct': '30'}, format='json',
        )
        assert r.status_code == status.HTTP_200_OK, r.data
        p.refresh_from_db()
        assert p.discount_margin_pct == Decimal('30')
        entry = AuditLog.objects.filter(
            action='proposal_margin_changed', resource_id=str(p.id),
        ).first()
        assert entry is not None
        assert _dec(entry.old_value['discount_margin_pct']) == Decimal('10')
        assert _dec(entry.new_value['discount_margin_pct']) == Decimal('30')


# ─── R8 · Congelamento de valor corrente fora do draft ───────────────────────

@pytest.mark.django_db
class TestValueFreezeR8:
    def _proposal_com_tabela(self, prospect, user, status='sent'):
        return make_proposal(
            prospect, user, plan_type='one_time', status=status,
            table_value=Decimal('57000'), discount_margin_pct=Decimal('10'),
            total_value=Decimal('57000'),
        )

    def test_operator_patch_total_value_em_sent_com_tabela_400(
        self, operator_client, prospect, admin_user,
    ):
        p = self._proposal_com_tabela(prospect, admin_user)
        r = operator_client.patch(
            f'{PROPOSALS_URL}{p.id}/', {'total_value': '30000.00'},
            format='json',
        )
        assert r.status_code == status.HTTP_400_BAD_REQUEST, r.data
        p.refresh_from_db()
        assert p.total_value == Decimal('57000')

    def test_operator_patch_one_time_amount_em_sent_com_tabela_400(
        self, operator_client, prospect, admin_user,
    ):
        p = self._proposal_com_tabela(prospect, admin_user)
        r = operator_client.patch(
            f'{PROPOSALS_URL}{p.id}/',
            {'payment_plan': {'one_time_amount': '30000.00'}}, format='json',
        )
        assert r.status_code == status.HTTP_400_BAD_REQUEST, r.data
        p.refresh_from_db()
        assert p.total_value == Decimal('57000')
        assert p.payment_plan.one_time_amount == Decimal('57000')

    def test_operator_patch_plan_type_em_sent_com_tabela_400(
        self, operator_client, prospect, admin_user,
    ):
        p = self._proposal_com_tabela(prospect, admin_user)
        r = operator_client.patch(
            f'{PROPOSALS_URL}{p.id}/',
            {'payment_plan': {'plan_type': 'recurring_only'}}, format='json',
        )
        assert r.status_code == status.HTTP_400_BAD_REQUEST, r.data
        p.refresh_from_db()
        assert p.payment_plan.plan_type == 'one_time'

    def test_operator_patch_valores_em_draft_200(
        self, operator_client, prospect, admin_user,
    ):
        p = self._proposal_com_tabela(prospect, admin_user, status='draft')
        r = operator_client.patch(
            f'{PROPOSALS_URL}{p.id}/',
            {'payment_plan': {'one_time_amount': '30000.00'}}, format='json',
        )
        assert r.status_code == status.HTTP_200_OK, r.data
        p.refresh_from_db()
        assert p.total_value == Decimal('30000')
        # Em draft não há audit de renegociação (valor ainda em construção)
        assert not AuditLog.objects.filter(
            action='proposal_value_changed', resource_id=str(p.id),
        ).exists()

    def test_manager_patch_valor_em_sent_200_com_audit(
        self, manager_client, prospect, admin_user,
    ):
        p = self._proposal_com_tabela(prospect, admin_user)
        r = manager_client.patch(
            f'{PROPOSALS_URL}{p.id}/',
            {'payment_plan': {'one_time_amount': '30000.00'}}, format='json',
        )
        assert r.status_code == status.HTTP_200_OK, r.data
        p.refresh_from_db()
        assert p.total_value == Decimal('30000')
        assert p.payment_plan.one_time_amount == Decimal('30000')
        entry = AuditLog.objects.filter(
            action='proposal_value_changed', resource_id=str(p.id),
        ).first()
        assert entry is not None
        assert _dec(entry.old_value['one_time_amount']) == Decimal('57000')
        assert _dec(entry.new_value['one_time_amount']) == Decimal('30000')

    def test_legada_operator_patch_valor_em_sent_200_com_audit(
        self, operator_client, prospect, admin_user,
    ):
        """Proposta legada (table_value null): comportamento atual preservado
        (operator PATCHa valor em sent), mas agora COM rastro de auditoria."""
        p = make_proposal(
            prospect, admin_user, plan_type='one_time', status='sent',
            total_value=Decimal('10000'),
        )
        r = operator_client.patch(
            f'{PROPOSALS_URL}{p.id}/', {'total_value': '9000.00'},
            format='json',
        )
        assert r.status_code == status.HTTP_200_OK, r.data
        p.refresh_from_db()
        assert p.total_value == Decimal('9000')
        entry = AuditLog.objects.filter(
            action='proposal_value_changed', resource_id=str(p.id),
        ).first()
        assert entry is not None
        assert _dec(entry.old_value['total_value']) == Decimal('10000')
        assert _dec(entry.new_value['total_value']) == Decimal('9000')

    def test_operator_patch_valor_igual_em_sent_200_sem_audit(
        self, operator_client, prospect, admin_user,
    ):
        """PATCH com o MESMO valor não é mudança: passa e não audita."""
        p = self._proposal_com_tabela(prospect, admin_user)
        r = operator_client.patch(
            f'{PROPOSALS_URL}{p.id}/',
            {'payment_plan': {'one_time_amount': '57000.00'}}, format='json',
        )
        assert r.status_code == status.HTTP_200_OK, r.data
        assert not AuditLog.objects.filter(
            action='proposal_value_changed', resource_id=str(p.id),
        ).exists()

    # ── PATCH parcial do plano (vetor do review ciclo 1) ─────────────────────

    def _setup_mensal_com_tabela(self, prospect, user):
        return make_proposal(
            prospect, user, plan_type='setup_plus_recurring', status='sent',
            table_value=Decimal('10000'), discount_margin_pct=Decimal('10'),
            total_value=Decimal('10000'),
            recurring_amount=Decimal('5000'), recurring_duration_months=12,
        )

    def test_operator_patch_recurring_parcial_em_sent_400_nada_muda(
        self, operator_client, prospect, admin_user,
    ):
        """Review ciclo 1: {'payment_plan': {'recurring_amount': X}} passava
        pelo freeze (chaves one_time_amount/plan_type ausentes) e ainda
        ZERAVA total_value via _enforce_commercial_total parcial. Agora a
        mensalidade planejada em proposta com tabela é congelada (D2) e o
        total permanece intacto."""
        p = self._setup_mensal_com_tabela(prospect, admin_user)
        r = operator_client.patch(
            f'{PROPOSALS_URL}{p.id}/',
            {'payment_plan': {'recurring_amount': '500.00'}}, format='json',
        )
        assert r.status_code == status.HTTP_400_BAD_REQUEST, r.data
        p.refresh_from_db()
        assert p.total_value == Decimal('10000')
        assert p.payment_plan.one_time_amount == Decimal('10000')
        assert p.payment_plan.recurring_amount == Decimal('5000')

    def test_manager_patch_recurring_parcial_nao_zera_total(
        self, manager_client, prospect, admin_user,
    ):
        """_enforce_commercial_total com dict parcial deve herdar
        plan_type/one_time_amount do plano atual — total_value NÃO colapsa
        para 0 (base de comissão e discount_pct preservados)."""
        p = self._setup_mensal_com_tabela(prospect, admin_user)
        r = manager_client.patch(
            f'{PROPOSALS_URL}{p.id}/',
            {'payment_plan': {'recurring_amount': '4000.00'}}, format='json',
        )
        assert r.status_code == status.HTTP_200_OK, r.data
        p.refresh_from_db()
        assert p.total_value == Decimal('10000')
        assert p.payment_plan.one_time_amount == Decimal('10000')
        assert p.payment_plan.plan_type == 'setup_plus_recurring'
        assert p.payment_plan.recurring_amount == Decimal('4000')


# ─── R3b · Regressão de status para draft (bypass do piso — review ciclo 1) ──

@pytest.mark.django_db
class TestRegressaoParaDraftR3b:
    def _sent(self, prospect, user):
        """Tabela 10000, margem 10% → piso 9000. sent_at setado como a action
        send faz (é a âncora do congelamento pós-envio)."""
        p = make_proposal(
            prospect, user, plan_type='one_time', status='sent',
            table_value=Decimal('10000'), discount_margin_pct=Decimal('10'),
            total_value=Decimal('10000'),
        )
        p.sent_at = timezone.now()
        p.save(update_fields=['sent_at'])
        return p

    def test_operator_regressao_sent_para_draft_400(
        self, operator_client, prospect, admin_user,
    ):
        p = self._sent(prospect, admin_user)
        r = operator_client.patch(
            f'{PROPOSALS_URL}{p.id}/', {'status': 'draft'}, format='json',
        )
        assert r.status_code == status.HTTP_400_BAD_REQUEST, r.data
        p.refresh_from_db()
        assert p.status == 'sent'

    def test_manager_regressao_sent_para_draft_200_com_audit(
        self, manager_client, prospect, admin_user,
    ):
        p = self._sent(prospect, admin_user)
        r = manager_client.patch(
            f'{PROPOSALS_URL}{p.id}/', {'status': 'draft'}, format='json',
        )
        assert r.status_code == status.HTTP_200_OK, r.data
        p.refresh_from_db()
        assert p.status == 'draft'
        entry = AuditLog.objects.filter(
            action='proposal_status_regressed', resource_id=str(p.id),
        ).first()
        assert entry is not None
        assert entry.old_value['status'] == 'sent'
        assert entry.new_value['status'] == 'draft'

    def test_exploit_regressao_nao_destrava_margem_nem_piso(
        self, manager_client, operator_client, operator2_client,
        prospect, admin_user,
    ):
        """Cadeia provada no review: sent→draft → operator infla margem
        (piso 9000→1000) → operator2 aprova a 2000. Agora: a proposta JÁ
        ENVIADA (sent_at) segue congelada mesmo em draft e o approve abaixo
        do piso original continua 403 para operator."""
        p = self._sent(prospect, admin_user)
        r = manager_client.patch(
            f'{PROPOSALS_URL}{p.id}/', {'status': 'draft'}, format='json',
        )
        assert r.status_code == status.HTTP_200_OK, r.data

        # (1) margem congelada para operator mesmo de volta ao draft
        r = operator_client.patch(
            f'{PROPOSALS_URL}{p.id}/', {'discount_margin_pct': '90'},
            format='json',
        )
        assert r.status_code == status.HTTP_400_BAD_REQUEST, r.data
        p.refresh_from_db()
        assert p.discount_margin_pct == Decimal('10')

        # (2) piso original (9000) segue valendo no approve
        r = operator2_client.post(
            _approve_url(p), {'closed_value': '2000.00'}, format='json',
        )
        assert r.status_code == status.HTTP_403_FORBIDDEN, r.data
        p.refresh_from_db()
        assert p.status == 'draft'
        assert p.total_value == Decimal('10000')

    def test_valores_congelados_em_draft_ja_enviada(
        self, operator_client, prospect, admin_user,
    ):
        """R8 keyed em sent_at: draft que JÁ foi enviada ≠ draft nunca
        enviada — total_value segue congelado para operator."""
        p = self._sent(prospect, admin_user)
        Proposal.objects.filter(pk=p.pk).update(status='draft')
        r = operator_client.patch(
            f'{PROPOSALS_URL}{p.id}/', {'total_value': '2000.00'},
            format='json',
        )
        assert r.status_code == status.HTTP_400_BAD_REQUEST, r.data
        p.refresh_from_db()
        assert p.total_value == Decimal('10000')

    def test_draft_nunca_enviada_segue_livre(
        self, operator_client, prospect, admin_user,
    ):
        """Retrocompat: draft sem sent_at continua editável por operator."""
        p = make_proposal(
            prospect, admin_user, plan_type='one_time', status='draft',
            table_value=Decimal('10000'), discount_margin_pct=Decimal('10'),
            total_value=Decimal('10000'),
        )
        r = operator_client.patch(
            f'{PROPOSALS_URL}{p.id}/', {'discount_margin_pct': '25'},
            format='json',
        )
        assert r.status_code == status.HTTP_200_OK, r.data
        p.refresh_from_db()
        assert p.discount_margin_pct == Decimal('25')

    # ── sent_at read-only (bypass provado no review ciclo 2) ─────────────────

    def test_operator_nao_anula_sent_at_para_destravar_freeze(
        self, manager_client, operator_client, prospect, admin_user,
    ):
        """Review ciclo 2: sent_at gravável permitia PATCH {'sent_at': null}
        numa proposta regredida a draft (R3b) — desancorava o freeze R4/R8 e
        o operator reescrevia tabela/margem (piso do approve colapsava).
        sent_at agora é read-only: o PATCH é ignorado e o freeze sobrevive."""
        p = self._sent(prospect, admin_user)
        r = manager_client.patch(
            f'{PROPOSALS_URL}{p.id}/', {'status': 'draft'}, format='json',
        )
        assert r.status_code == status.HTTP_200_OK, r.data

        # (1) anular a âncora do freeze → campo read-only, silenciosamente
        # ignorado (contrato DRF), sent_at intacto no banco.
        r = operator_client.patch(
            f'{PROPOSALS_URL}{p.id}/', {'sent_at': None}, format='json',
        )
        assert r.status_code == status.HTTP_200_OK, r.data
        p.refresh_from_db()
        assert p.sent_at is not None, (
            'sent_at anulado via PATCH — âncora do congelamento R4/R8 perdida'
        )

        # (2) margem e tabela seguem congeladas para operator
        r = operator_client.patch(
            f'{PROPOSALS_URL}{p.id}/', {'discount_margin_pct': '90'},
            format='json',
        )
        assert r.status_code == status.HTTP_400_BAD_REQUEST, r.data
        r = operator_client.patch(
            f'{PROPOSALS_URL}{p.id}/', {'table_value': '1000.00'},
            format='json',
        )
        assert r.status_code == status.HTTP_400_BAD_REQUEST, r.data
        p.refresh_from_db()
        assert p.discount_margin_pct == Decimal('10')
        assert p.table_value == Decimal('10000')

    def test_sent_at_ignorado_mesmo_com_payload_composto(
        self, manager_client, operator_client, prospect, admin_user,
    ):
        """Variante do exploit: anular sent_at NO MESMO PATCH que edita a
        margem não pode destravar o freeze (a validação lê a instância, não
        o payload — mas o campo read-only nem chega em attrs)."""
        p = self._sent(prospect, admin_user)
        r = manager_client.patch(
            f'{PROPOSALS_URL}{p.id}/', {'status': 'draft'}, format='json',
        )
        assert r.status_code == status.HTTP_200_OK, r.data

        r = operator_client.patch(
            f'{PROPOSALS_URL}{p.id}/',
            {'sent_at': None, 'discount_margin_pct': '90'}, format='json',
        )
        assert r.status_code == status.HTTP_400_BAD_REQUEST, r.data
        p.refresh_from_db()
        assert p.sent_at is not None
        assert p.discount_margin_pct == Decimal('10')

    def test_campos_de_sistema_read_only_no_patch(
        self, operator_client, prospect, admin_user,
    ):
        """viewed_at / view_count / public_token são gravados pelo sistema
        (send action, upload/rotação de token, tracking público) — PATCH
        via serializer é ignorado (pré-existentes graváveis no main;
        endurecidos aqui porque viraram vizinhos do sent_at load-bearing)."""
        p = self._sent(prospect, admin_user)
        token = uuid.uuid4()
        viewed = timezone.now()
        Proposal.objects.filter(pk=p.pk).update(
            public_token=token, view_count=3, viewed_at=viewed,
        )
        r = operator_client.patch(
            f'{PROPOSALS_URL}{p.id}/',
            {
                'view_count': 999,
                'public_token': str(uuid.uuid4()),
                'viewed_at': None,
            },
            format='json',
        )
        assert r.status_code == status.HTTP_200_OK, r.data
        p.refresh_from_db()
        assert p.view_count == 3
        assert p.public_token == token
        assert p.viewed_at is not None


# ═══ B2 · Approve estendido — fechamento (Realizado) ═════════════════════════


# ─── Approve com payload (fechamento explícito) ──────────────────────────────

@pytest.mark.django_db
class TestApproveComPayload:
    def _proposta(self, prospect, user, margin='40'):
        """Tabela 57000, margem 40% -> piso 34200 (payloads de 38000 passam)."""
        return make_proposal(
            prospect, user, plan_type='one_time', status='sent',
            table_value=Decimal('57000'), discount_margin_pct=Decimal(margin),
            total_value=Decimal('57000'),
        )

    def test_aplica_fechado_invariante_e_efeitos(
        self, manager_client, prospect, admin_user, customer,
    ):
        """Invariante §2.3-b: total_value == one_time_amount == closed_value;
        closed_value_at setado; comissão sobre o FECHADO; card -> coleta."""
        p = self._proposta(prospect, admin_user)
        payload = {
            'closed_value': '38000.00',
            'payment_plan': {
                'plan_type': 'one_time',
                'one_time_amount': '38000.00',
                'one_time_mode': 'metade_entrega',
                'split_start_pct': '50',
                'one_time_method': 'pix',
                'one_time_installments': 2,
            },
        }
        r = manager_client.post(_approve_url(p), payload, format='json')
        assert r.status_code == status.HTTP_200_OK, r.data
        p.refresh_from_db()
        assert p.status == 'approved'
        assert p.total_value == Decimal('38000.00')
        assert p.payment_plan.one_time_amount == Decimal('38000.00')
        assert p.payment_plan.one_time_mode == 'metade_entrega'
        assert p.payment_plan.split_start_pct == Decimal('50')
        assert p.payment_plan.final_on_delivery is True
        assert p.closed_value_at is not None
        assert _dec(r.data['discount_pct']) == Decimal('33.33')
        assert _dec(r.data['total_value']) == Decimal('38000.00')
        # Comissão 10% closer + 5% SDR sobre o FECHADO (38000)
        costs = ClientCost.objects.filter(customer=customer).order_by('description')
        assert [c.value for c in costs] == [
            Decimal('3800.00'), Decimal('1900.00'),
        ]
        # Card do prospect -> Coleta de Dados
        prospect.refresh_from_db()
        assert prospect.status == 'coleta_de_dados'

    def test_audit_proposal_closed_explicito(
        self, manager_client, prospect, admin_user,
    ):
        p = self._proposta(prospect, admin_user)
        payload = {
            'closed_value': '38000.00',
            'payment_plan': {
                'plan_type': 'one_time',
                'one_time_amount': '38000.00',
            },
        }
        r = manager_client.post(_approve_url(p), payload, format='json')
        assert r.status_code == status.HTTP_200_OK, r.data
        entry = AuditLog.objects.filter(
            action='proposal_closed', resource_id=str(p.id),
        ).first()
        assert entry is not None
        assert _dec(entry.old_value['total_value']) == Decimal('57000')
        assert _dec(entry.new_value['closed_value']) == Decimal('38000')
        assert entry.new_value['implicit'] is False

    def test_closed_value_sem_payment_plan_aplica_no_plano_existente(
        self, manager_client, prospect, admin_user,
    ):
        p = self._proposta(prospect, admin_user)
        r = manager_client.post(
            _approve_url(p), {'closed_value': '40000.00'}, format='json',
        )
        assert r.status_code == status.HTTP_200_OK, r.data
        p.refresh_from_db()
        assert p.total_value == Decimal('40000.00')
        assert p.payment_plan.one_time_amount == Decimal('40000.00')
        assert p.closed_value_at is not None

    def test_closed_value_sem_plano_cria_plano_one_time(
        self, manager_client, prospect, admin_user,
    ):
        p = make_proposal(
            prospect, admin_user, status='sent',
            table_value=Decimal('57000'), discount_margin_pct=Decimal('40'),
            total_value=Decimal('57000'),
        )
        r = manager_client.post(
            _approve_url(p), {'closed_value': '40000.00'}, format='json',
        )
        assert r.status_code == status.HTTP_200_OK, r.data
        p.refresh_from_db()
        plan = ProposalPaymentPlan.objects.get(proposal=p)
        assert plan.plan_type == 'one_time'
        assert plan.one_time_amount == Decimal('40000.00')
        assert p.total_value == Decimal('40000.00')


# ─── R2 · Reconciliação obrigatória valor × plano ────────────────────────────

@pytest.mark.django_db
class TestReconciliacaoR2:
    def _proposta(self, prospect, user):
        return make_proposal(
            prospect, user, plan_type='one_time', status='sent',
            table_value=Decimal('57000'), discount_margin_pct=Decimal('40'),
            total_value=Decimal('57000'),
        )

    def test_one_time_amount_divergente_400_mesmo_gestor(
        self, manager_client, prospect, admin_user,
    ):
        p = self._proposta(prospect, admin_user)
        payload = {
            'closed_value': '38000.00',
            'payment_plan': {
                'plan_type': 'one_time', 'one_time_amount': '37000.00',
            },
        }
        r = manager_client.post(_approve_url(p), payload, format='json')
        assert r.status_code == status.HTTP_400_BAD_REQUEST, r.data
        p.refresh_from_db()
        assert p.status == 'sent'
        assert p.total_value == Decimal('57000')
        assert p.closed_value_at is None

    def test_one_time_amount_ausente_forcado_igual_closed_value(
        self, manager_client, prospect, admin_user,
    ):
        p = self._proposta(prospect, admin_user)
        payload = {
            'closed_value': '38000.00',
            'payment_plan': {'plan_type': 'one_time', 'one_time_method': 'pix'},
        }
        r = manager_client.post(_approve_url(p), payload, format='json')
        assert r.status_code == status.HTTP_200_OK, r.data
        p.refresh_from_db()
        assert p.payment_plan.one_time_amount == Decimal('38000.00')
        assert p.total_value == Decimal('38000.00')

    def test_recurring_only_no_payload_de_fechamento_400(
        self, manager_client, prospect, admin_user,
    ):
        p = self._proposta(prospect, admin_user)
        payload = {
            'closed_value': '38000.00',
            'payment_plan': {
                'plan_type': 'recurring_only', 'recurring_amount': '3500.00',
            },
        }
        r = manager_client.post(_approve_url(p), payload, format='json')
        assert r.status_code == status.HTTP_400_BAD_REQUEST, r.data
        p.refresh_from_db()
        assert p.status == 'sent'

    def test_plano_existente_recurring_only_com_closed_value_400(
        self, manager_client, prospect, admin_user,
    ):
        """closed_value explícito sobre plano Só Mensal sem forma nova -> 400
        (§2.3-b aplica ao plano efetivo)."""
        p = make_proposal(
            prospect, admin_user, plan_type='recurring_only', status='sent',
            total_value=Decimal('0'), one_time_amount=Decimal('0'),
            recurring_amount=Decimal('3500'),
        )
        r = manager_client.post(
            _approve_url(p), {'closed_value': '1000.00'}, format='json',
        )
        assert r.status_code == status.HTTP_400_BAD_REQUEST, r.data
        p.refresh_from_db()
        assert p.status == 'sent'


# ─── R7 · Guard da recorrência no fechamento (D2: mensalidade SEM desconto) ──

@pytest.mark.django_db
class TestRecorrenciaFechamentoR7:
    def _setup_mensal(self, prospect, user):
        """Setup 20000 (margem 30% -> piso 14000) + mensalidade 5000×12."""
        return make_proposal(
            prospect, user, plan_type='setup_plus_recurring', status='sent',
            table_value=Decimal('20000'), discount_margin_pct=Decimal('30'),
            total_value=Decimal('20000'),
            recurring_amount=Decimal('5000'), recurring_duration_months=12,
        )

    def _payload(self, **plan_overrides):
        plan = {
            'plan_type': 'setup_plus_recurring',
            'one_time_amount': '18000.00',
        }
        plan.update(plan_overrides)
        return {'closed_value': '18000.00', 'payment_plan': plan}

    def test_operator_rebaixa_mensalidade_403_plano_intacto(
        self, operator_client, prospect, admin_user,
    ):
        p = self._setup_mensal(prospect, admin_user)
        r = operator_client.post(
            _approve_url(p), self._payload(recurring_amount='500.00'),
            format='json',
        )
        assert r.status_code == status.HTTP_403_FORBIDDEN, r.data
        p.refresh_from_db()
        assert p.status == 'sent'
        assert p.closed_value_at is None
        assert p.payment_plan.recurring_amount == Decimal('5000')
        assert AuditLog.objects.filter(
            action='proposal_recurring_change_denied', resource_id=str(p.id),
        ).exists()

    def test_manager_rebaixa_mensalidade_200_com_audit(
        self, manager_client, prospect, admin_user,
    ):
        p = self._setup_mensal(prospect, admin_user)
        r = manager_client.post(
            _approve_url(p), self._payload(recurring_amount='500.00'),
            format='json',
        )
        assert r.status_code == status.HTTP_200_OK, r.data
        p.refresh_from_db()
        assert p.status == 'approved'
        assert p.payment_plan.recurring_amount == Decimal('500.00')
        entry = AuditLog.objects.filter(
            action='proposal_recurring_changed_at_close', resource_id=str(p.id),
        ).first()
        assert entry is not None
        assert _dec(entry.old_value['recurring_amount']) == Decimal('5000')
        assert _dec(entry.new_value['recurring_amount']) == Decimal('500')

    def test_recorrencia_igual_200_sem_audit_de_recorrencia(
        self, operator_client, prospect, admin_user,
    ):
        p = self._setup_mensal(prospect, admin_user)
        r = operator_client.post(
            _approve_url(p),
            self._payload(recurring_amount='5000.00', recurring_duration_months=12),
            format='json',
        )
        assert r.status_code == status.HTTP_200_OK, r.data
        assert not AuditLog.objects.filter(
            action__in=[
                'proposal_recurring_changed_at_close',
                'proposal_recurring_change_denied',
            ],
            resource_id=str(p.id),
        ).exists()

    def test_payload_sem_campos_recorrentes_herda_planejado(
        self, operator_client, prospect, admin_user,
    ):
        p = self._setup_mensal(prospect, admin_user)
        r = operator_client.post(_approve_url(p), self._payload(), format='json')
        assert r.status_code == status.HTTP_200_OK, r.data
        p.refresh_from_db()
        assert p.payment_plan.recurring_amount == Decimal('5000')
        assert p.payment_plan.recurring_duration_months == 12

    def test_adicionar_recorrencia_em_one_time_puro_operator_200(
        self, operator_client, prospect, admin_user,
    ):
        """one_time -> setup_plus_recurring ADICIONA valor (não é canal de
        desconto): permitido para qualquer role."""
        p = make_proposal(
            prospect, admin_user, plan_type='one_time', status='sent',
            table_value=Decimal('57000'), discount_margin_pct=Decimal('0'),
            total_value=Decimal('57000'),
        )
        payload = {
            'closed_value': '57000.00',
            'payment_plan': {
                'plan_type': 'setup_plus_recurring',
                'one_time_amount': '57000.00',
                'recurring_amount': '2000.00',
                'recurring_duration_months': 12,
            },
        }
        r = operator_client.post(_approve_url(p), payload, format='json')
        assert r.status_code == status.HTTP_200_OK, r.data
        p.refresh_from_db()
        assert p.payment_plan.plan_type == 'setup_plus_recurring'
        assert p.payment_plan.recurring_amount == Decimal('2000.00')

    def test_operator_remove_recorrencia_via_plan_type_403_plano_intacto(
        self, operator_client, prospect, admin_user,
    ):
        """Bypass do review (ciclo 1): plan_type='one_time' com a mensalidade
        planejada reenviada INTACTA (exatamente o que o FecharNegocioModal
        manda) matava a recorrência (5000×12 = 60k) sem gestor e sem audit
        dedicado. Remoção da recorrência é divergência R7/D2."""
        p = self._setup_mensal(prospect, admin_user)
        payload = self._payload(
            plan_type='one_time',
            recurring_amount='5000.00', recurring_duration_months=12,
        )
        r = operator_client.post(_approve_url(p), payload, format='json')
        assert r.status_code == status.HTTP_403_FORBIDDEN, r.data
        p.refresh_from_db()
        assert p.status == 'sent'
        assert p.closed_value_at is None
        assert p.payment_plan.plan_type == 'setup_plus_recurring'
        assert p.payment_plan.recurring_amount == Decimal('5000')
        entry = AuditLog.objects.filter(
            action='proposal_recurring_change_denied', resource_id=str(p.id),
        ).first()
        assert entry is not None
        assert entry.old_value['plan_type'] == 'setup_plus_recurring'
        assert entry.new_value['plan_type'] == 'one_time'

    def test_operator_remove_recorrencia_sem_campos_recorrentes_403(
        self, operator_client, prospect, admin_user,
    ):
        """Variante sem reenviar recurring_* — só o plan_type já remove."""
        p = self._setup_mensal(prospect, admin_user)
        r = operator_client.post(
            _approve_url(p), self._payload(plan_type='one_time'), format='json',
        )
        assert r.status_code == status.HTTP_403_FORBIDDEN, r.data
        p.refresh_from_db()
        assert p.payment_plan.plan_type == 'setup_plus_recurring'

    def test_manager_remove_recorrencia_via_plan_type_200_com_audit(
        self, manager_client, prospect, admin_user,
    ):
        p = self._setup_mensal(prospect, admin_user)
        r = manager_client.post(
            _approve_url(p), self._payload(plan_type='one_time'), format='json',
        )
        assert r.status_code == status.HTTP_200_OK, r.data
        p.refresh_from_db()
        assert p.status == 'approved'
        assert p.payment_plan.plan_type == 'one_time'
        entry = AuditLog.objects.filter(
            action='proposal_recurring_changed_at_close', resource_id=str(p.id),
        ).first()
        assert entry is not None
        assert entry.old_value['plan_type'] == 'setup_plus_recurring'
        assert entry.new_value['plan_type'] == 'one_time'
        assert _dec(entry.old_value['recurring_amount']) == Decimal('5000')


# ─── D4 · Guard do piso por role (com payload) ───────────────────────────────

@pytest.mark.django_db
class TestPisoD4:
    def _proposta(self, prospect, user):
        """Tabela 57000, margem 10% -> piso 51300."""
        return make_proposal(
            prospect, user, plan_type='one_time', status='sent',
            table_value=Decimal('57000'), discount_margin_pct=Decimal('10'),
            total_value=Decimal('57000'),
        )

    def _payload(self, value):
        return {
            'closed_value': value,
            'payment_plan': {'plan_type': 'one_time', 'one_time_amount': value},
        }

    def test_operator_abaixo_do_piso_403_nada_muda(
        self, operator_client, prospect, admin_user, customer,
    ):
        p = self._proposta(prospect, admin_user)
        r = operator_client.post(
            _approve_url(p), self._payload('38000.00'), format='json',
        )
        assert r.status_code == status.HTTP_403_FORBIDDEN, r.data
        p.refresh_from_db()
        assert p.status == 'sent'
        assert p.closed_value_at is None
        assert p.total_value == Decimal('57000')
        assert p.payment_plan.one_time_amount == Decimal('57000')
        assert ClientCost.objects.filter(customer=customer).count() == 0
        assert AuditLog.objects.filter(
            action='proposal_close_below_floor_denied', resource_id=str(p.id),
        ).exists()

    @pytest.mark.parametrize('client_fixture', [
        'manager_client', 'admin_client',
    ])
    def test_gestor_abaixo_do_piso_200_com_audit(
        self, request, prospect, admin_user, client_fixture,
    ):
        client = request.getfixturevalue(client_fixture)
        p = self._proposta(prospect, admin_user)
        r = client.post(_approve_url(p), self._payload('38000.00'), format='json')
        assert r.status_code == status.HTTP_200_OK, r.data
        p.refresh_from_db()
        assert p.status == 'approved'
        assert p.total_value == Decimal('38000.00')
        entry = AuditLog.objects.filter(
            action='proposal_closed_below_floor', resource_id=str(p.id),
        ).first()
        assert entry is not None
        assert _dec(entry.old_value['floor_value']) == Decimal('51300.00')
        assert _dec(entry.new_value['closed_value']) == Decimal('38000')

    def test_operator_no_piso_exato_200(
        self, operator_client, prospect, admin_user,
    ):
        p = self._proposta(prospect, admin_user)
        r = operator_client.post(
            _approve_url(p), self._payload('51300.00'), format='json',
        )
        assert r.status_code == status.HTTP_200_OK, r.data
        p.refresh_from_db()
        assert p.status == 'approved'
        assert p.total_value == Decimal('51300.00')

    def test_legada_sem_tabela_payload_sem_check_de_piso(
        self, operator_client, prospect, admin_user,
    ):
        """Proposta legada (table_value null) + payload: fechamento explícito
        sem validação de piso (não há piso)."""
        p = make_proposal(
            prospect, admin_user, plan_type='one_time', status='sent',
            total_value=Decimal('10000'),
        )
        r = operator_client.post(
            _approve_url(p), self._payload('5000.00'), format='json',
        )
        assert r.status_code == status.HTTP_200_OK, r.data
        p.refresh_from_db()
        assert p.status == 'approved'
        assert p.total_value == Decimal('5000.00')
        assert p.closed_value_at is not None


# ─── R6/R8 · Piso validado em TODO approve com tabela (sem payload) ──────────

@pytest.mark.django_db
class TestPisoSemPayloadR6:
    def _proposta(self, prospect, user):
        """Tabela 57000, margem 10% -> piso 51300; valor corrente = tabela."""
        return make_proposal(
            prospect, user, plan_type='one_time', status='sent',
            table_value=Decimal('57000'), discount_margin_pct=Decimal('10'),
            total_value=Decimal('57000'),
        )

    def _rebaixa_via_patch(self, manager_client, p):
        r = manager_client.patch(
            f'{PROPOSALS_URL}{p.id}/',
            {'payment_plan': {'one_time_amount': '30000.00'}}, format='json',
        )
        assert r.status_code == status.HTTP_200_OK, r.data
        assert AuditLog.objects.filter(
            action='proposal_value_changed', resource_id=str(p.id),
        ).exists()

    def test_patch_rebaixado_nao_contorna_o_piso_no_approve(
        self, manager_client, operator2_client, prospect, admin_user,
    ):
        """Ataque R6/R8: gestor PATCHa valor p/ abaixo do piso; operator chama
        approve {} -> 403 (piso validado no valor EFETIVO), nada muda."""
        p = self._proposta(prospect, admin_user)
        self._rebaixa_via_patch(manager_client, p)
        r = operator2_client.post(_approve_url(p), {}, format='json')
        assert r.status_code == status.HTTP_403_FORBIDDEN, r.data
        p.refresh_from_db()
        assert p.status == 'sent'
        assert p.closed_value_at is None
        assert AuditLog.objects.filter(
            action='proposal_close_below_floor_denied', resource_id=str(p.id),
        ).exists()

    def test_manager_approve_sem_payload_abaixo_do_piso_200_com_audits(
        self, manager_client, prospect, admin_user,
    ):
        p = self._proposta(prospect, admin_user)
        self._rebaixa_via_patch(manager_client, p)
        r = manager_client.post(_approve_url(p), {}, format='json')
        assert r.status_code == status.HTTP_200_OK, r.data
        p.refresh_from_db()
        assert p.status == 'approved'
        assert p.closed_value_at is not None
        assert p.total_value == Decimal('30000.00')
        assert AuditLog.objects.filter(
            action='proposal_closed_below_floor', resource_id=str(p.id),
        ).exists()
        closed = AuditLog.objects.filter(
            action='proposal_closed', resource_id=str(p.id),
        ).first()
        assert closed is not None
        assert closed.new_value['implicit'] is True

    def test_approve_sem_payload_acima_do_piso_fechamento_implicito(
        self, admin_client, prospect, admin_user,
    ):
        """R6: approve {} em proposta com tabela = fechamento implícito no
        valor corrente — closed_value_at setado, discount_pct visível."""
        p = self._proposta(prospect, admin_user)
        r = admin_client.post(_approve_url(p), {}, format='json')
        assert r.status_code == status.HTTP_200_OK, r.data
        p.refresh_from_db()
        assert p.status == 'approved'
        assert p.closed_value_at is not None
        assert p.total_value == Decimal('57000')  # valor corrente preservado
        assert _dec(r.data['discount_pct']) == Decimal('0.00')
        closed = AuditLog.objects.filter(
            action='proposal_closed', resource_id=str(p.id),
        ).first()
        assert closed is not None
        assert closed.new_value['implicit'] is True


# ─── R1 · Trava pós-fechamento ───────────────────────────────────────────────

@pytest.mark.django_db
class TestTravaPosFechamentoR1:
    def _approved(self, prospect, user):
        return make_proposal(
            prospect, user, plan_type='one_time', status='approved',
            table_value=Decimal('57000'), total_value=Decimal('38000'),
        )

    @pytest.mark.parametrize('client_fixture', [
        'operator_client', 'manager_client', 'admin_client',
    ])
    @pytest.mark.parametrize('patch_body', [
        {'total_value': '1.00'},
        {'payment_plan': {'one_time_amount': '1.00'}},
        {'status': 'negotiation'},
        {'table_value': '1.00'},
        {'service_ids': []},
    ])
    def test_campos_comerciais_travados_403_para_todos(
        self, request, prospect, admin_user, client_fixture, patch_body,
    ):
        client = request.getfixturevalue(client_fixture)
        p = self._approved(prospect, admin_user)
        r = client.patch(f'{PROPOSALS_URL}{p.id}/', patch_body, format='json')
        assert r.status_code == status.HTTP_403_FORBIDDEN, r.data
        p.refresh_from_db()
        assert p.status == 'approved'
        assert p.total_value == Decimal('38000')
        assert p.payment_plan.one_time_amount == Decimal('38000')

    def test_nao_comercial_operator_403(
        self, operator_client, prospect, admin_user,
    ):
        p = self._approved(prospect, admin_user)
        r = operator_client.patch(
            f'{PROPOSALS_URL}{p.id}/', {'notes': 'ajuste'}, format='json',
        )
        assert r.status_code == status.HTTP_403_FORBIDDEN, r.data

    @pytest.mark.parametrize('client_fixture', [
        'manager_client', 'admin_client',
    ])
    def test_nao_comercial_gestor_200_com_audit(
        self, request, prospect, admin_user, client_fixture,
    ):
        client = request.getfixturevalue(client_fixture)
        p = self._approved(prospect, admin_user)
        r = client.patch(
            f'{PROPOSALS_URL}{p.id}/', {'notes': 'ajuste operacional'},
            format='json',
        )
        assert r.status_code == status.HTTP_200_OK, r.data
        p.refresh_from_db()
        assert p.notes == 'ajuste operacional'
        assert AuditLog.objects.filter(
            action='proposal_locked_update', resource_id=str(p.id),
        ).exists()


# ─── Payload inválido ────────────────────────────────────────────────────────

@pytest.mark.django_db
class TestPayloadInvalido:
    def _proposta(self, prospect, user):
        return make_proposal(
            prospect, user, plan_type='one_time', status='sent',
            table_value=Decimal('57000'), discount_margin_pct=Decimal('40'),
            total_value=Decimal('57000'),
        )

    def test_payment_plan_sem_closed_value_400(
        self, manager_client, prospect, admin_user,
    ):
        p = self._proposta(prospect, admin_user)
        payload = {'payment_plan': {
            'plan_type': 'one_time', 'one_time_amount': '38000.00',
        }}
        r = manager_client.post(_approve_url(p), payload, format='json')
        assert r.status_code == status.HTTP_400_BAD_REQUEST, r.data
        assert 'closed_value' in str(r.data)

    @pytest.mark.parametrize('bad_value', ['0', '-5', 'abc'])
    def test_closed_value_invalido_400(
        self, manager_client, prospect, admin_user, bad_value,
    ):
        p = self._proposta(prospect, admin_user)
        r = manager_client.post(
            _approve_url(p), {'closed_value': bad_value}, format='json',
        )
        assert r.status_code == status.HTTP_400_BAD_REQUEST, r.data
        p.refresh_from_db()
        assert p.status == 'sent'

    def test_entrada_maior_ou_igual_ao_total_400(
        self, manager_client, prospect, admin_user,
    ):
        p = self._proposta(prospect, admin_user)
        payload = {
            'closed_value': '38000.00',
            'payment_plan': {
                'plan_type': 'one_time',
                'one_time_amount': '38000.00',
                'one_time_mode': 'entrada_parcelas',
                'one_time_entry_amount': '38000.00',
            },
        }
        r = manager_client.post(_approve_url(p), payload, format='json')
        assert r.status_code == status.HTTP_400_BAD_REQUEST, r.data


# ─── Retrocompat · approve {} em proposta legada = fluxo atual ───────────────

@pytest.mark.django_db
class TestRetrocompatApproveLegado:
    def test_approve_sem_payload_legada_fluxo_atual_intacto(
        self, admin_client, prospect, admin_user, customer,
    ):
        """Proposta legada (table_value null): zero branch novo executa —
        sem piso, closed_value_at null, comissão sobre total_value, sem
        audits novos. Byte a byte o comportamento atual."""
        p = make_proposal(
            prospect, admin_user, plan_type='one_time', status='sent',
            total_value=Decimal('10000'),
        )
        r = admin_client.post(_approve_url(p), {}, format='json')
        assert r.status_code == status.HTTP_200_OK, r.data
        p.refresh_from_db()
        assert p.status == 'approved'
        assert p.closed_value_at is None
        assert p.total_value == Decimal('10000')
        costs = ClientCost.objects.filter(customer=customer).order_by('description')
        assert [c.value for c in costs] == [
            Decimal('1000.00'), Decimal('500.00'),
        ]
        prospect.refresh_from_db()
        assert prospect.status == 'coleta_de_dados'
        assert not AuditLog.objects.filter(
            action__in=[
                'proposal_closed', 'proposal_closed_below_floor',
                'proposal_close_below_floor_denied',
            ],
            resource_id=str(p.id),
        ).exists()


# ─── D7 · avg_discount_pct no dashboard comercial ────────────────────────────

@pytest.mark.django_db
class TestAvgDiscountStats:
    DASHBOARD_URL = f'{PROPOSALS_URL}dashboard/'

    def test_avg_discount_pct_media_das_fechadas(
        self, admin_client, prospect, admin_user,
    ):
        # Fechada com tabela: 57000 -> 38000 = 33.33% de desconto
        p1 = make_proposal(
            prospect, admin_user, plan_type='one_time', status='approved',
            table_value=Decimal('57000'), total_value=Decimal('38000'),
        )
        p1.closed_value_at = timezone.now()
        p1.save(update_fields=['closed_value_at'])
        # Legada aprovada (sem tabela) — fora do cálculo
        make_proposal(
            prospect, admin_user, plan_type='one_time', status='approved',
            total_value=Decimal('10000'),
        )
        # Só Mensal fechada — excluída (sem componente one-time)
        p3 = make_proposal(
            prospect, admin_user, plan_type='recurring_only', status='approved',
            table_value=Decimal('10000'), total_value=Decimal('0'),
            one_time_amount=Decimal('0'), recurring_amount=Decimal('3500'),
        )
        p3.closed_value_at = timezone.now()
        p3.save(update_fields=['closed_value_at'])

        r = admin_client.get(self.DASHBOARD_URL)
        assert r.status_code == status.HTTP_200_OK, r.data
        assert r.data['avg_discount_pct'] == pytest.approx(33.33, abs=0.01)

    def test_avg_discount_pct_none_sem_fechadas_com_tabela(
        self, admin_client, prospect, admin_user,
    ):
        make_proposal(
            prospect, admin_user, plan_type='one_time', status='approved',
            total_value=Decimal('10000'),
        )
        r = admin_client.get(self.DASHBOARD_URL)
        assert r.status_code == status.HTTP_200_OK, r.data
        assert r.data['avg_discount_pct'] is None


# ─── Listagem · filtro ?prospect= + page_size (review ciclo 1) ───────────────

@pytest.mark.django_db
class TestProposalListFilters:
    """O handleFecharNegocio (FunilTab) precisa achar a proposta aprovável do
    lead SEM depender da janela de paginação: filtro server-side ?prospect= e
    ?page_size= honrado (DynamicPageSizePagination)."""

    def _other_prospect(self, admin_user, customer):
        return Prospect.objects.create(
            customer=customer,
            company_name='Outro Lead LTDA',
            contact_name='Outro Contato',
            contact_email='outro@ppr.com',
            source='website',
            status='proposal',
            created_by=admin_user,
        )

    def test_filter_by_prospect(self, admin_client, prospect, admin_user, customer):
        other = self._other_prospect(admin_user, customer)
        mine = make_proposal(prospect, admin_user)
        make_proposal(other, admin_user)
        r = admin_client.get(PROPOSALS_URL, {'prospect': prospect.id})
        assert r.status_code == status.HTTP_200_OK, r.data
        results = r.data['results'] if isinstance(r.data, dict) else r.data
        assert {item['id'] for item in results} == {mine.id}

    def test_filter_by_prospect_invalido_200_vazio(
        self, admin_client, prospect, admin_user,
    ):
        make_proposal(prospect, admin_user)
        r = admin_client.get(PROPOSALS_URL, {'prospect': 'abc'})
        assert r.status_code == status.HTTP_200_OK, r.data
        results = r.data['results'] if isinstance(r.data, dict) else r.data
        assert results == []

    def test_page_size_honrado(self, admin_client, prospect, admin_user):
        for _ in range(3):
            make_proposal(prospect, admin_user)
        r = admin_client.get(PROPOSALS_URL, {'page_size': 2})
        assert r.status_code == status.HTTP_200_OK, r.data
        assert len(r.data['results']) == 2


# ─── Regressão (review ciclo 3): discount_pct extremo não pode dar 500 ───────

@pytest.mark.django_db
class TestDiscountPctExtremoSerialization:
    """table_value digitado errado (500 em vez de 50.000) + fechamento em
    57.000 gera desconto de -11300%. Com max_digits=6 no serializer o DRF
    estourava decimal.InvalidOperation → 500 no approve e em todo GET de
    propostas. O campo passa a max_digits=12 (como floor_value)."""

    def test_approve_e_get_sobrevivem_a_desconto_extremo(
        self, admin_client, prospect, operator_user,
    ):
        proposal = make_proposal(
            prospect, operator_user, plan_type='one_time',
            table_value=_dec('500'), total_value=_dec('57000'),
        )
        # Fechamento implícito (R6) acima do piso — deve responder 200,
        # nunca 500, mesmo com desconto absurdamente negativo.
        r = admin_client.post(_approve_url(proposal), {}, format='json')
        assert r.status_code == status.HTTP_200_OK, getattr(r, 'data', r)
        assert _dec(r.data['discount_pct']) == _dec('-11300.00')

        # E a listagem (mesmo serializer) também não pode quebrar.
        r = admin_client.get(PROPOSALS_URL)
        assert r.status_code == status.HTTP_200_OK
