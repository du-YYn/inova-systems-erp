import hmac
import io
import logging
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.conf import settings as django_settings
from django.db import models, transaction
from django.db.models import Count, Q, Sum
from django.http import HttpResponse
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import cm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from rest_framework import viewsets, status
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from core.audit import capture_exception, log_audit
from rest_framework.throttling import AnonRateThrottle
from rest_framework.views import APIView

from accounts.permissions import (
    HasSectorAccess, IsAdminOrReadOnly,
)
from .models import (
    Customer, Prospect, Proposal, Contract, ProspectActivity, WinLossReason,
    ProspectMessage, ClientOnboarding, PartnerCommission,
    Service, ProposalService, ProposalPaymentPlan,
    ContractService, ContractPaymentPlan,
)
from .serializers import (
    CustomerSerializer, ProspectSerializer,
    ProposalSerializer, ContractSerializer,
    ProposalPaymentPlanSerializer,
    ProspectActivitySerializer, WinLossReasonSerializer,
    WebsiteLeadSerializer, ProspectMessageSerializer,
    ClientOnboardingInternalSerializer,
    ServiceSerializer,
)

logger = logging.getLogger('sales')

# v32: status do funil que já estão NO fechamento ou ADIANTE dele. Mover um card
# para 'proposal' (ou rebaixá-lo de qualquer forma a partir destes) é regressão.
# Usado por:
#   - ProposalViewSet.send() — não rebaixar para 'proposal' ao (re)enviar proposta;
#   - ProposalViewSet._on_proposal_approved() — não mover para 'coleta_de_dados'.
# Inclui os equivalentes legados (won≈projeto_fechado, data_collection≈
# coleta_de_dados, production≈em_producao) e os ramos terminais (lost/
# disqualified/not_closed). Constante única para os dois pontos não divergirem.
ADVANCED_FUNNEL_STATUSES = (
    'coleta_de_dados', 'data_collection',
    'projeto_fechado', 'won',
    'em_producao', 'production',
    'concluded', 'lost', 'disqualified', 'not_closed',
)

# v32 ajustes (doc 09 §T-E2E P2.8): o Comercial passa a usar RBAC por setor
# (padrão F3, accounts.permissions.HasSectorAccess), espelhando o Financeiro
# (finance.views.FinanceSectorAccess). Fecha a segregação financeiro->comercial:
#   - operador/gerente DO setor comercial escreve no CRM (prospects/proposals/
#     onboardings/customers/contracts);
#   - quem é de OUTRO setor (ex.: financeiro) só LÊ — não cria/edita prospect
#     (era o bug: fran/financeiro conseguia criar prospect);
#   - admin mantém bypass total; viewer mantém leitura global (matriz
#     SECTOR_ACCESS_MATRIX).
# Endpoints PÚBLICOS (website-lead, proposal/onboarding public) e n8n NÃO usam
# estas ViewSets — vivem em views_public.py / n8n_views.py com auth própria, e
# ficam INTACTOS.
CommercialSectorAccess = HasSectorAccess('comercial')

# ─── B2 · Trava pós-fechamento da proposta (R1, arquitetura §2.7-a) ──────────
# Uma proposta approved/converted registra o REALIZADO — reescrevê-la por
# PATCH/PUT apagaria o fechado (comissão, F4, indicador de desconto leem
# total_value). Campos comerciais ficam travados para TODOS os roles; campos
# não-comerciais (notes, terms, valid_until...) seguem editáveis por gestor,
# com rastro (log_audit proposal_locked_update).
LOCKED_PROPOSAL_STATUSES = ('approved', 'converted')
COMMERCIAL_LOCKED_FIELDS = {
    'status', 'total_value', 'payment_plan', 'service_ids',
    'table_value', 'discount_margin_pct', 'inclusions',
    'hours_estimated', 'hourly_rate', 'billing_type',
    'prospect', 'customer',
}


def _apply_period_filter(queryset, request, field='created_at'):
    """Filtra um queryset por start_date / end_date passados na query string.

    Datas no formato YYYY-MM-DD. start_date eh inclusivo (>=), end_date eh
    inclusivo (<= 23:59:59 do dia). Strings invalidas sao ignoradas
    silenciosamente — chamador continua com o queryset sem filtro.

    Usado nos dashboards comerciais (D3): KPIs de acumulo (Aprovadas,
    Conversao) filtram por created_at; KPIs snapshot (Em Aberto, MRR,
    Contratos Ativos) NAO chamam este helper — sao sempre "agora".
    """
    from datetime import datetime
    start_str = (request.query_params.get('start_date') or '').strip()
    end_str = (request.query_params.get('end_date') or '').strip()

    if start_str:
        try:
            start = datetime.strptime(start_str, '%Y-%m-%d').date()
            queryset = queryset.filter(**{f'{field}__date__gte': start})
        except ValueError:
            pass
    if end_str:
        try:
            end = datetime.strptime(end_str, '%Y-%m-%d').date()
            queryset = queryset.filter(**{f'{field}__date__lte': end})
        except ValueError:
            pass
    return queryset


def log_crm_activity(prospect, activity_type, subject, user, description=''):
    """Registra atividade automática no histórico do CRM."""
    try:
        ProspectActivity.objects.create(
            prospect=prospect,
            activity_type=activity_type,
            subject=subject[:200],
            description=description,
            created_by=user,
        )
    except Exception as e:
        logger.warning(f"Falha ao registrar atividade CRM: {e}")


class DynamicPageSizePagination(PageNumberPagination):
    """Permite que o cliente controle o tamanho da página via ?page_size=N."""
    page_size_query_param = 'page_size'
    max_page_size = 500


