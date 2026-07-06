# Arquitetura de Implementação · Proposta Planejado × Realizado — Parte 1 (Comercial) · v3

> **Data:** 2026-07-04 (v3 — incorpora TODOS os achados das revisões de arquitetura v1→v2 e v2→v3) · **Spec base:** `docs/superpowers/specs/2026-07-04-proposta-planejado-realizado-design.md`
> **Branch:** `feat/proposta-planejado-realizado` · ERP em PRODUÇÃO → migrations **só aditivas**, retrocompat obrigatória.
> **Gates:** backend `bash .superpowers/backend-test.sh pytest sales/ finance/ -q` · frontend `npx tsc --noEmit`.

## 0. Correções acumuladas das revisões (todas endereçadas)

### 0.1 Revisão v1→v2

| # | Achado | Correção |
|---|---|---|
| R1 | **[crítico]** A "trava pós-approve" era premissa FALSA: `ProposalViewSet` é `ModelViewSet` puro; PATCH em proposta `approved` retorna 200, reescreve `total_value` via `_enforce_commercial_total` e até regride `status` | Trava vira **entrega explícita do B2** (§2.7): lock de escrita em `approved/converted` no `update/partial_update` da view + guard de transição de `status` no serializer |
| R2 | **[crítico]** Bypass do piso DENTRO do approve: guard validava só `closed_value`, mas `payment_plan.one_time_amount` divergente (menor) determinava o `total_value` final; `plan_type='recurring_only'` zerava `total_value` | Reconciliação obrigatória (§2.3-b): `one_time_amount` ≠ `closed_value` → **400**; ausente → forçado `= closed_value`; `recurring_only` no fechamento → **400**. Invariante pós-aplicação: `total_value == one_time_amount == closed_value` (testado) |
| R3 | **[crítico]** `PATCH {"status": "approved"}` direto contornava o piso (D4) e o S7B.3 inteiros | Guard no serializer (§3.2-c): transição para `approved`/`converted` via PATCH/PUT → **400** para qualquer role. Só as actions mudam para esses status |
| R4 | **[importante]** `table_value`/`discount_margin_pct` graváveis por operator em qualquer status, sem audit | Congelamento por status+role (§3.2-d): fora do draft exige manager/admin; TODA mudança emite `log_audit('proposal_margin_changed')` |
| R5 | **[importante]** F4 pré-cadastro divide `one_time_amount` em N parcelas IGUAIS — modos novos gerariam faturas erradas | Regra transitória no F4 (§2.9): modos não representáveis → pula o bloco one-time + `log_audit('invoice_precadastro_skipped_new_mode')` |

### 0.2 Revisão v2→v3 (esta versão)

| # | Achado | Correção nesta versão |
|---|---|---|
| R6 | **[importante]** Bypass do piso (D4) via approve **SEM payload**: `total_value`/`one_time_amount` seguiam graváveis por PATCH em `sent/negotiation` (lock §2.7-a só cobre approved/converted; §3.2-d só congelava tabela/margem); um operator não-criador rebaixava o valor por PATCH e chamava `POST /approve/` `{}` — que por design não executava branch novo: sem piso, sem 403, sem audit, `closed_value_at` null (desconto invisível no badge/`avg_discount_pct`). A invariante de §2.3-b era falsa nesse caminho | **O guard do piso passa a rodar em TODO approve de proposta com tabela, com ou sem payload** (§2.3-c): valor efetivo = `closed_value` do payload OU `proposal.total_value` corrente. Abaixo do piso → operator **403** / gestor **200 + audit**. E o approve sem payload de proposta com `table_value` vira **fechamento implícito** (§2.3-d): seta `closed_value_at` + `log_audit('proposal_closed')` — badge e `avg_discount_pct` nunca mais perdem o desconto real. Retrocompat preservada: propostas legadas (`table_value` null) seguem no caminho 100% atual |
| R7 | **[importante]** Canal de desconto sem guard nos campos recorrentes do fechamento: R2 só amarrava `one_time_amount == closed_value`; `recurring_*` passavam livres pelo `update_or_create` — operator fechava Setup+Mensal rebaixando `recurring_amount` (5000→500) sem piso, sem gestor e sem audit, contrariando D2 ("mensalidade SEM desconto") e alimentando F4/MRR/contrato com valor rebaixado sem rastro | Guard da recorrência no fechamento (§2.3-b2): `recurring_amount`/`recurring_duration_months` do payload divergentes do plano planejado → operator **403** (`proposal_recurring_change_denied` no audit) / gestor **200 + `log_audit('proposal_recurring_changed_at_close')`** com old/new. Iguais ou ausentes → passa. Adicionar recorrência onde não havia (one_time → setup_plus_recurring) é permitido e entra no audit `proposal_closed` |
| R8 | **[importante]** Mesma classe do R2 fora do payload: `total_value` gravável no serializer (fora de `read_only_fields`) e `payment_plan.one_time_amount` editável por operator em `sent/negotiation` sem audit — PATCH abaixo do piso + approve `{}` por outro operator/manager fechava abaixo do piso com 200, comissão sobre o rebaixado e zero rastro | Defesa em profundidade dupla: (i) o próprio R6 fecha o buraco no destino (piso validado no approve sobre o valor efetivo); (ii) congelamento §3.2-d **estendido** a `total_value` + `payment_plan.one_time_amount`/`plan_type`: mudança fora do draft em proposta com tabela → operator **400**; gestor OK; TODA mudança (qualquer proposta) emite `log_audit('proposal_value_changed')` com old/new |
| R9 | **[importante]** F2 internamente inconsistente: o critério "nenhum caminho restante chama approve sem passar pelo modal" era impossível — `sales/page.tsx` (órfã da sidebar mas roteável) tem `handleAction('approve')` chamando `POST /approve/` sem payload (L210-214) e modal de edição que PATCHa `total_value` direto (L191/196), que pós-B2 viraria 403/400 com toast genérico | `sales/page.tsx` **entra no pacote F2** (§4.4): ação approve passa a abrir o `FecharNegocioModal` compartilhado; o modal de edição deixa de enviar `total_value` (exibe readonly); Editar desabilitado em approved/converted. Critério de aceite do F2 volta a ser verdadeiro e verificável |

