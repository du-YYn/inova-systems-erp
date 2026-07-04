# Arquitetura de Implementação · Proposta Planejado × Realizado — Parte 1 (Comercial)

> **Data:** 2026-07-04 · **Spec base:** `docs/superpowers/specs/2026-07-04-proposta-planejado-realizado-design.md`
> **Branch:** `feat/proposta-planejado-realizado` · ERP em PRODUÇÃO → migrations **só aditivas**, retrocompat obrigatória.
> **Gates:** backend `bash .superpowers/backend-test.sh pytest sales/ -q` · frontend `npx tsc --noEmit`.

---

## 1. Modelo de dados (nomes finais) + migration aditiva

### 1.1 `Proposal` (backend/sales/models.py, inserir após `commissions_generated_at`, ~L409)

| Campo final | Definição Django exata | Semântica |
|---|---|---|
| `table_value` | `models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)` | **Valor de tabela** (planejado): projeto no Único, SETUP no Setup+Mensal. `null` = legada/Só Mensal — desliga todo o fluxo novo |
| `discount_margin_pct` | `models.DecimalField(max_digits=5, decimal_places=2, default=0)` | Margem de desconto autorizada (%). Piso = `table_value × (1 − margem/100)` |
| `inclusions` | `models.JSONField(default=list, blank=True)` | Lista `[{"name": str, "status": "incluso"\|"cliente_paga"\|"nao_tem"}]` — mesmo padrão dos JSONFields `scope`/`deliverables` |
| `closed_value_at` | `models.DateTimeField(null=True, blank=True)` | Timestamp do registro do fechamento (setado só pelo `approve` com payload) |

**Choices module-level** (para reuso serializer/validação):
```python
INCLUSION_STATUS_CHOICES = [('incluso', 'Incluso'), ('cliente_paga', 'Cliente paga'), ('nao_tem', 'Não tem')]
```

**Propriedades no model** (fonte única para serializer e para o guard do piso na view):
```python
@property
def floor_value(self):
    """Piso autorizado = table_value × (1 − discount_margin_pct/100). None sem tabela."""
    if self.table_value is None:
        return None
    return (self.table_value * (Decimal('1') - self.discount_margin_pct / Decimal('100'))).quantize(Decimal('0.01'))

@property
def closed_value(self):
    """Valor fechado p/ indicador: total_value (Único e Setup+Mensal — nos dois
    _enforce_commercial_total já garante total_value == one_time_amount).
    None quando recurring_only (billing sem componente one-time)."""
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
> Decisão: `discount_pct` só existe **pós-fechamento** (`closed_value_at` setado). Antes disso a UI mostra tabela/margem/piso, não desconto — evita badge de "desconto" em proposta que ainda nem negociou.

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
> `one_time_method` (pix/credit_card/boleto) **permanece intocado** e continua alimentando o F4. Regra de coerência no create do frontend: `avista|metade_entrega|entrada_parcelas → method=pix`, `boleto → boleto`, `cartao → credit_card`. `final_on_delivery` é setado `True` automaticamente pelo serializer quando `one_time_mode == 'metade_entrega'` (o gatilho é intrínseco ao modo).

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
> Gerar com `bash .superpowers/backend-test.sh python manage.py makemigrations sales` e conferir que o gerado bate com o acima (choices/defaults). Se o autogerado nomear diferente, renomear para `0038_proposal_planejado_realizado.py`. Verificar `makemigrations --check --dry-run` limpo depois.

---

## 2. Contrato do `approve` estendido (backend/sales/views.py L1173–1231)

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
- `closed_value`: obrigatório **se** `payment_plan` vier (é a âncora do fechamento). Deve ser > 0.
- `payment_plan`: mesma estrutura do create (`ProposalPaymentPlanSerializer`), forma final. Se vier sem `one_time_amount`, o backend força `one_time_amount = closed_value` (coerência).
- Se `closed_value` vier **sem** `payment_plan`: aplica só o valor sobre o plano existente (update de `one_time_amount`) — caso "fechou no mesmo formato, só mudou o preço".

### 2.2 Ordem de aplicação (posição exata no fluxo atual)

```python
@action(detail=True, methods=['post'])
def approve(self, request, pk=None):
    proposal = self.get_object()
    # [EXISTENTE] Guard 1 — S7B.3 self-approval (L1179-1186)  → 403
    # [EXISTENTE] Guard 2 — status ∈ (sent, draft, negotiation, viewed) (L1187) → 400
    # [NOVO] Guard 3 — piso (ANTES do atomic; read-only, não muda estado):
    closing = self._validate_closing_payload(proposal, request)  # None sem payload

    with transaction.atomic():                      # [EXISTENTE] núcleo atômico (L1199)
        if closing is not None:
            self._apply_closing_payload(proposal, closing, request.user)  # [NOVO]
        proposal.status = 'approved'
        proposal.save(update_fields=[...])          # inclui total_value/closed_value_at se closing
        self._ensure_customer_for_proposal(proposal, request.user)  # [EXISTENTE] P0.1/H1

    self._generate_commissions(proposal, request.user)   # [EXISTENTE] — agora sobre o FECHADO ✓
    if proposal.prospect:
        log_crm_activity(...)                              # [EXISTENTE]
        self._on_proposal_approved(proposal, request.user) # [EXISTENTE] card → coleta_de_dados
    return Response(ProposalSerializer(proposal).data)
