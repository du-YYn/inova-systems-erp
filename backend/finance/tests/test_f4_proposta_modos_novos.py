"""F4 pré-cadastro × modos novos do pagamento Único (R5, arquitetura §2.9).

O pré-cadastro atual divide `one_time_amount` em N parcelas IGUAIS — correto
para '' (legado), 'avista' (1×) e 'boleto'/'cartao sem juros' (N× iguais),
INCORRETO para os modos novos com parcelas desiguais ou gatilho de entrega:
  - entrada_parcelas: entrada X + parcelas (total−X)/N;
  - metade_entrega: parcela final vence no GATILHO da entrega (data
    desconhecida), mesmo com split=50;
  - cartao com juros: valor repassado difere do nominal.

Regra transitória: o bloco one-time desses modos é PULADO (recorrente segue
normal) + log_audit `invoice_precadastro_skipped_new_mode`. A geração correta
é da fase Financeiro.

Spec: docs/superpowers/specs/2026-07-04-proposta-planejado-realizado-design.md
Arquitetura: docs/superpowers/plans/2026-07-04-proposta-parte1-arquitetura.md §2.9
"""
import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model

from core.models import AuditLog
from finance.models import Invoice
from finance.services import precadastrar_invoice_da_proposta
from sales.models import Customer, Proposal, ProposalPaymentPlan, Prospect

User = get_user_model()

SKIP_ACTION = 'invoice_precadastro_skipped_new_mode'


# ─── Fixtures ────────────────────────────────────────────────────────────────

@pytest.fixture
def admin_user(db):
    return User.objects.create_user(
        username='admin_f4modos', email='admin@f4modos.com',
        password='admin_pass_123', role='admin',
    )


@pytest.fixture
def customer(admin_user):
    return Customer.objects.create(
        company_name='Cliente Modos Novos LTDA',
        email='cliente@f4modos.com',
        created_by=admin_user,
    )


@pytest.fixture
def prospect(admin_user, customer):
    return Prospect.objects.create(
        customer=customer,
        company_name='Cliente Modos Novos LTDA',
        contact_name='Contato Modos',
        contact_email='contato@f4modos.com',
        source='website',
        status='coleta_de_dados',
        created_by=admin_user,
    )


def make_proposal(prospect, user, plan_kwargs=None, **kwargs):
    defaults = dict(
        prospect=prospect,
        number=f'PROP-{uuid.uuid4().hex[:8]}',
        title='Proposta F4 modos novos',
        proposal_type='software_dev',
        billing_type='fixed',
        total_value=Decimal('6000'),
        status='approved',
        valid_until=date.today() + timedelta(days=30),
        created_by=user,
    )
    defaults.update(kwargs)
    proposal = Proposal.objects.create(**defaults)
    plan_defaults = dict(
        proposal=proposal,
        plan_type='setup_plus_recurring',
        one_time_amount=Decimal('6000'),
        one_time_method='pix',
        one_time_installments=2,
        one_time_first_due=date(2026, 7, 10),
        recurring_amount=Decimal('1500'),
        recurring_method='boleto',
        recurring_duration_months=3,
        recurring_first_due=date(2026, 8, 5),
    )
    plan_defaults.update(plan_kwargs or {})
    ProposalPaymentPlan.objects.create(**plan_defaults)
    return proposal


def _skip_audit(prospect):
    return AuditLog.objects.filter(action=SKIP_ACTION).first()


# ─── Modos NÃO representáveis: bloco one-time pulado + audit ─────────────────