---

## 1. Modelo de dados (nomes finais) + migration aditiva

### 1.1 `Proposal` (backend/sales/models.py, inserir após `commissions_generated_at`, ~L409)

| Campo final | Definição Django exata | Semântica |
|---|---|---|
| `table_value` | `models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)` | **Valor de tabela** (planejado): projeto no Único, SETUP no Setup+Mensal. `null` = legada/Só Mensal — desliga todo o fluxo novo (piso, fechamento implícito, congelamentos por role) |
| `discount_margin_pct` | `models.DecimalField(max_digits=5, decimal_places=2, default=0)` | Margem de desconto autorizada (%). Piso = `table_value × (1 − margem/100)` |
| `inclusions` | `models.JSONField(default=list, blank=True)` | Lista `[{"name": str, "status": "incluso"\|"cliente_paga"\|"nao_tem"}]` — mesmo padrão dos JSONFields `scope`/`deliverables` |
| `closed_value_at` | `models.DateTimeField(null=True, blank=True)` | Timestamp do registro do fechamento. Setado **exclusivamente** pela action `approve` — com payload (fechamento explícito) ou sem payload em proposta com tabela (fechamento implícito, §2.3-d) |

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
> Decisão: `discount_pct` só existe **pós-fechamento** (`closed_value_at` setado). Com o fechamento implícito do R6, TODA proposta com tabela aprovada tem `closed_value_at` — o indicador nunca fica cego.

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

### 2.1 Payload (opcional)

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
- `closed_value` **sem** `payment_plan`: aplica só o valor sobre o plano existente.
- **Sem payload:** proposta legada (`table_value` null) → comportamento de hoje, byte a byte. Proposta com tabela → **fechamento implícito no valor corrente** (§2.3-d): piso validado, `closed_value_at` setado, audit emitido. **[R6]**

### 2.2 Ordem de aplicação (posição exata no fluxo atual)

