# Arquitetura de Implementação · Proposta Planejado × Realizado — Parte 1 (Comercial) · v2

> **Data:** 2026-07-04 (v2 — incorpora TODOS os achados da revisão de arquitetura) · **Spec base:** `docs/superpowers/specs/2026-07-04-proposta-planejado-realizado-design.md`
> **Branch:** `feat/proposta-planejado-realizado` · ERP em PRODUÇÃO → migrations **só aditivas**, retrocompat obrigatória.
> **Gates:** backend `bash .superpowers/backend-test.sh pytest sales/ finance/ -q` · frontend `npx tsc --noEmit`.

## 0. Correções vs. v1 (achados da revisão — todos endereçados)

| # | Achado | Correção nesta versão |
|---|---|---|
| R1 | **[crítico]** A "trava pós-approve" era premissa FALSA: `ProposalViewSet` é `ModelViewSet` puro; PATCH em proposta `approved` retorna 200, reescreve `total_value` via `_enforce_commercial_total` e até regride `status` | Trava vira **entrega explícita do B2** (§2.7): lock de escrita em `approved/converted` no `update/partial_update` da view + guard de transição de `status` no serializer. Removida toda menção a "já existe" |
| R2 | **[crítico]** Bypass do piso DENTRO do approve: guard validava só `closed_value`, mas `payment_plan.one_time_amount` divergente (menor) determinava o `total_value` final via `_enforce_commercial_total`; variante `plan_type='recurring_only'` zerava `total_value` | Reconciliação obrigatória (§2.3-b): `one_time_amount` presente e ≠ `closed_value` → **400**; ausente → forçado `= closed_value`. `plan_type='recurring_only'` no payload de fechamento → **400**. Invariante pós-aplicação: `total_value == one_time_amount == closed_value` (testado) |
| R3 | **[crítico]** `PATCH {"status": "approved"}` direto contornava o piso (D4) e o S7B.3 (self-approval) inteiros | Guard no serializer (§3.2-c): transição para `approved`/`converted` via PATCH/PUT → **400** para qualquer role ("use a action"). Só as actions mudam para esses status |
| R4 | **[importante]** `table_value`/`discount_margin_pct` graváveis por operator em qualquer status, sem NENHUM `log_audit` de update em Proposal — operator podia setar margem 100 (piso 0) e aprovar qualquer valor | Congelamento por status+role (§3.2-d): mudar tabela/margem com `status != 'draft'` exige manager/admin (**400** p/ operator); TODA mudança emite `log_audit('proposal_margin_changed')` com old/new. Pós-fechamento, R1 trava tudo. Risco residual documentado (§2.8) |
| R5 | **[importante]** F4 pré-cadastro é consumidor ATIVO do plano e divide `one_time_amount` em N parcelas IGUAIS — modo novo `entrada_parcelas` (57k = 20k + 4×9.250) geraria 4×14.250 reais com flag `on`; `metade_entrega` split≠50 idem | Regra transitória explícita no F4 (§2.9, entrega do B2): modos não representáveis (`metade_entrega`, `entrada_parcelas`, `cartao` com juros) → F4 **pula o bloco one-time**, loga + `log_audit('invoice_precadastro_skipped_new_mode')`; recorrência segue normal. Vale para `dry_run` e `on`. Geração correta pelos modos novos continua sendo da fase Financeiro |

---

## 1. Modelo de dados (nomes finais) + migration aditiva

### 1.1 `Proposal` (backend/sales/models.py, inserir após `commissions_generated_at`, ~L409)

| Campo final | Definição Django exata | Semântica |
|---|---|---|
| `table_value` | `models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)` | **Valor de tabela** (planejado): projeto no Único, SETUP no Setup+Mensal. `null` = legada/Só Mensal — desliga todo o fluxo novo |
| `discount_margin_pct` | `models.DecimalField(max_digits=5, decimal_places=2, default=0)` | Margem de desconto autorizada (%). Piso = `table_value × (1 − margem/100)` |
| `inclusions` | `models.JSONField(default=list, blank=True)` | Lista `[{"name": str, "status": "incluso"\|"cliente_paga"\|"nao_tem"}]` — mesmo padrão dos JSONFields `scope`/`deliverables` |
| `closed_value_at` | `models.DateTimeField(null=True, blank=True)` | Timestamp do registro do fechamento (setado só pela action `approve` com payload) |

**Choices module-level** (reuso serializer/validação):
```python
INCLUSION_STATUS_CHOICES = [('incluso', 'Incluso'), ('cliente_paga', 'Cliente paga'), ('nao_tem', 'Não tem')]
```

**Propriedades no model** (fonte única para serializer E para o guard do piso na view):
```python
@property
def floor_value(self):
    """Piso autorizado = table_value × (1 − discount_margin_pct/100). None sem tabela."""
    if self.table_value is None:
        return None
    return (self.table_value * (Decimal('1') - self.discount_margin_pct / Decimal('100'))).quantize(Decimal('0.01'))

@property
def closed_value(self):
    """Valor fechado p/ indicador: total_value (Único e Setup+Mensal — nos dois,
    _enforce_commercial_total garante total_value == one_time_amount).
    None quando recurring_only (sem componente one-time)."""
    plan = getattr(self, 'payment_plan', None)
    if plan is not None and plan.plan_type == 'recurring_only':
        return None
    return self.total_value

@property
def discount_pct(self):
    """% de desconto realizado = (1 − fechado/tabela) × 100. Negativo = fechou acima.
    None se: sem tabela (legada), tabela zero, sem fechamento registrado, ou Só Mensal."""
    if self.table_value in (None, 0) or self.closed_value_at is None:
        return None
    closed = self.closed_value
    if closed is None:
        return None
    return ((Decimal('1') - closed / self.table_value) * Decimal('100')).quantize(Decimal('0.01'))
```
> Decisão: `discount_pct` só existe **pós-fechamento** (`closed_value_at` setado). Antes disso a UI mostra tabela/margem/piso, não desconto.