```

**Invariante central:** o fechamento é aplicado **dentro do atomic e ANTES de `_generate_commissions`** → a comissão (10% closer + 5% SDR sobre `total_value`) sai sobre o valor **fechado** sem tocar em `_generate_commissions`. Idempotência preservada (`commissions_generated_at`). `_derive_project_type`/`_on_proposal_approved` leem o plan já atualizado.

### 2.3 `_validate_closing_payload(proposal, request)` — guard do piso (D4)

| Condição | operator | manager / admin |
|---|---|---|
| Sem payload (`closed_value` ausente e `payment_plan` ausente) | segue fluxo atual | segue fluxo atual |
| `closed_value` ausente mas `payment_plan` presente | **400** `{"error": "closed_value é obrigatório ao informar a forma final."}` | idem |
| `closed_value` ≤ 0 ou não numérico | **400** `{"error": "closed_value inválido."}` | idem |
| `payment_plan` inválido (serializer `is_valid()` falha) | **400** com erros do serializer | idem |
| `proposal.floor_value` é None (legada, sem tabela) | aplica sem checar piso | idem |
| `closed_value >= floor_value` | **200** aplica | **200** aplica |
| `closed_value < floor_value` | **403** `PermissionDenied('Valor abaixo do piso autorizado (R$ {floor}) — requer aprovação de um gestor.')` + `log_audit('proposal_close_below_floor_denied', ...)` | **200** aplica + `log_audit('proposal_closed_below_floor', resource_type='proposal', resource_id=..., old_value={'table_value','floor_value'}, new_value={'closed_value','discount_pct'})` |

- Comparações em `Decimal` (converter `closed_value` via `Decimal(str(...))`; `InvalidOperation` → 400).
- Retorna dict normalizado `{'closed_value': Decimal, 'payment_plan_data': dict|None, 'below_floor': bool}` ou `None`.
- Roles: `request.user.role` — `operator`/`viewer` bloqueados abaixo do piso (viewer nem chega: RBAC de escrita já barra); `manager`/`admin` passam com audit.

### 2.4 `_apply_closing_payload(proposal, closing, user)` — aplicação (dentro do atomic)

1. Se `payment_plan_data`: valida via `ProposalPaymentPlanSerializer(data=..., partial=True)` e aplica com `ProposalPaymentPlan.objects.update_or_create(proposal=proposal, defaults=validated)` (mesmo mecanismo do create/update do serializer). Se `one_time_amount` ausente no payload → `defaults['one_time_amount'] = closing['closed_value']`. Se `one_time_mode == 'metade_entrega'` → `defaults['final_on_delivery'] = True`.
2. Sem `payment_plan_data`: `plan.one_time_amount = closed_value; plan.save()` no plano existente (se a proposta não tem plano — legada — cria `ProposalPaymentPlan(plan_type='one_time', one_time_amount=closed_value)`).
3. Recalcula total: reusar a regra existente — `ProposalSerializer._enforce_commercial_total(tmp, {'plan_type': plan.plan_type, 'one_time_amount': plan.one_time_amount})` e aplicar `proposal.total_value = tmp['total_value']` (recurring_only → 0; demais → one_time_amount). **Não duplicar a regra**.
4. `proposal.closed_value_at = timezone.now()`.
5. `log_audit('proposal_closed', ...)` com `old_value={'total_value': antigo}` e `new_value={'closed_value', 'one_time_mode', 'below_floor'}` (rastro do caso Barter 57k→38k).
6. O `proposal.save()` do approve passa a usar `update_fields=['status', 'total_value', 'closed_value_at', 'updated_at']` quando houver closing (manter `['status', 'updated_at']` sem closing).

### 2.5 Retrocompatibilidade (contratos que NÃO mudam)

- `POST /approve/` com body `{}` ou sem body → zero branch novo executa (N8N, `test_sales.py`, `test_v32_*` intactos).
- Trava pós-approve (PATCH bloqueado em approved) — já existe, sem mudança.
- `total_value` continua sendo o único campo lido por comissão/F4/pipeline/MRR — semanticamente vira "valor fechado/corrente", sem mudança de schema.
- Guard de status: fechamento com payload só nos mesmos status aprováveis de hoje (`sent/draft/negotiation/viewed`) — nenhum status novo.

### 2.6 Agregado `% desconto` no stats (D7, mínimo)

No endpoint de stats do CRM já existente (`ProposalViewSet`/dashboard comercial): adicionar `avg_discount_pct` = média de `discount_pct` das propostas com `closed_value_at` não-nulo e `table_value` não-nulo no período. Cálculo via annotate/aggregate em SQL (`Avg((1 - total_value/table_value) * 100)` filtrando `table_value > 0` e excluindo `payment_plan__plan_type='recurring_only'`) — sem loop Python. KPIs completos ficam para a fase Dashboard.

---

## 3. Serializers (backend/sales/serializers.py)

### 3.1 `ProposalPaymentPlanSerializer` (L340–349)
Adicionar aos `fields`:
```python
"one_time_mode", "one_time_entry_amount", "split_start_pct",
"final_on_delivery", "card_interest_mode", "card_fee_pct",
```
Validação leve em `validate()`: `entrada_parcelas` com `one_time_entry_amount >= one_time_amount` → erro "Entrada deve ser menor que o total"; `split_start_pct` fora de (0,100] → erro. (`ContractPaymentPlanSerializer` NÃO muda — fase Financeiro.)

### 3.2 `ProposalSerializer` (L419–598)

**Fields novos no `Meta.fields`** (após `"total_value"`):
```python
"table_value", "discount_margin_pct", "inclusions",
"closed_value_at", "floor_value", "discount_pct",
```

**Declarações:**
```python
floor_value = serializers.DecimalField(max_digits=12, decimal_places=2, read_only=True)   # property do model
discount_pct = serializers.DecimalField(max_digits=6, decimal_places=2, read_only=True)   # property do model
```

**`read_only_fields`** (L517) ganha: `"closed_value_at", "floor_value", "discount_pct"`.
- `closed_value_at` só é escrito pela action `approve` (campo de sistema).
- `table_value`/`discount_margin_pct`/`inclusions` são **graváveis no create/PATCH** (planejado editável enquanto draft/sent/negotiation — a trava pós-approve já bloqueia depois). "Imutável pós-criação" não é enforçado além da trava existente; o rastro fica no audit.

**Validações novas em `validate(attrs)`:**
- `discount_margin_pct` ∈ [0, 100].
- `inclusions`: lista de dicts com `name` (str não-vazia, max 120 chars) e `status` ∈ `{incluso, cliente_paga, nao_tem}`; item inválido → 400 (mesmo rigor dos JSONFields).
- `table_value` quando presente: > 0.

**`_enforce_commercial_total` (L531–548): NÃO muda.** Continua a única fonte de `total_value = one_time_amount | 0`. É **reusada** em dois pontos: create/update (como hoje) e `_apply_closing_payload` no approve (§2.4 item 3). Nenhuma linha do corpo é tocada.

**Create/update (L573–598): NÃO mudam** — os campos novos da Proposal fluem por `super().create/update` (ModelSerializer) e os do plano pelo `update_or_create` existente.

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
│   ├── Forma final (herda payment_plan planejado, editável — reusa os blocos de modo)
│   └── Confirmar → POST approve com payload
├── PropostasTab.tsx           [MODIFICADO]
│   ├── ação inline "Aprovar" (L350-376) → abre FecharNegocioModal
│   ├── drawer: botão "Aprovar Proposta" (L658-663) → "Fechar Negócio" → FecharNegocioModal
│   └── Badge % desconto (lista L341-347 + drawer L479-486, só status approved e discount_pct != null)
└── FunilTab.tsx               [MODIFICADO mínimo]
    └── ação de aprovar do card/drawer → FecharNegocioModal (mesmo componente)
```