```python
@action(detail=True, methods=['post'])
def approve(self, request, pk=None):
    proposal = self.get_object()
    # [EXISTENTE] Guard 1 — S7B.3 self-approval (L1179-1186)  → 403
    # [EXISTENTE] Guard 2 — status ∈ (sent, draft, negotiation, viewed) (L1187) → 400
    # [NOVO] Guard 3 — valida payload + recorrência + PISO (read-only, não muda estado).
    #        Com table_value não-nulo, RODA MESMO SEM PAYLOAD (fechamento implícito, R6):
    closing = self._validate_closing_payload(proposal, request)  # None só p/ legada sem payload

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
| Sem payload E `proposal.table_value is None` (legada) | `None` → fluxo atual intacto (único caminho que não executa branch novo) |
| `payment_plan` presente sem `closed_value` | **400** `{"error": "closed_value é obrigatório ao informar a forma final."}` |
| `closed_value` ≤ 0, não numérico ou `InvalidOperation` | **400** `{"error": "closed_value inválido."}` |
| `payment_plan` inválido (`ProposalPaymentPlanSerializer(data=..., partial=True).is_valid()` falha) | **400** com erros do serializer |

**(b) Reconciliação obrigatória valor×plano (fecha o bypass R2):**

| Condição | Resposta |
|---|---|
| `payment_plan.one_time_amount` presente e `Decimal(one_time_amount) != Decimal(closed_value)` | **400** `{"error": "one_time_amount da forma final difere de closed_value — os dois devem ser iguais."}` |
| `payment_plan.one_time_amount` ausente | forçado `= closed_value` na aplicação |
| `payment_plan.plan_type == 'recurring_only'` no payload de fechamento | **400** `{"error": "Fechamento com closed_value não se aplica a Só Mensal — aprove sem payload."}` (só `one_time`/`setup_plus_recurring`; `one_time ↔ setup_plus_recurring` permitido — nos dois vale `total_value == one_time_amount`) |

**(b2) [NOVO — R7] Guard da recorrência no fechamento (D2: mensalidade SEM desconto):**

Aplica quando o payload traz `payment_plan` E a proposta já tem plano com componente recorrente (`plan_type ∈ {recurring_only, setup_plus_recurring}`):

| Condição | operator | manager / admin |
|---|---|---|
| `recurring_amount` e `recurring_duration_months` do payload ausentes OU iguais aos do plano planejado (comparação em `Decimal`/`int`) | passa | passa |
| Qualquer um dos dois presente e **divergente** do planejado | **403** `PermissionDenied('Mensalidade planejada não pode ser alterada no fechamento por operador — requer gestor.')` + `log_audit('proposal_recurring_change_denied', old_value={planejado}, new_value={payload})`. Nada muda | **200** aplica + `log_audit('proposal_recurring_changed_at_close', resource_type='proposal', resource_id=..., old_value={'recurring_amount', 'recurring_duration_months'}, new_value={...})` |

- Plano planejado `one_time` puro + payload `setup_plus_recurring` = **adicionar** recorrência (aumenta valor, não é canal de desconto): permitido para qualquer role; os valores novos entram no `new_value` do audit `proposal_closed`.
- Campos operacionais (`recurring_day_of_month`, `recurring_first_due`, `recurring_method`, `recurring_notes`) seguem livres — não são canal de valor.
- Marca `recurring_changed: bool` no dict normalizado para o audit da aplicação.

**(c) [REVISADO — R6/R8] Guard do piso por role — roda em TODO approve com tabela, com ou sem payload:**

```python
effective_closed = closing['closed_value'] if has_payload else proposal.total_value
```

| Condição | operator | manager / admin |
|---|---|---|
| `proposal.floor_value is None` (legada, sem tabela) | sem check | idem |
| `effective_closed >= floor_value` | **200** aplica | **200** aplica |
| `effective_closed < floor_value` | **403** `PermissionDenied('Valor abaixo do piso autorizado (R$ {floor}) — requer aprovação de um gestor.')` + `log_audit('proposal_close_below_floor_denied', ...)`. **Nada muda** (guard roda antes do atomic) | **200** aplica + `log_audit('proposal_closed_below_floor', resource_type='proposal', resource_id=..., old_value={'table_value','floor_value'}, new_value={'closed_value','discount_pct'})` |

> É este item que mata o ataque R6/R8: rebaixar `total_value`/`one_time_amount` por PATCH antes do approve não adianta — o piso é validado sobre o **valor efetivo no momento do approve**, independente de payload. A invariante de §2.3-b vale agora para TODOS os caminhos: *não existe caminho no approve em que `total_value` final divirja do valor validado contra o piso*.

**(d) [NOVO — R6] Fechamento implícito (sem payload, proposta com tabela):**

Sem payload e `table_value` não-nulo → retorna dict normalizado `{'closed_value': proposal.total_value, 'payment_plan_data': None, 'below_floor': ..., 'implicit': True}`. A aplicação (§2.4) então: não toca no plano, seta `closed_value_at = now()` e emite `log_audit('proposal_closed')` com `implicit: true` nos detalhes. Resultado: badge `discount_pct` e `avg_discount_pct` (§2.6) enxergam TODO fechamento de proposta com tabela, inclusive os feitos por caminhos automáticos (N8N) — que hoje só produzem propostas legadas, mas ficam cobertos no dia em que criarem propostas com tabela.

- Comparações em `Decimal` (converter via `Decimal(str(...))`).
- Retorno geral: dict normalizado `{'closed_value': Decimal, 'payment_plan_data': dict|None, 'below_floor': bool, 'recurring_changed': bool, 'implicit': bool}` ou `None` (só legada sem payload).
- Roles via `request.user.role`; viewer nem chega (RBAC de escrita barra antes).

### 2.4 `_apply_closing_payload(proposal, closing, user)` — aplicação (dentro do atomic)

1. Se `payment_plan_data`: `defaults = validated`; **sempre** `defaults['one_time_amount'] = closing['closed_value']`; se `one_time_mode == 'metade_entrega'` → `defaults['final_on_delivery'] = True`; aplicar com `ProposalPaymentPlan.objects.update_or_create(proposal=proposal, defaults=defaults)`.
2. Sem `payment_plan_data` e **não-implícito** (`closed_value` explícito): `plan.one_time_amount = closed_value; plan.save()` no plano existente. Proposta sem plano → cria `ProposalPaymentPlan(plan_type='one_time', one_time_amount=closed_value)`. Plano existente `recurring_only` + `closed_value` explícito sem forma → **400** na validação (§2.3-b se aplica ao plano efetivo).
3. Se `implicit`: pular itens 1–2 (nada muda no plano nem no total — o valor corrente É o fechado).
4. Recalcula total **reusando** a regra existente (quando o plano mudou): `ProposalSerializer._enforce_commercial_total(tmp, {'plan_type': plan.plan_type, 'one_time_amount': plan.one_time_amount})` → `proposal.total_value = tmp['total_value']`. **Não duplicar a regra.**
5. `proposal.closed_value_at = timezone.now()` (explícito E implícito).
6. `log_audit('proposal_closed', ...)` com `old_value={'total_value': antigo, 'table_value': ...}` e `new_value={'closed_value', 'one_time_mode', 'below_floor', 'implicit', 'recurring_changed'}` (rastro do caso Barter 57k→38k).
7. Se `recurring_changed` → `log_audit('proposal_recurring_changed_at_close', ...)` (§2.3-b2).
8. O `proposal.save()` do approve usa `update_fields=['status', 'total_value', 'closed_value_at', 'updated_at']` com closing (mantém `['status', 'updated_at']` no caminho legado `closing is None`).

### 2.5 Retrocompatibilidade (contratos que NÃO mudam)

- `POST /approve/` com body `{}` em proposta **legada** (`table_value` null — o único universo que N8N e a suíte existente produzem) → zero branch novo executa: sem check de piso, sem `closed_value_at`, resposta e efeitos idênticos a hoje. `test_sales.py`/`test_v32_*` verdes sem edição.
- Proposta **com tabela** + approve `{}` = fechamento implícito (§2.3-d) — comportamento NOVO, mas só alcançável por propostas criadas pelo fluxo novo (opt-in por construção).
- `total_value` continua o único campo lido por comissão/F4/pipeline/MRR — semanticamente vira "valor fechado/corrente", sem mudança de schema.
- Fechamento com payload só nos mesmos status aprováveis de hoje (`sent/draft/negotiation/viewed`).

### 2.6 Agregado `% desconto` no stats (D7, mínimo)

No endpoint de stats comercial existente do `ProposalViewSet`: `avg_discount_pct` = média de desconto das propostas com `closed_value_at` e `table_value` não-nulos no período. SQL puro: `Avg((1 - total_value/table_value) * 100)` filtrando `table_value__gt=0` e excluindo `payment_plan__plan_type='recurring_only'`. Com o fechamento implícito (R6), o filtro `closed_value_at` cobre TODAS as propostas com tabela aprovadas. KPIs completos ficam para a fase Dashboard.

### 2.7 **[R1/R3] Trava pós-fechamento + guard de transição de status**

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

Efeitos: (i) operator não reescreve o realizado após aprovar; (ii) `_enforce_commercial_total` nunca roda sobre proposta fechada; (iii) regressão de `status` bloqueada; (iv) correções operacionais legítimas continuam possíveis para gestor, auditadas. Reversão de aprovação NÃO é caso de uso desta parte.

**(b) Guard de transição de status no serializer** (fecha R3): em `ProposalSerializer.validate(attrs)`:

```python
if self.instance is not None and 'status' in attrs:
    new_status = attrs['status']
    if new_status != self.instance.status and new_status in ('approved', 'converted'):
        raise serializers.ValidationError({
            'status': 'Transição para approved/converted só pela action correspondente '
                      '(/approve/), que valida piso, self-approval e gera os efeitos.'
        })