### 1.2 `ProposalPaymentPlan` (models.py, inserir após `recurring_notes`, ~L860)

| Campo final | Definição Django exata | Semântica |
|---|---|---|
| `one_time_mode` | `models.CharField(max_length=20, choices=ONE_TIME_MODE_CHOICES, blank=True, default='')` | Modo de cobrança do Único/Setup. `''` = legado (comporta-se como hoje via `one_time_method`) |
| `one_time_entry_amount` | `models.DecimalField(max_digits=12, decimal_places=2, default=0)` | Entrada X quando `entrada_parcelas` (parcelas Y = (total−X)/`one_time_installments`) |
| `split_start_pct` | `models.DecimalField(max_digits=5, decimal_places=2, default=50)` | % no início quando `metade_entrega` |
| `final_on_delivery` | `models.BooleanField(default=False)` | Parcela final vence no gatilho da entrega (Financeiro/Operacional consomem; aqui só registra) |
| `card_interest_mode` | `models.CharField(max_length=5, choices=CARD_INTEREST_CHOICES, blank=True, default='')` | `sem` (taxa nossa) · `com` (repassa ao cliente) — só quando `cartao` |
| `card_fee_pct` | `models.DecimalField(max_digits=5, decimal_places=2, default=0)` | Taxa da operadora informada na proposta |

```python
ONE_TIME_MODE_CHOICES = [
    ('avista', 'À vista (PIX)'),
    ('metade_entrega', '50% início + 50% na entrega'),
    ('entrada_parcelas', 'Entrada + parcelas'),
    ('boleto', 'Boleto parcelado'),
    ('cartao', 'Cartão de crédito'),
]
CARD_INTEREST_CHOICES = [('sem', 'Sem juros (taxa nossa)'), ('com', 'Com juros (repassa ao cliente)')]
```
> `one_time_method` (pix/credit_card/boleto) **permanece intocado** e continua alimentando o F4. Coerência no create do frontend: `avista|metade_entrega|entrada_parcelas → method=pix`, `boleto → boleto`, `cartao → credit_card`. `final_on_delivery` é setado `True` automaticamente pelo serializer quando `one_time_mode == 'metade_entrega'`.

### 1.3 Migration `0038_proposal_planejado_realizado.py` (aditiva pura)

```python
# Generated for feat/proposta-planejado-realizado — Parte 1 (Comercial).
# ADITIVA: só AddField com null/blank/default seguros. Nenhuma coluna
# existente é alterada, renomeada ou removida. Reversa = drop das colunas novas.
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('sales', '0037_prospect_status_opt_out'),
    ]

    operations = [
        # --- Proposal: momento PLANEJADO + timestamp do REALIZADO ---
        migrations.AddField(
            model_name='proposal',
            name='table_value',
            field=models.DecimalField(blank=True, decimal_places=2, max_digits=12, null=True),
        ),
        migrations.AddField(
            model_name='proposal',
            name='discount_margin_pct',
            field=models.DecimalField(decimal_places=2, default=0, max_digits=5),
        ),
        migrations.AddField(
            model_name='proposal',
            name='inclusions',
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AddField(
            model_name='proposal',
            name='closed_value_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        # --- ProposalPaymentPlan: modos do pagamento Único (D5) ---
        migrations.AddField(
            model_name='proposalpaymentplan',
            name='one_time_mode',
            field=models.CharField(blank=True, choices=[('avista', 'À vista (PIX)'), ('metade_entrega', '50% início + 50% na entrega'), ('entrada_parcelas', 'Entrada + parcelas'), ('boleto', 'Boleto parcelado'), ('cartao', 'Cartão de crédito')], default='', max_length=20),
        ),
        migrations.AddField(
            model_name='proposalpaymentplan',
            name='one_time_entry_amount',
            field=models.DecimalField(decimal_places=2, default=0, max_digits=12),
        ),
        migrations.AddField(
            model_name='proposalpaymentplan',
            name='split_start_pct',
            field=models.DecimalField(decimal_places=2, default=50, max_digits=5),
        ),
        migrations.AddField(
            model_name='proposalpaymentplan',
            name='final_on_delivery',
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name='proposalpaymentplan',
            name='card_interest_mode',
            field=models.CharField(blank=True, choices=[('sem', 'Sem juros (taxa nossa)'), ('com', 'Com juros (repassa ao cliente)')], default='', max_length=5),
        ),
        migrations.AddField(
            model_name='proposalpaymentplan',
            name='card_fee_pct',
            field=models.DecimalField(decimal_places=2, default=0, max_digits=5),
        ),
    ]
```
> Gerar com `bash .superpowers/backend-test.sh python manage.py makemigrations sales` e conferir que bate com o acima. Verificar `makemigrations --check --dry-run` limpo depois.

---

## 2. Contrato do `approve` estendido + travas (backend/sales/views.py L1173–1231)

### 2.1 Payload (opcional — ausência total = comportamento de hoje, byte a byte)

```json
POST /api/v1/sales/proposals/{id}/approve/
{
  "closed_value": 38000,
  "payment_plan": {
    "plan_type": "one_time",
    "one_time_amount": 38000,
    "one_time_mode": "metade_entrega",
    "split_start_pct": 50,
    "one_time_method": "pix",
    "one_time_installments": 2,
    "one_time_first_due": "2026-07-25"
  }
}
```
- `closed_value`: obrigatório **se** `payment_plan` vier (âncora do fechamento). Decimal > 0.
- `payment_plan`: mesma estrutura do create (`ProposalPaymentPlanSerializer`), forma final.
- `closed_value` **sem** `payment_plan`: aplica só o valor sobre o plano existente ("fechou no mesmo formato, só mudou o preço").