### 4.2 Regras de UI por forma (D1/D2)

| Forma | Bloco de valor | Desconto |
|---|---|---|
| Único (`one_time`) | Valor de tabela + Margem % → piso exibido; SEM campo "Valor Comercial" solto | sobre o projeto |
| Setup+Mensal (`setup_plus_recurring`) | Tabela+Margem **do SETUP** + bloco mensalidade separado | só sobre o SETUP |
| Só Mensal (`recurring_only`) | apenas mensalidade/dia/duração | **sem** bloco tabela/margem |

No create, `payment_plan.one_time_amount` é enviado igual ao `table_value` (planejado abre valendo tabela; o fechado só muda no FecharNegocio). `total_value` continua calculado pelo backend (`_enforce_commercial_total`) — o front não manda mais `total_value` manual.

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
Tratamento de erro no modal: **403** → toast "Abaixo do piso — requer aprovação de um gestor" (mantém modal aberto); **400** → toast com `error` do backend. Antes do submit, se `closed_value < floor_value`, exibir aviso inline âmbar "Abaixo do piso autorizado (R$ X) — será exigido perfil de gestor".

**Badge % desconto** (só `status === 'approved' && discount_pct !== null`): `−12.5%` (variant warning) para desconto; `+3.0%` (variant success) quando fechou acima da tabela. Valores em `<Sensitive>`.

