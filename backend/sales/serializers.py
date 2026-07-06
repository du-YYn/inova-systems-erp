import logging

from django.conf import settings
from django.db import transaction
from rest_framework import serializers
from core.audit import log_audit
from core.logging_utils import mask_cpf_cnpj, mask_email, mask_phone
from core.validators import validate_cpf, validate_cnpj
from .models import (
    Customer, Prospect, Proposal, Contract, ProspectActivity,
    WinLossReason, ProspectMessage, ClientOnboarding,
    Service, ProposalService, ProposalPaymentPlan,
    ContractService, ContractPaymentPlan,
    INCLUSION_STATUS_CHOICES,
)

logger = logging.getLogger(__name__)


class CustomerSerializer(serializers.ModelSerializer):
    created_by_name = serializers.CharField(
        source="created_by.username", read_only=True
    )
    onboarding_data = serializers.SerializerMethodField()

    def get_onboarding_data(self, obj):
        """📋 Dados do cadastro (onboarding) do cliente — painel read-only.

        Retorna TODOS os campos preenchidos pelo lead no formulário de cadastro
        (cadastro.inovasystemssolutions.com), tomando o último onboarding enviado
        vinculado a este cliente. None se o cliente não tem cadastro preenchido.
        """
        # Itera sobre obj.onboardings.all() (não .exclude()/.order_by(), que
        # disparariam nova query ignorando o prefetch_related da viewset → N+1).
        submitted = [o for o in obj.onboardings.all() if o.status != 'pending']
        if not submitted:
            return None
        ob = max(submitted, key=lambda o: (o.submitted_at or o.created_at, o.id))
        return {
            'id': ob.id,
            'status': ob.status,
            # empresa (contratante)
            'company_legal_name': ob.company_legal_name,
            'company_cnpj': ob.company_cnpj,
            'company_cep': ob.company_cep,
            'company_street': ob.company_street,
            'company_number': ob.company_number,
            'company_complement': ob.company_complement,
            'company_neighborhood': ob.company_neighborhood,
            'company_city': ob.company_city,
            'company_state': ob.company_state,
            # representante legal
            'rep_full_name': ob.rep_full_name,
            'rep_cpf': ob.rep_cpf,
            'rep_marital_status': ob.rep_marital_status,
            'rep_profession': ob.rep_profession,
            'rep_cep': ob.rep_cep,
            'rep_street': ob.rep_street,
            'rep_number': ob.rep_number,
            'rep_complement': ob.rep_complement,
            'rep_neighborhood': ob.rep_neighborhood,
            'rep_city': ob.rep_city,
            'rep_state': ob.rep_state,
            # contato financeiro
            'finance_contact_name': ob.finance_contact_name,
            'finance_contact_email': ob.finance_contact_email,
            'finance_contact_phone': ob.finance_contact_phone,
            'submitted_at': ob.submitted_at,
        }

    def to_representation(self, instance):
        # LGPD: role=viewer recebe PII mascarada (document/email/phone) e sem a
        # lista de contatos (que carrega PII aninhada). admin/manager/operator
        # mantêm o cadastro completo. Espelha ProspectSerializer.to_representation.
        data = super().to_representation(instance)
        request = self.context.get('request')
        user = getattr(request, 'user', None) if request else None
        if user and getattr(user, 'role', None) == 'viewer':
            data['document'] = mask_cpf_cnpj(data.get('document'))
            data['email'] = mask_email(data.get('email'))
            data['phone'] = mask_phone(data.get('phone'))
            data['contacts'] = []
            ob = data.get('onboarding_data')
            if ob:
                ob['company_cnpj'] = mask_cpf_cnpj(ob.get('company_cnpj'))
                ob['rep_cpf'] = mask_cpf_cnpj(ob.get('rep_cpf'))
                ob['finance_contact_email'] = mask_email(ob.get('finance_contact_email'))
                ob['finance_contact_phone'] = mask_phone(ob.get('finance_contact_phone'))
        return data

    class Meta:
        model = Customer
        fields = [
            "id",
            "customer_type",
            "segment",
            "company_name",
            "trading_name",
            "name",
            "document",
            "state_registration",
            "municipal_registration",
            "email",
            "phone",
            "website",
            "address",
            "city",
            "state",
            "cep",
            "contacts",
            "contract_value",
            "billing_frequency",
            "is_active",
            "source",
            "notes",
            "public_token",
            "onboarding_data",
            "created_by",
            "created_by_name",
            "created_at",
            "updated_at",
        ]
        # public_token (v32 F6): gerado pelo sistema (uuid4) — read_only;
        # equipe interna usa para montar o link do canal público de chamados.
        read_only_fields = [
            "id", "public_token", "created_by", "created_by_name",
            "created_at", "updated_at",
        ]


