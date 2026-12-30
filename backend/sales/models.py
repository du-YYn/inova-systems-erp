import uuid

from django.db import models
from django.conf import settings
from django.utils import timezone
from core.validators import validate_contact_list, validate_scope_list, validate_timeline_dict


class Customer(models.Model):
    TYPE_CHOICES = [
        ('PF', 'Pessoa Física'),
        ('PJ', 'Pessoa Jurídica'),
    ]

    SEGMENT_CHOICES = [
        ('startup', 'Startup'),
        ('smb', 'Pequena/Média Empresa'),
        ('enterprise', 'Enterprise'),
        ('government', 'Governo'),
        ('education', 'Educação'),
        ('health', 'Saúde'),
        ('finance', 'Financeiro'),
        ('retail', 'Varejo'),
        ('industry', 'Indústria'),
        ('tech', 'Tecnologia'),
        ('other', 'Outro'),
    ]

    SOURCE_CHOICES = [
        ('manual', 'Manual'),
        ('crm', 'Via CRM'),
    ]

    BILLING_FREQUENCY_CHOICES = [
        ('one_time', 'Pagamento Único'),
        ('monthly', 'Mensal'),
        ('quarterly', 'Trimestral'),
        ('semiannual', 'Semestral'),
        ('yearly', 'Anual'),
    ]

    customer_type = models.CharField(max_length=2, choices=TYPE_CHOICES, default='PJ')
    segment = models.CharField(max_length=20, choices=SEGMENT_CHOICES, default='smb')
    source = models.CharField(max_length=10, choices=SOURCE_CHOICES, default='manual')
    company_name = models.CharField(max_length=200, blank=True)
    trading_name = models.CharField(max_length=200, blank=True)
    name = models.CharField(max_length=200, blank=True)
    document = models.CharField(max_length=18, blank=True)  # CPF/CNPJ
    state_registration = models.CharField(max_length=30, blank=True)
    municipal_registration = models.CharField(max_length=30, blank=True)
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=20, blank=True)
    website = models.URLField(blank=True)
    address = models.TextField(blank=True)
    city = models.CharField(max_length=100, blank=True)
    state = models.CharField(max_length=2, blank=True)
    cep = models.CharField(max_length=9, blank=True)
    contacts = models.JSONField(default=list, validators=[validate_contact_list])  # [{"name": "", "email": "", "phone": "", "role": ""}]
    contract_value = models.DecimalField(max_digits=12, decimal_places=2, default=0, help_text='Valor do contrato')
    billing_frequency = models.CharField(max_length=20, choices=BILLING_FREQUENCY_CHOICES, default='monthly', blank=True)
    is_active = models.BooleanField(default=True)
    notes = models.TextField(blank=True)
    # v32 F6 (doc 05 §9): token do canal público de chamados — cliente abre
    # chamado sem login via POST /support/public/tickets/{public_token}/.
    # UUID4 (anti-enumeration, STRIDE Info disclosure doc 08 §8.1).
    public_token = models.UUIDField(
        default=uuid.uuid4, unique=True, editable=False,
        help_text='Token do canal público de abertura de chamados',
    )
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='customers')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'customers'
        ordering = ['-created_at']
        constraints = [
            # M1 (v32 ajustes): dedup robusto do Customer por e-mail. Índice
            # único PARCIAL — só aplica quando email != '' (vazio é o default
            # de PJ sem contato e PODE repetir). Aditivo e seguro para blanks;
            # transforma a corrida cross-prospect de _ensure_customer_for_proposal
            # numa colisão de banco tratável (IntegrityError -> re-resolve).
            models.UniqueConstraint(
                fields=['email'],
                condition=models.Q(email__gt=''),
                name='uniq_customer_email_not_blank',
            ),
        ]

    def __str__(self):
        return self.company_name or self.name