### 2.2 Ordem de aplicação (posição exata no fluxo atual)

```python
@action(detail=True, methods=['post'])
def approve(self, request, pk=None):
    proposal = self.get_object()
    # [EXISTENTE] Guard 1 — S7B.3 self-approval (L1179-1186)  → 403
    # [EXISTENTE] Guard 2 — status ∈ (sent, draft, negotiation, viewed) (L1187) → 400
    # [NOVO] Guard 3 — valida payload de fechamento + piso (read-only, não muda estado):
    closing = self._validate_closing_payload(proposal, request)  # None sem payload

    with transaction.atomic():                      # [EXISTENTE] núcleo atômico (L1199)
        if closing is not None:
            self._apply_closing_payload(proposal, closing, request.user)  # [NOVO]
        proposal.status = 'approved'
        proposal.save(update_fields=[...])          # + total_value/closed_value_at se closing
        self._ensure_customer_for_proposal(proposal, request.user)  # [EXISTENTE] P0.1/H1

    self._generate_commissions(proposal, request.user)   # [EXISTENTE] — agora sobre o FECHADO ✓
    if proposal.prospect:
        log_crm_activity(...)                              # [EXISTENTE]
        self._on_proposal_approved(proposal, request.user) # [EXISTENTE] card → coleta_de_dados
    return Response(ProposalSerializer(proposal).data)
```

**Invariante central:** fechamento aplicado **dentro do atomic e ANTES de `_generate_commissions`** → comissão (10% closer + 5% SDR sobre `total_value`) sai sobre o valor **fechado** sem tocar em `_generate_commissions`. Idempotência preservada (`commissions_generated_at`). `_derive_project_type`/`_on_proposal_approved` leem o plan já atualizado.

### 2.3 `_validate_closing_payload(proposal, request)` — validações e guard do piso (D4)

**(a) Validações estruturais (400 para qualquer role):**

| Condição | Resposta |
|---|---|
| Sem payload (`closed_value` e `payment_plan` ausentes) | `None` → fluxo atual intacto |
| `payment_plan` presente sem `closed_value` | **400** `{"error": "closed_value é obrigatório ao informar a forma final."}` |
| `closed_value` ≤ 0, não numérico ou `InvalidOperation` | **400** `{"error": "closed_value inválido."}` |
| `payment_plan` inválido (`ProposalPaymentPlanSerializer(data=..., partial=True).is_valid()` falha) | **400** com erros do serializer |

**(b) Reconciliação obrigatória valor×plano (fecha o bypass R2):**

| Condição | Resposta |
|---|---|
| `payment_plan.one_time_amount` presente e `Decimal(one_time_amount) != Decimal(closed_value)` | **400** `{"error": "one_time_amount da forma final difere de closed_value — os dois devem ser iguais."}` |
| `payment_plan.one_time_amount` ausente | forçado `= closed_value` na aplicação |
| `payment_plan.plan_type == 'recurring_only'` no payload de fechamento | **400** `{"error": "Fechamento com closed_value não se aplica a Só Mensal — aprove sem payload."}` (só `one_time`/`setup_plus_recurring` aceitos; `one_time ↔ setup_plus_recurring` permitido — nos dois o invariante `total_value == one_time_amount` vale) |

**Invariante garantido (testado):** ao final da aplicação, `proposal.total_value == plan.one_time_amount == closed_value`. Não existe caminho no approve em que `total_value` divirja do valor validado contra o piso.

**(c) Guard do piso por role:**

| Condição | operator | manager / admin |
|---|---|---|
| `proposal.floor_value is None` (legada, sem tabela) | aplica sem checar piso | idem |
| `closed_value >= floor_value` | **200** aplica | **200** aplica |
| `closed_value < floor_value` | **403** `PermissionDenied('Valor abaixo do piso autorizado (R$ {floor}) — requer aprovação de um gestor.')` + `log_audit('proposal_close_below_floor_denied', ...)`. **Nada muda** (guard roda antes do atomic) | **200** aplica + `log_audit('proposal_closed_below_floor', resource_type='proposal', resource_id=..., old_value={'table_value','floor_value'}, new_value={'closed_value','discount_pct'})` |

- Comparações em `Decimal` (converter via `Decimal(str(...))`).
- Retorna dict normalizado `{'closed_value': Decimal, 'payment_plan_data': dict|None, 'below_floor': bool}` ou `None`.
- Roles via `request.user.role`; viewer nem chega (RBAC de escrita barra antes).

### 2.4 `_apply_closing_payload(proposal, closing, user)` — aplicação (dentro do atomic)

1. Se `payment_plan_data`: `defaults = validated`; **sempre** `defaults['one_time_amount'] = closing['closed_value']` (após a reconciliação de §2.3-b, é igual ou estava ausente); se `one_time_mode == 'metade_entrega'` → `defaults['final_on_delivery'] = True`; aplicar com `ProposalPaymentPlan.objects.update_or_create(proposal=proposal, defaults=defaults)`.
2. Sem `payment_plan_data`: `plan.one_time_amount = closed_value; plan.save()` no plano existente. Proposta legada sem plano → cria `ProposalPaymentPlan(plan_type='one_time', one_time_amount=closed_value)`. Plano existente `recurring_only` + `closed_value` sem forma → **400** na validação (§2.3-b se aplica ao plano efetivo, não só ao payload).
3. Recalcula total **reusando** a regra existente: `ProposalSerializer._enforce_commercial_total(tmp, {'plan_type': plan.plan_type, 'one_time_amount': plan.one_time_amount})` → `proposal.total_value = tmp['total_value']`. **Não duplicar a regra.**
4. `proposal.closed_value_at = timezone.now()`.
5. `log_audit('proposal_closed', ...)` com `old_value={'total_value': antigo, 'table_value': ...}` e `new_value={'closed_value', 'one_time_mode', 'below_floor'}` (rastro do caso Barter 57k→38k).
6. O `proposal.save()` do approve usa `update_fields=['status', 'total_value', 'closed_value_at', 'updated_at']` com closing (mantém `['status', 'updated_at']` sem closing).