class ProspectSerializer(serializers.ModelSerializer):
    customer_name = serializers.CharField(
        source="customer.company_name", read_only=True
    )
    assigned_to_name = serializers.CharField(
        source="assigned_to.username", read_only=True
    )
    created_by_name = serializers.CharField(
        source="created_by.username", read_only=True
    )
    referred_by_name = serializers.SerializerMethodField()
    referred_by_partner_id = serializers.SerializerMethodField()
    meets_qualification = serializers.SerializerMethodField()
    days_since_created = serializers.SerializerMethodField()
    service_interest = serializers.ListField(
        child=serializers.ChoiceField(choices=Prospect.VALID_SERVICE_INTERESTS),
        default=list,
        allow_empty=True,
    )

    def get_referred_by_name(self, obj):
        if obj.referred_by_id:
            return obj.referred_by.full_name
        return None

    def get_referred_by_partner_id(self, obj):
        # Só expõe partner_id para admin/manager (proteção de dados do parceiro)
        request = self.context.get('request')
        if request and hasattr(request, 'user') and request.user.role not in ('admin', 'manager'):
            return None
        if obj.referred_by_id:
            try:
                return obj.referred_by.partner_profile.partner_id
            except Exception:
                return None
        return None

    def get_meets_qualification(self, obj):
        return obj.qualification_score >= 3

    def get_days_since_created(self, obj):
        from django.utils import timezone
        delta = timezone.now() - obj.created_at
        return delta.days

    # Campos considerados sensíveis sob ótica LGPD — ocultados para role=viewer:
    # - quiz_data / meeting_transcript: conteúdo livre digitado pelo lead, pode
    #   conter dados pessoais (endereço, histórico médico, etc.)
    # - payment_*: método e valores de pagamento do lead
    # - pre_meeting_scenario: estratégia comercial privada
    _SENSITIVE_FIELDS = (
        'quiz_data', 'meeting_transcript', 'pre_meeting_scenario',
        'payment_method', 'payment_type', 'payment_split_pct',
        'payment_installments', 'payment_monthly_value', 'payment_due_day',
        'payment_duration_months', 'payment_first_due',
        # v32 F2: escopo/estrutura definidos pelo Dev — conteúdo livre que
        # pode conter detalhes comerciais sensíveis (mesma lógica do transcript)
        'tech_analysis_notes',
    )

    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get('request')
        user = getattr(request, 'user', None) if request else None
        # Apenas role=viewer recebe versão reduzida; admin/manager/operator
        # continuam com acesso completo (operador precisa pra tocar o funil).
        if user and getattr(user, 'role', None) == 'viewer':
            for field in self._SENSITIVE_FIELDS:
                data.pop(field, None)
        return data

    def validate_referred_by(self, value):
        """S7B.2: mass-assignment — só admin/manager seta/altera referred_by.

        Antes: operator escolhia parceiro para receber comissão. Vetor de fraude
        (operator manda comissão para conta de parceiro cúmplice).

        Admin/manager continuam podendo, requests via n8n-bot / website-bot
        (que também são role=operator) ficam bloqueados — passes server-side
        via .objects.create() em n8n_views/WebsiteLeadSerializer não usam este
        serializer.
        """
        request = self.context.get('request')
        user = getattr(request, 'user', None) if request else None
        if user is None or not getattr(user, 'is_authenticated', False):
            # Sem usuário no contexto (ex.: shell, fixtures): deixa o caller.
            return value

        if getattr(user, 'role', None) in ('admin', 'manager'):
            return value

        # Se valor coincide com o atual da instância (PATCH sem alteração),
        # é no-op — não bloqueia.
        if self.instance is not None:
            current = getattr(self.instance, 'referred_by_id', None)
            new_id = getattr(value, 'id', None) if value is not None else None
            if current == new_id:
                return value

        raise serializers.ValidationError(
            'Apenas administradores e gerentes podem definir o parceiro de indicação.'
        )

    class Meta:
        model = Prospect
        fields = [
            "id",
            "customer",
            "customer_name",
            "company_name",
            "contact_name",
            "contact_email",
            "contact_phone",
            "source",
            "status",
            "service_interest",
            "temperature",
            "estimated_value",
            "proposal_value",
            "description",
            "next_action",
            "next_action_date",
            "assigned_to",
            "assigned_to_name",
            # qualificação
            "qualification_level",
            "usage_type",
            "quiz_data",
            "company_size",
            "has_operation",
            "has_budget",
            "is_decision_maker",
            "has_urgency",
            "qualification_score",
            "meets_qualification",
            # agendamento
            "closer_name",
            "meeting_scheduled_at",
            "meeting_link",
            "meeting_attended",
            # pós-agendamento
            "ebook_sent_at",
            "meeting_transcript",
            # reunião 2 + análise técnica (v32 F2)
            "project_type",
            "meeting_2_scheduled_at",
            "meeting_2_link",
            "meeting_2_attended",
            "tech_analysis_notes",
            "estimated_deadline_days",
            # follow-up
            "follow_up_reason",
            "follow_up_count",
            "last_follow_up_at",
            # pré-reunião
            "pre_meeting_scenario",
            # última mensagem
            "last_message",
            "last_message_at",
            # pagamento
            "payment_method",
            "payment_type",
            "payment_split_pct",
            "payment_installments",
            "payment_monthly_value",
            "payment_due_day",
            "payment_duration_months",
            "payment_first_due",
            # parceiro
            "referred_by",
            "referred_by_name",
            "referred_by_partner_id",
            # meta
            "created_by",
            "created_by_name",
            "days_since_created",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id", "created_by", "created_at", "updated_at",
            "meets_qualification", "days_since_created",
        ]