@extend_schema(tags=['sales'])
class CustomerViewSet(viewsets.ModelViewSet):
    # prefetch_related('onboardings'): CustomerSerializer.onboarding_data acessa
    # a relação reversa por cliente — sem prefetch isso seria N+1 na listagem.
    queryset = Customer.objects.select_related('created_by').prefetch_related('onboardings')
    serializer_class = CustomerSerializer
    permission_classes = [CommercialSectorAccess]
    pagination_class = DynamicPageSizePagination

    def get_queryset(self):
        queryset = super().get_queryset()
        search = self.request.query_params.get('search', None)
        customer_type = self.request.query_params.get('customer_type', None)
        if search:
            queryset = queryset.filter(
                models.Q(name__icontains=search) |
                models.Q(company_name__icontains=search) |
                models.Q(document__icontains=search) |
                models.Q(email__icontains=search)
            )
        if customer_type:
            queryset = queryset.filter(customer_type=customer_type)
        return queryset

    # Campos de PII auditados em create/update (LGPD): mudança nesses campos
    # gera trilha em audit_log. Espelha ProspectViewSet._audit_status_change.
    _PII_FIELDS = ('document', 'email', 'phone')

    def perform_create(self, serializer):
        customer = serializer.save(created_by=self.request.user)
        new_pii = {f: getattr(customer, f, '') for f in self._PII_FIELDS}
        # Só registra se algum campo de PII foi preenchido no cadastro.
        if any(new_pii.values()):
            self._audit_pii_change(customer, {}, new_pii)

    def perform_update(self, serializer):
        old_pii = {
            f: getattr(serializer.instance, f, '') for f in self._PII_FIELDS
        }
        customer = serializer.save()
        new_pii = {f: getattr(customer, f, '') for f in self._PII_FIELDS}
        changed_old = {f: old_pii[f] for f in self._PII_FIELDS if old_pii[f] != new_pii[f]}
        changed_new = {f: new_pii[f] for f in self._PII_FIELDS if old_pii[f] != new_pii[f]}
        if changed_old or changed_new:
            self._audit_pii_change(customer, changed_old, changed_new)

    def _audit_pii_change(self, customer, old_value, new_value):
        """Trilha de auditoria de mudança de PII do cliente (LGPD)."""
        log_audit(
            self.request.user,
            action='customer_pii_change',
            resource_type='customer',
            resource_id=customer.id,
            details=f'PII alterada: {", ".join(sorted(new_value.keys()))}',
            old_value=old_value,
            new_value=new_value,
            request=self.request,
        )

    def destroy(self, request, *args, **kwargs):
        customer = self.get_object()
        active = customer.contracts.filter(
            status__in=('active', 'pending_signature', 'renewed')
        ).count()
        if active:
            return Response(
                {'error': f'Não é possível excluir: {active} contrato(s) ativo(s).'},
                status=status.HTTP_400_BAD_REQUEST
            )
        from finance.models import Invoice
        pending = Invoice.objects.filter(
            customer=customer, status__in=('pending', 'sent')
        ).count()
        if pending:
            return Response(
                {'error': f'Não é possível excluir: {pending} fatura(s) pendente(s).'},
                status=status.HTTP_400_BAD_REQUEST
            )
        # F3a: audit antes do delete (preserva snapshot)
        snapshot = {
            'id': customer.id,
            'company_name': customer.company_name,
            'name': customer.name,
            'document': customer.document,
        }
        logger.info(
            'Cliente %s excluido por %s', customer.id, request.user.username,
        )
        log_audit(
            request.user, 'customer_delete', 'customer', customer.id,
            old_value=snapshot, request=request,
        )
        return super().destroy(request, *args, **kwargs)

    @staticmethod
    def _can_export_pii(user):
        """H3: quem pode exportar PII de cliente (LGPD).

        Permitido: admin (sempre); manager/operador DO comercial (ou sem setor
        atribuído — fallback role-based do H2). Negado: viewer (leitura global,
        mas PII não) e partner.
        """
        if not user or not user.is_authenticated:
            return False
        if user.role == 'admin':
            return True
        if user.role not in ('manager', 'operator'):
            return False  # viewer / partner / futuros
        user_sectors = set(user.sectors or [])
        # Sem setor -> fallback role-based (consistente com H2). Com setor ->
        # precisa ser do comercial (dono do recurso Customer).
        if not user_sectors:
            return True
        return 'comercial' in user_sectors

    @action(detail=True, methods=['get'], url_path='data-export')
    def data_export(self, request, pk=None):
        """LGPD Art. 18 II — direito de acesso aos dados.

        Retorna JSON com todos os dados pessoais do titular (cadastro,
        contratos, invoices, propostas, prospects). Gera audit log.

        H3 (code review): a permission base (CommercialSectorAccess) libera
        leitura global ao `viewer`, então o viewer conseguiria EXPORTAR PII de
        cliente. Esta é uma exportação de dados pessoais (LGPD) — restringe-se
        a admin/manager/operador DO comercial (mesma lógica do H2: manager/
        operator sem setor caem no fallback role-based). Checagem ADITIVA na
        action, sem mexer na permission base da ViewSet.
        """
        if not self._can_export_pii(request.user):
            log_audit(
                request.user, 'customer_data_export_denied', 'customer', pk,
                details=(
                    'Tentativa de exportar PII negada — papel/setor sem '
                    'permissão (LGPD).'
                ),
                request=request,
            )
            return Response(
                {'error': (
                    'Você não tem permissão para exportar dados pessoais de '
                    'cliente.'
                )},
                status=status.HTTP_403_FORBIDDEN,
            )
        customer = self.get_object()
        from finance.models import Invoice

        data = {
            'exported_at': timezone.now().isoformat(),
            'exported_by': request.user.username,
            'customer': {
                'id': customer.id,
                'customer_type': customer.customer_type,
                'name': customer.name,
                'company_name': customer.company_name,
                'document': customer.document,
                'email': customer.email,
                'phone': customer.phone,
                'whatsapp': getattr(customer, 'whatsapp', ''),
                'address': getattr(customer, 'address', ''),
                'city': getattr(customer, 'city', ''),
                'state': getattr(customer, 'state', ''),
                'zip_code': getattr(customer, 'zip_code', ''),
                'created_at': customer.created_at.isoformat() if customer.created_at else None,
                'is_active': customer.is_active,
            },
            'contracts': [
                {
                    'id': c.id, 'number': c.number, 'title': c.title,
                    'status': c.status, 'start_date': str(c.start_date) if c.start_date else None,
                    'end_date': str(c.end_date) if c.end_date else None,
                    'monthly_value': str(c.monthly_value or 0),
                }
                for c in customer.contracts.all()
            ],
            'invoices': [
                {
                    'id': i.id, 'number': i.number, 'invoice_type': i.invoice_type,
                    'status': i.status,
                    'issue_date': str(i.issue_date), 'due_date': str(i.due_date),
                    'value': str(i.value), 'total': str(i.total),
                    'paid_date': str(i.paid_date) if i.paid_date else None,
                }
                for i in Invoice.objects.filter(customer=customer)
            ],
            'proposals': [
                {
                    'id': p.id, 'title': p.title, 'status': p.status,
                    'total_value': str(p.total_value or 0),
                    'created_at': p.created_at.isoformat() if p.created_at else None,
                }
                for p in customer.proposals.all()
            ] if hasattr(customer, 'proposals') else [],
        }

        log_audit(
            request.user, 'customer_data_export', 'customer', customer.id,
            details=(
                f'contracts={len(data["contracts"])} '
                f'invoices={len(data["invoices"])}'
            ),
            request=request,
        )
        return Response(data)

    @action(detail=True, methods=['post'], url_path='anonymize')
    def anonymize(self, request, pk=None):
        """LGPD Art. 18 VI — direito ao esquecimento.

        Substitui dados pessoais por hash determinístico mantendo FKs
        (fatura antiga precisa ficar por obrigacao fiscal). Append-only
        no audit log — operacao registrada forever.

        Requer confirmacao explicita via body: {"confirm": "ANONIMIZAR"}
        """
        import hashlib

        # Hardening: so admin pode invocar
        if not request.user.is_authenticated or request.user.role != 'admin':
            return Response(
                {'error': 'Apenas administradores podem anonimizar clientes.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        confirm = (request.data or {}).get('confirm', '')
        if confirm != 'ANONIMIZAR':
            return Response(
                {'error': 'Envie {"confirm": "ANONIMIZAR"} para confirmar a operacao.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        customer = self.get_object()

        # Snapshot para audit (dados reais preservados APENAS no audit log)
        snapshot = {
            'id': customer.id,
            'company_name': customer.company_name,
            'name': customer.name,
            'document': customer.document,
            'email': customer.email,
            'phone': customer.phone,
        }

        # Hash determinístico curto (6 hex chars) para identificar registro anonimizado
        h = hashlib.sha256(f'{customer.id}:{customer.created_at}'.encode()).hexdigest()[:6].upper()

        # SEC-013: a anonimizacao do titular precisa alcancar os Prospects
        # vinculados (PII do quiz/WhatsApp/transcricao) e o conteudo das
        # ProspectMessage. Tudo na MESMA transacao — ou anonimiza tudo, ou nada.
        with transaction.atomic():
            customer.name = f'CLIENTE-ANON-{h}'
            customer.company_name = f'ANON-{h}'
            customer.document = ''
            customer.email = f'anon-{h.lower()}@anonymized.local'
            customer.phone = ''
            if hasattr(customer, 'whatsapp'):
                customer.whatsapp = ''
            if hasattr(customer, 'address'):
                customer.address = ''
            if hasattr(customer, 'city'):
                customer.city = ''
            if hasattr(customer, 'state'):
                customer.state = ''
            if hasattr(customer, 'zip_code'):
                customer.zip_code = ''
            customer.is_active = False  # anonymized != active
            customer.save()

            # ── Prospects vinculados ao titular ──────────────────────────────
            prospects = list(customer.prospects.all())
            prospects_snapshot = [
                {
                    'id': p.id,
                    'contact_name': p.contact_name,
                    'contact_email': p.contact_email,
                    'contact_phone': p.contact_phone,
                }
                for p in prospects
            ]
            messages_anonymized = 0
            for p in prospects:
                p.contact_name = f'CONTATO-ANON-{h}'
                p.contact_email = ''
                p.contact_phone = ''
                p.quiz_data = {}
                p.meeting_transcript = ''
                p.save(update_fields=[
                    'contact_name', 'contact_email', 'contact_phone',
                    'quiz_data', 'meeting_transcript',
                ])
                # Conteudo das mensagens (WhatsApp/e-mail/SMS) — PII livre.
                messages_anonymized += ProspectMessage.objects.filter(
                    prospect=p,
                ).update(content='', metadata=None)

            log_audit(
                request.user, 'customer_anonymize', 'customer', customer.id,
                old_value={**snapshot, 'prospects': prospects_snapshot},
                new_value={
                    'company_name': customer.company_name,
                    'email': customer.email,
                    'is_active': False,
                    'prospects_anonymized': len(prospects),
                    'messages_anonymized': messages_anonymized,
                },
                details=f'LGPD Art. 18 VI — anonimizacao solicitada por {request.user.username}',
                request=request,
            )
        return Response({
            'status': 'anonymized',
            'customer_id': customer.id,
            'anonymized_identifier': f'ANON-{h}',
            'prospects_anonymized': len(prospects),
            'messages_anonymized': messages_anonymized,
            'note': 'Dados pessoais substituidos. FKs preservadas por obrigacao fiscal.',
        })


@extend_schema(tags=['sales'])
class ProspectViewSet(viewsets.ModelViewSet):
    queryset = Prospect.objects.select_related('customer', 'assigned_to', 'created_by')
    serializer_class = ProspectSerializer
    permission_classes = [CommercialSectorAccess]
    pagination_class = DynamicPageSizePagination

    # ── Transições v32 (F2) ─────────────────────────────────────────────────
    # Os 4 status NOVOS só podem ser alcançados a partir dos status abaixo
    # (caminho principal do doc processo-v32/01-comercial §3). Transições para
    # status pré-existentes seguem permissivas (fluxos vivos em produção);
    # sair de um status novo também é livre (escape hatch operacional).
    V32_TRANSITIONS_INTO_NEW = {
        # qualified ──[SDR envia convite]──► meeting_invite
        # follow_up(nao_agendou) pode ser reativado com novo convite
        'meeting_invite': {'qualified', 'follow_up'},
        # meeting_1_done ──[closer aciona Dev]──► tech_analysis
        # meeting_done (legado) aceito durante a convivência de 1 release
        'tech_analysis': {'meeting_1_done', 'meeting_done'},
        # tech_analysis ──[Dev define escopo/prazo/valor]──► meeting_2_done
        'meeting_2_done': {'tech_analysis'},
        # Coleta de Dados: no fluxo v32, a APROVAÇÃO DA PROPOSTA (status
        # proposal) move o card para coleta_de_dados — não mais "won ->
        # data_collection". data_collection é o sinônimo legado de
        # coleta_de_dados; ambos compartilham os mesmos origens válidos
        # (doc 09 §T-E2E P0.2). won/proposal continuam aceitos pra não
        # quebrar registros e fluxos vivos.
        'data_collection': {'won', 'proposal', 'coleta_de_dados'},
    }

    # Subject da ProspectActivity automática criada ao entrar num status novo.
    # O activity_type é o próprio código do status (ver ACTIVITY_TYPE_CHOICES).
    V32_STATUS_ACTIVITY_SUBJECT = {
        'meeting_invite': 'Convite para Reunião enviado',
        'meeting_1_done': 'Reunião 1 realizada',
        'tech_analysis': 'Análise técnica e proposta iniciada',
        'meeting_2_done': 'Reunião 2 realizada',
        'data_collection': 'Coleta de dados iniciada',
    }

    def get_queryset(self):
        queryset = super().get_queryset()
        prospect_status = self.request.query_params.get('status', None)
        if prospect_status:
            queryset = queryset.filter(status=prospect_status)
        return queryset

    def perform_create(self, serializer):
        prospect = serializer.save(created_by=self.request.user)
        log_crm_activity(prospect, 'lead_created', f'Lead recebido — {prospect.company_name}', self.request.user)

    def _audit_status_change(self, prospect, old_status, new_status, origin='ui'):
        """Trilha de auditoria de TODA transição de status (v32 §7.1)."""
        log_audit(
            self.request.user,
            action='prospect_status_change',
            resource_type='prospect',
            resource_id=prospect.id,
            details=f'{old_status} -> {new_status} (origin={origin})',
            old_value={'status': old_status},
            new_value={'status': new_status},
            request=self.request,
        )

    def _log_status_activity(self, prospect, old_status, new_status):
        """ProspectActivity automática: tipo específico para status novos v32,
        genérica (status_changed) para os demais."""
        if new_status in self.V32_STATUS_ACTIVITY_SUBJECT:
            log_crm_activity(
                prospect, new_status,
                self.V32_STATUS_ACTIVITY_SUBJECT[new_status],
                self.request.user,
            )
        else:
            from_label = dict(Prospect.STATUS_CHOICES).get(old_status, old_status)
            to_label = dict(Prospect.STATUS_CHOICES).get(new_status, new_status)
            log_crm_activity(prospect, 'status_changed', f'{from_label} → {to_label}', self.request.user)

    def perform_update(self, serializer):
        from rest_framework.exceptions import ValidationError as DRFValidationError
        old_status = serializer.instance.status if serializer.instance else None
        new_status = serializer.validated_data.get('status', old_status)

        # Bug #7: para marcar como 'lost', exige WinLossReason ja registrado.
        # Frontend cria a WinLossReason ANTES do PATCH (ver FunilTab.handleLossSubmit),
        # mas o backend nao validava — qualquer PATCH com status=lost passava e
        # o KPI de motivo de perda ficava vazio quando o frontend falhava no
        # POST de win-loss.
        if new_status == 'lost' and old_status != 'lost':
            if not WinLossReason.objects.filter(
                prospect=serializer.instance, result='lost',
            ).exists():
                raise DRFValidationError({
                    'status': (
                        'Para marcar como Perdido, registre o motivo via '
                        'POST /sales/win-loss/ antes (result=lost).'
                    )
                })

        # v32 F2: transição inválida para status novo retorna 400 sem mudar estado
        if (
            new_status != old_status
            and new_status in self.V32_TRANSITIONS_INTO_NEW
            and old_status not in self.V32_TRANSITIONS_INTO_NEW[new_status]
        ):
            allowed = ', '.join(sorted(self.V32_TRANSITIONS_INTO_NEW[new_status]))
            raise DRFValidationError({
                'status': (
                    f'Transição inválida: {old_status} → {new_status}. '
                    f'"{new_status}" só pode ser alcançado a partir de: {allowed}.'
                )
            })

        instance = serializer.save()
        # Log status change (atividade CRM + trilha de auditoria)
        if old_status and old_status != instance.status:
            self._log_status_activity(instance, old_status, instance.status)
            self._audit_status_change(instance, old_status, instance.status)
        hot_statuses = (
            'scheduled', 'pre_meeting', 'meeting_done', 'meeting_1_done',
            'tech_analysis', 'meeting_2_done', 'proposal', 'won',
            'data_collection', 'production',
        )
        if instance.status in hot_statuses and instance.temperature != 'hot':
            instance.temperature = 'hot'
            instance.save(update_fields=['temperature'])
        # Gerar faturas/comissão ao fechar lead.
        # v32: o funil novo fecha o card pela coluna "Projeto Fechado"
        # (status `projeto_fechado`) — não mais por `won` (que virou apenas o
        # alias legado, ver frontend COLUMN_STATUS_ALIASES). O gate exclusivo
        # em `won` deixava o caminho PRIMÁRIO de fechamento (drag → projeto_fechado)
        # sem gerar PartnerCommission/recebíveis (perda silenciosa de comissão do
        # parceiro indicador). Tratamos os status de fechamento como equivalentes.
        # Idempotente: _generate_partner_commission deduplica via
        # PartnerCommission.filter(prospect=...).exists(); _generate_receivables
        # via prospect.receivables_generated_at.
        CLOSING_STATUSES = ('won', 'projeto_fechado')
        if old_status not in CLOSING_STATUSES and instance.status in CLOSING_STATUSES:
            self._generate_receivables(instance, self.request.user)
            self._generate_partner_commission(instance)
        # Marcar entrada como paga ao ir para produção
        if old_status != 'production' and instance.status == 'production':
            self._mark_entry_paid(instance, self.request.user)

    @staticmethod
    def _resolve_project_value(prospect):
        """Bug #10: comissao de parceiro NAO pode ser derivada de campo
        livremente editavel (prospect.proposal_value). Prefere o valor de
        uma Proposal aprovada/convertida — esse valor passou pelo workflow
        de aprovacao e e' auditavel. So cai em prospect.proposal_value /
        estimated_value como fallback (leads sem proposta formal).
        """
        approved_proposal = Proposal.objects.filter(
            prospect=prospect,
            status__in=['approved', 'converted'],
        ).order_by('-created_at').first()
        if approved_proposal and approved_proposal.total_value:
            return float(approved_proposal.total_value)
        return float(prospect.proposal_value or prospect.estimated_value or 0)

    @staticmethod
    def _generate_partner_commission(prospect):
        """Gera comissão do parceiro (se lead foi indicado por parceiro)."""
        if not prospect.referred_by_id:
            return
        # Parceiro inativo não recebe comissão
        if not prospect.referred_by.is_active:
            logger.warning(
                f"Comissão não gerada: parceiro {prospect.referred_by_id} está inativo "
                f"(prospect {prospect.id})"
            )
            return
        # Evitar duplicata (forma segura para OneToOne)
        if PartnerCommission.objects.filter(prospect=prospect).exists():
            return
        project_value = ProspectViewSet._resolve_project_value(prospect)
        if project_value < 10_000:
            logger.info(
                f"Comissão não gerada: valor R${project_value:.2f} abaixo da faixa mínima "
                f"(prospect {prospect.id}, parceiro {prospect.referred_by_id})"
            )
            return
        result = PartnerCommission.calculate(project_value)
        if result['value'] > 0:
            PartnerCommission.objects.create(
                partner=prospect.referred_by,
                prospect=prospect,
                project_value=project_value,
                commission_pct=result['pct'],
                commission_value=result['value'],
            )
            logger.info(
                f"Comissão {result['pct']}% = R${result['value']} gerada para "
                f"parceiro {prospect.referred_by.full_name} — prospect {prospect.id}"
            )
            # Email de comissão → SOMENTE o parceiro que indicou
            from notifications.email_renderer import send_template_email
            fmt_val = f"R$ {project_value:,.2f}".replace(',', 'X').replace('.', ',').replace('X', '.')
            fmt_comm = f"R$ {float(result['value']):,.2f}".replace(',', 'X').replace('.', ',').replace('X', '.')
            send_template_email.delay('lead_closed', prospect.referred_by.email, {
                'nome_parceiro': prospect.referred_by.full_name,
                'empresa_lead': prospect.company_name,
                'valor_projeto': fmt_val,
                'valor_comissao': fmt_comm,
            })

    @staticmethod
    def _proposal_plan_exists(prospect):
        """True se o prospect tem proposta aprovada/convertida COM plano de
        pagamento — nesse caso o pré-cadastro F4 (a partir do
        ProposalPaymentPlan) é a fonte da verdade dos recebíveis, e o caminho
        legado NÃO deve gerar nada (dedupe da cobrança em dobro, doc 09 §04 E).
        """
        return Proposal.objects.filter(
            prospect=prospect,
            status__in=['approved', 'converted'],
            payment_plan__isnull=False,
        ).exists()

    @staticmethod
    def _generate_receivables(prospect, user):
        """Gera faturas A Receber ao fechar lead (CAMINHO LEGADO).

        v32 ajustes (doc 09 §04 item E / cobrança em dobro do teste E2E): se
        existe proposta com ProposalPaymentPlan, os recebíveis nascem do
        pré-cadastro F4 (finance.services.precadastrar_invoice_da_proposta) na
        submissão da Coleta de Dados. Para NÃO cobrar em dobro, este caminho
        legado só roda quando NÃO há plano de pagamento na proposta (leads
        antigos sem plano estruturado).

        Idempotente: se `prospect.receivables_generated_at` ja esta setado,
        nao gera de novo (evita duplicacao em won -> production -> won).
        Atomico: o conjunto de invoices eh criado dentro de uma unica
        transacao — se qualquer parcela falhar, nenhuma fica commitada.
        """
        from finance.models import Invoice
        from finance.invoice_generator import _next_invoice_number
        from django.db import transaction as db_tx
        from datetime import date
        from decimal import Decimal, ROUND_HALF_UP

        # Bug #3: idempotencia — nao re-gerar se ja rodou
        if prospect.receivables_generated_at is not None:
            return

        # Dedupe (cobrança em dobro): o pré-cadastro F4 da proposta cobre este
        # prospect — não gerar recebíveis legados em paralelo.
        #
        # CORREÇÃO (deploy v32 sobre prod): o dedupe só é válido quando o F4
        # REALMENTE gera as invoices, i.e. AUTOMATION_FIN_PRECADASTRO == 'on'.
        # Com a flag em 'off'/'dry_run' (DEFAULT = dry_run) o signal F4 só loga e
        # NÃO cria nada; suprimir o legado nesse caso deixaria o deal SEM nenhum
        # recebível (perda silenciosa de faturamento). Só desligamos o legado
        # quando a automação F4 está ativa de fato.
        from finance.flags import get_automation_flag
        f4_active = get_automation_flag('AUTOMATION_FIN_PRECADASTRO') == 'on'
        if f4_active and ProspectViewSet._proposal_plan_exists(prospect):
            logger.info(
                'Receivables legado pulado para prospect %s: proposta com '
                'ProposalPaymentPlan existe e F4 ativo — pré-cadastro F4 é a fonte.',
                prospect.id,
            )
            return

        # L4 (code review): valores monetários em Decimal (não float). Os campos
        # de Invoice são DecimalField; float introduzia erro de ponto flutuante
        # (ex.: 0.1+0.2) que se acumula em parcelas e diverge do total.
        def _money(amount):
            return Decimal(str(amount or 0)).quantize(
                Decimal('0.01'), rounding=ROUND_HALF_UP,
            )

        total = _money(prospect.proposal_value or prospect.estimated_value or 0)
        if total <= 0:
            return

        customer = Customer.objects.filter(
            company_name__iexact=prospect.company_name
        ).first()

        pay_type = prospect.payment_type or 'one_time'
        due = prospect.payment_first_due or date.today()
        method = prospect.payment_method or ''
        desc_base = f'{prospect.company_name}'

        def make_invoice(desc, value, due_date):
            # Numeração robusta via PostgreSQL sequence (invoice_seq_receivable,
            # migration finance/0012). nextval() é atômico em nível DB — imune à
            # colisão de REC-NNNNN que parsing do "último número" causava
            # (IntegrityError -> 500 no teste E2E quando rodava em paralelo ao
            # pré-cadastro F4).
            Invoice.objects.create(
                invoice_type='receivable',
                number=_next_invoice_number('receivable'),
                description=desc,
                customer=customer,
                value=value, discount=0, interest=0, tax=0, total=value,
                issue_date=date.today(), due_date=due_date,
                status='pending',
                payment_method=method,
                notes=f'Gerada do lead: {prospect.company_name}',
                created_by=user,
            )

        # Bug #5: todo o conjunto de receivables fica numa unica transacao.
        # Se a 2a parcela falhar, a 1a NAO fica commitada — o estado
        # "metade gerado" deixa de existir.
        with db_tx.atomic():
            if pay_type == 'one_time':
                make_invoice(f'{desc_base} — Pagamento único', total, due)

            elif pay_type == 'split':
                pct = prospect.payment_split_pct or 50
                entrada = _money(total * Decimal(pct) / Decimal('100'))
                entrega = _money(total - entrada)
                make_invoice(f'{desc_base} — Entrada ({pct}%)', entrada, due)
                # Entrega: 3 meses depois
                em = due.month + 3
                ey = due.year + (em - 1) // 12
                em = (em - 1) % 12 + 1
                entrega_due = date(ey, em, min(due.day, 28))
                make_invoice(
                    f'{desc_base} — Entrega ({100 - pct}%)',
                    entrega, entrega_due,
                )

            elif pay_type == 'installments':
                n = prospect.payment_installments or 1
                parcela = _money(total / Decimal(n))
                for i in range(n):
                    m = due.month + i
                    y = due.year + (m - 1) // 12
                    m = (m - 1) % 12 + 1
                    d = min(due.day, 28)
                    # Última parcela absorve a diferença de arredondamento para
                    # o somatório bater com o total exatamente.
                    value = parcela if i < n - 1 else total - parcela * (n - 1)
                    make_invoice(f'{desc_base} — Parcela {i + 1}/{n}', value,
                                 date(y, m, d))

            elif pay_type == 'monthly':
                mv = _money(prospect.payment_monthly_value or total)
                make_invoice(f'{desc_base} — Mensalidade', mv, due)

            elif pay_type == 'setup_monthly':
                setup = _money(prospect.estimated_value or total)
                mv = _money(prospect.payment_monthly_value or 0)
                make_invoice(f'{desc_base} — Setup', setup, due)
                if mv > 0:
                    m2 = due.month + 1
                    y2 = due.year + (m2 - 1) // 12
                    m2 = (m2 - 1) % 12 + 1
                    make_invoice(f'{desc_base} — Mensalidade', mv,
                                 date(y2, m2, min(due.day, 28)))

            # Marca como gerado DENTRO da mesma transacao — se algo acima
            # falhar, o flag tambem rola back e a proxima tentativa pode rodar.
            prospect.receivables_generated_at = timezone.now()
            prospect.save(update_fields=['receivables_generated_at'])

    @staticmethod
    def _mark_entry_paid(prospect, user):
        """Marca primeira fatura A Receber como paga ao ir para produção.

        CAMINHO LEGADO (v32 F4, doc 08 §12.1): a transição para o status
        deprecado `production` continua marcando a entrada como paga durante
        a convivência de 1 release. O caminho novo é o evento entrada_paga
        do Financeiro (finance/events.py, via Invoice da entrada -> paid).
        Desativação prevista na F5.
        """
        from finance.models import Invoice
        from django.utils import timezone
        logger.info(
            'CAMINHO LEGADO _mark_entry_paid: prospect %s movido para '
            'production — substituido pelo evento entrada_paga do Financeiro '
            '(F4); convivencia ate a F5.', prospect.id,
        )
        inv = Invoice.objects.filter(
            invoice_type='receivable', status='pending',
            description__icontains=prospect.company_name,
        ).order_by('due_date').first()
        if inv:
            inv.status = 'paid'
            inv.paid_date = timezone.now().date()
            inv.paid_amount = inv.total
            inv.save(update_fields=['status', 'paid_date', 'paid_amount'])
            log_crm_activity(prospect, 'won', f'Pagamento recebido — {inv.description}', user)

    @action(detail=True, methods=['post'])
    def conclude(self, request, pk=None):
        """Conclui projeto — resolve faturas pendentes e desativa cliente."""
        from finance.models import Invoice
        prospect = self.get_object()
        # v32: o status novo é 'em_producao'; 'production' é o alias legado.
        # Aceita ambos para que cards v32 também possam ser concluídos.
        if prospect.status not in ('production', 'em_producao'):
            return Response(
                {'error': 'Só projetos em produção podem ser concluídos.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # Resolver faturas pendentes conforme request
        # body: { invoices: [{ id: 1, action: 'pay' }, { id: 2, action: 'cancel' }] }
        # IDOR guard (F1.8): so permite invoice cujo customer bate com o Customer
        # vinculado ao prospect. Previne operator marcar invoice alheia como paga.
        customer_for_prospect = Customer.objects.filter(
            company_name__iexact=prospect.company_name,
        ).first()
        invoice_actions = request.data.get('invoices', [])
        for ia in invoice_actions:
            inv_id = ia.get('id')
            if not inv_id:
                continue
            # Filtra pelo customer vinculado ao prospect. Se nao ha customer
            # correspondente, nao aceita nenhuma action em invoice.
            inv_qs = Invoice.objects.filter(id=inv_id)
            if customer_for_prospect:
                inv_qs = inv_qs.filter(customer=customer_for_prospect)
            else:
                continue
            inv = inv_qs.first()
            if not inv:
                logger.warning(
                    "conclude: tentativa de agir em invoice id=%s fora do escopo "
                    "do prospect id=%s por user=%s",
                    inv_id, prospect.id, request.user.username,
                )
                continue
            if ia.get('action') == 'pay':
                inv.status = 'paid'
                inv.paid_date = timezone.now().date()
                inv.paid_amount = inv.total
                inv.save(update_fields=['status', 'paid_date', 'paid_amount'])
            elif ia.get('action') == 'cancel':
                inv.status = 'cancelled'
                inv.save(update_fields=['status'])

        # Desativar cliente se solicitado
        if request.data.get('deactivate_customer', True):
            customer = Customer.objects.filter(
                company_name__iexact=prospect.company_name,
            ).first()
            if customer:
                customer.is_active = False
                customer.save(update_fields=['is_active'])

        # Mover para concluído
        old_status = prospect.status
        prospect.status = 'concluded'
        prospect.save(update_fields=['status'])
        log_crm_activity(
            prospect, 'concluded',
            f'Projeto concluído — {prospect.company_name}',
            request.user,
        )
        self._audit_status_change(prospect, old_status, 'concluded', origin='action:conclude')
        return Response(ProspectSerializer(prospect).data)

    @action(detail=True, methods=['get'], url_path='pending-invoices')
    def pending_invoices(self, request, pk=None):
        """Lista faturas pendentes do prospect para o modal de conclusão."""
        from finance.models import Invoice
        prospect = self.get_object()
        invoices = Invoice.objects.filter(
            invoice_type='receivable', status='pending',
            description__icontains=prospect.company_name,
        ).values('id', 'number', 'description', 'total', 'due_date', 'status')
        return Response(list(invoices))

    @action(detail=False, methods=['get'])
    def pipeline(self, request):
        STATUS_ORDER = [
            # caminho principal v32 (12 etapas)
            'new', 'qualifying', 'qualified', 'meeting_invite',
            'scheduled', 'pre_meeting', 'meeting_1_done', 'tech_analysis',
            'meeting_2_done', 'proposal', 'won', 'data_collection',
            # ramos
            'disqualified', 'no_show', 'follow_up',
            # legados
            'meeting_done', 'production', 'concluded', 'not_closed', 'lost',
        ]
        pipeline = self.get_queryset().values('status').annotate(
            count=Count('id'),
            total_value=Sum('estimated_value')
        )
        pipeline_dict = {row['status']: row for row in pipeline}
        ordered = [
            pipeline_dict.get(s, {'status': s, 'count': 0, 'total_value': 0})
            for s in STATUS_ORDER
        ]
        return Response(ordered)

    @action(detail=True, methods=['post'])
    def qualify(self, request, pk=None):
        """Registra os critérios de qualificação e avança o status."""
        prospect = self.get_object()
        data = request.data
        has_operation   = data.get('has_operation')
        has_budget      = data.get('has_budget')
        is_decision_maker = data.get('is_decision_maker')
        has_urgency     = data.get('has_urgency')
        score = sum([
            bool(has_operation), bool(has_budget),
            bool(is_decision_maker), bool(has_urgency),
        ])
        old_status = prospect.status
        prospect.has_operation    = has_operation
        prospect.has_budget       = has_budget
        prospect.is_decision_maker = is_decision_maker
        prospect.has_urgency      = has_urgency
        prospect.qualification_score = score
        prospect.status = 'qualified' if score >= 3 else 'disqualified'
        prospect.save()
        act_type = 'qualified' if score >= 3 else 'disqualified'
        log_crm_activity(prospect, act_type, f'Score {score}/4', request.user)
        if old_status != prospect.status:
            self._audit_status_change(prospect, old_status, prospect.status, origin='action:qualify')
        logger.info(f"Prospect {prospect.id} qualificado (score {score}/4) por {request.user.username}")
        return Response(ProspectSerializer(prospect).data)

    @action(detail=True, methods=['post'])
    def schedule_meeting(self, request, pk=None):
        """Registra o agendamento da reunião via Calendly."""
        prospect = self.get_object()
        closer_name = request.data.get('closer_name', '')
        meeting_scheduled_at = request.data.get('meeting_scheduled_at')
        meeting_link = request.data.get('meeting_link', '')
        if not meeting_scheduled_at:
            return Response({'error': 'meeting_scheduled_at é obrigatório'}, status=status.HTTP_400_BAD_REQUEST)
        old_status = prospect.status
        prospect.closer_name = closer_name
        prospect.meeting_scheduled_at = meeting_scheduled_at
        prospect.meeting_link = meeting_link
        prospect.status = 'scheduled'
        prospect.temperature = 'hot'
        prospect.save()
        log_crm_activity(prospect, 'meeting_scheduled', f'Reunião agendada — {meeting_scheduled_at}', request.user)
        if old_status != 'scheduled':
            self._audit_status_change(prospect, old_status, 'scheduled', origin='action:schedule_meeting')
        logger.info(f"Prospect {prospect.id} agendado para {meeting_scheduled_at} por {request.user.username}")
        return Response(ProspectSerializer(prospect).data)

    @action(detail=True, methods=['post'])
    def mark_no_show(self, request, pk=None):
        """Lead não compareceu à reunião."""
        prospect = self.get_object()
        old_status = prospect.status
        prospect.meeting_attended = False
        prospect.status = 'no_show'
        prospect.follow_up_reason = 'nao_compareceu'
        prospect.save()
        log_crm_activity(prospect, 'no_show', 'Não compareceu à reunião', request.user)
        if old_status != 'no_show':
            self._audit_status_change(prospect, old_status, 'no_show', origin='action:mark_no_show')
        logger.info(f"Prospect {prospect.id} marcado como no-show por {request.user.username}")
        return Response(ProspectSerializer(prospect).data)

    @action(detail=True, methods=['post'])
    def mark_attended(self, request, pk=None):
        """Lead compareceu à reunião (v32: Reunião 1 → meeting_1_done)."""
        prospect = self.get_object()
        old_status = prospect.status
        prospect.meeting_attended = True
        prospect.status = 'meeting_1_done'
        prospect.save()
        log_crm_activity(prospect, 'meeting_1_done', 'Reunião 1 realizada', request.user)
        if old_status != 'meeting_1_done':
            self._audit_status_change(prospect, old_status, 'meeting_1_done', origin='action:mark_attended')
        logger.info(f"Prospect {prospect.id} marcado como reunião realizada por {request.user.username}")
        return Response(ProspectSerializer(prospect).data)

    @action(detail=True, methods=['post'])
    def mark_ebook_sent(self, request, pk=None):
        """Registra que o e-book personalizado foi enviado ao lead."""
        prospect = self.get_object()
        prospect.ebook_sent_at = timezone.now()
        prospect.save()
        logger.info(f"E-book enviado para prospect {prospect.id} por {request.user.username}")
        return Response(ProspectSerializer(prospect).data)

    @action(detail=True, methods=['get'])
    def messages(self, request, pk=None):
        """GET /api/v1/sales/prospects/{id}/messages/ — histórico de mensagens."""
        prospect = self.get_object()
        qs = ProspectMessage.objects.filter(prospect=prospect).order_by('sent_at')
        page = self.paginate_queryset(qs)
        if page is not None:
            serializer = ProspectMessageSerializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        serializer = ProspectMessageSerializer(qs, many=True)
        return Response(serializer.data)

    @action(detail=True, methods=['post'], url_path='create-onboarding')
    def create_onboarding(self, request, pk=None):
        """Cria formulário de onboarding para um prospect fechado (idempotente)."""
        from django.db import IntegrityError

        prospect = self.get_object()
        # v32 ajustes (doc 09 §T-E2E P0.2 / T01): aprovar a proposta move o card
        # para `coleta_de_dados` — é AÍ que o link do forms precisa estar
        # disponível. Aceitamos os status novos (coleta_de_dados/projeto_fechado/
        # em_producao) além dos legados equivalentes (won/data_collection/
        # production). Status nessa lista são "fechados ou em coleta".
        ONBOARDING_ALLOWED_STATUSES = (
            'won', 'data_collection', 'production',           # legados
            'coleta_de_dados', 'projeto_fechado', 'em_producao',  # v32 novos
        )
        if prospect.status not in ONBOARDING_ALLOWED_STATUSES:
            return Response(
                {'error': (
                    'Cadastro só pode ser criado para leads em Coleta de Dados '
                    'ou fechados.'
                )},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # Retorna existente se já criado
        if hasattr(prospect, 'onboarding'):
            try:
                onboarding = prospect.onboarding
                return Response(
                    ClientOnboardingInternalSerializer(onboarding).data,
                    status=status.HTTP_200_OK,
                )
            except ClientOnboarding.DoesNotExist:
                pass
        # Criar com proteção contra duplicata (race condition)
        try:
            with transaction.atomic():
                onboarding = ClientOnboarding.objects.create(
                    prospect=prospect,
                    customer=prospect.customer,
                    created_by=request.user,
                )
        except IntegrityError:
            # Criação concorrente — retorna o existente
            onboarding = ClientOnboarding.objects.get(prospect=prospect)
            return Response(
                ClientOnboardingInternalSerializer(onboarding).data,
                status=status.HTTP_200_OK,
            )
        log_crm_activity(
            prospect, 'other',
            'Formulário de cadastro criado',
            request.user,
        )
        logger.info(f"Onboarding criado para prospect {prospect.id} por {request.user.username}")
        return Response(
            ClientOnboardingInternalSerializer(onboarding).data,
            status=status.HTTP_201_CREATED,
        )


@extend_schema(tags=['sales'])
class ProposalViewSet(viewsets.ModelViewSet):
    queryset = Proposal.objects.select_related('customer', 'prospect', 'assigned_to', 'created_by')
    serializer_class = ProposalSerializer
    permission_classes = [CommercialSectorAccess]
    # (review ciclo 1) O default global (PAGE_SIZE=20, sem page_size_query_
    # param) ignorava ?page_size= — o Fechar Negócio só enxergava as 20
    # propostas mais recentes.
    pagination_class = DynamicPageSizePagination

    def get_queryset(self):
        queryset = super().get_queryset()
        prop_status = self.request.query_params.get('status', None)
        if prop_status:
            queryset = queryset.filter(status=prop_status)
        # Filtro server-side por lead (review ciclo 1): o FunilTab localiza a
        # proposta aprovável do prospect sem varrer a lista paginada inteira.
        prospect_id = self.request.query_params.get('prospect', None)
        if prospect_id:
            try:
                queryset = queryset.filter(prospect_id=int(prospect_id))
            except (TypeError, ValueError):
                queryset = queryset.none()
        return queryset

    def update(self, request, *args, **kwargs):
        """[R1] Trava pós-fechamento (§2.7-a) — cobre PUT e PATCH.

        Antes do B2 NÃO existia trava nenhuma: PATCH em proposta approved
        retornava 200, reescrevia total_value via _enforce_commercial_total e
        até regredia status. Agora:
          (i) campos comerciais em approved/converted -> 403 para TODOS;
          (ii) demais campos -> 403 para operator, 200 + audit para gestor;
          (iii) fechamento é registrado APENAS pela action approve.
        """
        proposal = self.get_object()
        if proposal.status in LOCKED_PROPOSAL_STATUSES:
            touched = COMMERCIAL_LOCKED_FIELDS & set(request.data.keys())
            if touched:
                return Response(
                    {'error': (
                        f'Proposta fechada — campos comerciais travados: '
                        f'{sorted(touched)}. Fechamento é registrado apenas '
                        f'pela action approve.'
                    )},
                    status=status.HTTP_403_FORBIDDEN,
                )
            if getattr(request.user, 'role', None) not in ('manager', 'admin'):
                return Response(
                    {'error': 'Proposta fechada — edição requer gestor.'},
                    status=status.HTTP_403_FORBIDDEN,
                )
            # Gestor editando campos NÃO-comerciais (notes, terms, valid_until,
            # assigned_to, title, description...) — permitido COM rastro:
            log_audit(
                request.user, 'proposal_locked_update', 'proposal',
                resource_id=str(proposal.id),
                details=(
                    f'Edição pós-fechamento nos campos: '
                    f'{sorted(request.data.keys())}'
                ),
                request=request,
            )
        return super().update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        proposal = self.get_object()
        # Remover arquivo do disco
        if proposal.proposal_file:
            try:
                proposal.proposal_file.delete(save=False)
            except Exception as e:
                logger.warning(f"Erro ao remover arquivo da proposta {proposal.id}: {e}")
        logger.info(
            f"Proposta {proposal.id} ({proposal.number}) "
            f"excluída por {request.user.username}"
        )
        return super().destroy(request, *args, **kwargs)

    def perform_create(self, serializer):
        with transaction.atomic():
            last_proposal = Proposal.objects.select_for_update().order_by('-id').first()
            if last_proposal:
                try:
                    last_seq = int(last_proposal.number.split('-')[1])
                except (IndexError, ValueError):
                    last_seq = 0
            else:
                last_seq = 0
            next_number = f"PROP-{last_seq + 1:05d}"
            proposal = serializer.save(
                number=next_number,
                status='draft',
                created_by=self.request.user,
            )
            if proposal.prospect_id:
                log_crm_activity(
                    proposal.prospect, 'proposal_created',
                    f'Proposta #{next_number} — R$ {proposal.total_value}',
                    self.request.user,
                )

    @action(detail=True, methods=['post'])
    def send(self, request, pk=None):
        proposal = self.get_object()
        if proposal.status != 'draft':
            return Response(
                {'error': f'Apenas propostas em rascunho podem ser enviadas (status atual: {proposal.status})'},
                status=status.HTTP_400_BAD_REQUEST
            )
        proposal.status = 'sent'
        proposal.sent_at = timezone.now()
        proposal.save()
        # Mover lead para "Proposta Enviada" ao enviar.
        # v32: os status de fechamento/produção vêm DEPOIS de 'proposal'. Reenviar
        # (ou enviar uma 2ª proposta) NÃO pode rebaixar um card já avançado para
        # 'proposal'. Usa a constante compartilhada com _on_proposal_approved para
        # os dois pontos não divergirem (inclui coleta_de_dados/projeto_fechado/
        # em_producao/concluded/disqualified + legados).
        if proposal.prospect_id:
            Prospect.objects.filter(pk=proposal.prospect_id).exclude(
                status__in=ADVANCED_FUNNEL_STATUSES,
            ).update(status='proposal')
        if proposal.prospect:
            log_crm_activity(proposal.prospect, 'proposal_sent', f'Proposta #{proposal.number} enviada', request.user)
        logger.info(f"Proposta {proposal.id} enviada por {request.user.username}")
        return Response(ProposalSerializer(proposal).data)

    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        proposal = self.get_object()
        # S7B.3: self-approval — operator não pode aprovar a própria proposta
        # (dispara _generate_commissions → ClientCost para si mesmo).
        # admin/manager seguem podendo, é hierarquia normal do funil.
        if (
            proposal.created_by_id == request.user.id
            and getattr(request.user, 'role', None) == 'operator'
        ):
            raise PermissionDenied(
                'Operadores não podem aprovar a própria proposta.'
            )
        if proposal.status not in ('sent', 'draft', 'negotiation', 'viewed'):
            return Response(
                {'error': f'Proposta não pode ser aprovada (status atual: {proposal.status})'},
                status=status.HTTP_400_BAD_REQUEST
            )
        # [B2] Guard 3 — valida o payload de fechamento (R2), a recorrência
        # (R7) e o PISO por role (D4/R6/R8). Read-only: roda ANTES do atomic,
        # nada muda em caso de 400/403. Com table_value não-nulo o guard roda
        # MESMO SEM payload (fechamento implícito, R6). None só para proposta
        # legada sem payload — único caminho que não executa branch novo.
        closing = self._validate_closing_payload(proposal, request)
        if isinstance(closing, Response):
            return closing

        # M2: núcleo atômico — a mudança de status e a garantia do Customer
        # commitam juntos (transação coerente). _ensure_customer_for_proposal
        # roda em SAVEPOINT (atomic aninhado) com seu próprio try/except: se a
        # criação do Customer falhar, só o savepoint dele faz rollback (sem
        # Customer pela metade) — o status `approved` permanece e a aprovação
        # NÃO é derrubada (H1). O select_for_update no prospect (dentro do
        # helper) continua intacto.
        with transaction.atomic():
            update_fields = ['status', 'updated_at']
            if closing is not None:
                # [B2] Fechamento aplicado DENTRO do atomic e ANTES de
                # _generate_commissions — comissão sai sobre o FECHADO.
                self._apply_closing_payload(proposal, closing, request)
                update_fields = [
                    'status', 'total_value', 'closed_value_at', 'updated_at',
                ]
            proposal.status = 'approved'
            proposal.save(update_fields=update_fields)

            # P0.1 (raiz do caminho feliz, doc 09 §T-E2E): garante o Customer do
            # prospect ANTES de qualquer efeito que dependa dele. Sem isso, o
            # pré-cadastro F4, o _sync_customer do onboarding e o
            # LegalCase(contrato) abortavam calados no submit, e a comissão
            # (abaixo) nunca era gerada. Idempotente: reaproveita o Customer
            # existente (por FK / e-mail / empresa).
            self._ensure_customer_for_proposal(proposal, request.user)

        # Gerar comissões automaticamente (agora com Customer garantido — P1.6)
        self._generate_commissions(proposal, request.user)

        if proposal.prospect:
            log_crm_activity(
                proposal.prospect, 'proposal_approved',
                f'Proposta #{proposal.number} aprovada — R$ {proposal.total_value}',
                request.user,
            )
            # v32 ajustes (doc 09 §04, item 01°/02°): aprovar a proposta
            #   (a) deriva o project_type do prospect da forma de pagamento
            #       (one_time -> fechado / recurring -> recorrente), eliminando
            #       a duplicidade B do doc;
            #   (b) MOVE o card do prospect para a Coleta de Dados
            #       (status coleta_de_dados) — o fechamento (won/projeto_fechado)
            #       NÃO é automatizado no aceite (decisão de John 2026-06-11).
            # Isolado em try/except para não derrubar a aprovação.
            self._on_proposal_approved(proposal, request.user)

        logger.info(f"Proposta {proposal.id} aprovada por {request.user.username}")
        return Response(ProposalSerializer(proposal).data)

    def _validate_closing_payload(self, proposal, request):
        """[B2 §2.3] Valida o fechamento e o piso — read-only, roda antes do atomic.

        Retorna:
          - None: proposta legada (table_value null) SEM payload — fluxo
            atual byte a byte (nenhum branch novo executa);
          - Response 400: payload estruturalmente inválido / reconciliação
            R2 violada;
          - dict normalizado {'closed_value', 'payment_plan_data',
            'below_floor', 'recurring_changed', 'recurring_old',
            'recurring_new', 'implicit'} para _apply_closing_payload.
        Levanta PermissionDenied (403) para operator abaixo do piso (D4/R6)
        ou alterando a mensalidade planejada no fechamento (R7/D2).
        """
        data = request.data if isinstance(request.data, dict) else {}
        raw_closed = data.get('closed_value')
        payment_plan_data = data.get('payment_plan')
        has_payload = raw_closed is not None or payment_plan_data is not None

        if not has_payload and proposal.table_value is None:
            return None  # legada sem payload — comportamento atual intacto

        plan = getattr(proposal, 'payment_plan', None)
        role = getattr(request.user, 'role', None)
        is_gestor = role in ('manager', 'admin')

        closing = {
            'payment_plan_data': None,
            'below_floor': False,
            'recurring_changed': False,
            'recurring_old': None,
            'recurring_new': None,
            'implicit': not has_payload,
        }

        if has_payload:
            # (a) validações estruturais — 400 para qualquer role
            if raw_closed is None:
                return Response(
                    {'error': 'closed_value é obrigatório ao informar a forma final.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            try:
                closed_value = Decimal(str(raw_closed))
            except (InvalidOperation, ValueError, TypeError):
                closed_value = None
            if (
                closed_value is None
                or not closed_value.is_finite()
                or closed_value <= 0
            ):
                return Response(
                    {'error': 'closed_value inválido.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            closing['closed_value'] = closed_value

            if payment_plan_data is not None:
                plan_serializer = ProposalPaymentPlanSerializer(
                    data=payment_plan_data, partial=True,
                )
                if not plan_serializer.is_valid():
                    return Response(
                        plan_serializer.errors,
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                validated_plan = dict(plan_serializer.validated_data)

                # (b) Reconciliação obrigatória valor × plano (R2): o
                # one_time_amount da forma final determina o total_value —
                # divergente do closed_value seria bypass do piso.
                provided_amount = validated_plan.get('one_time_amount')
                if (
                    provided_amount is not None
                    and Decimal(provided_amount) != closed_value
                ):
                    return Response(
                        {'error': (
                            'one_time_amount da forma final difere de '
                            'closed_value — os dois devem ser iguais.'
                        )},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                effective_plan_type = validated_plan.get('plan_type') or (
                    plan.plan_type if plan is not None else 'one_time'
                )
                if effective_plan_type == 'recurring_only':
                    return Response(
                        {'error': (
                            'Fechamento com closed_value não se aplica a '
                            'Só Mensal — aprove sem payload.'
                        )},
                        status=status.HTTP_400_BAD_REQUEST,
                    )

                # (b2) [R7] Guard da recorrência (D2: mensalidade SEM
                # desconto): payload divergente do plano planejado só gestor.
                if plan is not None and plan.plan_type in (
                    'recurring_only', 'setup_plus_recurring',
                ):
                    planned_amount = Decimal(plan.recurring_amount or 0)
                    planned_months = plan.recurring_duration_months or 0
                    # (review ciclo 1) REMOÇÃO da recorrência é divergência
                    # tanto quanto rebaixá-la: plan_type saindo de *_recurring
                    # mata a mensalidade planejada inteira (ex.: 5000×12 =
                    # 60k) — F4/contrato deixariam de gerar a recorrência.
                    payload_plan_type = validated_plan.get('plan_type')
                    removes_recurrence = (
                        payload_plan_type is not None
                        and payload_plan_type not in (
                            'recurring_only', 'setup_plus_recurring',
                        )
                    )
                    divergent = removes_recurrence
                    payload_amount = validated_plan.get('recurring_amount')
                    if (
                        payload_amount is not None
                        and Decimal(payload_amount) != planned_amount
                    ):
                        divergent = True
                    payload_months = validated_plan.get(
                        'recurring_duration_months',
                    )
                    if (
                        payload_months is not None
                        and int(payload_months) != int(planned_months)
                    ):
                        divergent = True
                    if divergent:
                        old_rec = {
                            'plan_type': plan.plan_type,
                            'recurring_amount': str(planned_amount),
                            'recurring_duration_months': planned_months,
                        }
                        new_rec = {
                            'plan_type': (
                                payload_plan_type if payload_plan_type
                                else plan.plan_type
                            ),
                            'recurring_amount': str(
                                payload_amount if payload_amount is not None
                                else planned_amount
                            ),
                            'recurring_duration_months': (
                                int(payload_months)
                                if payload_months is not None
                                else planned_months
                            ),
                        }
                        if not is_gestor:
                            log_audit(
                                request.user,
                                'proposal_recurring_change_denied', 'proposal',
                                resource_id=str(proposal.id),
                                details=(
                                    'Fechamento tentou alterar ou remover a '
                                    'mensalidade planejada (D2) sem perfil '
                                    'de gestor.'
                                ),
                                old_value=old_rec, new_value=new_rec,
                                request=request,
                            )
                            raise PermissionDenied(
                                'Mensalidade planejada não pode ser alterada '
                                'ou removida no fechamento por operador — '
                                'requer gestor.'
                            )
                        closing['recurring_changed'] = True
                        closing['recurring_old'] = old_rec
                        closing['recurring_new'] = new_rec

                closing['payment_plan_data'] = validated_plan
            else:
                # closed_value sem forma nova aplica sobre o plano EFETIVO —
                # que não pode ser Só Mensal (§2.3-b no plano efetivo).
                if plan is not None and plan.plan_type == 'recurring_only':
                    return Response(
                        {'error': (
                            'Fechamento com closed_value não se aplica a '
                            'Só Mensal — aprove sem payload.'
                        )},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
        else:
            # (d) [R6] Fechamento implícito: proposta COM tabela aprovada sem
            # payload fecha no valor corrente — piso validado, closed_value_at
            # setado, audit emitido. Badge/avg_discount_pct nunca ficam cegos.
            closing['closed_value'] = proposal.total_value or Decimal('0')

        # (c) [R6/R8] Guard do piso sobre o valor EFETIVO — roda em TODO
        # approve de proposta com tabela, com ou sem payload. Rebaixar o valor
        # por PATCH antes do approve NÃO contorna o piso.
        floor = proposal.floor_value
        if floor is not None and closing['closed_value'] < floor:
            closing['below_floor'] = True
            if not is_gestor:
                log_audit(
                    request.user, 'proposal_close_below_floor_denied',
                    'proposal', resource_id=str(proposal.id),
                    details=(
                        f'Approve abaixo do piso autorizado (R$ {floor}) '
                        f'negado para role={role}.'
                    ),
                    old_value={
                        'table_value': str(proposal.table_value),
                        'floor_value': str(floor),
                    },
                    new_value={'closed_value': str(closing['closed_value'])},
                    request=request,
                )
                raise PermissionDenied(
                    f'Valor abaixo do piso autorizado (R$ {floor}) — '
                    f'requer aprovação de um gestor.'
                )

        return closing

    def _apply_closing_payload(self, proposal, closing, request):
        """[B2 §2.4] Aplica o fechamento — DENTRO do atomic, ANTES das comissões.

        Não persiste a proposal (o approve salva com update_fields) — só muda
        a instância + o plano. Reusa _enforce_commercial_total como única
        fonte da regra total_value = one_time_amount | 0.
        """
        user = request.user
        old_total = proposal.total_value
        plan = getattr(proposal, 'payment_plan', None)

        if not closing['implicit']:
            if closing['payment_plan_data'] is not None:
                defaults = dict(closing['payment_plan_data'])
                # one_time_amount SEMPRE ancorado no closed_value (R2:
                # divergência já deu 400; ausência é forçada aqui).
                defaults['one_time_amount'] = closing['closed_value']
                if defaults.get('one_time_mode') == 'metade_entrega':
                    defaults['final_on_delivery'] = True
                plan, _created = ProposalPaymentPlan.objects.update_or_create(
                    proposal=proposal, defaults=defaults,
                )
            elif plan is None:
                plan = ProposalPaymentPlan.objects.create(
                    proposal=proposal, plan_type='one_time',
                    one_time_amount=closing['closed_value'],
                )
            else:
                plan.one_time_amount = closing['closed_value']
                plan.save()
            # Mantém o cache da relação reversa coerente para
            # _derive_project_type e para o ProposalSerializer da resposta.
            proposal.payment_plan = plan
            # Recalcula o total REUSANDO a regra existente (não duplicar):
            tmp = {}
            ProposalSerializer._enforce_commercial_total(tmp, {
                'plan_type': plan.plan_type,
                'one_time_amount': plan.one_time_amount,
            })
            proposal.total_value = tmp['total_value']

        # Explícito E implícito: o fechamento fica datado (indicador D7).
        proposal.closed_value_at = timezone.now()

        # Rastro do caso Barter (57k -> 38k): TODO fechamento é auditado.
        log_audit(
            user, 'proposal_closed', 'proposal',
            resource_id=str(proposal.id),
            details=(
                f'Fechamento registrado — R$ {closing["closed_value"]} '
                + ('(implícito no valor corrente).' if closing['implicit']
                   else '(payload do Fechar Negócio).')
            ),
            old_value={
                'total_value': str(old_total),
                'table_value': (
                    str(proposal.table_value)
                    if proposal.table_value is not None else None
                ),
            },
            new_value={
                'closed_value': str(closing['closed_value']),
                'one_time_mode': getattr(plan, 'one_time_mode', '') or '',
                'below_floor': closing['below_floor'],
                'implicit': closing['implicit'],
                'recurring_changed': closing['recurring_changed'],
            },
            request=request,
        )
        if closing['below_floor']:
            log_audit(
                user, 'proposal_closed_below_floor', 'proposal',
                resource_id=str(proposal.id),
                details=(
                    f'Gestor aprovou fechamento abaixo do piso '
                    f'(R$ {proposal.floor_value}).'
                ),
                old_value={
                    'table_value': str(proposal.table_value),
                    'floor_value': str(proposal.floor_value),
                },
                new_value={
                    'closed_value': str(closing['closed_value']),
                    'discount_pct': str(proposal.discount_pct),
                },
                request=request,
            )
        if closing['recurring_changed']:
            log_audit(
                user, 'proposal_recurring_changed_at_close', 'proposal',
                resource_id=str(proposal.id),
                details='Gestor alterou a mensalidade planejada no fechamento (D2).',
                old_value=closing['recurring_old'],
                new_value=closing['recurring_new'],
                request=request,
            )

    @staticmethod
    def _derive_project_type(plan):
        """Deriva o project_type do Prospect a partir do plano de pagamento.

        Regra (doc 09 §04 item 02°): pagamento ÚNICO -> projeto fechado;
        qualquer recorrência (recurring_only / setup_plus_recurring) ->
        projeto recorrente. Retorna '' se não há plano (não sobrescreve).
        """
        if plan is None:
            return ''
        if plan.plan_type == 'one_time':
            return 'fechado'
        if plan.plan_type in ('recurring_only', 'setup_plus_recurring'):
            return 'recorrente'
        return ''

    @staticmethod
    def _ensure_customer_for_proposal(proposal, user):
        """P0.1: cria/obtém o Customer do prospect e vincula proposta+prospect.

        Ponto certo do funil (doc 09 §T-E2E P0.1): ao aprovar a proposta — que
        move o card para a Coleta de Dados — o Customer já precisa existir, pois
        o submit do onboarding dispara o pré-cadastro F4, o _sync_customer e o
        LegalCase(contrato), todos dependentes de um Customer.

        Idempotente:
          - se a proposta já tem customer, não faz nada;
          - reaproveita Customer existente por e-mail do contato;
          - só então cria um novo (mesma regra do convert_to_contract).
        Isolado em try/except — uma falha aqui NÃO derruba a aprovação.

        Returns: o Customer resolvido (ou None se não foi possível).
        """
        if proposal.customer_id:
            return proposal.customer
        prospect = proposal.prospect
        if prospect is None:
            return None
        from django.db import IntegrityError
        try:
            try:
                with transaction.atomic():
                    customer = ProposalViewSet._resolve_or_create_customer(
                        prospect, proposal, user,
                    )
            except IntegrityError as exc:
                # M1: corrida cross-prospect — outra aprovação criou o Customer
                # (unique de Customer.email) entre o nosso filter e o create.
                # Re-resolve por e-mail e segue (sem duplicar). Se ainda assim
                # não achar, re-levanta para o tratamento visível abaixo.
                logger.info(
                    'P0.1: IntegrityError ao criar Customer (proposta %s) — '
                    'corrida concorrente; re-resolvendo por e-mail: %s',
                    proposal.number, exc,
                )
                with transaction.atomic():
                    customer = ProposalViewSet._resolve_or_create_customer(
                        prospect, proposal, user, recreate_ok=False,
                    )
            return customer
        except Exception as exc:  # noqa: BLE001 — isolamento de efeito colateral
            # H1: a falha NÃO pode sumir. Aprovação segue (não derrubada), mas
            # o erro fica VISÍVEL: stack no log + audit de falha + Sentry.
            logger.exception(
                'P0.1: falha ao garantir Customer para a proposta %s '
                '(prospect %s) — aprovação mantida, efeito colateral perdido.',
                proposal.id, getattr(prospect, 'id', None),
            )
            log_audit(
                user, 'customer_autocreate_failed', 'proposal', proposal.id,
                details=(
                    f'Falha ao garantir Customer na aprovação da proposta '
                    f'{proposal.number} (prospect '
                    f'{getattr(prospect, "id", None)}): {exc!r}. '
                    f'Pré-cadastro F4 / LegalCase(contrato) podem não disparar.'
                ),
                new_value={
                    'proposal': proposal.id,
                    'prospect': getattr(prospect, 'id', None),
                    'error': repr(exc),
                },
            )
            capture_exception(exc)
            return None

    @staticmethod
    def _resolve_or_create_customer(prospect, proposal, user, recreate_ok=True):
        """Resolve (e vincula) o Customer do prospect numa transação coerente.

        M1: dedup robusto por chave estável — reaproveita por FK do prospect,
        depois por e-mail (chave única do Customer), e só então cria. Sempre
        revincula proposta + onboarding ao Customer (idempotente).

        `recreate_ok=False` é usado no retry pós-IntegrityError: nesse caminho
        NÃO recriamos (a corrida já criou); se não acharmos por e-mail/empresa,
        deixamos a exceção propagar para o tratamento visível (H1).
        """
        # Lock no prospect para evitar corrida com outra aprovação.
        prospect = Prospect.objects.select_for_update().get(pk=prospect.pk)
        if prospect.customer_id:
            customer = prospect.customer
        else:
            prospect_email = (prospect.contact_email or '').strip()
            prospect_company = (prospect.company_name or '').strip()
            customer = None
            if prospect_email:
                customer = Customer.objects.filter(email=prospect_email).first()
            # Fallback de dedup por empresa (leads sem e-mail) — chave estável
            # o suficiente para não duplicar o mesmo cliente no funil.
            if customer is None and prospect_company:
                customer = Customer.objects.filter(
                    company_name__iexact=prospect_company,
                ).first()
            if customer is None:
                if not recreate_ok:
                    # Retry pós-corrida não achou: propaga p/ tratamento visível.
                    raise Customer.DoesNotExist(
                        f'Customer não resolvido após IntegrityError '
                        f'(proposta {proposal.number}).'
                    )
                if not prospect_company:
                    logger.warning(
                        'P0.1: prospect %s sem company_name — Customer '
                        'não criado na aprovação da proposta %s.',
                        prospect.id, proposal.number,
                    )
                    return None
                customer = Customer.objects.create(
                    customer_type='PJ',
                    company_name=prospect_company,
                    name=(prospect.contact_name or '').strip(),
                    email=prospect_email,
                    phone=(prospect.contact_phone or '').strip(),
                    source='crm',
                    created_by=user,
                )
                logger.info(
                    'P0.1: Customer %s (%s) auto-criado na aprovação da '
                    'proposta %s.',
                    customer.id, customer.company_name, proposal.number,
                )
            prospect.customer = customer
            prospect.save(update_fields=['customer'])
        # Vincula a proposta ao Customer (sempre — idempotente).
        if proposal.customer_id != customer.id:
            proposal.customer = customer
            proposal.save(update_fields=['customer'])
        # Vincula o onboarding existente, se houver, ao Customer.
        onboarding = getattr(prospect, 'onboarding', None)
        if onboarding is not None and not onboarding.customer_id:
            onboarding.customer = customer
            onboarding.save(update_fields=['customer'])
        return customer

    def _on_proposal_approved(self, proposal, user):
        """Efeitos colaterais da aprovação da proposta (isolados).

        1. Deriva/atualiza prospect.project_type da forma de pagamento.
        2. Move o card do prospect para `coleta_de_dados` (etapa nova).

        Um erro aqui NÃO derruba a aprovação — só loga.
        """
        prospect = proposal.prospect
        if prospect is None:
            return
        try:
            plan = getattr(proposal, 'payment_plan', None)
            derived = self._derive_project_type(plan)
            update_fields = []
            if derived and prospect.project_type != derived:
                prospect.project_type = derived
                update_fields.append('project_type')

            # Move o card para Coleta de Dados (não rebaixa terminais nem
            # estados já avançados do fechamento). Mesma constante compartilhada
            # com send() para os dois pontos não divergirem.
            old_status = prospect.status
            if old_status not in ADVANCED_FUNNEL_STATUSES:
                prospect.status = 'coleta_de_dados'
                update_fields.append('status')

            if update_fields:
                prospect.save(update_fields=update_fields)

            if 'status' in update_fields:
                log_crm_activity(
                    prospect, 'data_collection',
                    'Proposta aprovada — card movido para Coleta de Dados',
                    user,
                )
                self._audit_proposal_status_move(
                    prospect, old_status, 'coleta_de_dados', user,
                )
        except Exception as exc:  # noqa: BLE001 — isolamento de efeito colateral
            logger.warning(
                'Falha ao aplicar efeitos de aprovação na proposta %s '
                '(prospect %s): %s', proposal.id, getattr(prospect, 'id', None), exc,
            )

    @staticmethod
    def _audit_proposal_status_move(prospect, old_status, new_status, user):
        """Trilha de auditoria do movimento de card disparado pela aprovação."""
        try:
            log_audit(
                user,
                action='prospect_status_change',
                resource_type='prospect',
                resource_id=prospect.id,
                details=f'{old_status} -> {new_status} (origin=action:proposal_approve)',
                old_value={'status': old_status},
                new_value={'status': new_status},
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning('Falha ao auditar movimento de card: %s', exc)

    @staticmethod
    def _generate_commissions(proposal, user):
        """Gera ClientCost de comissão Closer/SDR ao aprovar proposta.

        Idempotente: se `proposal.commissions_generated_at` ja esta setado,
        nao gera de novo (evita duplicacao em re-aprovacao quando admin
        reverte status via Django Admin).

        P1.6 (doc 09 §T-E2E): a flag `commissions_generated_at` SÓ é marcada no
        bloco atômico final, depois de criar os ClientCost. Os aborts (sem
        valor / sem Customer) retornam ANTES de marcar a flag, então o approve
        re-tenta na próxima vez. Com o Customer garantido em
        _ensure_customer_for_proposal (P0.1), o abort por "sem Customer" não
        acontece mais no caminho feliz.
        """
        from decimal import Decimal, ROUND_HALF_UP
        from django.db import transaction as db_tx
        from finance.models import ClientCost

        # Bug #4: idempotencia — nao re-gerar se ja rodou
        if proposal.commissions_generated_at is not None:
            return

        total = proposal.total_value or Decimal('0')
        if total <= 0:
            return

        # M1: usar o Customer JÁ vinculado à proposta (garantido por
        # _ensure_customer_for_proposal antes desta chamada). O fallback antigo
        # casava por company_name (NÃO único) — podia pegar o cliente errado em
        # homônimos. Agora cai no Customer do prospect (FK estável), nunca por
        # nome. `refresh_from_db` cobre o caso de a FK ter sido setada na mesma
        # request (a instância em memória poderia estar defasada).
        customer = proposal.customer
        if not customer and proposal.prospect_id:
            proposal.refresh_from_db(fields=['customer'])
            customer = proposal.customer
        if not customer and proposal.prospect_id and proposal.prospect.customer_id:
            customer = proposal.prospect.customer

        if not customer:
            logger.warning(f"Comissão não gerada — proposta #{proposal.number} sem cliente vinculado")
            return

        ref_month = timezone.now().date().replace(day=1)
        CLOSER_PCT = Decimal('10')
        SDR_PCT = Decimal('5')

        # Atomic: ou cria os 2 ClientCost + marca flag, ou nada.
        with db_tx.atomic():
            for desc, pct in [('Comissão Closer', CLOSER_PCT), ('Comissão SDR', SDR_PCT)]:
                value = (total * pct / Decimal('100')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                ClientCost.objects.create(
                    customer=customer,
                    cost_category='comercial',
                    description=desc,
                    value=value,
                    reference_month=ref_month,
                    notes=f'Automática — Proposta #{proposal.number} ({pct}% de R${total:.2f})',
                    created_by=user,
                )
            proposal.commissions_generated_at = timezone.now()
            proposal.save(update_fields=['commissions_generated_at'])

    @action(detail=True, methods=['post'])
    def reject(self, request, pk=None):
        proposal = self.get_object()
        if proposal.status in ('approved', 'rejected'):
            return Response(
                {'error': f'Proposta não pode ser rejeitada (status atual: {proposal.status})'},
                status=status.HTTP_400_BAD_REQUEST
            )
        proposal.status = 'rejected'
        proposal.save()
        if proposal.prospect:
            log_crm_activity(proposal.prospect, 'proposal_rejected', f'Proposta #{proposal.number} rejeitada', request.user)
        logger.info(f"Proposta {proposal.id} rejeitada por {request.user.username}")
        return Response(ProposalSerializer(proposal).data)

    @action(detail=True, methods=['get'], url_path='pdf')
    def pdf(self, request, pk=None):
        proposal = self.get_object()
        buffer = io.BytesIO()
        doc = SimpleDocTemplate(
            buffer, pagesize=A4,
            rightMargin=2*cm, leftMargin=2*cm,
            topMargin=2*cm, bottomMargin=2*cm,
        )
        styles = getSampleStyleSheet()
        title_style = ParagraphStyle(
            'title', parent=styles['Title'],
            textColor=colors.HexColor('#A6864A'), fontSize=20,
        )
        story = []
        story.append(Paragraph('INOVA SYSTEMS', title_style))
        story.append(Paragraph(f'Proposta Comercial #{proposal.number}', styles['Title']))
        story.append(Spacer(1, 0.5*cm))
        story.append(Paragraph(f'<b>Título:</b> {proposal.title}', styles['Normal']))
        if proposal.customer:
            client_name = proposal.customer.company_name or proposal.customer.name
        elif proposal.prospect:
            client_name = proposal.prospect.company_name
        else:
            client_name = '—'
        story.append(Paragraph(f'<b>Cliente:</b> {client_name}', styles['Normal']))
        if proposal.prospect and not proposal.customer:
            story.append(Paragraph(
                f'<b>Contato:</b> {proposal.prospect.contact_name} — {proposal.prospect.contact_email}',
                styles['Normal'],
            ))
        story.append(Paragraph(f'<b>Tipo:</b> {proposal.get_proposal_type_display()}', styles['Normal']))
        story.append(Paragraph(f'<b>Modalidade:</b> {proposal.get_billing_type_display()}', styles['Normal']))
        story.append(Paragraph(
            f'<b>Válida até:</b> {proposal.valid_until.strftime("%d/%m/%Y")}',
            styles['Normal'],
        ))
        story.append(Spacer(1, 0.5*cm))
        if proposal.description:
            story.append(Paragraph('<b>Descrição:</b>', styles['Heading2']))
            story.append(Paragraph(proposal.description, styles['Normal']))
            story.append(Spacer(1, 0.3*cm))
        data = [
            ['Item', 'Valor'],
            ['Horas Estimadas', f'{proposal.hours_estimated}h'],
            ['Taxa Horária', f'R$ {proposal.hourly_rate}'],
            ['Valor Total', f'R$ {proposal.total_value}'],
        ]
        table = Table(data, colWidths=[12*cm, 5*cm])
        table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#A6864A')),
            ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
            ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
            ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#F5F5F5')]),
            ('GRID', (0, 0), (-1, -1), 0.5, colors.grey),
            ('PADDING', (0, 0), (-1, -1), 6),
        ]))
        story.append(table)
        if proposal.notes:
            story.append(Spacer(1, 0.5*cm))
            story.append(Paragraph('<b>Observações:</b>', styles['Heading2']))
            story.append(Paragraph(proposal.notes, styles['Normal']))
        if proposal.terms:
            story.append(Spacer(1, 0.5*cm))
            story.append(Paragraph('<b>Termos e Condições:</b>', styles['Heading2']))
            story.append(Paragraph(proposal.terms, styles['Normal']))
        doc.build(story)
        buffer.seek(0)
        response = HttpResponse(buffer, content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="proposta-{proposal.number}.pdf"'
        return response

    @action(detail=True, methods=['post'])
    def convert_to_contract(self, request, pk=None):
        proposal = self.get_object()
        if proposal.status != 'approved':
            return Response(
                {'error': 'Apenas propostas aprovadas podem ser convertidas em contrato'},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Impede conversão duplicada
        if Contract.objects.filter(proposal=proposal).exists():
            return Response(
                {'error': 'Esta proposta já foi convertida em contrato.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        with transaction.atomic():
            last_contract = Contract.objects.select_for_update().order_by('-id').first()
            if last_contract:
                try:
                    last_seq = int(last_contract.number.split('-')[1])
                except (IndexError, ValueError):
                    last_seq = 0
            else:
                last_seq = 0
            next_number = f"CTR-{last_seq + 1:05d}"

            # Resolve customer — busca por email, ou AUTO-CRIA a partir dos
            # dados do prospect se não existir. Antes exigia que o lead
            # estivesse em "won" no funil para ter Customer, obrigando o
            # usuário a alternar entre funil e propostas. Agora a conversão
            # em contrato é autônoma — a operação comercial flui direto.
            customer = proposal.customer
            if not customer and proposal.prospect:
                prospect = proposal.prospect
                prospect_email = (prospect.contact_email or '').strip()
                prospect_company = (prospect.company_name or '').strip()

                # 1. Tenta reaproveitar Customer existente por email
                if prospect_email:
                    customer = Customer.objects.filter(email=prospect_email).first()

                # 2. Se não achou, cria Customer a partir do prospect.
                #    Precisa no mínimo de company_name — sem ele, abortamos
                #    com erro descritivo (não dá pra criar cliente anônimo).
                if not customer:
                    if not prospect_company:
                        return Response(
                            {'error': 'O lead precisa ter "Nome da Empresa" preenchido para gerar o contrato.'},
                            status=status.HTTP_400_BAD_REQUEST,
                        )
                    customer = Customer.objects.create(
                        customer_type='PJ',
                        company_name=prospect_company,
                        name=(prospect.contact_name or '').strip(),
                        email=prospect_email,
                        phone=(prospect.contact_phone or '').strip(),
                        source='crm',
                        created_by=request.user,
                    )
                    logger.info(
                        f"Customer {customer.id} ({customer.company_name}) "
                        f"auto-criado em convert_to_contract da proposta #{proposal.number}"
                    )

                # 3. Linka proposta e prospect ao customer (existente ou novo)
                Prospect.objects.filter(pk=proposal.prospect_id).update(customer=customer)
                Proposal.objects.filter(pk=proposal.pk).update(customer=customer)

            if not customer:
                return Response(
                    {'error': 'Não foi possível determinar o cliente para o contrato.'},
                    status=status.HTTP_400_BAD_REQUEST
                )

            # monthly_value do contrato vem da parte RECORRENTE do payment_plan
            # da proposta — não do total_value (que é só o setup/one-time).
            # Esse campo alimenta o MRR no Dashboard Financeiro e o cálculo
            # de faturas recorrentes quando o contrato é ativado.
            src_plan_for_mrr = getattr(proposal, 'payment_plan', None)
            contract_monthly = (
                src_plan_for_mrr.recurring_amount
                if src_plan_for_mrr is not None else 0
            )

            contract = Contract.objects.create(
                proposal=proposal,
                customer=customer,
                number=next_number,
                title=proposal.title,
                contract_type=proposal.proposal_type,
                billing_type=proposal.billing_type,
                start_date=timezone.now().date(),
                monthly_value=contract_monthly,
                hourly_rate=proposal.hourly_rate,
                status='pending_signature',
                notes=proposal.notes,
                terms=proposal.terms,
                created_by=request.user
            )

            # Copia serviços da proposta para o contrato (escopo inicial,
            # editável depois na tela de contratos)
            for item in proposal.service_items.all():
                ContractService.objects.create(
                    contract=contract,
                    service=item.service,
                    notes=item.notes,
                    display_order=item.display_order,
                )

            # Copia plano de pagamento. update_or_create evita IntegrityError
            # se já existir um plano (safeguard — convert_to_contract só roda
            # uma vez por proposta, mas defensivo nunca é demais).
            src_plan = getattr(proposal, 'payment_plan', None)
            if src_plan is not None:
                ContractPaymentPlan.objects.update_or_create(
                    contract=contract,
                    defaults={
                        'plan_type': src_plan.plan_type,
                        'one_time_amount': src_plan.one_time_amount,
                        'one_time_method': src_plan.one_time_method,
                        'one_time_installments': src_plan.one_time_installments,
                        'one_time_first_due': src_plan.one_time_first_due,
                        'one_time_notes': src_plan.one_time_notes,
                        'recurring_amount': src_plan.recurring_amount,
                        'recurring_method': src_plan.recurring_method,
                        'recurring_day_of_month': src_plan.recurring_day_of_month,
                        'recurring_duration_months': src_plan.recurring_duration_months,
                        'recurring_first_due': src_plan.recurring_first_due,
                        'recurring_notes': src_plan.recurring_notes,
                    },
                )

            # Marca a proposta como convertida — sai do pipeline "em aberto"
            # do dashboard. Sem isso, a proposta fica eternamente como
            # 'approved' e continua sendo contabilizada como pipeline mesmo
            # após o contrato ser criado.
            proposal.status = 'converted'
            proposal.save(update_fields=['status'])

        # Log de atividade no CRM
        if proposal.prospect:
            log_crm_activity(
                proposal.prospect,
                'contract_created',
                f'Contrato #{next_number} criado a partir da proposta #{proposal.number}',
                request.user,
            )

        logger.info(f"Proposta {proposal.id} convertida em contrato {contract.id} por {request.user.username}")
        return Response(ContractSerializer(contract).data, status=status.HTTP_201_CREATED)

    @action(detail=False, methods=['get'])
    def dashboard(self, request):
        # Bug D2: 'approved' NAO conta como "em aberto". Quando o cliente
        # aprova, a proposta sai do KPI "Propostas em Aberto" e vai
        # exclusivamente para "Propostas Aprovadas". Sem essa separacao,
        # toda proposta aprovada era contada duas vezes (em ambos os cards),
        # inflando o total e quebrando a taxa de aprovacao.
        open_statuses = ['sent', 'viewed', 'negotiation']

        # D3: filtro de periodo opcional. 'Em Aberto' eh snapshot — ignora
        # o filtro (proposta enviada ha 90 dias e ainda esperando resposta
        # do cliente CONTINUA em aberto agora, independente do periodo de
        # analise). 'Aprovadas' eh acumulo — filtra por created_at no
        # periodo solicitado.
        all_props = Proposal.objects.all()
        approved_qs = all_props.filter(status='approved')
        approved_qs = _apply_period_filter(approved_qs, request)

        open_stats = all_props.aggregate(
            pipeline_count=Count('id', filter=Q(status__in=open_statuses)),
            pipeline_value=Sum('total_value', filter=Q(status__in=open_statuses)),
        )
        approved_stats = approved_qs.aggregate(
            approved_count=Count('id'),
            approved_value=Sum('total_value'),
        )

        # B2/D7 (mínimo): % médio de desconto das propostas FECHADAS no
        # período — closed_value_at é setado pela action approve (fechamento
        # explícito ou implícito R6), então o filtro cobre TODO fechamento de
        # proposta com tabela. Só Mensal fica fora (sem componente one-time).
        # KPIs completos ficam para a fase Dashboard.
        closed_qs = all_props.filter(
            closed_value_at__isnull=False,
            table_value__isnull=False,
            table_value__gt=0,
        ).exclude(payment_plan__plan_type='recurring_only')
        closed_qs = _apply_period_filter(closed_qs, request, field='closed_value_at')
        discount_expr = models.ExpressionWrapper(
            (
                models.Value(Decimal('1'))
                - models.F('total_value') / models.F('table_value')
            ) * models.Value(Decimal('100')),
            output_field=models.DecimalField(max_digits=8, decimal_places=2),
        )
        avg_discount = closed_qs.aggregate(
            avg=models.Avg(discount_expr),
        )['avg']

        return Response({
            'sent_count':     open_stats['pipeline_count'] or 0,
            'sent_value':     float(open_stats['pipeline_value'] or 0),
            'approved_count': approved_stats['approved_count'] or 0,
            'approved_value': float(approved_stats['approved_value'] or 0),
            'avg_discount_pct': (
                round(float(avg_discount), 2)
                if avg_discount is not None else None
            ),
        })

    @action(detail=True, methods=['post'], url_path='upload-pdf')
    def upload_pdf(self, request, pk=None):
        """Upload de arquivo da proposta (HTML ou PDF).

        F7B.3: HTML eh sanitizado server-side com bleach antes de salvar
        (allow-list de tags/atributos/schemes). Magic bytes sao verificados
        para impedir bypass por extensao trocada.
        """
        import uuid
        from django.core.files.base import ContentFile
        from .html_sanitizer import sanitize_proposal_html

        proposal = self.get_object()
        file = request.FILES.get('proposal_file')
        if not file:
            return Response({'error': 'Nenhum arquivo.'}, status=status.HTTP_400_BAD_REQUEST)
        if file.size > 10 * 1024 * 1024:
            return Response({'error': 'Máximo 10MB.'}, status=status.HTTP_400_BAD_REQUEST)

        name_lower = file.name.lower()
        is_pdf_ext = name_lower.endswith('.pdf')
        is_html_ext = name_lower.endswith(('.html', '.htm'))
        if not (is_pdf_ext or is_html_ext):
            return Response({'error': 'Apenas HTML ou PDF.'}, status=status.HTTP_400_BAD_REQUEST)

        # F7B.3: validar magic bytes para impedir `evil.html` que e' na verdade
        # binario / SVG / outro formato. Le primeiros 8 bytes, depois rebobina.
        head = file.read(8)
        file.seek(0)

        if is_pdf_ext:
            if not head.startswith(b'%PDF-'):
                return Response(
                    {'error': 'Arquivo PDF invalido (magic bytes nao conferem).'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            proposal.proposal_file = file
        else:  # HTML
            # Magic bytes "soft": HTML pode comecar com BOM, espacos, comentario
            # ou tag. Rejeita binarios obvios (bytes nulos/control sequences
            # tipicas de formatos binarios).
            if b'\x00' in head or head.startswith((b'\x89PNG', b'GIF8', b'\xff\xd8\xff', b'PK')):
                return Response(
                    {'error': 'Arquivo HTML invalido (parece binario).'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            # Sanitizar com bleach antes de salvar.
            raw = file.read()
            file.seek(0)
            try:
                cleaned = sanitize_proposal_html(raw)
            except Exception as exc:
                logger.warning('upload_pdf: falha ao sanitizar HTML da proposta %s: %s', proposal.number, exc)
                return Response(
                    {'error': 'Erro ao processar HTML.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            proposal.proposal_file = ContentFile(cleaned.encode('utf-8'), name=file.name)

        if not proposal.public_token:
            proposal.public_token = uuid.uuid4()
        proposal.save(update_fields=['proposal_file', 'public_token'])

        # Auto-criar onboarding para o prospect (gera link de cadastro)
        # Cria mesmo sem customer — será vinculado ao fechar o lead
        if proposal.prospect_id:
            from django.db import IntegrityError as DBIntegrityError
            try:
                ClientOnboarding.objects.get(prospect=proposal.prospect)
            except ClientOnboarding.DoesNotExist:
                try:
                    with transaction.atomic():
                        ClientOnboarding.objects.create(
                            prospect=proposal.prospect,
                            customer=proposal.prospect.customer,  # pode ser None
                            created_by=request.user,
                        )
                    logger.info(
                        f"Onboarding auto-criado para prospect {proposal.prospect_id} "
                        f"via upload da proposta {proposal.number}"
                    )
                except DBIntegrityError:
                    pass  # Criação concorrente — já existe

        return Response(ProposalSerializer(proposal).data)

    @action(detail=True, methods=['get'], url_path='download-pdf')
    def download_pdf(self, request, pk=None):
        """Download do PDF da proposta (autenticado — admin/manager)."""
        from django.http import FileResponse
        proposal = self.get_object()
        if not proposal.proposal_file:
            return Response(
                {'error': 'Nenhum PDF anexado.'},
                status=status.HTTP_404_NOT_FOUND,
            )
        return FileResponse(
            proposal.proposal_file.open('rb'),
            as_attachment=True,
            filename=proposal.proposal_file.name.split('/')[-1],
        )

    @action(detail=True, methods=['get'], url_path='views-history')
    def views_history(self, request, pk=None):
        """Histórico de visualizações da proposta."""
        proposal = self.get_object()
        views = proposal.views.all()[:50]
        return Response([{
            'viewed_at': v.viewed_at.isoformat(),
            'ip_address': v.ip_address,
            'user_agent': v.user_agent[:100],
        } for v in views])

    @action(detail=True, methods=['post'], url_path='regenerate-token',
            permission_classes=[CommercialSectorAccess])
    def regenerate_token(self, request, pk=None):
        """Rotaciona o public_token da proposta (F7B.6).

        Use quando o link publico vazou ou foi compartilhado por engano.
        Invalida imediatamente o link antigo — qualquer GET com o token
        velho passa a retornar 404. Acao auditada.
        """
        import uuid
        proposal = self.get_object()
        old_token = str(proposal.public_token) if proposal.public_token else None
        proposal.public_token = uuid.uuid4()
        proposal.save(update_fields=['public_token'])

        log_audit(
            request.user, 'regenerate_proposal_token', 'proposal', proposal.id,
            details=f'old={old_token[:8] + "..." if old_token else "none"}',
        )
        logger.info(
            'Proposta %s: token rotacionado por %s',
            proposal.number, request.user.username,
        )
        return Response({
            'public_token': str(proposal.public_token),
            'message': 'Token regenerado. Link antigo invalidado.',
        })


@extend_schema(tags=['sales'])
class ContractViewSet(viewsets.ModelViewSet):
    queryset = Contract.objects.select_related('customer', 'proposal', 'created_by')
    serializer_class = ContractSerializer
    permission_classes = [CommercialSectorAccess]

    def get_queryset(self):
        queryset = super().get_queryset()
        contract_status = self.request.query_params.get('status', None)
        search = self.request.query_params.get('search', None)
        if contract_status:
            queryset = queryset.filter(status=contract_status)
        if search:
            queryset = queryset.filter(
                Q(title__icontains=search) |
                Q(number__icontains=search) |
                Q(customer__company_name__icontains=search) |
                Q(customer__name__icontains=search)
            )
        return queryset

    def destroy(self, request, *args, **kwargs):
        contract = self.get_object()
        if contract.status in ('active', 'pending_signature', 'renewed'):
            return Response(
                {'error': 'Contratos ativos, em assinatura ou renovados não podem ser excluídos. Cancele-o primeiro.'},
                status=status.HTTP_400_BAD_REQUEST
            )
        return super().destroy(request, *args, **kwargs)

    def perform_create(self, serializer):
        with transaction.atomic():
            last_contract = Contract.objects.select_for_update().order_by('-id').first()
            if last_contract:
                try:
                    last_seq = int(last_contract.number.split('-')[1])
                except (IndexError, ValueError):
                    last_seq = 0
            else:
                last_seq = 0
            next_number = f"CTR-{last_seq + 1:05d}"
            serializer.save(number=next_number, created_by=self.request.user)

    @action(detail=True, methods=['post'])
    def submit(self, request, pk=None):
        contract = self.get_object()
        if contract.status != 'draft':
            return Response(
                {'error': f'Apenas contratos em rascunho podem ser enviados para assinatura (status atual: {contract.status})'},
                status=status.HTTP_400_BAD_REQUEST
            )
        contract.status = 'pending_signature'
        contract.save()
        logger.info(f"Contrato {contract.id} enviado para assinatura por {request.user.username}")
        return Response(ContractSerializer(contract).data)

    @action(detail=True, methods=['post'])
    def activate(self, request, pk=None):
        """Ativa um contrato em pending_signature.

        Payload opcional (usado pelo ContractActivationModal):
        - `payment_provider`: id do PaymentProvider (Asaas, etc.)
        - `activation_mode`: 'pix' | 'card_anticipated' | 'card_installments' | 'boleto'
        - `installments`: int (default 1; ignorado para pix)
        - `anticipate`: bool (cartão apenas)
        - `repass_fee`: bool (cartão apenas)

        Se o payload vier, gera Invoices (setup + recorrência) automaticamente
        usando `finance.invoice_generator`.
        """
        from finance.models import PaymentProvider
        from finance.invoice_generator import generate_activation_invoices

        contract = self.get_object()
        # S7B.4: self-approval — operator não pode ativar contrato próprio
        # (gera invoices vinculadas ao próprio fluxo comercial, pode mascarar
        # fraude/forçar batimento). admin/manager livres.
        if (
            contract.created_by_id == request.user.id
            and getattr(request.user, 'role', None) == 'operator'
        ):
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied(
                'Operadores não podem ativar o próprio contrato.'
            )
        if contract.status != 'pending_signature':
            return Response(
                {'error': f'Contrato não pode ser ativado (status atual: {contract.status})'},
                status=status.HTTP_400_BAD_REQUEST
            )

        data = request.data or {}
        valid_modes = ('pix', 'card_anticipated', 'card_installments', 'boleto')
        provider_id = data.get('payment_provider')
        mode = data.get('activation_mode')

        # F4.1: parsing defensivo de installments (400 ao inves de 500)
        raw_installments = data.get('installments')
        if raw_installments is None or raw_installments == '':
            installments = 1
        else:
            try:
                installments = int(raw_installments)
            except (TypeError, ValueError):
                return Response(
                    {'installments': 'Valor inteiro invalido.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        anticipate = bool(data.get('anticipate', False))
        repass_fee = bool(data.get('repass_fee', False))

        generate_invoices = bool(provider_id or mode)
        provider = None
        if generate_invoices:
            if mode not in valid_modes:
                return Response(
                    {'activation_mode': f'Deve ser um de: {", ".join(valid_modes)}.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if not provider_id:
                return Response(
                    {'payment_provider': 'Obrigatório quando activation_mode é informado.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            # F4.3: busca o objeto ja validado e passa para o generator (remove TOCTOU)
            provider = PaymentProvider.objects.filter(
                id=provider_id, is_active=True,
            ).first()
            if provider is None:
                return Response(
                    {'payment_provider': 'Provider não encontrado ou inativo.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            # F4.1: bounds de installments
            if installments < 1 or installments > 12:
                return Response(
                    {'installments': 'Deve estar entre 1 e 12.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            # F4.1: validar combinacoes invalidas (previne confusao + DoS)
            if mode == 'pix' and installments > 1:
                return Response(
                    {'installments': 'PIX aceita apenas 1 parcela.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if anticipate and mode != 'card_anticipated':
                return Response(
                    {'anticipate': 'anticipate=True so e valido com mode=card_anticipated.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if repass_fee and mode not in ('card_anticipated', 'card_installments'):
                return Response(
                    {'repass_fee': 'repass_fee=True so e valido para modos de cartao.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        invoices_summary = None
        try:
            with transaction.atomic():
                contract.status = 'active'
                contract.save()

                if generate_invoices:
                    result = generate_activation_invoices(
                        contract=contract,
                        user=request.user,
                        provider=provider,  # F4.3: passa objeto validado
                        mode=mode,
                        installments=installments,
                        anticipate=anticipate,
                        repass_fee=repass_fee,
                    )
                    invoices_summary = {
                        'setup_count': len(result['setup_invoices']),
                        'recurring_count': len(result['recurring_invoices']),
                        'total_fees_setup': str(result['total_fees_setup']),
                        'total_fees_recurring': str(result['total_fees_recurring']),
                    }
        except ValueError as exc:
            return Response(
                {'error': str(exc)},
                status=status.HTTP_400_BAD_REQUEST,
            )

        logger.info(
            "Contrato %s ativado por %s (mode=%s, provider=%s, invoices=%s)",
            contract.id, request.user.username, mode, provider_id,
            invoices_summary,
        )
        log_audit(
            request.user, 'contract_activate', 'contract', contract.id,
            details=f'mode={mode} provider={provider_id} installments={installments}',
            new_value={'status': 'active', **(invoices_summary or {})},
            request=request,
        )
        response = ContractSerializer(contract).data
        if invoices_summary is not None:
            response['invoices_generated'] = invoices_summary
        return Response(response)

    @action(detail=True, methods=['post'])
    def cancel(self, request, pk=None):
        contract = self.get_object()
        if contract.status not in ('pending_signature', 'active'):
            return Response(
                {'error': f'Contrato não pode ser cancelado (status atual: {contract.status})'},
                status=status.HTTP_400_BAD_REQUEST
            )
        old_status = contract.status
        contract.status = 'cancelled'
        contract.save()
        logger.info(f"Contrato {contract.id} cancelado por {request.user.username}")
        log_audit(
            request.user, 'contract_cancel', 'contract', contract.id,
            old_value={'status': old_status}, new_value={'status': 'cancelled'},
            request=request,
        )
        return Response(ContractSerializer(contract).data)

    @action(detail=True, methods=['post'])
    def renew(self, request, pk=None):
        contract = self.get_object()
        if contract.status not in ('expired', 'active'):
            return Response(
                {'error': f'Contrato não pode ser renovado (status atual: {contract.status})'},
                status=status.HTTP_400_BAD_REQUEST
            )
        old_status = contract.status
        with transaction.atomic():
            contract.status = 'renewed'
            contract.save()

            # Calculate new dates based on original duration
            start_date = timezone.now().date()
            if contract.start_date and contract.end_date:
                duration = contract.end_date - contract.start_date
                end_date = start_date + duration
            else:
                end_date = None

            last = Contract.objects.select_for_update().order_by('-id').first()
            try:
                last_seq = int(last.number.split('-')[1])
            except (IndexError, ValueError, AttributeError):
                last_seq = 0

            new_contract = Contract.objects.create(
                proposal=contract.proposal,
                customer=contract.customer,
                number=f"CTR-{last_seq + 1:05d}",
                title=contract.title,
                contract_type=contract.contract_type,
                billing_type=contract.billing_type,
                start_date=start_date,
                end_date=end_date,
                auto_renew=contract.auto_renew,
                renewal_days=contract.renewal_days,
                monthly_value=contract.monthly_value,
                hourly_rate=contract.hourly_rate,
                total_hours_monthly=contract.total_hours_monthly,
                status='draft',
                notes=contract.notes,
                terms=contract.terms,
                created_by=request.user,
            )
        logger.info(f"Contrato {contract.id} renovado → novo contrato {new_contract.id} por {request.user.username}")
        log_audit(
            request.user, 'contract_renew', 'contract', contract.id,
            old_value={'status': old_status},
            new_value={'status': 'renewed', 'new_contract_id': new_contract.id},
            request=request,
        )
        return Response(ContractSerializer(new_contract).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['get'], url_path='download')
    def download_file(self, request, pk=None):
        """Download autenticado do PDF do contrato."""
        from django.http import FileResponse
        contract = self.get_object()
        if not contract.contract_file:
            return Response({'error': 'Nenhum arquivo anexado.'}, status=status.HTTP_404_NOT_FOUND)
        return FileResponse(contract.contract_file.open('rb'), as_attachment=True,
                            filename=contract.contract_file.name.split('/')[-1])

    @action(detail=True, methods=['post'], url_path='upload')
    def upload_file(self, request, pk=None):
        """Upload de PDF para contrato existente."""
        contract = self.get_object()
        file = request.FILES.get('contract_file')
        if not file:
            return Response({'error': 'Nenhum arquivo enviado.'}, status=status.HTTP_400_BAD_REQUEST)
        if file.size > 10 * 1024 * 1024:
            return Response({'error': 'Máximo 10MB.'}, status=status.HTTP_400_BAD_REQUEST)
        if not file.name.lower().endswith('.pdf'):
            return Response({'error': 'Apenas PDF.'}, status=status.HTTP_400_BAD_REQUEST)
        contract.contract_file = file
        contract.save(update_fields=['contract_file'])
        logger.info(f"PDF anexado ao contrato {contract.id} por {request.user.username}")
        return Response(ContractSerializer(contract).data)

    @action(detail=False, methods=['get'])
    def dashboard(self, request):
        # Auto-expire contracts (runs only on dashboard, not every list call)
        try:
            today = timezone.now().date()
            Contract.objects.filter(
                status='active', end_date__isnull=False, end_date__lt=today
            ).update(status='expired')
        except Exception:
            logger.warning("Falha ao auto-expirar contratos", exc_info=True)

        qs = self.get_queryset()
        active_statuses = Q(status='active') | Q(status='renewed')
        stats = qs.aggregate(
            total=Count('id'),
            active_count=Count('id', filter=Q(status='active') | Q(status='renewed')),
            mrr=Sum('monthly_value', filter=active_statuses),
            expiring_count=Count(
                'id',
                filter=Q(status='active', end_date__lte=timezone.now().date() + timedelta(days=30))
            )
        )
        return Response({
            'total_contracts': stats['total'],
            'active_contracts': stats['active_count'],
            'mrr': float(stats['mrr'] or 0),
            'expiring_contracts': stats['expiring_count'],
        })

    @action(detail=True, methods=['get'], url_path='onboarding-data')
    def onboarding_data(self, request, pk=None):
        """Retorna dados do onboarding vinculado ao contrato."""
        contract = self.get_object()
        onboarding = None
        # Tenta via prospect da proposta
        if contract.proposal and contract.proposal.prospect_id:
            onboarding = getattr(contract.proposal.prospect, 'onboarding', None)
        # Fallback via customer
        if not onboarding and contract.customer_id:
            onboarding = contract.customer.onboardings.filter(
                status__in=('submitted', 'reviewed'),
            ).first()
        if not onboarding:
            return Response(
                {'detail': 'Nenhum cadastro encontrado.'},
                status=status.HTTP_404_NOT_FOUND,
            )
        return Response(ClientOnboardingInternalSerializer(onboarding).data)


@extend_schema(tags=['sales'])
class ProspectActivityViewSet(viewsets.ModelViewSet):
    queryset = ProspectActivity.objects.select_related('prospect', 'created_by')
    serializer_class = ProspectActivitySerializer
    permission_classes = [CommercialSectorAccess]

    def get_queryset(self):
        queryset = super().get_queryset()
        prospect_id = self.request.query_params.get('prospect', None)
        activity_type = self.request.query_params.get('activity_type', None)
        search = self.request.query_params.get('search', None)
        if prospect_id:
            queryset = queryset.filter(prospect_id=prospect_id)
        if activity_type:
            queryset = queryset.filter(activity_type=activity_type)
        if search:
            queryset = queryset.filter(
                Q(subject__icontains=search) |
                Q(description__icontains=search) |
                Q(prospect__company_name__icontains=search)
            )
        return queryset

    def perform_create(self, serializer):
        serializer.save(created_by=self.request.user)


@extend_schema(tags=['sales'])
class WinLossReasonViewSet(viewsets.ModelViewSet):
    queryset = WinLossReason.objects.select_related('prospect')
    serializer_class = WinLossReasonSerializer
    permission_classes = [CommercialSectorAccess]
    http_method_names = ['get', 'post', 'head', 'options']


@extend_schema(tags=['sales'])
class ClientOnboardingViewSet(viewsets.ModelViewSet):
    """CRUD interno dos formulários de onboarding."""
    queryset = ClientOnboarding.objects.select_related('prospect', 'customer', 'created_by')
    serializer_class = ClientOnboardingInternalSerializer
    permission_classes = [CommercialSectorAccess]
    pagination_class = DynamicPageSizePagination

    def get_queryset(self):
        queryset = super().get_queryset()
        onboarding_status = self.request.query_params.get('status', None)
        search = self.request.query_params.get('search', None)
        prospect_id = self.request.query_params.get('prospect', None)
        if prospect_id:
            queryset = queryset.filter(prospect_id=prospect_id)
        if onboarding_status:
            queryset = queryset.filter(status=onboarding_status)
        if search:
            queryset = queryset.filter(
                Q(prospect__company_name__icontains=search) |
                Q(company_legal_name__icontains=search) |
                Q(rep_full_name__icontains=search) |
                Q(company_cnpj__icontains=search) |
                Q(rep_cpf__icontains=search)
            )
        return queryset

    def perform_create(self, serializer):
        serializer.save(created_by=self.request.user)

    @action(detail=True, methods=['post'], url_path='mark-reviewed')
    def mark_reviewed(self, request, pk=None):
        """Marca cadastro como revisado pela equipe."""
        onboarding = self.get_object()
        if onboarding.status != 'submitted':
            return Response(
                {'error': 'Só formulários preenchidos podem ser revisados.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        onboarding.status = 'reviewed'
        onboarding.save(update_fields=['status', 'updated_at'])
        logger.info(f"Onboarding {onboarding.id} revisado por {request.user.username}")
        return Response(ClientOnboardingInternalSerializer(onboarding).data)


@extend_schema(tags=['sales'])
class ServiceViewSet(viewsets.ModelViewSet):
    """Catálogo de serviços. Leitura para todos autenticados; escrita apenas admin.

    Soft delete: se o serviço está em uso por alguma proposta ou contrato,
    é apenas desativado (is_active=False) em vez de excluído.
    """
    queryset = Service.objects.all()
    serializer_class = ServiceSerializer
    permission_classes = [IsAdminOrReadOnly]

    def get_queryset(self):
        queryset = super().get_queryset()
        # Writes do admin enxergam tudo; leituras mostram apenas ativos por padrão
        if self.request.method in ('GET', 'HEAD', 'OPTIONS'):
            include_inactive = self.request.query_params.get('include_inactive') == '1'
            if not include_inactive:
                queryset = queryset.filter(is_active=True)
        search = self.request.query_params.get('search')
        if search:
            queryset = queryset.filter(
                Q(name__icontains=search) | Q(code__icontains=search)
            )
        return queryset

    def destroy(self, request, *args, **kwargs):
        service = self.get_object()
        # username defensivo: AnonymousUser não tem .username
        username = getattr(request.user, 'username', 'anonymous')
        used_in_proposals = ProposalService.objects.filter(service=service).exists()
        used_in_contracts = ContractService.objects.filter(service=service).exists()
        if used_in_proposals or used_in_contracts:
            service.is_active = False
            service.save(update_fields=['is_active', 'updated_at'])
            logger.info(
                f"Serviço {service.id} ({service.code}) desativado (em uso) por {username}"
            )
            return Response(ServiceSerializer(service).data, status=status.HTTP_200_OK)
        logger.info(f"Serviço {service.id} ({service.code}) excluído por {username}")
        return super().destroy(request, *args, **kwargs)


class WebsiteLeadThrottle(AnonRateThrottle):
    rate = '10/hour'


@extend_schema(tags=['sales'])
class WebsiteLeadCreateView(APIView):
    """Endpoint público para receber leads do site. Protegido por API Key."""
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [WebsiteLeadThrottle]

    MAX_BODY_SIZE = 16 * 1024  # 16 KB

    def post(self, request):
        client_ip = request.META.get('HTTP_X_FORWARDED_FOR', '').split(',')[0].strip() \
            or request.META.get('REMOTE_ADDR', 'unknown')

        # Rejeitar payloads grandes (proteção DoS)
        if len(request.body) > self.MAX_BODY_SIZE:
            logger.warning(f"Payload too large from {client_ip} ({len(request.body)} bytes)")
            return Response(
                {'error': 'Payload too large'}, status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
            )

        # Validação timing-safe da API Key — checada ANTES do Origin para
        # permitir chamadas server-to-server legítimas (proxies cURL do site
        # e do formsads não enviam header Origin/Referer). A API key é o
        # gate de autenticação primário; o Origin é defense-in-depth.
        api_key = request.headers.get('X-API-Key', '')
        expected_key = getattr(django_settings, 'WEBSITE_API_KEY', '')
        if not expected_key or not hmac.compare_digest(api_key, expected_key):
            logger.warning(f"Unauthorized lead submission attempt from {client_ip}")
            return Response(
                {'error': 'Unauthorized'}, status=status.HTTP_401_UNAUTHORIZED
            )

        # S7B.8 / defense-in-depth: valida Origin/Referer DEPOIS da API key.
        # Bot externo com API key vazada vindo de um browser ainda precisa
        # spoofar o header (e CORS impede). Só rejeitamos quando o header
        # está PRESENTE e não casa a allowlist — server-to-server legítimo
        # (sem Origin/Referer) + API key válida prossegue.
        # SEC-018: comparação por IGUALDADE (ou prefixo de path com "/" após o
        # origin) — startswith puro deixava passar
        # 'https://inovasystems.com.evil.com' como prefixo de 'https://inovasystems.com'.
        allowed_origins = getattr(django_settings, 'WEBSITE_ALLOWED_ORIGINS', []) or []
        origin = request.META.get('HTTP_ORIGIN') or request.META.get('HTTP_REFERER', '')
        if origin and not any(
            o == origin or origin.startswith(o + '/')
            for o in allowed_origins if o
        ):
            logger.warning(
                f"Website lead origin rejected from {client_ip} "
                f"(origin={origin[:80]})"
            )
            return Response(
                {'error': 'Origin not allowed'},
                status=status.HTTP_403_FORBIDDEN,
            )

        serializer = WebsiteLeadSerializer(data=request.data)
        if not serializer.is_valid():
            # F3b: nao vazar valores do payload (email, whatsapp, nome).
            # Apenas os NOMES dos campos invalidos.
            invalid_fields = list(serializer.errors.keys())
            logger.warning(
                f"Invalid lead data from {client_ip} (fields: {invalid_fields})"
            )
            return Response(
                {'error': 'Invalid data'}, status=status.HTTP_400_BAD_REQUEST
            )

        prospect = serializer.save()
        logger.info(
            f"Lead recebido do site: {prospect.contact_name} ({prospect.contact_email}) from {client_ip}"
        )
        return Response(
            {'success': True, 'id': prospect.id}, status=status.HTTP_201_CREATED
        )