### 2.5 Retrocompatibilidade (contratos que NÃO mudam)

- `POST /approve/` com body `{}` ou sem body → zero branch novo executa (N8N, `test_sales.py`, `test_v32_*` intactos).
- `total_value` continua o único campo lido por comissão/F4/pipeline/MRR — semanticamente vira "valor fechado/corrente", sem mudança de schema.
- Fechamento com payload só nos mesmos status aprováveis de hoje (`sent/draft/negotiation/viewed`).

### 2.6 Agregado `% desconto` no stats (D7, mínimo)

No endpoint de stats comercial existente do `ProposalViewSet`: `avg_discount_pct` = média de desconto das propostas com `closed_value_at` e `table_value` não-nulos no período. SQL puro: `Avg((1 - total_value/table_value) * 100)` filtrando `table_value__gt=0` e excluindo `payment_plan__plan_type='recurring_only'`. KPIs completos ficam para a fase Dashboard.

### 2.7 **[NOVO — R1/R3] Trava pós-fechamento + guard de transição de status**

Hoje NÃO existe nenhuma trava (verificado empiricamente: PATCH em `approved` retorna 200, reescreve `total_value` e regride `status`). Esta trava é **entrega do B2**, não premissa.

**(a) Lock de escrita na view** — `ProposalViewSet.update()` (cobre PUT e PATCH; `partial_update` delega para `update` no DRF):

```python
LOCKED_PROPOSAL_STATUSES = ('approved', 'converted')
# Campos comerciais congelados PÓS-FECHAMENTO para TODOS os roles (admin incluso):
COMMERCIAL_LOCKED_FIELDS = {
    'status', 'total_value', 'payment_plan', 'service_ids',
    'table_value', 'discount_margin_pct', 'inclusions',
    'hours_estimated', 'hourly_rate', 'billing_type',
    'prospect', 'customer',
}

def update(self, request, *args, **kwargs):
    proposal = self.get_object()
    if proposal.status in LOCKED_PROPOSAL_STATUSES:
        touched = COMMERCIAL_LOCKED_FIELDS & set(request.data.keys())
        if touched:
            return Response(
                {'error': f'Proposta fechada — campos comerciais travados: {sorted(touched)}. '
                          'Fechamento é registrado apenas pela action approve.'},
                status=status.HTTP_403_FORBIDDEN,
            )
        if getattr(request.user, 'role', None) not in ('manager', 'admin'):
            return Response(
                {'error': 'Proposta fechada — edição requer gestor.'},
                status=status.HTTP_403_FORBIDDEN,
            )
        # manager/admin editando campos NÃO-comerciais (notes, terms, assigned_to,
        # valid_until, title, description...) — permitido COM rastro:
        log_audit(request.user, 'proposal_locked_update', 'proposal',
                  resource_id=str(proposal.id),
                  details=f'Edição pós-fechamento nos campos: {sorted(request.data.keys())}')
    return super().update(request, *args, **kwargs)
```

Efeitos: (i) operator não reescreve o realizado após aprovar no piso (o ataque R1 morre com 403 + sem side-effects); (ii) `_enforce_commercial_total` nunca roda sobre proposta fechada porque `payment_plan`/`total_value` nem entram; (iii) regressão de `status` (approved→negotiation) bloqueada por `status ∈ COMMERCIAL_LOCKED_FIELDS`; (iv) correções operacionais legítimas (nota, arquivo, responsável) continuam possíveis para gestor, auditadas. Reversão de aprovação NÃO é caso de uso desta parte (se necessário um dia, será action explícita com regras próprias).

**(b) Guard de transição de status no serializer** (fecha R3 para propostas ainda não fechadas): em `ProposalSerializer.validate(attrs)`:

```python
if self.instance is not None and 'status' in attrs:
    new_status = attrs['status']
    if new_status != self.instance.status and new_status in ('approved', 'converted'):
        raise serializers.ValidationError({
            'status': 'Transição para approved/converted só pela action correspondente '
                      '(/approve/), que valida piso, self-approval e gera os efeitos.'
        })
```
→ `PATCH {"status": "approved"}` vira **400** para qualquer role (admin incluso — a action é o único caminho, senão comissão/Customer/card ficariam inconsistentes de qualquer forma). O frontend nunca envia `status` em PATCH (verificado: `ProposalFormModal.tsx` e `sales/page.tsx` não mandam `status`), e nenhum teste existente PATCHa status de proposta — mudança segura.

### 2.8 **[NOVO — R4] Governança de `table_value`/`discount_margin_pct`**

- **Create:** qualquer role de escrita pode setar (o closer cria a proposta planejada). A atividade `proposal_created` do `perform_create` passa a incluir tabela e margem na mensagem (`Proposta #N — R$ X · tabela R$ Y · margem Z%`) — trilha desde o nascimento.
- **Update:** ver §3.2-d — mudança com `status != 'draft'` exige manager/admin (400 para operator) e **toda** mudança emite `log_audit('proposal_margin_changed')` com old/new.
- **Pós-fechamento:** congelados para todos (§2.7-a).
- **Risco residual documentado:** operator pode criar proposta já com margem alta. Mitigações em camadas: S7B.3 impede que ele mesmo aprove a própria proposta (fechamento abaixo do piso exigiria um segundo operator + margem manipulada, ambos com trilha); audit de criação + `proposal_margin_changed`; e o badge de desconto/stats expõe o padrão ao gestor. Aprovação prévia formal de margem (workflow de alçada) fica fora da Parte 1.