class ServiceSerializer(serializers.ModelSerializer):
    class Meta:
        model = Service
        fields = [
            "id", "code", "name", "description",
            "default_recurrence", "is_active", "display_order",
            "created_at", "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]


class ProposalServiceSerializer(serializers.ModelSerializer):
    service_code = serializers.CharField(source='service.code', read_only=True)
    service_name = serializers.CharField(source='service.name', read_only=True)
    service_default_recurrence = serializers.CharField(
        source='service.default_recurrence', read_only=True,
    )

    class Meta:
        model = ProposalService
        fields = [
            "id", "service", "service_code", "service_name",
            "service_default_recurrence", "notes", "display_order",
        ]


class ProposalPaymentPlanSerializer(serializers.ModelSerializer):
    class Meta:
        model = ProposalPaymentPlan
        fields = [
            "plan_type",
            "one_time_amount", "one_time_method", "one_time_installments",
            "one_time_first_due", "one_time_notes",
            "one_time_mode", "one_time_entry_amount", "split_start_pct",
            "final_on_delivery", "card_interest_mode", "card_fee_pct",
            "recurring_amount", "recurring_method", "recurring_day_of_month",
            "recurring_duration_months", "recurring_first_due", "recurring_notes",
        ]

    def validate(self, attrs):
        """Validações leves dos modos do pagamento Único (D5)."""
        mode = attrs.get('one_time_mode', '')
        if mode == 'entrada_parcelas':
            entry = attrs.get('one_time_entry_amount')
            total = attrs.get('one_time_amount')
            if entry is not None and total is not None and entry >= total:
                raise serializers.ValidationError({
                    'one_time_entry_amount': 'Entrada deve ser menor que o total.',
                })
        split = attrs.get('split_start_pct')
        if split is not None and not (0 < split <= 100):
            raise serializers.ValidationError({
                'split_start_pct': 'Percentual do início deve estar entre 0 (exclusivo) e 100.',
            })
        if mode == 'metade_entrega':
            # A parcela final do 50/50 vence no gatilho da entrega — sempre.
            attrs['final_on_delivery'] = True
        return attrs


class ContractServiceSerializer(serializers.ModelSerializer):
    service_code = serializers.CharField(source='service.code', read_only=True)
    service_name = serializers.CharField(source='service.name', read_only=True)
    service_default_recurrence = serializers.CharField(
        source='service.default_recurrence', read_only=True,
    )

    class Meta:
        model = ContractService
        fields = [
            "id", "service", "service_code", "service_name",
            "service_default_recurrence", "notes", "display_order",
        ]


class ContractPaymentPlanSerializer(serializers.ModelSerializer):
    class Meta:
        model = ContractPaymentPlan
        fields = [
            "plan_type",
            "one_time_amount", "one_time_method", "one_time_installments",
            "one_time_first_due", "one_time_notes",
            "recurring_amount", "recurring_method", "recurring_day_of_month",
            "recurring_duration_months", "recurring_first_due", "recurring_notes",
        ]


def _sync_proposal_services(proposal, service_ids):
    """Sincroniza serviços da proposta de forma atômica e segura.

    Usa transaction.atomic — ou deleta e recria todos, ou mantém intocado.
    IDs inexistentes são pulados silenciosamente (logged warning) — sem
    IntegrityError de FK. Faz .get() primeiro para validar o Service existe,
    em vez de depender do DB reclamar da FK depois.
    """
    with transaction.atomic():
        proposal.service_items.all().delete()
        for order, sid in enumerate(service_ids):
            try:
                service = Service.objects.get(id=sid)
            except Service.DoesNotExist:
                logger.warning(
                    f'Service id={sid} não existe — ignorado em proposal {proposal.id}'
                )
                continue
            ProposalService.objects.create(
                proposal=proposal, service=service, display_order=order,
            )


def _sync_contract_services(contract, service_ids):
    """Sincroniza serviços do contrato (mesma estratégia da proposta)."""
    with transaction.atomic():
        contract.service_items.all().delete()
        for order, sid in enumerate(service_ids):
            try:
                service = Service.objects.get(id=sid)
            except Service.DoesNotExist:
                logger.warning(
                    f'Service id={sid} não existe — ignorado em contract {contract.id}'
                )
                continue
            ContractService.objects.create(
                contract=contract, service=service, display_order=order,
            )


class ProposalSerializer(serializers.ModelSerializer):
    customer_name = serializers.SerializerMethodField()
    prospect_company = serializers.SerializerMethodField()
    public_url = serializers.SerializerMethodField()
    assigned_to_name = serializers.CharField(
        source="assigned_to.username", read_only=True
    )
    created_by_name = serializers.CharField(
        source="created_by.username", read_only=True
    )
    services = ProposalServiceSerializer(
        many=True, source='service_items', read_only=True,
    )
    payment_plan = ProposalPaymentPlanSerializer(required=False, allow_null=True)
    service_ids = serializers.ListField(
        child=serializers.IntegerField(),
        write_only=True, required=False,
    )
    # P2.9 (doc 09 §T-E2E): billing_type e valid_until OPCIONAIS no payload
    # (antes o POST quebrava com 400 quando faltavam). billing_type é derivado
    # da forma de pagamento (payment_plan) no create; valid_until = hoje + 30d.
    billing_type = serializers.ChoiceField(
        choices=Proposal.BILLING_TYPE_CHOICES, required=False,
    )
    valid_until = serializers.DateField(required=False)
    # Derivados do momento PLANEJADO × REALIZADO (properties do model):
    # piso autorizado e % de desconto realizado — sempre read-only.
    floor_value = serializers.DecimalField(
        max_digits=12, decimal_places=2, read_only=True,
    )
    # max_digits=12 (como floor_value): com 6, um table_value digitado errado
    # (500 em vez de 50.000) fechado a 57.000 gera -11300.00% e o DRF estoura
    # decimal.InvalidOperation → 500 no approve e em todo GET (review ciclo 3).
    discount_pct = serializers.DecimalField(
        max_digits=12, decimal_places=2, read_only=True,
    )

    # Mapa forma de pagamento (ProposalPaymentPlan.plan_type) → billing_type.
    # one_time → fixed (preço fechado); recorrências → monthly (mensal).
    _PLAN_TO_BILLING = {
        'one_time': 'fixed',
        'recurring_only': 'monthly',
        'setup_plus_recurring': 'monthly',
    }

    def get_customer_name(self, obj):
        if obj.customer_id:
            return obj.customer.company_name or obj.customer.name or ''
        return ''

    def get_prospect_company(self, obj):
        if obj.prospect_id:
            return obj.prospect.company_name or ''
        return ''

    def get_public_url(self, obj):
        """Link publico compartilhavel da proposta (`<base>/p/<token>`).

        FONTE DA VERDADE do link — o frontend consome este valor em vez de
        derivar o host no cliente. Retorna None enquanto a proposta nao tem
        `public_token` (gerado no upload do arquivo), espelhando a UI que so
        mostra o botao "Copiar link" quando ha token.
        """
        if not obj.public_token:
            return None
        base = (settings.PROPOSAL_PUBLIC_BASE_URL or '').rstrip('/')
        return f'{base}/p/{obj.public_token}'

    class Meta:
        model = Proposal
        fields = [
            "id",
            "prospect",
            "prospect_company",
            "customer",
            "customer_name",
            "number",
            "title",
            "proposal_type",
            "billing_type",
            "version",
            "description",
            "scope",
            "deliverables",
            "timeline",
            "requirements",
            "hours_estimated",
            "hourly_rate",
            "total_value",
            "table_value",
            "discount_margin_pct",
            "inclusions",
            "closed_value_at",
            "floor_value",
            "discount_pct",
            "status",
            "valid_until",
            "notes",
            "terms",
            "proposal_file",
            "public_token",
            "public_url",
            "view_count",
            "sent_at",
            "viewed_at",
            "assigned_to",
            "assigned_to_name",
            "created_by",
            "created_by_name",
            "created_at",
            "updated_at",
            "services",
            "payment_plan",
            "service_ids",
        ]
        read_only_fields = [
            "id", "number", "created_by", "created_by_name",
            "created_at", "updated_at",
            # Sistema: só a action approve grava o fechamento; derivados vêm
            # das properties do model.
            "closed_value_at", "floor_value", "discount_pct",
            # Sistema (review ciclo 2): sent_at é a ÂNCORA do congelamento
            # R4/R8 (sobrevive à regressão sent→draft do R3b) — gravável,
            # permitia PATCH {'sent_at': null} por operator e destravava
            # tabela/margem (colapso do piso D4). Só a action send grava.
            # viewed_at/view_count/public_token idem: gravados pelo sistema
            # (tracking público, upload/rotação de token), nunca pelo client.
            "sent_at", "viewed_at", "view_count", "public_token",
        ]

    def validate_table_value(self, value):
        if value is not None and value <= 0:
            raise serializers.ValidationError(
                'Valor de tabela deve ser maior que zero.'
            )
        return value

    def validate_discount_margin_pct(self, value):
        if value is not None and not (0 <= value <= 100):
            raise serializers.ValidationError(
                'Margem de desconto deve estar entre 0 e 100%.'
            )
        return value

    def validate_inclusions(self, value):
        """Lista [{name, status}] com status ∈ {incluso, cliente_paga, nao_tem}."""
        if not isinstance(value, list):
            raise serializers.ValidationError(
                'inclusions deve ser uma lista de itens {name, status}.'
            )
        valid_statuses = {code for code, _label in INCLUSION_STATUS_CHOICES}
        for item in value:
            if not isinstance(item, dict):
                raise serializers.ValidationError(
                    'Cada item de inclusions deve ser um objeto {name, status}.'
                )
            name = item.get('name')
            if not isinstance(name, str) or not name.strip() or len(name) > 120:
                raise serializers.ValidationError(
                    'Item de inclusions precisa de name (texto não vazio, máx. 120 caracteres).'
                )
            if item.get('status') not in valid_statuses:
                raise serializers.ValidationError(
                    "Status de inclusão inválido — use 'incluso', 'cliente_paga' ou 'nao_tem'."
                )
        return value

    def validate(self, attrs):
        # Em PATCH/partial update, customer/prospect podem não vir no payload,
        # mas já existem na instância — exigir apenas se o resultado combinado
        # ficaria sem ambos.
        customer = attrs.get('customer') or (self.instance.customer if self.instance else None)
        prospect = attrs.get('prospect') or (self.instance.prospect if self.instance else None)
        if not customer and not prospect:
            raise serializers.ValidationError(
                "É necessário informar um cliente ou um lead do funil."
            )

        instance = self.instance

        # (R3) Guard de transição de status: approved/converted SÓ pelas
        # actions (/approve/, conversão) — que validam piso, self-approval e
        # geram os efeitos (Customer, comissões, card). PATCH direto → 400.
        if instance is not None and 'status' in attrs:
            new_status = attrs['status']
            if new_status != instance.status and new_status in ('approved', 'converted'):
                raise serializers.ValidationError({
                    'status': 'Transição para approved/converted só pela action '
                              'correspondente (/approve/), que valida piso, '
                              'self-approval e gera os efeitos.'
                })
            # (R3b — review ciclo 1) Regressão para draft reabriria a edição
            # livre de tabela/margem/valores (colapso do piso D4): fora do
            # draft -> draft só por gestor (com audit no update()).
            if new_status == 'draft' and instance.status != 'draft':
                req = self.context.get('request')
                if getattr(getattr(req, 'user', None), 'role', None) not in (
                    'manager', 'admin',
                ):
                    raise serializers.ValidationError({
                        'status': 'Proposta enviada não volta para rascunho '
                                  'por operador — requer gestor.'
                    })

        # (R4 + R8) Congelamento de valores planejados após deixar o draft.
        # Keyed TAMBÉM em sent_at (review ciclo 1): regressão de status para
        # draft (R3b, só gestor) NÃO destrava margem/valores para operator —
        # o piso do planejado sobrevive ao replanejamento.
        left_draft = instance is not None and (
            instance.status != 'draft' or instance.sent_at is not None
        )
        if left_draft:
            request = self.context.get('request')
            role = getattr(getattr(request, 'user', None), 'role', None)
            is_gestor = role in ('manager', 'admin')

            if not is_gestor:
                # (R4) tabela/margem: só gestor fora do draft
                for field in ('table_value', 'discount_margin_pct'):
                    if field in attrs and attrs[field] != getattr(instance, field):
                        raise serializers.ValidationError({
                            field: 'Após o envio, valor de tabela e margem só '
                                   'podem ser alterados por um gestor.'
                        })

                # (R8) valor corrente: em proposta COM tabela, só gestor fora
                # do draft (o piso é revalidado no approve — defesa dupla).
                if instance.table_value is not None:
                    if (
                        'total_value' in attrs
                        and attrs['total_value'] != instance.total_value
                    ):
                        raise serializers.ValidationError({
                            'total_value': 'Após o envio, o valor só muda pelo '
                                           'fechamento (Fechar Negócio) ou por um gestor.'
                        })
                    plan = getattr(instance, 'payment_plan', None)
                    plan_attrs = attrs.get('payment_plan') or {}
                    if plan is not None and plan_attrs:
                        if (
                            'one_time_amount' in plan_attrs
                            and plan_attrs['one_time_amount'] != plan.one_time_amount
                        ):
                            raise serializers.ValidationError({
                                'payment_plan': 'Após o envio, one_time_amount só '
                                                'muda pelo fechamento ou por um gestor.'
                            })
                        if (
                            'plan_type' in plan_attrs
                            and plan_attrs['plan_type'] != plan.plan_type
                        ):
                            raise serializers.ValidationError({
                                'payment_plan': 'Após o envio, a forma de pagamento '
                                                'só muda pelo fechamento ou por um gestor.'
                            })
                        # (R8b — review ciclo 1) Mensalidade planejada (D2):
                        # em plano recorrente com tabela, PATCH parcial de
                        # recurring_* fora do draft não é canal de desconto.
                        if plan.plan_type in (
                            'recurring_only', 'setup_plus_recurring',
                        ):
                            for rec_field in (
                                'recurring_amount',
                                'recurring_duration_months',
                            ):
                                if (
                                    rec_field in plan_attrs
                                    and plan_attrs[rec_field]
                                    != getattr(plan, rec_field)
                                ):
                                    raise serializers.ValidationError({
                                        'payment_plan': (
                                            'Após o envio, a mensalidade '
                                            'planejada só pode ser alterada '
                                            'por um gestor.'
                                        )
                                    })
        return attrs

    @staticmethod
    def _enforce_commercial_total(validated_data, payment_plan_data):
        """Regra de negócio: total_value da proposta = APENAS valor one-time
        (setup/projeto único). A recorrência fica em payment_plan.recurring_*
        e só vira receita quando o contrato for ativado (Contract.monthly_value).

        Se o payload tem payment_plan, sobrescreve total_value com one_time_amount
        (ou 0 quando plan_type=recurring_only). Evita que dashboards do
        pipeline comercial fiquem inflados por projeções de 12 meses.
        """
        if not payment_plan_data:
            return
        plan_type = payment_plan_data.get('plan_type', 'one_time')
        one_time = payment_plan_data.get('one_time_amount') or 0
        if plan_type == 'recurring_only':
            validated_data['total_value'] = 0
        else:
            validated_data['total_value'] = one_time

    def _apply_optional_defaults(self, validated_data, payment_plan_data):
        """P2.9: preenche billing_type e valid_until quando omitidos no payload.

        - billing_type: derivado da forma de pagamento (payment_plan.plan_type)
          via _PLAN_TO_BILLING; sem plano, cai em 'fixed' (preço fechado).
        - valid_until: hoje + 30 dias.

        Só atua no CREATE (campos ausentes do payload). No UPDATE não força
        defaults — preserva o valor já gravado na instância.
        """
        from datetime import timedelta
        from django.utils import timezone

        if not validated_data.get('billing_type'):
            plan_type = (payment_plan_data or {}).get('plan_type', 'one_time')
            validated_data['billing_type'] = self._PLAN_TO_BILLING.get(
                plan_type, 'fixed',
            )
        if not validated_data.get('valid_until'):
            validated_data['valid_until'] = (
                timezone.now().date() + timedelta(days=30)
            )

    def create(self, validated_data):
        service_ids = validated_data.pop('service_ids', None)
        payment_plan_data = validated_data.pop('payment_plan', None)
        self._apply_optional_defaults(validated_data, payment_plan_data)
        self._enforce_commercial_total(validated_data, payment_plan_data)
        proposal = super().create(validated_data)
        if service_ids is not None:
            _sync_proposal_services(proposal, service_ids)
        if payment_plan_data is not None:
            ProposalPaymentPlan.objects.update_or_create(
                proposal=proposal, defaults=payment_plan_data,
            )
        return proposal

    @staticmethod
    def _audit_str(value):
        """Valores Decimal/None em dict JSON-serializável do AuditLog."""
        return str(value) if value is not None else None

    def update(self, instance, validated_data):
        service_ids = validated_data.pop('service_ids', None)
        payment_plan_data = validated_data.pop('payment_plan', None)

        # Snapshot pré-update para os audits R4/R8 (primeiros audits de update
        # em Proposal — rastro do caso Barter 57k→38k).
        request = self.context.get('request')
        user = getattr(request, 'user', None)
        old_status = instance.status
        old_table_value = instance.table_value
        old_margin_pct = instance.discount_margin_pct
        old_total_value = instance.total_value
        old_plan = getattr(instance, 'payment_plan', None)
        old_one_time_amount = old_plan.one_time_amount if old_plan is not None else None
        old_plan_type = old_plan.plan_type if old_plan is not None else None

        # PATCH parcial do plano (review ciclo 1): completa plan_type e
        # one_time_amount com o plano ATUAL antes do recálculo — sem isso,
        # _enforce_commercial_total assumia plan_type='one_time' +
        # one_time_amount=0 e ZERAVA total_value (ex.: PATCH só de
        # recurring_amount corrompia base de comissão e discount_pct).
        effective_plan_data = payment_plan_data
        if payment_plan_data and old_plan is not None:
            effective_plan_data = dict(payment_plan_data)
            effective_plan_data.setdefault('plan_type', old_plan.plan_type)
            effective_plan_data.setdefault(
                'one_time_amount', old_plan.one_time_amount,
            )
        self._enforce_commercial_total(validated_data, effective_plan_data)
        proposal = super().update(instance, validated_data)
        if service_ids is not None:
            _sync_proposal_services(proposal, service_ids)
        if payment_plan_data is not None:
            plan_obj, _created = ProposalPaymentPlan.objects.update_or_create(
                proposal=proposal, defaults=payment_plan_data,
            )
        else:
            plan_obj = old_plan
        new_one_time_amount = plan_obj.one_time_amount if plan_obj is not None else None
        new_plan_type = plan_obj.plan_type if plan_obj is not None else None

        # (R3b) Regressão de status para draft (só gestor chega aqui) fica
        # auditada — rastro do replanejamento pós-envio.
        if old_status != 'draft' and proposal.status == 'draft':
            log_audit(
                user, 'proposal_status_regressed', 'proposal',
                resource_id=str(proposal.id),
                details='Proposta voltou para rascunho após deixar o draft (gestor).',
                old_value={'status': old_status},
                new_value={'status': 'draft'},
                request=request,
            )

        # (R4) TODA mudança de tabela/margem (qualquer status) fica auditada.
        if (
            proposal.table_value != old_table_value
            or proposal.discount_margin_pct != old_margin_pct
        ):
            log_audit(
                user, 'proposal_margin_changed', 'proposal',
                resource_id=str(proposal.id),
                old_value={
                    'table_value': self._audit_str(old_table_value),
                    'discount_margin_pct': self._audit_str(old_margin_pct),
                },
                new_value={
                    'table_value': self._audit_str(proposal.table_value),
                    'discount_margin_pct': self._audit_str(proposal.discount_margin_pct),
                },
                request=request,
            )

        # (R8) Mudança efetiva de valor corrente fora do draft — auditada em
        # QUALQUER proposta (legada inclusa): primeiro rastro de renegociação
        # por PATCH (o bloqueio por role acontece no validate, só com tabela).
        value_changed = (
            proposal.total_value != old_total_value
            or new_one_time_amount != old_one_time_amount
            or new_plan_type != old_plan_type
        )
        if old_status != 'draft' and value_changed:
            log_audit(
                user, 'proposal_value_changed', 'proposal',
                resource_id=str(proposal.id),
                old_value={
                    'total_value': self._audit_str(old_total_value),
                    'one_time_amount': self._audit_str(old_one_time_amount),
                    'plan_type': old_plan_type,
                },
                new_value={
                    'total_value': self._audit_str(proposal.total_value),
                    'one_time_amount': self._audit_str(new_one_time_amount),
                    'plan_type': new_plan_type,
                },
                request=request,
            )
        return proposal


class ContractSerializer(serializers.ModelSerializer):
    customer_name = serializers.SerializerMethodField()
    proposal_title = serializers.CharField(source="proposal.title", read_only=True)
    created_by_name = serializers.CharField(
        source="created_by.username", read_only=True
    )
    services = ContractServiceSerializer(
        many=True, source='service_items', read_only=True,
    )
    payment_plan = ContractPaymentPlanSerializer(required=False, allow_null=True)
    service_ids = serializers.ListField(
        child=serializers.IntegerField(),
        write_only=True, required=False,
    )

    def get_customer_name(self, obj):
        if obj.customer_id:
            return obj.customer.company_name or obj.customer.name or ''
        return ''

    class Meta:
        model = Contract
        fields = [
            "id",
            "proposal",
            "proposal_title",
            "customer",
            "customer_name",
            "number",
            "title",
            "service_types",
            "contract_type",
            "billing_type",
            "start_date",
            "end_date",
            "auto_renew",
            "renewal_days",
            "monthly_value",
            "hourly_rate",
            "total_hours_monthly",
            "status",
            "contract_file",
            "notes",
            "terms",
            "created_by",
            "created_by_name",
            "created_at",
            "updated_at",
            "services",
            "payment_plan",
            "service_ids",
        ]
        # status read_only: forca transicao via actions activate/cancel/renew
        # (que chamam generate_activation_invoices e log_audit).
        read_only_fields = [
            "id", "number", "status",
            "created_by", "created_by_name", "created_at", "updated_at",
        ]

    def validate_contract_file(self, value):
        if value:
            if value.size > 10 * 1024 * 1024:
                raise serializers.ValidationError('Arquivo muito grande. Máximo 10MB.')
            if not value.name.lower().endswith('.pdf'):
                raise serializers.ValidationError('Apenas arquivos PDF são permitidos.')
        return value

    def create(self, validated_data):
        service_ids = validated_data.pop('service_ids', None)
        payment_plan_data = validated_data.pop('payment_plan', None)
        contract = super().create(validated_data)
        if service_ids is not None:
            _sync_contract_services(contract, service_ids)
        if payment_plan_data is not None:
            ContractPaymentPlan.objects.update_or_create(
                contract=contract, defaults=payment_plan_data,
            )
        return contract

    def update(self, instance, validated_data):
        service_ids = validated_data.pop('service_ids', None)
        payment_plan_data = validated_data.pop('payment_plan', None)
        contract = super().update(instance, validated_data)
        if service_ids is not None:
            _sync_contract_services(contract, service_ids)
        if payment_plan_data is not None:
            ContractPaymentPlan.objects.update_or_create(
                contract=contract, defaults=payment_plan_data,
            )
        return contract


class ProspectActivitySerializer(serializers.ModelSerializer):
    created_by_name = serializers.SerializerMethodField()
    prospect_name = serializers.SerializerMethodField()

    def get_created_by_name(self, obj):
        return obj.created_by.username if obj.created_by_id else None

    def get_prospect_name(self, obj):
        if obj.prospect_id:
            return obj.prospect.company_name or obj.prospect.contact_name or ''
        return ''

    class Meta:
        model = ProspectActivity
        fields = [
            "id",
            "prospect",
            "prospect_name",
            "activity_type",
            "subject",
            "description",
            "outcome",
            "next_action",
            "next_action_date",
            "duration_minutes",
            "date",
            "created_by",
            "created_by_name",
            "created_at",
        ]
        read_only_fields = ["id", "created_by", "created_by_name", "created_at"]


class WebsiteLeadSerializer(serializers.Serializer):
    """Recebe dados do quiz do site e cria um Prospect."""
    VALID_SERVICES = {
        'Aplicação Web', 'Aplicativo Mobile', 'Inteligência Artificial',
        'Automações', 'Ainda não sei',
    }
    VALID_SIZES = {'Solo / MEI', 'Pequena empresa', 'Média empresa', 'Grande empresa'}
    VALID_REVENUE = {
        'Até R$20 mil', 'R$20 mil a R$100 mil',
        'R$100 mil a R$500 mil', 'Acima de R$500 mil',
    }
    VALID_BUDGETS = {
        'Menos de R$3.000', 'R$3.000 a R$10.000',
        'Menos de R$10.000', 'R$10.000 a R$30.000',
        'R$30.000 a R$100.000', 'Acima de R$100.000',
    }

    nome = serializers.CharField(max_length=200)
    empresa = serializers.CharField(max_length=200)
    email = serializers.EmailField()
    whatsapp = serializers.CharField(max_length=20)
    servico = serializers.CharField(max_length=500, required=False, default='')
    tamanho = serializers.CharField(max_length=200, required=False, default='')
    faturamento = serializers.CharField(max_length=200, required=False, default='')
    budget = serializers.CharField(max_length=200, required=False, default='')
    status = serializers.CharField(max_length=200, required=False, default='')
    descricao = serializers.CharField(max_length=500, required=False, default='', allow_blank=True)

    def validate_whatsapp(self, value):
        import re
        if not re.match(r'^[\d\s()+\-]{8,20}$', value):
            raise serializers.ValidationError('Formato de telefone inválido.')
        # Normaliza para formato internacional (+55DDDNUMERO). O agente de
        # WhatsApp (n8n) precisa do número com DDI; o form do site enviava sem
        # o +55 (ex.: 17999741755) e o lead nao era abordado, enquanto o
        # formsads ja enviava com +55. Idempotente para numeros que ja trazem o
        # 55 (>11 digitos). LeadSearchView ja compara so por digitos.
        digits = re.sub(r'\D', '', value)
        if len(digits) <= 11:  # numero nacional (DDD + 8/9 digitos) sem DDI
            digits = '55' + digits
        return '+' + digits

    def validate_servico(self, value):
        if value:
            services = [s.strip() for s in value.split(',')]
            for s in services:
                if s and s not in self.VALID_SERVICES:
                    raise serializers.ValidationError(f'Serviço inválido: {s}')
        return value

    def validate_tamanho(self, value):
        if value and value not in self.VALID_SIZES:
            raise serializers.ValidationError('Tamanho de empresa inválido.')
        return value

    def validate_faturamento(self, value):
        if value and value not in self.VALID_REVENUE:
            raise serializers.ValidationError('Faixa de faturamento inválida.')
        return value

    def validate_budget(self, value):
        if value and value not in self.VALID_BUDGETS:
            raise serializers.ValidationError('Faixa de orçamento inválida.')
        return value

    def _get_or_create_website_user(self):
        from django.contrib.auth import get_user_model
        from django.db import IntegrityError
        User = get_user_model()
        try:
            with transaction.atomic():
                website_user, _ = User.objects.get_or_create(
                    username='website-bot',
                    defaults={
                        'first_name': 'Website',
                        'last_name': 'Bot',
                        'email': 'website-bot@inovasystems.com.br',
                        'role': 'operator',
                        'is_active': False,
                    },
                )
        except IntegrityError:
            website_user = User.objects.get(username='website-bot')
        return website_user

    def create(self, validated_data):
        import json

        website_user = self._get_or_create_website_user()

        # Mapear tamanho do quiz para company_size do Prospect
        tamanho = validated_data.get('tamanho', '')
        if 'grande' in tamanho.lower() or '100' in tamanho:
            company_size = 'large'
        elif 'média' in tamanho.lower() or 'media' in tamanho.lower():
            company_size = 'medium'
        else:
            company_size = 'small'

        # Guardar todos os dados originais do quiz (com limite de 8KB)
        quiz_data = {
            'servico': validated_data.get('servico', ''),
            'tamanho': validated_data.get('tamanho', ''),
            'faturamento': validated_data.get('faturamento', ''),
            'budget': validated_data.get('budget', ''),
            'status_quiz': validated_data.get('status', ''),
        }
        if len(json.dumps(quiz_data)) > 8192:
            raise serializers.ValidationError('Quiz data too large.')

        # Recalcular qualification_level server-side
        # Nível 2 — Consciente do Problema: escolheu "Ainda não sei" ou budget baixo
        # Nível 3 — Consciente da Solução: escolheu solução específica
        # Nível 4 — Consciente do Produto: solução específica + budget alto + empresa média/grande
        budget = validated_data.get('budget', '')
        servico = validated_data.get('servico', '')
        qualified_budgets = {
            'R$10.000 a R$30.000', 'R$30.000 a R$100.000', 'Acima de R$100.000',
        }
        high_budgets = {'R$30.000 a R$100.000', 'Acima de R$100.000'}
        has_specific_service = servico and 'Ainda não sei' not in servico

        if has_specific_service and budget in high_budgets and company_size in ('medium', 'large'):
            qualification_level = '4'
        elif has_specific_service and budget in qualified_budgets:
            qualification_level = '3'
        else:
            qualification_level = '2'

        description = validated_data.get('descricao', '') or validated_data.get('servico', '')

        prospect = Prospect.objects.create(
            contact_name=validated_data['nome'],
            company_name=validated_data['empresa'],
            contact_email=validated_data['email'],
            contact_phone=validated_data['whatsapp'],
            source='website',
            status='new',
            description=description,
            company_size=company_size,
            qualification_level=qualification_level,
            quiz_data=quiz_data,
            created_by=website_user,
        )
        return prospect


class ProspectMessageSerializer(serializers.ModelSerializer):
    content = serializers.CharField(max_length=5000)

    def validate_metadata(self, value):
        import json
        if value is not None and len(json.dumps(value)) > 4096:
            raise serializers.ValidationError('metadata excede 4KB.')
        return value

    class Meta:
        model = ProspectMessage
        fields = ['id', 'prospect', 'direction', 'content', 'channel', 'sent_at', 'metadata', 'created_at']
        read_only_fields = ['id', 'created_at']


class WinLossReasonSerializer(serializers.ModelSerializer):
    class Meta:
        model = WinLossReason
        fields = [
            "id",
            "prospect",
            "result",
            "reason",
            "competitor",
            "actual_value",
            "notes",
            "created_at",
        ]
        read_only_fields = ["id", "created_at"]


# ── Client Onboarding ────────────────────────────────────────────────────────

class ClientOnboardingPublicSerializer(serializers.ModelSerializer):
    """Serializer público para o formulário de cadastro do cliente."""
    prospect_company_name = serializers.CharField(
        source='prospect.company_name', read_only=True,
    )

    class Meta:
        model = ClientOnboarding
        fields = [
            'public_token', 'status', 'prospect_company_name',
            # empresa
            'company_legal_name', 'company_cnpj',
            'company_street', 'company_number', 'company_complement',
            'company_neighborhood', 'company_city', 'company_state', 'company_cep',
            # representante
            'rep_full_name', 'rep_marital_status', 'rep_profession', 'rep_cpf',
            'rep_street', 'rep_number', 'rep_complement',
            'rep_neighborhood', 'rep_city', 'rep_state', 'rep_cep',
            # financeiro
            'finance_contact_name', 'finance_contact_phone', 'finance_contact_email',
        ]
        read_only_fields = ['public_token', 'status', 'prospect_company_name']

    def validate_company_cnpj(self, value):
        if value:
            validate_cnpj(value)
        return value

    def validate_rep_cpf(self, value):
        if value:
            validate_cpf(value)
        return value

    def validate(self, attrs):
        required_fields = {
            'company_legal_name': 'Razão Social',
            'company_cnpj': 'CNPJ',
            'company_street': 'Rua da empresa',
            'company_number': 'Número da empresa',
            'company_complement': 'Complemento da empresa',
            'company_neighborhood': 'Bairro da empresa',
            'company_city': 'Cidade da empresa',
            'company_state': 'Estado da empresa',
            'company_cep': 'CEP da empresa',
            'rep_full_name': 'Nome do representante',
            'rep_marital_status': 'Estado civil',
            'rep_profession': 'Profissão',
            'rep_cpf': 'CPF do representante',
            'rep_street': 'Rua do representante',
            'rep_number': 'Número do representante',
            'rep_complement': 'Complemento do representante',
            'rep_neighborhood': 'Bairro do representante',
            'rep_city': 'Cidade do representante',
            'rep_state': 'Estado do representante',
            'rep_cep': 'CEP do representante',
            'finance_contact_name': 'Nome do contato financeiro',
            'finance_contact_phone': 'Telefone do financeiro',
            'finance_contact_email': 'E-mail do financeiro',
        }
        errors = {}
        for field, label in required_fields.items():
            if not attrs.get(field, '').strip():
                errors[field] = f'{label} é obrigatório.'
        if errors:
            raise serializers.ValidationError(errors)
        return attrs


class ClientOnboardingInternalSerializer(serializers.ModelSerializer):
    """Serializer interno para visualização e gestão dos cadastros."""
    prospect_company_name = serializers.CharField(
        source='prospect.company_name', read_only=True,
    )
    customer_name = serializers.SerializerMethodField()
    created_by_name = serializers.CharField(
        source='created_by.username', read_only=True,
    )

    def get_customer_name(self, obj):
        if obj.customer_id:
            return obj.customer.company_name or obj.customer.name or ''
        return ''

    class Meta:
        model = ClientOnboarding
        fields = [
            'id', 'prospect', 'prospect_company_name',
            'customer', 'customer_name', 'public_token', 'status',
            # empresa
            'company_legal_name', 'company_cnpj',
            'company_street', 'company_number', 'company_complement',
            'company_neighborhood', 'company_city', 'company_state', 'company_cep',
            # representante
            'rep_full_name', 'rep_marital_status', 'rep_profession', 'rep_cpf',
            'rep_street', 'rep_number', 'rep_complement',
            'rep_neighborhood', 'rep_city', 'rep_state', 'rep_cep',
            # financeiro
            'finance_contact_name', 'finance_contact_phone', 'finance_contact_email',
            # rastreamento
            'submitted_at', 'ip_address', 'user_agent',
            # auditoria
            'created_by', 'created_by_name', 'created_at', 'updated_at',
        ]
        read_only_fields = [
            'id', 'public_token', 'submitted_at',
            'ip_address', 'user_agent',
            'created_by', 'created_by_name',
            'created_at', 'updated_at',
        ]