@pytest.mark.django_db
class TestModosNovosSkipOneTime:
    def test_entrada_parcelas_pula_bloco_unico_recorrente_segue(
        self, prospect, admin_user,
    ):
        make_proposal(prospect, admin_user, plan_kwargs={
            'one_time_mode': 'entrada_parcelas',
            'one_time_entry_amount': Decimal('2000'),
        })
        created = precadastrar_invoice_da_proposta(prospect)
        # Só as 3 mensalidades — NENHUMA invoice do bloco único
        assert len(created) == 3
        assert all('Mensalidade' in inv.description for inv in created)
        assert not any(
            'Entrada (' in inv.description or 'Parcela (' in inv.description
            for inv in created
        )
        entry = _skip_audit(prospect)
        assert entry is not None
        assert 'entrada_parcelas' in entry.details

    @pytest.mark.parametrize('split', [Decimal('50'), Decimal('60')])
    def test_metade_entrega_pulado_com_qualquer_split(
        self, prospect, admin_user, split,
    ):
        """Mesmo com split=50 o modo é pulado: a parcela final vence no
        GATILHO da entrega (data desconhecida)."""
        make_proposal(prospect, admin_user, plan_kwargs={
            'one_time_mode': 'metade_entrega',
            'split_start_pct': split,
            'final_on_delivery': True,
        })
        created = precadastrar_invoice_da_proposta(prospect)
        assert len(created) == 3
        assert all('Mensalidade' in inv.description for inv in created)
        assert _skip_audit(prospect) is not None

    def test_cartao_com_juros_pulado(self, prospect, admin_user):
        make_proposal(prospect, admin_user, plan_kwargs={
            'one_time_mode': 'cartao',
            'one_time_method': 'credit_card',
            'card_interest_mode': 'com',
            'card_fee_pct': Decimal('3.49'),
        })
        created = precadastrar_invoice_da_proposta(prospect)
        assert len(created) == 3
        assert all('Mensalidade' in inv.description for inv in created)
        entry = _skip_audit(prospect)
        assert entry is not None
        assert 'cartao' in entry.details

    def test_one_time_puro_com_modo_novo_nao_cria_nada_mas_audita(
        self, prospect, admin_user,
    ):
        """Plano SÓ único com modo não representável: nada é criado, mas o
        skip fica auditado (parcelas devem ser criadas manualmente)."""
        make_proposal(prospect, admin_user, plan_kwargs={
            'plan_type': 'one_time',
            'one_time_mode': 'entrada_parcelas',
            'one_time_entry_amount': Decimal('2000'),
            'recurring_amount': Decimal('0'),
        })
        created = precadastrar_invoice_da_proposta(prospect)
        assert created == []
        assert Invoice.objects.filter(precadastro_origem=prospect).count() == 0
        assert _skip_audit(prospect) is not None


# ─── Modos representáveis: comportamento atual intacto ───────────────────────

@pytest.mark.django_db
class TestModosLegadosIntactos:
    @pytest.mark.parametrize('plan_kwargs', [
        {},                                                    # legado ''
        {'one_time_mode': 'avista', 'one_time_installments': 1},
        {'one_time_mode': 'boleto', 'one_time_method': 'boleto'},
        {'one_time_mode': 'cartao', 'one_time_method': 'credit_card',
         'card_interest_mode': 'sem'},
    ])
    def test_bloco_unico_gerado_em_n_parcelas_iguais(
        self, prospect, admin_user, plan_kwargs,
    ):
        make_proposal(prospect, admin_user, plan_kwargs=plan_kwargs)
        created = precadastrar_invoice_da_proposta(prospect)
        n = plan_kwargs.get('one_time_installments', 2)
        one_time = [inv for inv in created if 'Mensalidade' not in inv.description]
        recurring = [inv for inv in created if 'Mensalidade' in inv.description]
        assert len(one_time) == n
        assert sum(inv.total for inv in one_time) == Decimal('6000.00')
        assert len(recurring) == 3
        assert _skip_audit(prospect) is None


# ─── dry_run: plano calculado também pula o bloco único ──────────────────────

@pytest.mark.django_db
class TestDryRunModosNovos:
    def test_dry_run_nao_planeja_bloco_unico_e_audita_skip(
        self, prospect, admin_user,
    ):
        make_proposal(prospect, admin_user, plan_kwargs={
            'one_time_mode': 'entrada_parcelas',
            'one_time_entry_amount': Decimal('2000'),
        })
        planned = precadastrar_invoice_da_proposta(prospect, dry_run=True)
        # dry_run não escreve invoices...
        assert Invoice.objects.filter(precadastro_origem=prospect).count() == 0
        # ...e o plano calculado NÃO contém o bloco único
        assert len(planned) == 3
        assert all('Mensalidade' in e['description'] for e in planned)
        # audit de skip presente mesmo em dry_run
        assert _skip_audit(prospect) is not None