### 2.9 **[NOVO — R5] Regra transitória do F4 (pré-cadastro) para os modos novos**

`_build_precadastro_entries` (backend/finance/services.py L72-137) divide `one_time_amount` em N parcelas **iguais** — correto para `''` (legado), `avista` (1×), `boleto`/`cartao sem juros` (N× iguais). **Incorreto** para os modos novos com parcelas desiguais/gatilho. Regra transitória (entra no B2, arquivo `backend/finance/services.py`):

```python
# Modos cujo parcelamento NÃO é representável pelo split igualitário atual.
# A fase Financeiro implementará a geração correta (entrada+parcelas,
# split configurável, parcela final no gatilho da entrega, juros de cartão).
PRECADASTRO_UNSUPPORTED_MODES = ('metade_entrega', 'entrada_parcelas')

def _one_time_representable(plan) -> bool:
    mode = getattr(plan, 'one_time_mode', '') or ''
    if mode in PRECADASTRO_UNSUPPORTED_MODES:
        return False
    if mode == 'cartao' and getattr(plan, 'card_interest_mode', '') == 'com':
        return False  # valor com juros repassado difere do nominal
    return True
```

Em `_build_precadastro_entries`: `has_one_time = has_one_time and _one_time_representable(plan)`. No caller (`precadastrar_invoice_da_proposta`), quando o bloco one-time for pulado por modo não suportado: `logger.warning(...)` + `log_audit(None, 'invoice_precadastro_skipped_new_mode', 'invoice', details=f'one_time_mode={mode} não representável — parcelas do único NÃO pré-cadastradas (criar manualmente até a fase Financeiro). prospect={id}')`. O bloco recorrente segue gerando normalmente.

- Vale para `dry_run` **e** `on` — não dependemos do estado da flag `AUTOMATION_FIN_PRECADASTRO` em prod (hoje default `dry_run`, mas a regra protege mesmo se ligarem).
- `metade_entrega` é pulado mesmo com split=50: a parcela final tem vencimento no **gatilho da entrega** (data desconhecida), não em `first_due + 1 mês`.
- Testes novos em `backend/finance/tests/test_f4_proposta_modos_novos.py` (não editar `test_f4_financeiro.py`).

---

## 3. Serializers (backend/sales/serializers.py)

### 3.1 `ProposalPaymentPlanSerializer` (L340–349)

Adicionar aos `fields`:
```python
"one_time_mode", "one_time_entry_amount", "split_start_pct",
"final_on_delivery", "card_interest_mode", "card_fee_pct",
```
Validação leve em `validate()`: `entrada_parcelas` com `one_time_entry_amount >= one_time_amount` → erro "Entrada deve ser menor que o total"; `split_start_pct` fora de (0, 100] → erro. (`ContractPaymentPlanSerializer` NÃO muda — fase Financeiro.)

### 3.2 `ProposalSerializer` (L419–598)

**(a) Fields novos no `Meta.fields`** (após `"total_value"`):
```python
"table_value", "discount_margin_pct", "inclusions",
"closed_value_at", "floor_value", "discount_pct",
```

**Declarações:**
```python
floor_value = serializers.DecimalField(max_digits=12, decimal_places=2, read_only=True)   # property do model
discount_pct = serializers.DecimalField(max_digits=6, decimal_places=2, read_only=True)   # property do model
```

**(b) `read_only_fields`** (L517) ganha: `"closed_value_at", "floor_value", "discount_pct"` (`closed_value_at` só é escrito pela action `approve`).

**(c) Guard de transição de `status`** em `validate(attrs)` — conforme §2.7-b (400 para PATCH→approved/converted). `status` continua gravável para os demais valores (ex.: negotiation), preservando comportamento atual; o lock da view (§2.7-a) cobre o pós-fechamento.

**(d) Congelamento de tabela/margem** em `validate(attrs)` + audit no `update()` — conforme §2.8:
```python
# validate(): update mudando table_value/discount_margin_pct fora do draft → só gestor
if self.instance is not None:
    role = getattr(self.context['request'].user, 'role', None)
    for f in ('table_value', 'discount_margin_pct'):
        if f in attrs and attrs[f] != getattr(self.instance, f):
            if self.instance.status != 'draft' and role not in ('manager', 'admin'):
                raise serializers.ValidationError({
                    f: 'Após o envio, valor de tabela e margem só podem ser alterados por um gestor.'
                })
```
No `update()`, antes do `super().update(...)`: se `table_value` ou `discount_margin_pct` mudarem → `log_audit(user, 'proposal_margin_changed', 'proposal', resource_id=..., old_value={...}, new_value={...})` (user via `self.context['request'].user`). É o **primeiro** audit de update em Proposal — não existe hoje (verificado), então nada a reusar.

**(e) Validações novas em `validate(attrs)`:**
- `discount_margin_pct` ∈ [0, 100].
- `inclusions`: lista de dicts com `name` (str não-vazia, max 120 chars) e `status` ∈ `{incluso, cliente_paga, nao_tem}`; item inválido → 400.
- `table_value` quando presente: > 0.

**(f) `_enforce_commercial_total` (L531–548): corpo NÃO muda.** Continua a única fonte de `total_value = one_time_amount | 0`, reusada em: create/update (como hoje — que pós-fechamento nunca mais roda, pois §2.7-a barra `payment_plan`/`total_value` antes) e `_apply_closing_payload` (§2.4 item 3).

**(g) Create/update (L573–598):** create não muda; update ganha só o hook de audit do item (d). Campos novos da Proposal fluem por `super().create/update`; os do plano pelo `update_or_create` existente.

---

## 4. Frontend (frontend/app/(dashboard)/crm/)

### 4.1 Árvore de componentes