```
→ `PATCH {"status": "approved"}` vira **400** para qualquer role. O frontend nunca envia `status` em PATCH (verificado: `ProposalFormModal.tsx` e `sales/page.tsx` não mandam `status`), e nenhum teste existente PATCHa status de proposta — mudança segura.

### 2.8 **[R4 + R8] Governança de valores planejados (`table_value`/`discount_margin_pct`/`total_value`/`one_time_amount`)**

- **Create:** qualquer role de escrita pode setar (o closer cria a proposta planejada). A atividade `proposal_created` do `perform_create` passa a incluir tabela e margem na mensagem (`Proposta #N — R$ X · tabela R$ Y · margem Z%`).
- **Update — tabela/margem (R4):** ver §3.2-d — mudança com `status != 'draft'` exige manager/admin (**400** p/ operator); TODA mudança emite `log_audit('proposal_margin_changed')` com old/new.
- **Update — valor corrente (R8):** ver §3.2-d — em proposta **com tabela**, mudança de `total_value` (top-level) ou `payment_plan.one_time_amount`/`plan_type` (nested, comparados aos valores atuais) com `status != 'draft'` exige manager/admin (**400** p/ operator). Em QUALQUER proposta (legada inclusa), toda mudança efetiva desses campos fora do draft emite `log_audit('proposal_value_changed')` com old/new — primeiro rastro de renegociação por PATCH.
- **Pós-fechamento:** tudo congelado para todos (§2.7-a).
- **Defesa em profundidade:** mesmo que um PATCH rebaixado passe (gestor, ou proposta legada), o piso é revalidado no approve sobre o valor efetivo (§2.3-c) — o congelamento é rastro/atrito, o approve é a barreira.
- **Risco residual documentado:** operator pode criar proposta já com margem alta ou tabela baixa. Mitigações em camadas: S7B.3 (não aprova a própria); audit de criação + `proposal_margin_changed`/`proposal_value_changed`; badge de desconto/stats expõe o padrão ao gestor. Workflow formal de alçada de margem fica fora da Parte 1.

### 2.9 **[R5] Regra transitória do F4 (pré-cadastro) para os modos novos**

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

Em `_build_precadastro_entries`: `has_one_time = has_one_time and _one_time_representable(plan)`. No caller (`precadastrar_invoice_da_proposta`), quando o bloco one-time for pulado: `logger.warning(...)` + `log_audit(None, 'invoice_precadastro_skipped_new_mode', 'invoice', details=f'one_time_mode={mode} não representável — parcelas do único NÃO pré-cadastradas (criar manualmente até a fase Financeiro). prospect={id}')`. O bloco recorrente segue gerando normalmente.