class Prospect(models.Model):
    SOURCE_CHOICES = [
        ('website', 'Website'),
        ('referral', 'Indicação'),
        ('linkedin', 'LinkedIn'),
        ('event', 'Evento'),
        ('cold_outreach', 'Cold Outreach'),
        ('quiz', 'Quiz / Formulário'),
        ('other', 'Outro'),
        # ── Prospecção Fria Outbound (Fase 1) — aditivo ──────────────────────
        ('receita_federal', 'Receita Federal'),
        ('linkedin_outbound', 'LinkedIn Outbound'),
    ]

    STATUS_CHOICES = [
        # ── Caminho principal v32 (12 etapas, doc processo-v32/01-comercial) ──
        ('new',             'Lead Recebido'),          # quiz preenchido, aguardando abordagem SDR
        ('qualifying',      'Em Qualificação'),        # SDR iniciou conversa
        ('qualified',       'Qualificado'),            # passou ≥3/4 critérios de qualificação
        ('meeting_invite',  'Convite para Reunião'),   # v32: SDR enviou convite de agendamento
        ('scheduled',       'Agendado'),               # reunião marcada via Calendly/Google
        ('pre_meeting',     'Pré-Reunião'),            # sequência de comprometimento em andamento
        ('meeting_1_done',  'Reunião 1 Realizada'),    # v32: renomeia meeting_done (data migration 0033)
        ('tech_analysis',   'Análise Técnica e Proposta'),  # v32: Dev define escopo/prazo/valor
        ('meeting_2_done',  'Reunião 2 Realizada'),    # v32: reunião de apresentação da proposta
        ('proposal',        'Proposta Enviada'),       # proposta comercial enviada
        ('won',             'Projeto Fechado'),        # projeto contratado
        ('data_collection', 'Coleta de Dados'),        # v32: ClientOnboarding enviado ao cliente
        # ── v32 ajustes (doc 09 §04) — funil otimizado da proposta ───────────
        # Status NOVOS aditivos. Convivem com os equivalentes legados acima
        # (won≈projeto_fechado, data_collection≈coleta_de_dados, production≈
        # em_producao). Nenhuma chave renomeada — migração só aditiva.
        ('coleta_de_dados', 'Coleta de Dados'),        # aprovar proposta -> coleta (forms onboarding)
        ('projeto_fechado', 'Projeto Fechado'),        # cliente enviou o forms (assinatura/pagamento pendentes)
        ('em_producao',     'Em Produção'),            # leitura: projeto iniciado pela Produção
        # ── Ramos e terminais ────────────────────────────────────────────────
        ('disqualified',    'Desqualificado'),         # não atende critérios mínimos (terminal)
        ('no_show',         'Não Compareceu'),         # lead não apareceu na reunião
        ('follow_up',       'Em Follow-up'),           # sequência de reativação
        ('opt_out',         'Opt-out'),                # lead pediu para não ser mais contatado (terminal; espelha o status do n8n)
        # ── Prospecção Fria Outbound (Fase 1) — etapas próprias, aditivas ────
        # (26 caracteres no maior: status.max_length foi de 20 para 30)
        ('outbound_base',              'Base'),
        ('outbound_prospecting',       'Em Prospecção'),
        ('outbound_in_conversation',   'Em Conversa'),
        ('outbound_pre_qualified',     'Pré-qualificado'),
        ('outbound_meeting_scheduled', 'Reunião Agendada'),
        ('outbound_meeting_confirmed', 'Reunião Confirmada'),
        # ── Legados (deprecados na v32; permanecem para registros antigos) ───
        ('meeting_done',    'Reunião Realizada'),      # legado: substituído por meeting_1_done
        ('production',      'Em Produção'),            # legado: cliente pagou, projeto em execução
        ('concluded',       'Concluído'),              # legado: projeto entregue, faturas resolvidas
        ('not_closed',      'Não Fechou'),             # legado: agora vira follow_up(nao_fechou)
        ('lost',            'Perdido'),                # legado: deal perdido (analytics)
    ]

    # Status deprecados na v32 — permanecem no enum para registros antigos em
    # produção, mas somem do funil novo (a UI agrupa numa coluna "Legados").
    LEGACY_STATUSES = ['meeting_done', 'production', 'concluded', 'not_closed', 'lost']

    # ── Prospecção Fria Outbound (Fase 1) ────────────────────────────────────
    # Pertencimento ao funil outbound (decisão D1): origem outbound OU status
    # outbound. 'cold_outreach' (origem antiga) continua no funil inbound.
    OUTBOUND_STATUSES = (
        'outbound_base', 'outbound_prospecting', 'outbound_in_conversation',
        'outbound_pre_qualified', 'outbound_meeting_scheduled',
        'outbound_meeting_confirmed',
    )
    OUTBOUND_SOURCES = ('receita_federal', 'linkedin_outbound')
    OUTBOUND_CHANNEL_CHOICES = (
        ('email', 'E-mail'),
        ('whatsapp', 'WhatsApp'),
        ('phone', 'Telefone'),
        ('social_selling', 'Social Selling'),
        ('multi', 'Multicanal'),
    )

    FOLLOW_UP_REASON_CHOICES = [
        ('nao_agendou',     'Não Agendou'),        # qualificado mas não agendou reunião
        ('nao_compareceu',  'Não Compareceu'),     # agendou mas não compareceu
        ('nao_fechou',      'Não Fechou'),         # reunião realizada mas não fechou
    ]

    PRE_MEETING_SCENARIO_CHOICES = [
        (1, '2 a 5 dias de antecedência'),
        (2, 'Reunião no dia seguinte'),
    ]

    QUALIFICATION_LEVEL_CHOICES = [
        ('2', 'Nível 2 — Consciente do Problema'),
        ('3', 'Nível 3 — Consciente da Solução'),
        ('4', 'Nível 4 — Consciente do Produto'),
    ]

    USAGE_TYPE_CHOICES = [
        ('internal',   'Uso Interno'),
        ('commercial', 'Uso Comercial'),
    ]

    COMPANY_SIZE_CHOICES = [
        ('small',  'Pequena'),
        ('medium', 'Média'),
        ('large',  'Grande'),
    ]

    SERVICE_INTEREST_CHOICES = [
        ('software_dev',  'Sistema Web'),
        ('mobile',        'Aplicativo Mobile'),
        ('site',          'Site Institucional'),
        ('e_commerce',    'E-commerce'),
        ('landing_page',  'Landing Page'),
        ('automation',    'Automação de Processos'),
        ('ai',            'Inteligência Artificial'),
        ('erp',           'ERP / Sistema de Gestão'),
        ('integration',   'Integração de Sistemas'),
        ('consulting',    'Consultoria Técnica'),
        ('support',       'Suporte e Manutenção'),
    ]

    # Lista de valores válidos (usada no serializer)
    VALID_SERVICE_INTERESTS = [c[0] for c in SERVICE_INTEREST_CHOICES]

    TEMPERATURE_CHOICES = [
        ('hot',  'Quente'),
        ('warm', 'Morno'),
        ('cold', 'Frio'),
    ]

    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name='prospects', null=True, blank=True)
    company_name = models.CharField(max_length=200)
    contact_name = models.CharField(max_length=200)
    contact_email = models.EmailField(blank=True, default='')
    contact_phone = models.CharField(max_length=20, blank=True)
    source = models.CharField(max_length=20, choices=SOURCE_CHOICES, default='website')
    status = models.CharField(max_length=30, choices=STATUS_CHOICES, default='new')
    service_interest = models.JSONField(
        default=list, blank=True,
        help_text='Lista de serviços de interesse do lead'
    )
    temperature = models.CharField(
        max_length=10, choices=TEMPERATURE_CHOICES, default='warm',
        help_text='Temperatura do lead: quente, morno ou frio'
    )
    estimated_value = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    proposal_value = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True,
        help_text='Valor definido pelo Closer para a proposta comercial'
    )
    description = models.TextField(blank=True)
    next_action = models.TextField(blank=True)
    next_action_date = models.DateField(null=True, blank=True)
    assigned_to = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='assigned_prospects'
    )

    # ── Qualificação ──────────────────────────────────────────────────────────
    qualification_level = models.CharField(
        max_length=1, choices=QUALIFICATION_LEVEL_CHOICES, blank=True,
        help_text='Nível do lead conforme resposta do Step 1 do quiz'
    )
    usage_type = models.CharField(
        max_length=20, choices=USAGE_TYPE_CHOICES, blank=True,
        help_text='Cenário A (uso interno) ou Cenário B (produto comercial)'
    )
    quiz_data = models.JSONField(default=dict, blank=True, help_text='Dados brutos do quiz')
    company_size = models.CharField(max_length=10, choices=COMPANY_SIZE_CHOICES, blank=True)

    # Critérios de qualificação mínima (doc Bloco 7 — Regras Gerais)
    has_operation   = models.BooleanField(null=True, blank=True, help_text='Tem operação rodando')
    has_budget      = models.BooleanField(null=True, blank=True, help_text='Budget compatível com o ticket da Inova')
    is_decision_maker = models.BooleanField(null=True, blank=True, help_text='É tomador de decisão ou tem acesso a ele')
    has_urgency     = models.BooleanField(null=True, blank=True, help_text='Tem urgência real — problema gera custo ou trava crescimento')
    qualification_score = models.IntegerField(default=0, help_text='Soma dos critérios atendidos (0–4). Score ≥3 = qualificado')

    # ── Agendamento ───────────────────────────────────────────────────────────
    closer_name = models.CharField(max_length=100, blank=True, help_text='Nome do Closer responsável pela reunião')
    meeting_scheduled_at = models.DateTimeField(null=True, blank=True)
    meeting_link = models.URLField(blank=True, help_text='Link do Calendly / Google Meet / Zoom')
    meeting_attended = models.BooleanField(null=True, blank=True, help_text='Lead compareceu à reunião?')

    # ── Pós-agendamento ───────────────────────────────────────────────────────
    ebook_sent_at = models.DateTimeField(null=True, blank=True)
    meeting_transcript = models.TextField(blank=True, help_text='Transcrição processada da reunião comercial')

    # ── Reunião 2 + Análise Técnica (v32 F2) ─────────────────────────────────
    # A Reunião 1 reusa meeting_scheduled_at / meeting_link / meeting_attended
    # (decisão do doc 01: não renomear colunas em produção).
    PROJECT_TYPE_CHOICES = [
        ('fechado',    'Fechado'),
        ('recorrente', 'Recorrente'),
    ]
    project_type = models.CharField(
        max_length=20, choices=PROJECT_TYPE_CHOICES, blank=True,
        help_text='Tipo do projeto definido na Análise Técnica (fechado/recorrente)'
    )
    meeting_2_scheduled_at = models.DateTimeField(null=True, blank=True)
    meeting_2_link = models.URLField(blank=True, help_text='Link da Reunião 2 (apresentação da proposta)')
    meeting_2_attended = models.BooleanField(null=True, blank=True, help_text='Lead compareceu à Reunião 2?')
    tech_analysis_notes = models.TextField(blank=True, help_text='Escopo macro + estrutura definidos pelo Dev')
    estimated_deadline_days = models.IntegerField(
        null=True, blank=True,
        help_text='Prazo estimado em dias — alimenta o Game Plan (motor de cronograma)'
    )

    # ── Follow-up ────────────────────────────────────────────────────────────
    follow_up_reason = models.CharField(
        max_length=20, choices=FOLLOW_UP_REASON_CHOICES, blank=True,
        help_text='Sub-cenário do follow-up: nao_agendou, nao_compareceu, nao_fechou'
    )
    follow_up_count = models.IntegerField(default=0, help_text='Número de follow-ups realizados')
    last_follow_up_at = models.DateTimeField(null=True, blank=True, help_text='Data/hora do último follow-up')

    # ── Pré-reunião ──────────────────────────────────────────────────────────
    pre_meeting_scenario = models.IntegerField(
        choices=PRE_MEETING_SCENARIO_CHOICES, null=True, blank=True,
        help_text='Cenário de pré-reunião: 1 (2-5 dias) ou 2 (dia seguinte)'
    )

    # ── Última mensagem (SDR via n8n) ────────────────────────────────────────
    last_message = models.TextField(blank=True, help_text='Última mensagem do lead via WhatsApp')
    last_message_at = models.DateTimeField(null=True, blank=True)

    # ── Condições de pagamento (preenchido ao fechar lead) ────────────────
    PAYMENT_METHOD_CHOICES = [
        ('pix', 'PIX'), ('credit_card', 'Cartão de Crédito'),
        ('boleto', 'Boleto Bancário'), ('transfer', 'Transferência'),
    ]
    PAYMENT_TYPE_CHOICES = [
        ('one_time', 'Pagamento Único'),
        ('split', 'Entrada + Entrega'),
        ('installments', 'Parcelado'),
        ('monthly', 'Recorrente Mensal'),
        ('setup_monthly', 'Entrada + Mensal'),
    ]
    payment_method = models.CharField(max_length=20, choices=PAYMENT_METHOD_CHOICES, blank=True)
    payment_type = models.CharField(max_length=20, choices=PAYMENT_TYPE_CHOICES, blank=True)
    payment_split_pct = models.IntegerField(default=50, help_text='% da entrada (para tipo split)')
    payment_installments = models.IntegerField(default=1, help_text='Número de parcelas')
    payment_monthly_value = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    payment_due_day = models.IntegerField(default=15, help_text='Dia do vencimento')
    payment_duration_months = models.IntegerField(default=12, help_text='Duração em meses')
    payment_first_due = models.DateField(null=True, blank=True, help_text='Vencimento da primeira parcela/entrada')

    # ── Parceiro de indicação ──────────────────────────────────────────────
    referred_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='referrals',
        help_text='Parceiro que indicou este lead',
    )

    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='created_prospects')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    # Idempotencia: marca quando _generate_receivables rodou com sucesso para
    # este prospect. Sem isso, won -> production -> won re-dispara e duplica
    # faturas.
    receivables_generated_at = models.DateTimeField(null=True, blank=True)

    # ── Prospecção Fria Outbound (Fase 1) ────────────────────────────────────
    # CNPJ no formato canônico XX.XXX.XXX/XXXX-XX (aceita o alfanumérico de
    # 2026). Único quando preenchido (constraint parcial abaixo).
    cnpj = models.CharField(max_length=18, blank=True, default='', db_index=True)
    segment = models.CharField(max_length=100, blank=True, default='', db_index=True)
    city = models.CharField(max_length=100, blank=True, default='', db_index=True)
    state = models.CharField(max_length=2, blank=True, default='')
    website = models.URLField(max_length=300, blank=True, default='')
    outbound_channel = models.CharField(
        max_length=20, choices=OUTBOUND_CHANNEL_CHOICES, blank=True, default='',
    )
    last_contact_at = models.DateTimeField(null=True, blank=True)
    opt_out_requested = models.BooleanField(default=False)
    opt_out_at = models.DateTimeField(null=True, blank=True)
    enriched_at = models.DateTimeField(
        null=True, blank=True, help_text='Data da coleta/enriquecimento dos dados',
    )
    enrichment_data = models.JSONField(default=dict, blank=True)

    class Meta:
        db_table = 'prospects'
        ordering = ['-created_at']
        constraints = (
            # Mesmo padrão de Customer.uniq_customer_email_not_blank: único só
            # quando preenchido ('' pode repetir).
            models.UniqueConstraint(
                fields=['cnpj'],
                condition=models.Q(cnpj__gt=''),
                name='uniq_prospect_cnpj_not_blank',
            ),
        )

    def __str__(self):
        return f"{self.company_name} - {self.get_status_display()}"

    @classmethod
    def outbound_q(cls):
        """Q do pertencimento ao funil outbound (D1). Inbound = ~outbound_q()."""
        return models.Q(source__in=cls.OUTBOUND_SOURCES) | models.Q(status__in=cls.OUTBOUND_STATUSES)

    @property
    def is_outbound(self):
        return self.source in self.OUTBOUND_SOURCES or self.status in self.OUTBOUND_STATUSES

    def save(self, *args, **kwargs):
        """Normaliza o CNPJ e sincroniza o opt-out antes de gravar.

        - CNPJ com 14 caracteres válidos no formato vira XX.XXX.XXX/XXXX-XX
          (valor malformado fica como está: quem valida é o serializer).
        - status 'opt_out' ⇒ opt_out_requested; flag sem data ⇒ data = agora;
          flag desmarcada ⇒ data limpa.
        Com update_fields, os campos mexidos aqui entram na lista (o n8n grava
        o status com update_fields).
        """
        from .outbound import canonical_cnpj  # import tardio: outbound importa models

        touched = set()
        if self.cnpj:
            canon = canonical_cnpj(self.cnpj)
            if canon and canon != self.cnpj:
                self.cnpj = canon
                touched.add('cnpj')
        if self.status == 'opt_out' and not self.opt_out_requested:
            self.opt_out_requested = True
            touched.add('opt_out_requested')
        if self.opt_out_requested and self.opt_out_at is None:
            self.opt_out_at = timezone.now()
            touched.add('opt_out_at')
        elif not self.opt_out_requested and self.opt_out_at is not None:
            self.opt_out_at = None
            touched.add('opt_out_at')

        update_fields = kwargs.get('update_fields')
        if update_fields is not None and touched:
            kwargs['update_fields'] = set(update_fields) | touched
        adding = self._state.adding
        super().save(*args, **kwargs)

        # Lista de supressão (sobrevive a DELETE/anonimização): com opt-out,
        # grava os hashes dos identificadores; ao retirar, apaga só as linhas
        # deste prospect.
        from .outbound import sync_opt_out_suppression
        sync_opt_out_suppression(self, adding=adding, was_opted_out=getattr(self, '_loaded_opt_out', None))
        self._loaded_opt_out = self.opt_out_requested

    @classmethod
    def from_db(cls, db, field_names, values):
        instance = super().from_db(db, field_names, values)
        if 'opt_out_requested' in instance.__dict__:
            instance._loaded_opt_out = instance.opt_out_requested
        return instance

    def refresh_from_db(self, *args, **kwargs):
        super().refresh_from_db(*args, **kwargs)
        if 'opt_out_requested' in self.__dict__:
            self._loaded_opt_out = self.opt_out_requested