```
crm/
├── ProposalFormModal.tsx      [REESTRUTURADO — Planejado, protótipo v6]
│   ├── Título → Serviços (existente)
│   ├── <InclusionsBlock>       (D6 — inline no arquivo, lista padrão + custom)
│   ├── <PaymentTypeSelector>   (D1 — 3 cards: Único / Setup+Mensal / Só Mensal,
│   │                            NADA pré-selecionado; campos fechados até escolher)
│   ├── <OneTimeValueBlock>     (D2 — Valor de tabela + Margem % + piso calculado ao vivo)
│   ├── <OneTimeModeBlock>      (D5 — modos avista/metade_entrega/entrada_parcelas/boleto/cartao
│   │                            + campos condicionais split_start_pct / entry_amount / card_*)
│   ├── <RecurringBlock>        (existente: mensalidade/dia/duração — Setup+Mensal e Só Mensal)
│   └── PaymentSummary          (existente, estendido com piso e modo)
├── FecharNegocioModal.tsx     [NOVO — Realizado, D3: tela mínima]
│   ├── Tabela (travada, readonly) + piso
│   ├── Valor fechado (input) → nota dentro/abaixo do piso ao vivo
│   ├── Forma final (herda payment_plan planejado, editável — reusa os blocos de modo;
│   │    SEM opção Só Mensal; one_time_amount espelha closed_value, não editável à parte)
│   └── Confirmar → POST approve com payload
├── PropostasTab.tsx           [MODIFICADO]
│   ├── ação inline "Aprovar" (L350-376) → abre FecharNegocioModal
│   ├── drawer: botão "Aprovar Proposta" (L658-663) → "Fechar Negócio" → FecharNegocioModal
│   ├── botão "Editar": desabilitado quando status approved/converted (espelha a trava §2.7)
│   └── Badge % desconto (lista L341-347 + drawer L479-486, só approved e discount_pct != null)
└── FunilTab.tsx               [MODIFICADO mínimo]
    └── ação de aprovar do card/drawer → FecharNegocioModal (mesmo componente)
```

### 4.2 Regras de UI por forma (D1/D2)

| Forma | Bloco de valor | Desconto |
|---|---|---|
| Único (`one_time`) | Valor de tabela + Margem % → piso exibido; SEM campo "Valor Comercial" solto | sobre o projeto |
| Setup+Mensal (`setup_plus_recurring`) | Tabela+Margem **do SETUP** + bloco mensalidade separado | só sobre o SETUP |
| Só Mensal (`recurring_only`) | apenas mensalidade/dia/duração | **sem** bloco tabela/margem |

No create, `payment_plan.one_time_amount` é enviado igual ao `table_value` (planejado abre valendo tabela; o fechado só muda no FecharNegocio). `total_value` deixa de ser enviado pelo front — o backend calcula (`_enforce_commercial_total`).

No **FecharNegocioModal**, `payment_plan.one_time_amount` é sempre espelhado do input `closed_value` (o backend rejeita divergência com 400 — §2.3-b); `plan_type` só oferece Único/Setup+Mensal (recurring_only é 400 no fechamento).

### 4.3 Contratos de payload (TypeScript)

```typescript
// Extensões nos tipos existentes
interface Proposal {
  // ...existentes
  table_value: string | null;
  discount_margin_pct: string;          // Decimal serializado
  inclusions: InclusionItem[];
  closed_value_at: string | null;       // read-only
  floor_value: string | null;           // read-only, derivado
  discount_pct: string | null;          // read-only, derivado (null pré-fechamento)
}
interface InclusionItem { name: string; status: 'incluso' | 'cliente_paga' | 'nao_tem'; }

interface PaymentPlanData {
  // ...existentes (plan_type, one_time_amount, one_time_method, one_time_installments, ...)
  one_time_mode?: '' | 'avista' | 'metade_entrega' | 'entrada_parcelas' | 'boleto' | 'cartao';
  one_time_entry_amount?: string;
  split_start_pct?: string;
  final_on_delivery?: boolean;
  card_interest_mode?: '' | 'sem' | 'com';
  card_fee_pct?: string;
}
```

**POST/PATCH `/sales/proposals/`** (ProposalFormModal):
```json
{
  "prospect": 123, "title": "Sistema ERP", "notes": "",
  "table_value": "57000.00", "discount_margin_pct": "10",
  "inclusions": [
    {"name": "Servidor", "status": "incluso"},
    {"name": "Domínio", "status": "cliente_paga"},
    {"name": "Suporte", "status": "incluso"},
    {"name": "Treinamento", "status": "nao_tem"}
  ],
  "service_ids": [1, 3],
  "payment_plan": {
    "plan_type": "one_time", "one_time_amount": "57000.00",
    "one_time_mode": "entrada_parcelas", "one_time_entry_amount": "20000.00",
    "one_time_installments": 4, "one_time_method": "pix", "one_time_first_due": "2026-07-20"
  }
}
```

**POST `/sales/proposals/{id}/approve/`** (FecharNegocioModal):
```json
{
  "closed_value": 38000,
  "payment_plan": { "plan_type": "one_time", "one_time_amount": "38000.00",
    "one_time_mode": "metade_entrega", "split_start_pct": "50",
    "one_time_method": "pix", "one_time_installments": 2 }
}
```
Tratamento de erro no modal: **403** → toast "Abaixo do piso — requer aprovação de um gestor" (mantém modal aberto); **400** → toast com `error` do backend. Antes do submit, se `closed_value < floor_value`, aviso inline âmbar "Abaixo do piso autorizado (R$ X) — será exigido perfil de gestor".

**Badge % desconto** (só `status === 'approved' && discount_pct !== null`): `−12.5%` (variant warning) para desconto; `+3.0%` (variant success) quando fechou acima da tabela. Valores em `<Sensitive>`.