- Vale para `dry_run` **e** `on` — não dependemos do estado da flag `AUTOMATION_FIN_PRECADASTRO` em prod.
- `metade_entrega` é pulado mesmo com split=50: a parcela final vence no **gatilho da entrega** (data desconhecida).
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

**(c) Guard de transição de `status`** em `validate(attrs)` — conforme §2.7-b (400 para PATCH→approved/converted). `status` continua gravável para os demais valores (ex.: negotiation).

**(d) Congelamento de valores planejados** em `validate(attrs)` + audit no `update()` — conforme §2.8 (R4 **+ R8**):

```python
# validate() — update fora do draft:
if self.instance is not None and self.instance.status != 'draft':
    role = getattr(self.context['request'].user, 'role', None)
    is_gestor = role in ('manager', 'admin')
    plan = getattr(self.instance, 'payment_plan', None)

    # (R4) tabela/margem: só gestor fora do draft
    for f in ('table_value', 'discount_margin_pct'):
        if f in attrs and attrs[f] != getattr(self.instance, f) and not is_gestor:
            raise serializers.ValidationError({
                f: 'Após o envio, valor de tabela e margem só podem ser alterados por um gestor.'})

    # (R8) valor corrente: em proposta COM tabela, só gestor fora do draft
    if self.instance.table_value is not None and not is_gestor:
        if 'total_value' in attrs and attrs['total_value'] != self.instance.total_value:
            raise serializers.ValidationError({
                'total_value': 'Após o envio, o valor só muda pelo fechamento (Fechar Negócio) ou por um gestor.'})
        pp = self.initial_data.get('payment_plan') or {}
        if plan is not None and pp:
            if 'one_time_amount' in pp and Decimal(str(pp['one_time_amount'])) != plan.one_time_amount:
                raise serializers.ValidationError({
                    'payment_plan': 'Após o envio, one_time_amount só muda pelo fechamento ou por um gestor.'})
            if 'plan_type' in pp and pp['plan_type'] != plan.plan_type:
                raise serializers.ValidationError({
                    'payment_plan': 'Após o envio, a forma de pagamento só muda pelo fechamento ou por um gestor.'})
```

No `update()`, antes do `super().update(...)`:
- `table_value`/`discount_margin_pct` mudaram → `log_audit(user, 'proposal_margin_changed', 'proposal', resource_id=..., old_value={...}, new_value={...})`.
- `total_value` (efetivo pós-`_enforce_commercial_total`) ou `payment_plan.one_time_amount`/`plan_type` mudaram e `status != 'draft'` → `log_audit(user, 'proposal_value_changed', 'proposal', resource_id=..., old_value={...}, new_value={...})` — **em qualquer proposta, legada inclusa** (o bloqueio por role é só com tabela; o rastro é universal).
- São os **primeiros** audits de update em Proposal — não existe nenhum hoje (verificado).

> Nota de retrocompat da suíte: os testes existentes que PATCHam plano em `sent` usam `admin_client`/`manager_client` — o bloqueio (operator-only, e só com `table_value` não-nulo) não os atinge. Verificar suíte verde no gate do B1.

**(e) Validações novas em `validate(attrs)`:**
- `discount_margin_pct` ∈ [0, 100].
- `inclusions`: lista de dicts com `name` (str não-vazia, max 120 chars) e `status` ∈ `{incluso, cliente_paga, nao_tem}`; item inválido → 400.
- `table_value` quando presente: > 0.

**(f) `_enforce_commercial_total` (L531–548): corpo NÃO muda.** Continua a única fonte de `total_value = one_time_amount | 0`, reusada em: create/update (como hoje — pós-fechamento nunca mais roda, §2.7-a barra antes) e `_apply_closing_payload` (§2.4 item 4).

**(g) Create/update (L573–598):** create não muda; update ganha só os hooks de audit do item (d). Campos novos da Proposal fluem por `super().create/update`; os do plano pelo `update_or_create` existente.

---

## 4. Frontend (frontend/app/(dashboard)/)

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
│   │    SEM opção Só Mensal; one_time_amount espelha closed_value; campos de MENSALIDADE
│   │    readonly p/ operator [R7 — divergência é 403 no backend], editáveis p/ gestor c/ aviso)
│   └── Confirmar → POST approve com payload
├── PropostasTab.tsx           [MODIFICADO]
│   ├── ação inline "Aprovar" (L350-376) → abre FecharNegocioModal
│   ├── drawer: botão "Aprovar Proposta" (L658-663) → "Fechar Negócio" → FecharNegocioModal
│   ├── botão "Editar": desabilitado quando status approved/converted (espelha a trava §2.7)
│   └── Badge % desconto (lista L341-347 + drawer L479-486, só approved e discount_pct != null)
├── FunilTab.tsx               [MODIFICADO mínimo]
│   └── ação de aprovar do card/drawer → FecharNegocioModal (mesmo componente)
sales/
└── page.tsx                   [MODIFICADO — R9; página órfã da sidebar, mas ROTEÁVEL]
    ├── handleAction perde 'approve' (L210-214): botão de aprovar → FecharNegocioModal compartilhado
    ├── modal de edição (L186-208): deixa de enviar total_value no PATCH (exibe readonly;
    │    valor só muda pelos fluxos novos) — evita o 400/403 pós-B2 com toast genérico
    └── botão Editar desabilitado em approved/converted (espelha §2.7)