class ProspectOptOutSuppression(models.Model):
    """Lista de supressão do opt-out (LGPD), independente do prospect.

    Guarda só o SHA-256 de "<kind>:<valor normalizado>" (CNPJ canônico, e-mail
    minúsculo, telefone nacional), sem segredo: estável mesmo se a SECRET_KEY
    girar (minimização, como nas listas de supressão de e-mail). prospect_id
    SEM FK: a linha sobrevive ao DELETE do prospect. prospect_id nulo = linha
    do próprio cliente anonimizado (documento/e-mail/telefone do Customer).
    """
    KIND_CHOICES = (('cnpj', 'CNPJ'), ('email', 'E-mail'), ('phone', 'Telefone'))
    ORIGIN_CHOICES = (
        ('opt_out', 'Opt-out'),
        ('backfill', 'Backfill'),
        ('anonymize', 'Anonimização'),
    )

    kind = models.CharField(max_length=10, choices=KIND_CHOICES)
    value_hash = models.CharField(max_length=64)
    prospect_id = models.IntegerField(null=True, blank=True, db_index=True)
    origin = models.CharField(max_length=20, choices=ORIGIN_CHOICES)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'prospect_opt_out_suppressions'
        indexes = (models.Index(fields=['kind', 'value_hash'], name='prospect_supp_kind_hash_idx'),)
        constraints = (
            # Upsert idempotente (bulk_create ignore_conflicts). A origem entra
            # na chave para que retirar o opt-out (que apaga opt_out/backfill)
            # não leve junto a linha da anonimização do mesmo identificador.
            models.UniqueConstraint(
                fields=['kind', 'value_hash', 'prospect_id', 'origin'],
                condition=models.Q(prospect_id__isnull=False),
                name='uniq_prospect_supp_with_prospect',
            ),
            models.UniqueConstraint(
                fields=['kind', 'value_hash', 'origin'],
                condition=models.Q(prospect_id__isnull=True),
                name='uniq_prospect_supp_without_prospect',
            ),
        )

    def __str__(self):
        return f'{self.kind}:{self.value_hash[:8]}… ({self.origin})'