Propostas legadas (`table_value === null`): modal de fechamento mostra "Sem valor de tabela registrado", pula nota de piso, e o approve segue sem validação de piso (backend idem).

---

## 5. Plano de testes e gates

### 5.1 Backend — `backend/sales/tests/test_proposta_planejado_realizado.py` (novo)
Padrão do módulo: fixtures no estilo `test_v32_ajustes_proposta.py` (`make_proposal`, `admin_client`, `manager_client` + adicionar `operator_user/operator_client`), `@pytest.mark.django_db`, asserts com `, r.data`.

| Grupo | Casos |
|---|---|
| Criação (planejado) | POST com `table_value`/`discount_margin_pct`/`inclusions` persiste e retorna; `floor_value` correto; `inclusions` status inválido → 400; `discount_margin_pct` 101 → 400; Só Mensal sem tabela OK |
| Semântica por forma (D2) | Único: `total_value == one_time_amount`; Setup+Mensal: tabela=SETUP, `recurring_amount` intacto; recurring_only: `total_value == 0`, `discount_pct` null pós-fechamento |
| Approve com payload | aplica `closed_value` → `total_value` e `one_time_amount` atualizados E IGUAIS (invariante §2.3-b), `closed_value_at` setado; comissão ClientCost = 10%+5% **do fechado**; plan final gravado (modo/split/entry); card → `coleta_de_dados` |
| **Reconciliação (R2)** | `one_time_amount` divergente de `closed_value` → **400** (mesmo manager); `one_time_amount` ausente → forçado = `closed_value`; `plan_type='recurring_only'` no fechamento → **400**; operator com `closed_value`=piso + `one_time_amount` menor → **400** (não 200) |
| Piso (D4) | operator abaixo do piso → **403** + nada muda (status sent, sem comissão, sem `closed_value_at`); manager abaixo → **200** + `AuditLog(action='proposal_closed_below_floor')`; operator no piso exato → 200; legada sem tabela → sem check |
| **Trava pós-fechamento (R1)** | PATCH em approved com `payment_plan`/`total_value`/`status`/`table_value` → **403** para operator/manager/admin, valores intactos no banco; PATCH em approved só com `notes` → 403 p/ operator, **200 + AuditLog `proposal_locked_update`** p/ manager/admin; PATCH `{'status':'negotiation'}` em approved → 403 |
| **Guard de status (R3)** | PATCH `{'status':'approved'}` em proposta sent → **400** para qualquer role (sem comissão, sem Customer); PATCH `{'status':'negotiation'}` em sent → 200 (comportamento atual preservado) |
| **Margem (R4)** | operator PATCH `discount_margin_pct` em draft → 200 + `AuditLog proposal_margin_changed`; operator PATCH margem em sent → **400**; manager PATCH margem em sent → 200 + audit com old/new |
| Payload inválido | `payment_plan` sem `closed_value` → 400; `closed_value` ≤ 0 → 400; entrada ≥ total → 400 |
| Retrocompat | approve sem payload = fluxo atual (status, Customer, comissão sobre total_value antigo, `closed_value_at` null); suíte existente (`test_sales.py`, `test_v32_*`, `test_services_and_payment_plan.py`) verde **sem edição** |
| `discount_pct` | 57000→38000 = 33.33; fechou acima → negativo; null pré-fechamento; null sem tabela |
| Migration | `makemigrations --check --dry-run` limpo |

### 5.2 Backend — `backend/finance/tests/test_f4_proposta_modos_novos.py` (novo, R5)

| Caso | Assert |
|---|---|
| plan `one_time_mode='entrada_parcelas'`, flag `on` | NENHUMA invoice do bloco único criada; recorrentes (se setup_plus_recurring) criadas; `AuditLog invoice_precadastro_skipped_new_mode` existe |
| `one_time_mode='metade_entrega'` (split 50 e ≠50), flag `on` | idem — pulado nos dois (gatilho de entrega não representável) |
| `one_time_mode='cartao'` + `card_interest_mode='com'` | pulado + audit |
| `one_time_mode` em (`''`, `'avista'`, `'boleto'`, `'cartao'` sem juros) | comportamento atual intacto (N parcelas iguais) |
| flag `dry_run` com modo novo | dry_run não "planeja" o bloco único; audit de skip presente |

Comando gate: `cd "C:/Users/Wladimir/inova-erp-feat-proposta" && bash .superpowers/backend-test.sh pytest sales/ finance/ -q` (cobertura ≥70% mantida).

### 5.3 Frontend
Gate: `cd "C:/Users/Wladimir/inova-erp-feat-proposta/frontend" && npx tsc --noEmit` (+ `npx next lint` antes do PR). Verificação manual guiada: forma-primeiro (campos fechados até escolher), piso ao vivo, fluxo FecharNegocio 403, botão Editar desabilitado em approved.

---

## 6. Pacotes de trabalho (ordem: B1 → B2 → F1 → F2; F1 pode paralelizar com B2 após B1)

### B1 — Modelo + migration + serializer (fundação)
**Arquivos:** `backend/sales/models.py` · `backend/sales/migrations/0038_proposal_planejado_realizado.py` · `backend/sales/serializers.py` · `backend/sales/tests/test_proposta_planejado_realizado.py` (grupos Criação/Semântica/discount_pct/Margem-R4)
**Entrega:** §1 completo (campos + choices + properties) + §3 completo — incluindo guard de transição de status (§3.2-c), congelamento+audit de tabela/margem (§3.2-d) e validações (§3.2-e).
**Critérios de aceite:**
- [ ] `makemigrations --check --dry-run` limpo; migration é só `AddField`
- [ ] POST proposta com tabela/margem/inclusos persiste; GET retorna `floor_value` calculado e `discount_pct: null`
- [ ] `inclusions` status inválido → 400; margem fora de [0,100] → 400
- [ ] `closed_value_at`/`floor_value`/`discount_pct` rejeitados como input (read-only)
- [ ] PATCH `{'status':'approved'}` → 400 (R3); PATCH margem por operator fora do draft → 400 + audit nas mudanças permitidas (R4)
- [ ] Suíte `sales/` inteira verde (retrocompat) via wrapper Docker