Propostas legadas (`table_value === null`): modal de fechamento mostra "Sem valor de tabela registrado", pula nota de piso, e o approve segue sem validação de piso (backend idem).

---

## 5. Plano de testes e gates

### 5.1 Backend — `backend/sales/tests/test_proposta_planejado_realizado.py` (novo)
Padrão do módulo: fixtures no estilo `test_v32_ajustes_proposta.py` (`make_proposal`, `admin_client`, `manager_client` + adicionar `operator_user/operator_client`), `@pytest.mark.django_db`, asserts com `, r.data`.

| Grupo | Casos |
|---|---|
| Criação (planejado) | POST com `table_value`/`discount_margin_pct`/`inclusions` persiste e retorna; `floor_value` correto na resposta; `inclusions` com status inválido → 400; `discount_margin_pct` 101 → 400; Só Mensal sem tabela OK |
| Semântica por forma (D2) | Único: `total_value == one_time_amount`; Setup+Mensal: tabela=SETUP, `recurring_amount` intacto; recurring_only: `total_value == 0`, `discount_pct` null pós-fechamento |
| Approve com payload | aplica `closed_value` → `total_value` e `one_time_amount` atualizados, `closed_value_at` setado; comissão ClientCost = 10%+5% **do fechado**; plan final gravado (modo/split/entry); card → `coleta_de_dados` |
| Piso (D4) | operator abaixo do piso → **403** + nada muda (status segue sent, sem comissão); manager abaixo do piso → **200** + `AuditLog(action='proposal_closed_below_floor')`; operator no piso exato → 200; legada sem tabela → sem check |
| Payload inválido | `payment_plan` sem `closed_value` → 400; `closed_value` ≤ 0 → 400; entrada ≥ total → 400 |
| Retrocompat | approve sem payload = fluxo atual (status, Customer, comissão sobre total_value antigo, `closed_value_at` continua null); suíte existente (`test_sales.py`, `test_v32_*`, `test_services_and_payment_plan.py`) verde sem edição |
| `discount_pct` | 57000→38000 = 33.33; fechou acima → negativo; null pré-fechamento; null sem tabela |
| Migration | `makemigrations --check --dry-run` limpo |

Comando gate: `cd "C:/Users/Wladimir/inova-erp-feat-proposta" && bash .superpowers/backend-test.sh pytest sales/ -q` (cobertura ≥70% mantida).

### 5.2 Frontend
Gate: `cd "C:/Users/Wladimir/inova-erp-feat-proposta/frontend" && npx tsc --noEmit` (+ `npx next lint` antes do PR). Verificação manual guiada: forma-primeiro (campos fechados até escolher), piso ao vivo, fluxo FecharNegocio 403.

---

## 6. Pacotes de trabalho (ordem de execução: B1 → B2 → F1 → F2; F1 pode paralelizar com B2 após B1)

### B1 — Modelo + migration + serializer (fundação)
**Arquivos:** `backend/sales/models.py` · `backend/sales/migrations/0038_proposal_planejado_realizado.py` · `backend/sales/serializers.py` · `backend/sales/tests/test_proposta_planejado_realizado.py` (grupos Criação/Semântica/discount_pct-propriedades)
**Entrega:** §1 completo (campos + choices + properties `floor_value`/`closed_value`/`discount_pct`) + §3 (fields novos nos 2 serializers, read_only, validações de inclusions/margem) + migration 0038.
**Critérios de aceite:**
- [ ] `makemigrations --check --dry-run` limpo; migration é só `AddField`
- [ ] POST proposta com tabela/margem/inclusos persiste; GET retorna `floor_value` calculado e `discount_pct: null`
- [ ] `inclusions` status inválido → 400; margem fora de [0,100] → 400
- [ ] `closed_value_at`/`floor_value`/`discount_pct` rejeitados como input (read-only)
- [ ] Suíte `sales/` inteira verde (retrocompat) via wrapper Docker