class Proposal(models.Model):
    TYPE_CHOICES = [
        ('software_dev', 'Desenvolvimento de Software'),
        ('automation', 'Automação de Processos'),
        ('ai', 'Inteligência Artificial'),
        ('consulting', 'Consultoria Técnica'),
        ('maintenance', 'Manutenção'),
        ('support', 'Suporte'),
        ('mixed', 'Múltiplos Serviços'),
    ]

    BILLING_TYPE_CHOICES = [
        ('hourly', 'Por Hora'),
        ('fixed', 'Preço Fixo'),
        ('monthly', 'Mensal'),
        ('milestone', 'Por Marco'),
    ]

    STATUS_CHOICES = [
        ('draft', 'Rascunho'),
        ('sent', 'Enviada'),
        ('viewed', 'Visualizada'),
        ('negotiation', 'Em Negociação'),
        ('approved', 'Aprovada'),
        ('converted', 'Convertida em Contrato'),
        ('rejected', 'Recusada'),
        ('expired', 'Expirada'),
    ]

    prospect = models.ForeignKey(Prospect, on_delete=models.CASCADE, related_name='proposals', null=True, blank=True)
    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name='proposals', null=True, blank=True)
    number = models.CharField(max_length=20, unique=True)
    title = models.CharField(max_length=200)
    proposal_type = models.CharField(max_length=20, choices=TYPE_CHOICES)
    billing_type = models.CharField(max_length=20, choices=BILLING_TYPE_CHOICES)
    version = models.IntegerField(default=1)

    description = models.TextField(blank=True)
    scope = models.JSONField(default=list, validators=[validate_scope_list])  # Escopo inclusions/exclusions
    deliverables = models.JSONField(default=list, validators=[validate_scope_list])  # Entregáveis
    timeline = models.JSONField(default=dict, validators=[validate_timeline_dict])  # {"start": "", "end": "", "phases": []}
    requirements = models.JSONField(default=list, validators=[validate_scope_list])  # Requisitos técnicos

    hours_estimated = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    hourly_rate = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    total_value = models.DecimalField(max_digits=12, decimal_places=2, default=0)

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='draft')
    valid_until = models.DateField()
    notes = models.TextField(blank=True)
    terms = models.TextField(blank=True)

    proposal_file = models.FileField(upload_to='proposals/%Y/%m/', blank=True, null=True, help_text='PDF da proposta')
    public_token = models.UUIDField(default=None, null=True, blank=True, unique=True, help_text='Token para link público')
    view_count = models.IntegerField(default=0)

    sent_at = models.DateTimeField(null=True, blank=True)
    viewed_at = models.DateTimeField(null=True, blank=True)

    assigned_to = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='assigned_proposals'
    )
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='created_proposals')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    # Idempotencia: marca quando _generate_commissions rodou com sucesso para
    # esta proposta. Sem isso, re-aprovar duplica os ClientCost de Closer/SDR.
    commissions_generated_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'proposals'
        ordering = ['-created_at']

    def __str__(self):
        return f"Proposta #{self.number} - {self.title}"


class ProposalView(models.Model):
    """Registro de visualização pública de proposta."""
    proposal = models.ForeignKey(Proposal, on_delete=models.CASCADE, related_name='views')
    viewed_at = models.DateTimeField(auto_now_add=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.CharField(max_length=500, blank=True)

    class Meta:
        db_table = 'proposal_views'
        ordering = ['-viewed_at']

    def __str__(self):
        return f"View {self.proposal.number} — {self.viewed_at}"


class Contract(models.Model):
    TYPE_CHOICES = [
        ('software_dev', 'Desenvolvimento de Software'),
        ('automation', 'Automação de Processos'),
        ('ai', 'Inteligência Artificial'),
        ('consulting', 'Consultoria Técnica'),
        ('maintenance', 'Manutenção'),
        ('support', 'Suporte'),
        ('saas', 'SaaS/Assinatura'),
        ('mixed', 'Múltiplos Serviços'),
    ]

    BILLING_TYPE_CHOICES = [
        ('hourly', 'Por Hora'),
        ('fixed', 'Preço Fixo'),
        ('monthly', 'Mensal'),
        ('milestone', 'Por Marco'),
    ]

    STATUS_CHOICES = [
        ('draft', 'Rascunho'),
        ('pending_signature', 'Pendente Assinatura'),
        ('active', 'Ativo'),
        ('expired', 'Expirado'),
        ('cancelled', 'Cancelado'),
        ('renewed', 'Renovado'),
    ]

    proposal = models.ForeignKey(Proposal, on_delete=models.SET_NULL, null=True, blank=True, related_name='contracts')
    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name='contracts')
    number = models.CharField(max_length=20, unique=True)
    title = models.CharField(max_length=200)
    service_types = models.JSONField(default=list, blank=True, help_text='Lista de tipos de serviço')
    contract_type = models.CharField(max_length=20, choices=TYPE_CHOICES, blank=True, default='')
    billing_type = models.CharField(max_length=20, choices=BILLING_TYPE_CHOICES)

    start_date = models.DateField()
    end_date = models.DateField(null=True, blank=True)
    auto_renew = models.BooleanField(default=False)
    renewal_days = models.IntegerField(default=30)

    monthly_value = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    hourly_rate = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    total_hours_monthly = models.DecimalField(max_digits=8, decimal_places=2, default=0)

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='draft')
    contract_file = models.FileField(upload_to='contracts/%Y/%m/', blank=True, null=True, help_text='PDF do contrato')
    notes = models.TextField(blank=True)
    terms = models.TextField(blank=True)

    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='contracts')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'contracts'
        ordering = ['-created_at']

    def __str__(self):
        return f"Contrato #{self.number} - {self.customer.company_name or self.customer.name}"


