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