```

### 4.2 Regras de UI por forma (D1/D2)

| Forma | Bloco de valor | Desconto |
|---|---|---|
| Único (`one_time`) | Valor de tabela + Margem % → piso exibido; SEM campo "Valor Comercial" solto | sobre o projeto |
| Setup+Mensal (`setup_plus_recurring`) | Tabela+Margem **do SETUP** + bloco mensalidade separado | só sobre o SETUP |
| Só Mensal (`recurring_only`) | apenas mensalidade/dia/duração | **sem** bloco tabela/margem |

No create, `payment_plan.one_time_amount` é enviado igual ao `table_value` (planejado abre valendo tabela; o fechado só muda no FecharNegocio). `total_value` deixa de ser enviado pelo front — o backend calcula (`_enforce_commercial_total`).

No **FecharNegocioModal**, `payment_plan.one_time_amount` é sempre espelhado do input `closed_value` (o backend rejeita divergência com 400 — §2.3-b); `plan_type` só oferece Único/Setup+Mensal; campos de mensalidade herdados readonly para operator (§2.3-b2 — divergência seria 403), com nota "mensalidade não tem desconto"; gestor pode editar com aviso de audit.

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
Tratamento de erro no modal: **403** → toast com a mensagem do backend (piso → "requer gestor"; mensalidade alterada → idem), modal aberto; **400** → toast com `error` do backend. Antes do submit, se `closed_value < floor_value`, aviso inline âmbar "Abaixo do piso autorizado (R$ X) — será exigido perfil de gestor".

**Badge % desconto** (só `status === 'approved' && discount_pct !== null`): `−12.5%` (variant warning) para desconto; `+3.0%` (variant success) quando fechou acima da tabela. Valores em `<Sensitive>`.

Propostas legadas (`table_value === null`): modal de fechamento mostra "Sem valor de tabela registrado", pula nota de piso, e o approve segue sem validação de piso (backend idem).

### 4.4 **[NOVO — R9] `sales/page.tsx` (rota `/sales`, órfã da sidebar mas roteável)**

É exatamente a UI do bypass R6/R8 e ficou fora do pacote F2 na v2. Entra no F2 com três mudanças mínimas:
1. **Approve:** remover `'approve'` do `handleAction` (L210-214); o botão de aprovar passa a abrir o `FecharNegocioModal` (import do componente de `crm/`). Nenhum caminho do front chama `POST /approve/` sem passar pelo modal.
2. **Edição:** o modal de edição local (L186-208) **deixa de enviar `total_value`** no body do PATCH (o campo vira display readonly com nota "valor muda pelo fechamento"); mantém title/notes/valid_until/etc. Sem isso, pós-B2 o PATCH de operator em proposta com tabela viraria 400 com o toast genérico "Erro ao salvar proposta".
3. **Trava visual:** botão Editar desabilitado quando `status ∈ {approved, converted}` (espelha §2.7-a; evita 403 surpresa).

Decisão: **não** remover a página nesta parte (fora de escopo; é rota funcional em prod) — apenas alinhá-la ao contrato novo. Remoção/unificação com a aba Propostas fica como débito registrado.

---

## 5. Plano de testes e gates

### 5.1 Backend — `backend/sales/tests/test_proposta_planejado_realizado.py` (novo)
Padrão do módulo: fixtures no estilo `test_v32_ajustes_proposta.py` (`make_proposal`, `admin_client`, `manager_client` + adicionar `operator_user/operator_client` e um segundo operator p/ contornar S7B.3 nos cenários de ataque), `@pytest.mark.django_db`, asserts com `, r.data`.

| Grupo | Casos |
|---|---|
| Criação (planejado) | POST com `table_value`/`discount_margin_pct`/`inclusions` persiste e retorna; `floor_value` correto; `inclusions` status inválido → 400; `discount_margin_pct` 101 → 400; Só Mensal sem tabela OK |
| Semântica por forma (D2) | Único: `total_value == one_time_amount`; Setup+Mensal: tabela=SETUP, `recurring_amount` intacto; recurring_only: `total_value == 0`, `discount_pct` null pós-fechamento |
| Approve com payload | aplica `closed_value` → `total_value` e `one_time_amount` atualizados E IGUAIS (invariante §2.3-b), `closed_value_at` setado; comissão ClientCost = 10%+5% **do fechado**; plan final gravado (modo/split/entry); card → `coleta_de_dados` |
| **Reconciliação (R2)** | `one_time_amount` divergente de `closed_value` → **400** (mesmo manager); ausente → forçado = `closed_value`; `plan_type='recurring_only'` no fechamento → **400**; operator com `closed_value`=piso + `one_time_amount` menor → **400** |
| **Recorrência no fechamento (R7)** | Setup+Mensal planejado 5000/mês: operator fecha com payload `recurring_amount=500` → **403** + `AuditLog proposal_recurring_change_denied` + plano intacto; manager idem → **200** + `AuditLog proposal_recurring_changed_at_close` com old/new; payload com recorrência IGUAL → 200 sem audit de recorrência; payload sem campos recorrentes → herda planejado; one_time puro → setup_plus_recurring (adição) → 200 p/ operator |
| Piso (D4) | operator abaixo do piso → **403** + nada muda (status sent, sem comissão, sem `closed_value_at`); manager abaixo → **200** + `AuditLog proposal_closed_below_floor`; operator no piso exato → 200; legada sem tabela → sem check |
| **Piso sem payload (R6/R8)** | manager PATCHa `one_time_amount` p/ abaixo do piso em `sent` (permitido + `AuditLog proposal_value_changed`) → segundo operator chama approve `{}` → **403** (piso validado no valor efetivo, nada muda); manager approve `{}` na mesma → **200** + `closed_value_at` setado + `AuditLog proposal_closed_below_floor` + `proposal_closed(implicit)`; proposta com tabela acima do piso + approve `{}` → 200 + `closed_value_at` setado + `discount_pct` calculado (badge/avg funcionam) |
| **Congelamento de valor (R8)** | operator PATCH `total_value` ou `payment_plan.one_time_amount`/`plan_type` divergente em proposta com tabela `sent` → **400**; mesmo PATCH em `draft` → 200; manager em `sent` → 200 + `AuditLog proposal_value_changed`; proposta legada (sem tabela): operator PATCH valor em sent → 200 (comportamento atual) + `AuditLog proposal_value_changed` |
| **Trava pós-fechamento (R1)** | PATCH em approved com `payment_plan`/`total_value`/`status`/`table_value` → **403** para operator/manager/admin, valores intactos; PATCH em approved só com `notes` → 403 p/ operator, **200 + AuditLog `proposal_locked_update`** p/ gestor; PATCH `{'status':'negotiation'}` em approved → 403 |
| **Guard de status (R3)** | PATCH `{'status':'approved'}` em sent → **400** para qualquer role (sem comissão, sem Customer); PATCH `{'status':'negotiation'}` em sent → 200 |
| **Margem (R4)** | operator PATCH `discount_margin_pct` em draft → 200 + `AuditLog proposal_margin_changed`; operator PATCH margem em sent → **400**; manager em sent → 200 + audit old/new |
| Payload inválido | `payment_plan` sem `closed_value` → 400; `closed_value` ≤ 0 → 400; entrada ≥ total → 400 |
| Retrocompat | approve `{}` em proposta **legada** (`table_value` null) = fluxo atual byte a byte (status, Customer, comissão sobre total_value, `closed_value_at` **null**, zero audits novos); suíte existente (`test_sales.py`, `test_v32_*`, `test_services_and_payment_plan.py`) verde **sem edição** |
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
Gate: `cd "C:/Users/Wladimir/inova-erp-feat-proposta/frontend" && npx tsc --noEmit` (+ `npx next lint` antes do PR). Verificação manual guiada: forma-primeiro (campos fechados até escolher), piso ao vivo, fluxo FecharNegocio 403 (piso e mensalidade), botão Editar desabilitado em approved, **rota `/sales` abre o mesmo modal e o edit não envia `total_value`** (R9).

---

## 6. Pacotes de trabalho (ordem: B1 → B2 → F1 → F2; F1 pode paralelizar com B2 após B1)

### B1 — Modelo + migration + serializer (fundação)
**Arquivos:** `backend/sales/models.py` · `backend/sales/migrations/0038_proposal_planejado_realizado.py` · `backend/sales/serializers.py` · `backend/sales/tests/test_proposta_planejado_realizado.py` (grupos Criação/Semântica/discount_pct/Margem-R4/**Congelamento-R8**/Guard-status-R3)
**Entrega:** §1 completo (campos + choices + properties) + §3 completo — guard de transição de status (§3.2-c), congelamento+audit de tabela/margem (§3.2-d/R4) **e de total_value/one_time_amount/plan_type (§3.2-d/R8, incl. `proposal_value_changed`)**, validações (§3.2-e).
**Critérios de aceite:**
- [ ] `makemigrations --check --dry-run` limpo; migration é só `AddField`
- [ ] POST proposta com tabela/margem/inclusos persiste; GET retorna `floor_value` calculado e `discount_pct: null`
- [ ] `inclusions` status inválido → 400; margem fora de [0,100] → 400
- [ ] `closed_value_at`/`floor_value`/`discount_pct` rejeitados como input (read-only)
- [ ] PATCH `{'status':'approved'}` → 400 (R3); PATCH margem por operator fora do draft → 400 (R4)
- [ ] **PATCH `total_value`/`one_time_amount`/`plan_type` divergente por operator fora do draft em proposta com tabela → 400; por gestor → 200 + `AuditLog proposal_value_changed`; em legada → 200 + audit (R8)**
- [ ] Suíte `sales/` inteira verde (retrocompat) via wrapper Docker

### B2 — Approve + piso (com e sem payload) + travas + F4 transitório + indicador (depende de B1)
**Arquivos:** `backend/sales/views.py` (`approve`, `_validate_closing_payload`, `_apply_closing_payload`, `update` com lock §2.7-a, stats) · `backend/finance/services.py` (§2.9) · `backend/sales/tests/test_proposta_planejado_realizado.py` (grupos Approve/Reconciliação/**Recorrência-R7**/Piso/**Piso-sem-payload-R6**/Trava/Retrocompat) · `backend/finance/tests/test_f4_proposta_modos_novos.py` (novo)
**Entrega:** §2 completo — payload opcional com reconciliação R2, **guard da recorrência R7 (403 operator / 200+audit gestor)**, **guard do piso sobre o valor EFETIVO em todo approve com tabela, payload ou não (R6/R8)**, **fechamento implícito sem payload (`closed_value_at` + `proposal_closed`, R6)**, aplicação no atomic antes das comissões, reuso de `_enforce_commercial_total`, trava pós-fechamento R1, audits (`proposal_closed`/`proposal_closed_below_floor`/`proposal_close_below_floor_denied`/`proposal_recurring_changed_at_close`/`proposal_recurring_change_denied`/`proposal_locked_update`), regra transitória do F4 (R5), `avg_discount_pct` no stats.
**Critérios de aceite:**
- [ ] Approve com payload: comissão sobre o **fechado**; invariante `total_value == one_time_amount == closed_value` no banco
- [ ] `one_time_amount` divergente → 400; `recurring_only` no fechamento → 400 (R2)
- [ ] **Recorrência divergente no fechamento: operator → 403 + audit denied; gestor → 200 + `proposal_recurring_changed_at_close` (R7)**
- [ ] operator abaixo do piso → 403 e proposta intacta; manager abaixo → 200 + `proposal_closed_below_floor`
- [ ] **Approve `{}` em proposta com tabela: piso validado no `total_value` corrente (operator 403 se abaixo / gestor 200+audit); `closed_value_at` setado; `discount_pct` visível (R6/R8). Rebaixar valor via PATCH antes NÃO contorna o piso**
- [ ] PATCH pós-approve: campos comerciais → 403 p/ todos; não-comerciais → 403 operator / 200+audit gestor; regressão de status → 403 (R1)
- [ ] F4 com `one_time_mode` ∈ {entrada_parcelas, metade_entrega, cartao+com} NÃO cria/planeja invoices do único + audit de skip; modos legados intactos (R5)
- [ ] Approve `{}` em proposta **legada** → resposta e efeitos idênticos a hoje, `closed_value_at` null (nenhum teste existente editado)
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
- [ ] `total_value` não é enviado no create/update (backend calcula)
- [ ] Edição de proposta legada (`table_value` null) abre sem quebrar; dark mode + `<Sensitive>` nos valores

### F2 — Fechar Negócio + badge + saneamento da rota `/sales` (depende de B2 e F1)
**Arquivos:** `frontend/app/(dashboard)/crm/FecharNegocioModal.tsx` (novo) · `PropostasTab.tsx` · `FunilTab.tsx` · **`frontend/app/(dashboard)/sales/page.tsx` (R9)**
**Entrega:** §4 lado Realizado — modal mínimo (tabela travada → valor fechado + nota de piso ao vivo → forma final herdada/editável, `one_time_amount` espelhando `closed_value`, mensalidade readonly p/ operator, sem opção Só Mensal) chamando approve com payload; ações "Aprovar" (inline + drawer + funil **+ `/sales`**) passam a abrir o modal; badge % desconto; botão Editar desabilitado em approved/converted (CRM **e** `/sales`); edit da `/sales` sem `total_value` no PATCH (§4.4).
**Critérios de aceite:**
- [ ] `npx tsc --noEmit` limpo
- [ ] Modal carrega tabela/piso readonly e herda o payment_plan planejado como forma final default; mensalidade readonly p/ operator com nota D2
- [ ] `closed_value` abaixo do piso mostra aviso âmbar antes do submit; 403 do backend → toast com a mensagem sem fechar o modal; 400 → toast com o erro
- [ ] Sucesso → toast, refresh da lista/funil, proposta approved com badge `−X%` (ou `+X%`)
- [ ] Proposta legada: modal funciona sem tabela ("Sem valor de tabela registrado") e aprova sem nota de piso
- [ ] **`/sales`: botão de aprovar abre o mesmo FecharNegocioModal; `handleAction` não tem mais 'approve'; edit não envia `total_value`; Editar desabilitado pós-fechamento (R9)**
- [ ] Nenhum caminho restante no frontend chama `POST /approve/` sem passar pelo modal — **verificável por grep: única ocorrência de `/approve/` fora do FecharNegocioModal = zero**

---

## 7. Fora deste plano (guardrails)
- Geração CORRETA de faturas pelos modos novos / taxas de cartão / parcela com gatilho → fase Financeiro/Operacional (aqui: captura do dado + **skip auditado no F4**, §2.9).
- `ContractPaymentPlan` não muda.
- Comissão do Só Mensal (B3) — pendência de negócio, não implementar.
- KPIs completos de dashboard — só o `avg_discount_pct` mínimo no stats (B2).
- Action de "des-aprovar"/reverter fechamento — fora de escopo (a trava §2.7 não tem bypass; se o negócio pedir, será action explícita futura).
- Remoção/unificação da rota `/sales` com a aba Propostas — débito registrado (R9 só a alinha ao contrato novo).
- NUNCA push; branch fixa `feat/proposta-planejado-realizado`; migrations só aditivas.