class ProspectActivity(models.Model):
    ACTIVITY_TYPE_CHOICES = [
        ('call', 'Ligação'),
        ('email', 'E-mail'),
        ('meeting', 'Reunião'),
        ('whatsapp', 'WhatsApp'),
        ('demo', 'Demonstração'),
        ('linkedin', 'LinkedIn'),
        ('other', 'Outro'),
        # Tipos automáticos (gerados pelo sistema)
        ('lead_created', 'Lead Recebido'),
        ('status_changed', 'Status Alterado'),
        ('qualified', 'Qualificado'),
        ('disqualified', 'Não Qualificado'),
        ('meeting_scheduled', 'Reunião Agendada'),
        ('no_show', 'Não Compareceu'),
        ('meeting_done', 'Reunião Realizada'),
        # Tipos automáticos v32 (F2) — status novos do caminho principal
        ('meeting_invite', 'Convite para Reunião'),
        ('meeting_1_done', 'Reunião 1 Realizada'),
        ('tech_analysis', 'Análise Técnica e Proposta'),
        ('meeting_2_done', 'Reunião 2 Realizada'),
        ('data_collection', 'Coleta de Dados'),
        ('proposal_created', 'Proposta Criada'),
        ('proposal_sent', 'Proposta Enviada'),
        ('proposal_approved', 'Proposta Aprovada'),
        ('proposal_rejected', 'Proposta Rejeitada'),
        ('won', 'Lead Fechado'),
        ('production', 'Em Produção'),
        ('concluded', 'Projeto Concluído'),
        ('lost', 'Lead Perdido'),
        ('follow_up', 'Follow-up'),
        ('contract_created', 'Contrato Criado'),
    ]

    prospect = models.ForeignKey(Prospect, on_delete=models.CASCADE, related_name='activities')
    activity_type = models.CharField(max_length=30, choices=ACTIVITY_TYPE_CHOICES, default='call')
    subject = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    outcome = models.TextField(blank=True)
    next_action = models.TextField(blank=True)
    next_action_date = models.DateField(null=True, blank=True)
    duration_minutes = models.IntegerField(default=0)
    date = models.DateTimeField(default=timezone.now)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='prospect_activities',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'prospect_activities'
        ordering = ['-date']

    def __str__(self):
        return f"{self.get_activity_type_display()} - {self.prospect.company_name} - {self.subject}"


class WinLossReason(models.Model):
    RESULT_CHOICES = [
        ('won', 'Ganho'),
        ('lost', 'Perdido'),
    ]

    REASON_CHOICES = [
        ('price', 'Preço'),
        ('timeline', 'Prazo'),
        ('competitor', 'Concorrente'),
        ('no_budget', 'Sem Orçamento'),
        ('no_fit', 'Sem Fit'),
        ('no_response', 'Sem Resposta'),
        ('relationship', 'Relacionamento'),
        ('other', 'Outro'),
    ]

    prospect = models.OneToOneField(Prospect, on_delete=models.CASCADE, related_name='win_loss')
    result = models.CharField(max_length=10, choices=RESULT_CHOICES)
    reason = models.CharField(max_length=50, choices=REASON_CHOICES)
    competitor = models.CharField(max_length=100, blank=True)
    actual_value = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'win_loss_reasons'

    def __str__(self):
        return f"{self.get_result_display()} - {self.prospect.company_name} ({self.get_reason_display()})"


class ProspectMessage(models.Model):
    DIRECTION_CHOICES = [
        ('inbound', 'Lead → Inova'),
        ('outbound', 'Inova → Lead'),
    ]
    CHANNEL_CHOICES = [
        ('whatsapp', 'WhatsApp'),
        ('email', 'E-mail'),
        ('sms', 'SMS'),
    ]

    prospect = models.ForeignKey(Prospect, on_delete=models.CASCADE, related_name='messages')
    direction = models.CharField(max_length=10, choices=DIRECTION_CHOICES)
    content = models.TextField()
    channel = models.CharField(max_length=10, choices=CHANNEL_CHOICES, default='whatsapp')
    sent_at = models.DateTimeField()
    metadata = models.JSONField(null=True, blank=True, help_text='Media URLs, wamid, delivery status, etc.')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'prospect_messages'
        ordering = ['sent_at']
        indexes = [
            models.Index(fields=['prospect', 'sent_at']),
        ]

    def __str__(self):
        return f"{self.get_direction_display()} - {self.prospect.company_name} - {self.sent_at}"