### B2 — Approve + piso + travas + F4 transitório + indicador (depende de B1)
**Arquivos:** `backend/sales/views.py` (`approve`, `_validate_closing_payload`, `_apply_closing_payload`, `update` com lock §2.7-a, stats) · `backend/finance/services.py` (§2.9) · `backend/sales/tests/test_proposta_planejado_realizado.py` (grupos Approve/Reconciliação/Piso/Trava/Retrocompat) · `backend/finance/tests/test_f4_proposta_modos_novos.py` (novo)
**Entrega:** §2 completo — payload opcional com reconciliação R2, guard do piso por role (403/200+audit), aplicação no atomic antes das comissões, reuso de `_enforce_commercial_total`, trava pós-fechamento R1 (`COMMERCIAL_LOCKED_FIELDS` + escape auditado p/ gestor), audits (`proposal_closed`/`proposal_closed_below_floor`/`proposal_close_below_floor_denied`/`proposal_locked_update`), regra transitória do F4 (R5), `avg_discount_pct` no stats.
**Critérios de aceite:**
- [ ] Approve com payload: comissão sobre o **fechado**; invariante `total_value == one_time_amount == closed_value` no banco
- [ ] `one_time_amount` divergente → 400; `recurring_only` no fechamento → 400 (R2)
- [ ] operator abaixo do piso → 403 e proposta intacta; manager abaixo → 200 + AuditLog `proposal_closed_below_floor`
- [ ] PATCH pós-approve: campos comerciais → 403 p/ todos; não-comerciais → 403 operator / 200+audit gestor; regressão de status → 403 (R1)
- [ ] F4 com `one_time_mode` ∈ {entrada_parcelas, metade_entrega, cartao+com} NÃO cria/planeja invoices do único + audit de skip; modos legados intactos (R5)
- [ ] Approve `{}` → resposta e efeitos idênticos a hoje (nenhum teste existente editado)
- [ ] Suíte `sales/ finance/` verde, cobertura ≥70%

### F1 — Modal Nova Proposta reestruturado (depende de B1)
**Arquivos:** `frontend/app/(dashboard)/crm/ProposalFormModal.tsx` · tipos do módulo (interfaces `Proposal`/`PaymentPlanData` onde estiverem declaradas)
**Entrega:** §4.1–4.3 lado Planejado — ordem título→serviços→inclusos→forma (nada pré-selecionado, campos fechados até escolher)→valores por forma (tabela+margem+piso ao vivo; sem "Valor Comercial" solto; sem enviar `total_value`)→modos D5 com campos condicionais→PaymentSummary estendido.
**Critérios de aceite:**
- [ ] `npx tsc --noEmit` limpo
- [ ] Sem forma escolhida: blocos de valor ocultos e submit desabilitado
- [ ] Único/Setup+Mensal: tabela+margem obrigatórios, piso recalcula ao digitar; Só Mensal: sem bloco de desconto
- [ ] Inclusos: 4 itens padrão (Servidor/Domínio/Suporte/Treinamento) + adicionar custom, 3 estados por item
- [ ] Modos condicionais: `metade_entrega`→split %, `entrada_parcelas`→entrada+parcelas, `cartao`→juros+taxa
- [ ] Edição de proposta legada (`table_value` null) abre sem quebrar; dark mode + `<Sensitive>` nos valores

### F2 — Fechar Negócio + badge (depende de B2 e F1)
**Arquivos:** `frontend/app/(dashboard)/crm/FecharNegocioModal.tsx` (novo) · `PropostasTab.tsx` · `FunilTab.tsx`
**Entrega:** §4 lado Realizado — modal mínimo (tabela travada → valor fechado + nota de piso ao vivo → forma final herdada/editável, `one_time_amount` espelhando `closed_value`, sem opção Só Mensal) chamando approve com payload; ações "Aprovar" (inline + drawer + funil) passam a abrir o modal; badge % desconto; botão Editar desabilitado em approved/converted.
**Critérios de aceite:**
- [ ] `npx tsc --noEmit` limpo
- [ ] Modal carrega tabela/piso readonly e herda o payment_plan planejado como forma final default
- [ ] `closed_value` abaixo do piso mostra aviso âmbar antes do submit; 403 do backend → toast de gestor sem fechar o modal; 400 → toast com o erro
- [ ] Sucesso → toast, refresh da lista/funil, proposta approved com badge `−X%` (ou `+X%`)
- [ ] Proposta legada: modal funciona sem tabela ("Sem valor de tabela registrado") e aprova sem nota de piso
- [ ] Nenhum caminho restante chama `approve` sem passar pelo modal; Editar desabilitado pós-fechamento (espelha §2.7)

---

## 7. Fora deste plano (guardrails)
- Geração CORRETA de faturas pelos modos novos / taxas de cartão / parcela com gatilho → fase Financeiro/Operacional (aqui: captura do dado + **skip auditado no F4**, §2.9).
- `ContractPaymentPlan` não muda.
- Comissão do Só Mensal (B3) — pendência de negócio, não implementar.
- KPIs completos de dashboard — só o `avg_discount_pct` mínimo no stats (B2).
- Action de "des-aprovar"/reverter fechamento — fora de escopo (a trava §2.7 não tem bypass; se o negócio pedir, será action explícita futura).
- NUNCA push; branch fixa `feat/proposta-planejado-realizado`; migrations só aditivas.