### B2 — Approve + piso + indicador (depende de B1)
**Arquivos:** `backend/sales/views.py` (`approve`, `_validate_closing_payload`, `_apply_closing_payload`, stats) · `backend/sales/tests/test_proposta_planejado_realizado.py` (grupos Approve/Piso/Inválido/Retrocompat)
**Entrega:** §2 completo — payload opcional, guard do piso por role (403/200+audit), aplicação dentro do atomic antes das comissões, reuso de `_enforce_commercial_total`, `log_audit('proposal_closed')`/`('proposal_closed_below_floor')`/`('proposal_close_below_floor_denied')`, `avg_discount_pct` no stats.
**Critérios de aceite:**
- [ ] Approve com payload: comissão ClientCost calculada sobre o **fechado**; `closed_value_at` setado; plan final persistido
- [ ] operator abaixo do piso → 403 e proposta permanece intacta (status/valores/sem comissão)
- [ ] manager abaixo do piso → 200 + AuditLog `proposal_closed_below_floor`
- [ ] Approve `{}` → resposta e efeitos idênticos a hoje (nenhum teste existente editado)
- [ ] Suíte `sales/` verde, cobertura ≥70%

### F1 — Modal Nova Proposta reestruturado (depende de B1)
**Arquivos:** `frontend/app/(dashboard)/crm/ProposalFormModal.tsx` · tipos do módulo (interface `Proposal`/`PaymentPlanData` onde estiverem declarados)
**Entrega:** §4.1–4.3 lado Planejado — ordem título→serviços→inclusos→forma (nada pré-selecionado, campos fechados até escolher)→valores por forma (tabela+margem+piso ao vivo; sem "Valor Comercial" solto)→modos D5 com campos condicionais→PaymentSummary estendido. Payload conforme §4.3.
**Critérios de aceite:**
- [ ] `npx tsc --noEmit` limpo
- [ ] Sem forma escolhida: blocos de valor ocultos e submit desabilitado
- [ ] Único/Setup+Mensal: tabela+margem obrigatórios, piso recalcula ao digitar; Só Mensal: sem bloco de desconto
- [ ] Inclusos: 4 itens padrão (Servidor/Domínio/Suporte/Treinamento) + adicionar custom, 3 estados por item
- [ ] Modos condicionais: `metade_entrega`→split %, `entrada_parcelas`→entrada+parcelas, `cartao`→juros+taxa
- [ ] Edição de proposta legada (`table_value` null) abre sem quebrar; dark mode + `<Sensitive>` nos valores

### F2 — Fechar Negócio + badge (depende de B2 e F1)
**Arquivos:** `frontend/app/(dashboard)/crm/FecharNegocioModal.tsx` (novo) · `PropostasTab.tsx` · `FunilTab.tsx`
**Entrega:** §4 lado Realizado — modal mínimo (tabela travada → valor fechado + nota de piso ao vivo → forma final herdada/editável) chamando approve com payload; ações "Aprovar" (inline + drawer + funil) passam a abrir o modal; badge % desconto em lista e drawer.
**Critérios de aceite:**
- [ ] `npx tsc --noEmit` limpo
- [ ] Modal carrega tabela/piso readonly e herda o payment_plan planejado como forma final default
- [ ] `closed_value` abaixo do piso mostra aviso âmbar antes do submit; 403 do backend → toast de gestor sem fechar o modal
- [ ] Sucesso → toast, refresh da lista/funil, proposta aparece approved com badge `−X%` (ou `+X%` acima da tabela)
- [ ] Proposta legada: modal funciona sem tabela ("Sem valor de tabela registrado") e aprova sem nota de piso
- [ ] Nenhum caminho restante chama `approve` sem passar pelo modal (funil + aba propostas)

---

## 7. Fora deste plano (guardrails)
- Faturas pelos modos novos / taxas de cartão / parcela com gatilho → fase Financeiro/Operacional (aqui só captura o dado).
- `ContractPaymentPlan` não muda.
- Comissão do Só Mensal (B3) — pendência de negócio, não implementar.
- KPIs completos de dashboard — só o `avg_discount_pct` mínimo no stats (B2).
- NUNCA push; branch fixa `feat/proposta-planejado-realizado`; migrations só aditivas.