class ClientOnboarding(models.Model):
    """Formulário de cadastro do cliente para geração de contrato."""

    STATUS_CHOICES = [
        ('pending', 'Pendente'),
        ('submitted', 'Preenchido'),
        ('reviewed', 'Revisado'),
    ]

    MARITAL_STATUS_CHOICES = [
        ('solteiro', 'Solteiro(a)'),
        ('casado', 'Casado(a)'),
        ('divorciado', 'Divorciado(a)'),
        ('viuvo', 'Viúvo(a)'),
        ('separado', 'Separado(a)'),
        ('uniao_estavel', 'União Estável'),
    ]

    # ── Relacionamentos ──────────────────────────────────────────────────────
    prospect = models.OneToOneField(
        Prospect, on_delete=models.CASCADE, related_name='onboarding',
    )
    customer = models.ForeignKey(
        Customer, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='onboardings',
    )

    # ── Token + Status ────────────────────────────────────────────────────────
    public_token = models.UUIDField(
        default=uuid.uuid4, unique=True, db_index=True,
        help_text='Token para acesso público ao formulário',
    )
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')

    # ── Dados da Empresa (CONTRATANTE) ────────────────────────────────────────
    company_legal_name = models.CharField(max_length=300, blank=True, help_text='Razão Social')
    company_cnpj = models.CharField(max_length=18, blank=True)
    company_street = models.CharField(max_length=300, blank=True)
    company_number = models.CharField(max_length=20, blank=True)
    company_complement = models.CharField(max_length=100, blank=True)
    company_neighborhood = models.CharField(max_length=100, blank=True, help_text='Bairro')
    company_city = models.CharField(max_length=100, blank=True)
    company_state = models.CharField(max_length=2, blank=True)
    company_cep = models.CharField(max_length=9, blank=True)

    # ── Representante Legal ───────────────────────────────────────────────────
    rep_full_name = models.CharField(max_length=300, blank=True)
    rep_marital_status = models.CharField(
        max_length=20, choices=MARITAL_STATUS_CHOICES, blank=True,
    )
    rep_profession = models.CharField(max_length=200, blank=True)
    rep_cpf = models.CharField(max_length=14, blank=True)
    rep_street = models.CharField(max_length=300, blank=True)
    rep_number = models.CharField(max_length=20, blank=True)
    rep_complement = models.CharField(max_length=100, blank=True)
    rep_neighborhood = models.CharField(max_length=100, blank=True, help_text='Bairro')
    rep_city = models.CharField(max_length=100, blank=True)
    rep_state = models.CharField(max_length=2, blank=True)
    rep_cep = models.CharField(max_length=9, blank=True)

    # ── Setor Financeiro ───────────────────────────────────────────────────
    finance_contact_name = models.CharField(max_length=300, blank=True, help_text='Nome do contato financeiro')
    finance_contact_phone = models.CharField(max_length=20, blank=True)
    finance_contact_email = models.EmailField(blank=True)

    # ── Rastreamento ─────────────────────────────────────────────────────────
    submitted_at = models.DateTimeField(null=True, blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.CharField(max_length=500, blank=True)

    # ── Auditoria ────────────────────────────────────────────────────────────
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name='created_onboardings',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'client_onboardings'
        ordering = ['-created_at']

    def __str__(self):
        return f"Onboarding — {self.prospect.company_name} ({self.get_status_display()})"


class PartnerCommission(models.Model):
    """Comissão do parceiro por lead fechado."""

    STATUS_CHOICES = [
        ('pending', 'Pendente'),
        ('paid', 'Pago'),
    ]

    # Tabela de faixas de comissão (max exclusivo — usa < para comparar)
    COMMISSION_TIERS = [
        # (min_value, max_exclusive, pct, min_commission, max_commission)
        (10_000, 25_001, 10, 1_000, 2_500),
        (25_001, 50_001, 8, 2_000, 4_000),
        (50_001, 100_001, 6, 3_000, 6_000),
        (100_001, 200_001, 5, 5_000, 10_000),
        (200_001, None, 4, 8_000, 12_000),
    ]

    partner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        related_name='commissions',
    )
    prospect = models.OneToOneField(
        Prospect, on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='partner_commission',
    )
    project_value = models.DecimalField(max_digits=12, decimal_places=2)
    commission_pct = models.DecimalField(max_digits=5, decimal_places=2)
    commission_value = models.DecimalField(max_digits=12, decimal_places=2)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='pending')
    paid_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'partner_commissions'
        ordering = ['-created_at']

    def __str__(self):
        return f"Comissão {self.partner.full_name} — {self.prospect.company_name} — R${self.commission_value}"

    @classmethod
    def calculate(cls, project_value: float) -> dict:
        """Calcula comissão pela tabela de faixas."""
        from decimal import Decimal, ROUND_HALF_UP
        value = float(project_value)
        for min_val, max_val, pct, min_comm, max_comm in cls.COMMISSION_TIERS:
            if value >= min_val and (max_val is None or value < max_val):
                raw = value * pct / 100
                clamped = max(min_comm, min(raw, max_comm))
                return {
                    'pct': Decimal(str(pct)),
                    'value': Decimal(str(clamped)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP),
                }
        return {'pct': Decimal('0'), 'value': Decimal('0')}


# ─────────────────────────────────────────────────────────────────────────────
# Catálogo de Serviços + Plano de Pagamento (Proposal / Contract)
# ─────────────────────────────────────────────────────────────────────────────

SERVICE_RECURRENCE_CHOICES = [
    ('one_time', 'Pagamento Único'),
    ('monthly', 'Mensal'),
]

PAYMENT_PLAN_TYPE_CHOICES = [
    ('one_time', 'Pagamento Único'),
    ('recurring_only', 'Apenas Mensal'),
    ('setup_plus_recurring', 'Setup + Mensal'),
]

ONE_TIME_METHOD_CHOICES = [
    ('pix', 'PIX (à vista)'),
    ('credit_card', 'Cartão Parcelado'),
    ('boleto', 'Boleto Parcelado'),
]

RECURRING_METHOD_CHOICES = [
    ('pix', 'PIX'),
    ('credit_card', 'Cartão de Crédito'),
    ('boleto', 'Boleto'),
    ('transfer', 'Transferência'),
]


class Service(models.Model):
    """Catálogo de serviços que podem ser incluídos em propostas e contratos."""
    code = models.SlugField(max_length=50, unique=True, help_text='Código único (ex: software_dev)')
    name = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    default_recurrence = models.CharField(
        max_length=20, choices=SERVICE_RECURRENCE_CHOICES, default='one_time',
    )
    is_active = models.BooleanField(default=True)
    display_order = models.IntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'services'
        ordering = ['display_order', 'name']

    def __str__(self):
        return self.name


class ProposalService(models.Model):
    """Serviços incluídos em uma proposta (apenas escopo — valor é global na proposta)."""
    proposal = models.ForeignKey(
        Proposal, on_delete=models.CASCADE, related_name='service_items',
    )
    service = models.ForeignKey(
        Service, on_delete=models.PROTECT, related_name='proposal_items',
    )
    notes = models.CharField(max_length=500, blank=True)
    display_order = models.IntegerField(default=0)

    class Meta:
        db_table = 'proposal_services'
        ordering = ['display_order', 'id']
        constraints = [
            models.UniqueConstraint(
                fields=['proposal', 'service'], name='unique_proposal_service',
            ),
        ]

    def __str__(self):
        return f"{self.proposal.number} — {self.service.name}"


class ProposalPaymentPlan(models.Model):
    """Plano de pagamento de uma proposta."""
    proposal = models.OneToOneField(
        Proposal, on_delete=models.CASCADE, related_name='payment_plan',
    )
    plan_type = models.CharField(
        max_length=30, choices=PAYMENT_PLAN_TYPE_CHOICES, default='one_time',
    )

    # Bloco "one-time" (usado em one_time e setup_plus_recurring)
    one_time_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    one_time_method = models.CharField(
        max_length=20, choices=ONE_TIME_METHOD_CHOICES, blank=True,
    )
    one_time_installments = models.IntegerField(default=1)
    one_time_first_due = models.DateField(null=True, blank=True)
    one_time_notes = models.TextField(blank=True)

    # Bloco "recurring" (usado em recurring_only e setup_plus_recurring)
    recurring_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    recurring_method = models.CharField(
        max_length=20, choices=RECURRING_METHOD_CHOICES, blank=True,
    )
    recurring_day_of_month = models.IntegerField(null=True, blank=True)
    recurring_duration_months = models.IntegerField(null=True, blank=True)
    recurring_first_due = models.DateField(null=True, blank=True)
    recurring_notes = models.TextField(blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'proposal_payment_plans'

    def __str__(self):
        return f"Pagamento — {self.proposal.number} ({self.get_plan_type_display()})"


class ContractService(models.Model):
    """Serviços incluídos em um contrato (cópia inicial da proposta, editável)."""
    contract = models.ForeignKey(
        Contract, on_delete=models.CASCADE, related_name='service_items',
    )
    service = models.ForeignKey(
        Service, on_delete=models.PROTECT, related_name='contract_items',
    )
    notes = models.CharField(max_length=500, blank=True)
    display_order = models.IntegerField(default=0)

    class Meta:
        db_table = 'contract_services'
        ordering = ['display_order', 'id']
        constraints = [
            models.UniqueConstraint(
                fields=['contract', 'service'], name='unique_contract_service',
            ),
        ]

    def __str__(self):
        return f"{self.contract.number} — {self.service.name}"


class ContractPaymentPlan(models.Model):
    """Plano de pagamento de um contrato (cópia inicial da proposta, editável)."""
    contract = models.OneToOneField(
        Contract, on_delete=models.CASCADE, related_name='payment_plan',
    )
    plan_type = models.CharField(
        max_length=30, choices=PAYMENT_PLAN_TYPE_CHOICES, default='one_time',
    )

    one_time_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    one_time_method = models.CharField(
        max_length=20, choices=ONE_TIME_METHOD_CHOICES, blank=True,
    )
    one_time_installments = models.IntegerField(default=1)
    one_time_first_due = models.DateField(null=True, blank=True)
    one_time_notes = models.TextField(blank=True)

    recurring_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    recurring_method = models.CharField(
        max_length=20, choices=RECURRING_METHOD_CHOICES, blank=True,
    )
    recurring_day_of_month = models.IntegerField(null=True, blank=True)
    recurring_duration_months = models.IntegerField(null=True, blank=True)
    recurring_first_due = models.DateField(null=True, blank=True)
    recurring_notes = models.TextField(blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'contract_payment_plans'

    def __str__(self):
        return f"Pagamento — {self.contract.number} ({self.get_plan_type_display()})"


# ─── Prospecção Outbound — Fase 2 (Automação, Cadência e Governança) ─────────


class OutboundAutomationConfig(models.Model):
    """Configuração singleton da automação outbound (Fase 2).

    Todos os interruptores (global e por canal) começam DESLIGADOS por padrão
    para evitar disparos acidentais em produção.
    """
    PROVIDER_CHOICES = [
        ('simulated', 'Simulado (local / testes)'),
        ('twilio_vapi', 'Twilio + Vapi (Voz IA)'),
        ('twilio_retell', 'Twilio + Retell (Voz IA)'),
        ('meta_cloud_api', 'Meta WhatsApp Cloud API (Coexistência)'),
        ('smartlead', 'Smartlead (E-mail Frio)'),
        ('instantly', 'Instantly (E-mail Frio)'),
    ]

    # Interruptores de segurança — SEMPRE desligados por padrão
    global_enabled = models.BooleanField(default=False)
    voice_enabled = models.BooleanField(default=False)
    whatsapp_enabled = models.BooleanField(default=False)
    email_enabled = models.BooleanField(default=False)

    # Compliance: padrão é WhatsApp automático apenas para quem autorizou
    whatsapp_require_opt_in = models.BooleanField(default=True)

    # Tetos diários por canal
    daily_cap_voice = models.PositiveIntegerField(default=120)
    daily_cap_whatsapp = models.PositiveIntegerField(default=15)
    daily_cap_email = models.PositiveIntegerField(default=200)

    # Janela de horário de envio
    window_start_hour = models.PositiveSmallIntegerField(default=9)
    window_end_hour = models.PositiveSmallIntegerField(default=18)
    window_timezone = models.CharField(max_length=64, default='America/Sao_Paulo')
    allow_weekends = models.BooleanField(default=False)

    # Provedores selecionados (padrão: simulated)
    voice_provider = models.CharField(max_length=30, choices=PROVIDER_CHOICES, default='simulated')
    whatsapp_provider = models.CharField(max_length=30, choices=PROVIDER_CHOICES, default='simulated')
    email_provider = models.CharField(max_length=30, choices=PROVIDER_CHOICES, default='simulated')

    # Identidade e roteiro configurável da IA (nunca se passa pelo John)
    ai_assistant_name = models.CharField(
        max_length=120, default='Assistente Virtual da Inova',
    )
    whatsapp_script_config = models.JSONField(default=dict, blank=True)

    # Modelo de linguagem nas respostas do WhatsApp (ADR-007). Desligado por padrão;
    # mesmo ligado, só vale com provedor/modelo/chave nas variáveis de ambiente.
    ai_llm_enabled = models.BooleanField(default=False)

    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='outbound_config_updates',
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'outbound_automation_config'
        verbose_name = 'Configuração Outbound Fase 2'

    def __str__(self):
        return f"OutboundConfig(global={self.global_enabled})"


class OutboundCadence(models.Model):
    """Máquina de estados da cadência outbound por prospect (1-to-1)."""

    STATE_CHOICES = [
        ('idle', 'Aguardando'),
        ('queued', 'Na Fila'),
        ('voice_active', 'Voz Ativa'),
        ('whatsapp_active', 'WhatsApp Ativo'),
        ('email_active', 'E-mail Ativo'),
        ('pre_qualified', 'Pré-qualificado'),
        ('meeting_offered', 'Horários Oferecidos'),
        ('meeting_scheduled', 'Reunião Agendada'),
        ('meeting_confirmed', 'Reunião Confirmada'),
        ('no_show_recovery', 'Recuperação No-Show'),
        ('handoff_human', 'Aguardando Humano'),
        ('completed', 'Concluída'),
        ('stopped_opt_out', 'Parada (Opt-out)'),
        ('failed', 'Falha Operacional'),
    ]

    EXCLUSIVE_CHANNEL_CHOICES = [
        ('', 'Não alocado'),
        ('voice', 'Ligação (Voz)'),
        ('whatsapp_api', 'WhatsApp API (Abordagem Direta)'),
    ]

    OPT_IN_CHANNEL_CHOICES = [
        ('', 'Sem autorização'),
        ('voice_call', 'Ligação Telefônica'),
        ('landing_page', 'Página de Captura'),
        ('whatsapp_inbound', 'Contato Espontâneo no WhatsApp'),
        ('manual_crm', 'Registro Manual no CRM'),
    ]

    EMAIL_STOP_REASON_CHOICES = [
        ('', 'Ativa'),
        ('replied', 'Lead respondeu'),
        ('landing_signup', 'Cadastro na página'),
        ('scheduled', 'Reunião agendada'),
        ('opt_out', 'Pedido de descadastro'),
        ('bounced', 'E-mail inválido/bounce'),
        ('completed', 'Sequência concluída'),
    ]

    prospect = models.OneToOneField(
        Prospect, on_delete=models.CASCADE, related_name='outbound_cadence',
    )
    state = models.CharField(max_length=30, choices=STATE_CHOICES, default='idle', db_index=True)

    # Regra de exclusividade: ligação x abordagem fria pela API do WhatsApp
    exclusive_channel = models.CharField(
        max_length=20, choices=EXCLUSIVE_CHANNEL_CHOICES, blank=True, default='', db_index=True,
    )

    # Consentimento explícito para WhatsApp (LGPD / Política Meta)
    whatsapp_opt_in_granted = models.BooleanField(default=False, db_index=True)
    whatsapp_opt_in_channel = models.CharField(
        max_length=30, choices=OPT_IN_CHANNEL_CHOICES, blank=True, default='',
    )
    whatsapp_opt_in_at = models.DateTimeField(null=True, blank=True)
    whatsapp_opt_in_proof = models.TextField(blank=True, default='')

    # Controle de ligações (Voz)
    voice_attempts = models.PositiveSmallIntegerField(default=0)
    last_voice_outcome = models.CharField(max_length=40, blank=True, default='')

    # Qualificação IA no WhatsApp
    ai_stage = models.PositiveSmallIntegerField(default=0)
    # Turnos recentes da conversa (texto com dados pessoais mascarados) e marcadores
    # como "já se identificou como assistente virtual". Limitado a N turnos.
    ai_context = models.JSONField(default=dict, blank=True)
    # Última mensagem recebida do lead pelo webhook: abre a janela de 24h da Meta.
    whatsapp_last_inbound_at = models.DateTimeField(null=True, blank=True)

    # Agendamento e anti no-show
    offered_slots = models.JSONField(default=list, blank=True)
    reminder_d1_sent_at = models.DateTimeField(null=True, blank=True)
    reminder_d0_sent_at = models.DateTimeField(null=True, blank=True)

    # Sequência de e-mail 0/1/4/8
    email_step = models.PositiveSmallIntegerField(default=0)
    email_next_send_at = models.DateTimeField(null=True, blank=True, db_index=True)
    email_stopped_reason = models.CharField(
        max_length=30, choices=EMAIL_STOP_REASON_CHOICES, blank=True, default='',
    )
    # Tentativas seguidas do passo atual (retentativa segura com espera crescente).
    email_attempts = models.PositiveSmallIntegerField(default=0)
    # Provedor de campanha (Smartlead): a sequência roda lá; o ERP inscreve e
    # propaga paradas (resposta no WhatsApp, agendamento, descadastro).
    email_provider_ref = models.CharField(max_length=120, blank=True, default='')
    email_enrolled_at = models.DateTimeField(null=True, blank=True)
    email_provider_stop_synced_at = models.DateTimeField(null=True, blank=True)

    # Handoff humano e visibilidade operacional de falhas
    handoff_reason = models.CharField(max_length=255, blank=True, default='')
    handoff_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True, default='')
    last_error_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'outbound_cadences'
        indexes = [
            models.Index(fields=['state', 'updated_at'], name='outbound_cad_state_upd_idx'),
        ]

    def __str__(self):
        return f"Cadence(prospect={self.prospect_id}, state={self.state})"


class OutboundInteractionLog(models.Model):
    """Registro auditável de interações, tentativas e falhas da cadência outbound."""

    CHANNEL_CHOICES = [
        ('voice', 'Voz / Ligação'),
        ('whatsapp', 'WhatsApp'),
        ('email', 'E-mail'),
        ('meeting', 'Agenda / Reunião'),
        ('system', 'Sistema'),
    ]

    DIRECTION_CHOICES = [
        ('outbound', 'Saída'),
        ('inbound', 'Entrada'),
        ('system', 'Sistema'),
    ]

    STATUS_CHOICES = [
        ('queued', 'Na Fila'),
        ('sent', 'Enviado'),
        ('delivered', 'Entregue'),
        ('answered', 'Atendida'),
        ('no_answer', 'Não Atendida'),
        ('voicemail', 'Caixa Postal'),
        ('busy', 'Ocupado'),
        ('replied', 'Respondido'),
        ('blocked', 'Bloqueado por Regra'),
        ('failed', 'Falha'),
        ('read', 'Lida'),
        # O provedor pode ter recebido (tempo esgotado depois do envio): não reenviar.
        ('uncertain', 'Resultado incerto'),
    ]

    prospect = models.ForeignKey(
        Prospect, on_delete=models.CASCADE, related_name='outbound_interactions',
    )
    channel = models.CharField(max_length=20, choices=CHANNEL_CHOICES, db_index=True)
    direction = models.CharField(max_length=15, choices=DIRECTION_CHOICES, default='outbound')
    provider = models.CharField(max_length=40, blank=True, default='simulated')
    external_id = models.CharField(max_length=120, blank=True, default='', db_index=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='sent', db_index=True)
    outcome = models.CharField(max_length=60, blank=True, default='')
    duration_seconds = models.PositiveIntegerField(default=0)
    payload_summary = models.JSONField(default=dict, blank=True)
    error_message = models.TextField(blank=True, default='')
    # Classificação da falha (timeout, network, auth, rate_limited...) para o painel.
    error_kind = models.CharField(max_length=40, blank=True, default='')
    # Retentativa segura (ADR-009): número da tentativa e quando repetir.
    attempt = models.PositiveSmallIntegerField(default=1)
    next_retry_at = models.DateTimeField(null=True, blank=True, db_index=True)
    # Chave lógica da ação (ex.: lembrete D-1 de uma reunião): evita envio duplicado.
    dedupe_key = models.CharField(max_length=120, blank=True, default='', db_index=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='outbound_interactions_created',
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        db_table = 'outbound_interaction_logs'
        ordering = ['-created_at', '-id']
        indexes = [
            models.Index(fields=['channel', 'direction', 'created_at'], name='outbound_log_ch_dir_dt_idx'),
            models.Index(fields=['status', 'created_at'], name='outbound_log_status_dt_idx'),
        ]

    def __str__(self):
        return f"Interaction({self.channel}/{self.direction}/{self.status} prospect={self.prospect_id})"


class OutboundWebhookReceipt(models.Model):
    """Recibo de evento de webhook: (provedor, id do evento) único = processa no máximo uma vez.

    A Meta reenvia por até 7 dias e pode duplicar; Retell e Smartlead também reenviam.
    O recibo é gravado ANTES de processar; se o processamento falhar, fica 'failed'
    e visível no painel, sem reprocessar (nunca responder duas vezes ao lead).
    """

    PROVIDER_CHOICES = [
        ('meta_whatsapp', 'WhatsApp (Meta)'),
        ('retell', 'Retell (voz)'),
        ('smartlead', 'Smartlead (e-mail)'),
    ]
    STATUS_CHOICES = [
        ('processing', 'Processando'),
        ('processed', 'Processado'),
        ('ignored', 'Ignorado'),
        ('failed', 'Falhou'),
    ]

    provider = models.CharField(max_length=30, choices=PROVIDER_CHOICES)
    event_id = models.CharField(max_length=200)
    event_type = models.CharField(max_length=60, blank=True, default='')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='processing', db_index=True)
    prospect = models.ForeignKey(
        Prospect, on_delete=models.SET_NULL, null=True, blank=True, related_name='outbound_webhook_receipts',
    )
    error_message = models.TextField(blank=True, default='')
    received_at = models.DateTimeField(auto_now_add=True, db_index=True)
    processed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'outbound_webhook_receipts'
        ordering = ['-received_at', '-id']
        constraints = [
            models.UniqueConstraint(fields=['provider', 'event_id'], name='outbound_webhook_receipt_uniq'),
        ]

    def __str__(self):
        return f"WebhookReceipt({self.provider}:{self.event_id} {self.status})"


class OutboundLLMUsageDay(models.Model):
    """Uso diário do modelo de linguagem (dia no fuso da operação) para os tetos de custo.

    `reserved_tokens` conta chamadas em andamento, para dois processos não estourarem
    o teto ao mesmo tempo (reserva com select_for_update).
    """

    day = models.DateField(unique=True)
    calls = models.PositiveIntegerField(default=0)
    input_tokens = models.PositiveBigIntegerField(default=0)
    output_tokens = models.PositiveBigIntegerField(default=0)
    reserved_tokens = models.PositiveBigIntegerField(default=0)
    failures = models.PositiveIntegerField(default=0)
    budget_blocks = models.PositiveIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'outbound_llm_usage_days'
        ordering = ['-day']

    def __str__(self):
        return f"LLMUsage({self.day}: {self.calls} chamadas)"
