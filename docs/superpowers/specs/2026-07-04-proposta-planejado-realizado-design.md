# Design · Proposta em 2 momentos — Planejado × Realizado (Parte 1: Comercial)

> **Data:** 2026-07-04 · **Status:** design validado em protótipo interativo com John (v1→v6) + fluxograma operacional · aguardando revisão do spec
> **Escopo:** `backend/sales/` (Proposal + ProposalPaymentPlan) + frontend do CRM (modal Nova Proposta + fechamento)
> **Fases seguintes (fora deste spec):** Financeiro (custos & provisões, faturas pela forma real, taxas) · Operacional (gatilho da entrega) · Jurídico (webhook Autentique) · Dashboard (KPIs completos)

## 1. Problema (achados B1/B2 + processo real)

Hoje a proposta tem **um único valor** (`total_value`): negociar = editar por cima (o valor original some — caso Barter: 57k → 38k, rastro só no audit log). Não existe margem de desconto, não existe registro do que está incluso para o cliente (servidor, domínio, suporte...), e as formas reais de pagamento (50/50 na entrega, entrada X + parcelas Y, cartão com/sem juros) não são representáveis.

O processo real tem **2 momentos comerciais**:
1. **PLANEJADO** — antes da 2ª reunião: proposta com valor de tabela + margem de desconto autorizada (piso).
2. **REALIZADO** — no fechamento: valor fechado de fato + forma final de pagamento → **% de desconto** vira indicador.

## 2. Decisões validadas no protótipo (v1→v6)

| # | Decisão |
|---|---|
| D1 | **Forma de pagamento PRIMEIRO** (Único / Setup+Mensal / Só Mensal), só então os campos de valores abrem, adaptados à forma |
| D2 | **Desconto/margem**: Único = sobre o valor do projeto · Setup+Mensal = sobre o **SETUP** (mensalidade sem desconto) · Só Mensal = **sem** bloco de desconto |
| D3 | **Realizado é uma tela mínima**: o comercial vê apenas valor de tabela (travado) → valor fechado + forma final. Nada de serviços/custos ali |
| D4 | Abaixo do piso (tabela × (1−margem)) → **exige aprovação do gestor** |
| D5 | Modos do pagamento Único: à vista (PIX) · **50% início + 50% NA ENTREGA** · **entrada X + parcelas Y** (valores livres) · boleto até 12× · **cartão com ou sem juros** |
| D6 | **O que está incluso** para o cliente: itens com estado Incluso / Cliente paga / Não tem (servidor, domínio, suporte, treinamento, +custom) |
| D7 | Indicadores de dashboard: **Planejado × Realizado × % Desconto** (o Resultado do projeto entra na fase Financeiro) |
| D8 | Custos & Provisões são **input do Financeiro** (Parte 3) — fora deste spec |

## 3. Mapeamento no ERP (aproveitar, não refazer)

O ciclo atual **já tem os 2 momentos** — draft/sent/negotiation (planejado) → `approve` (realizado, trava tudo). O que falta é guardar os dois valores e o input do fechamento:

| Momento novo | Mecanismo existente | Ajuste (aditivo) |
|---|---|---|
| Planejado | `Proposal` draft/sent + `ProposalPaymentPlan` + `service_items` | ➕ campos de tabela/margem/inclusos + novos modos no plano |
| Negociação | status `sent/viewed/negotiation` | — (sem mudança) |
| Realizado | action **`approve`** (cria Customer, gera comissão, move card → Coleta de Dados) | O approve ganha **payload de fechamento** (valor fechado + forma final) aplicado ANTES dos efeitos atuais |

**Ponto-chave de compatibilidade:** `total_value` (e `one_time_amount`) passam a significar **o valor FECHADO/corrente**. Todo consumidor existente (comissão 10%+5%, pré-cadastro F4, pipeline, MRR) continua lendo os mesmos campos e passa automaticamente a operar sobre o realizado. O valor de tabela vive em campos **novos** — zero quebra.

## 4. Modelo de dados (aditivo, sem alterar coluna existente)

### 4.1 `Proposal` — campos novos
| campo | tipo | semântica |
|---|---|---|
| `table_value` | Decimal(12,2), null=True | **Valor de tabela**: do projeto (Único) ou do SETUP (Setup+Mensal). Null = proposta legada/Só Mensal |
| `discount_margin_pct` | Decimal(5,2), default 0 | Margem de desconto autorizada (%). Piso = `table_value × (1 − margem/100)` |
| `inclusions` | JSONField, default list | Lista `[{name, status}]` com `status ∈ {incluso, cliente_paga, nao_tem}` (segue o padrão dos JSONFields `scope`/`deliverables` já existentes) |
| `closed_value_at` | DateTimeField, null=True | Quando o fechamento (realizado) foi registrado |

Propriedades derivadas (serializer, read-only): `floor_value` (piso), `discount_pct` = `1 − fechado/tabela` (fechado = `total_value` no Único; `payment_plan.one_time_amount` no Setup+Mensal; null no Só Mensal ou sem tabela).

### 4.2 `ProposalPaymentPlan` — campos novos (modos do pagamento Único)
| campo | tipo | semântica |
|---|---|---|
| `one_time_mode` | Char choices, blank | `avista` · `metade_entrega` (50/50 c/ gatilho na entrega) · `entrada_parcelas` · `boleto` · `cartao`. Blank = legado (comporta-se como hoje) |
| `one_time_entry_amount` | Decimal(12,2), default 0 | Entrada X quando `entrada_parcelas` (parcelas Y = (total−X)/N; N = `one_time_installments` existente) |
| `split_start_pct` | Decimal(5,2), default 50 | % no início quando `metade_entrega` |
| `final_on_delivery` | Boolean, default False | A parcela final vence **no gatilho da entrega** (consumido pela fase Financeiro/Operacional; aqui só registra) |
| `card_interest_mode` | Char choices, blank | `sem` (taxa nossa) · `com` (repassa ao cliente) |
| `card_fee_pct` | Decimal(5,2), default 0 | Taxa da operadora informada na proposta |

> Os campos existentes (`one_time_method/installments/first_due`, `recurring_*`) permanecem e continuam alimentando o F4 como hoje. **A geração de faturas pelos modos novos é da fase Financeiro** — este spec só captura o dado corretamente.

### 4.3 Semânticas por forma
- **Único:** `table_value` = tabela do projeto; fechado = `one_time_amount`/`total_value`.
- **Setup+Mensal:** `table_value` = tabela do SETUP; fechado do setup = `one_time_amount`; mensalidade (`recurring_amount`) **sem desconto** (D2).
- **Só Mensal:** sem `table_value`/margem (D2); nada muda além da UI.

## 5. Fluxo do fechamento (Realizado)

### 5.1 Backend — `approve` estendido
`POST /sales/proposals/{id}/approve/` passa a aceitar payload **opcional**:
```json
{ "closed_value": 38000, "payment_plan": { ...forma final (mesma estrutura do create)... } }
```
Ordem: (1) valida piso; (2) aplica fechamento — atualiza `one_time_amount`/plan e recalcula `total_value` (mecanismo `_enforce_commercial_total` existente), seta `closed_value_at`; (3) segue os efeitos atuais do approve (Customer, comissões — que agora saem **sobre o fechado** ✓, card → Coleta de Dados). Sem payload → approve funciona como hoje (retrocompatível, N8N/testes intactos).

**Guarda do piso (D4):** `closed_value < floor_value` → operator recebe **403** com mensagem "abaixo do piso — requer gestor"; `manager`/`admin` podem aprovar (fica no audit log). Registrar `log_audit('proposal_closed_below_floor')` quando gestor aprovar abaixo do piso.

**Trava pós-fechamento:** já existe (approved bloqueia PATCH) — sem mudança.

### 5.2 % desconto (D7)
Expor `discount_pct` no serializer + badge na UI. Agregado simples no endpoint de stats do CRM (média de desconto das fechadas no período) — o dashboard completo (4 KPIs) fica para a fase Dashboard.

## 6. Frontend (CRM)

1. **Modal "Nova Proposta" reestruturado** (protótipo v6):
   - Título → Serviços → **O que está incluso** (D6: lista padrão servidor/domínio/suporte/treinamento + adicionar item; Incluso/Cliente paga/Não tem) → **Forma de pagamento** (D1: 3 opções, nada pré-selecionado, campos fechados até escolher) → valores adaptados (D2) + modo de cobrança (D5) → "Criar Proposta".
   - Sem campo "Valor Comercial" solto: no Único/Setup+Mensal os campos são **Valor de tabela + Margem (%)** (mostra o piso calculado); Só Mensal só mensalidade/duração/dia.
2. **Fechamento ("Fechar negócio")**: no card do funil e na aba Propostas, o botão de aprovar abre o **modal do Realizado** (D3): tabela travada → **valor fechado** + nota de desconto (dentro/abaixo do piso) + **forma final** (herda a planejada, editável). Confirmar → chama `approve` com o payload.
3. **Badge `% desconto`** na proposta fechada (lista + detalhe).

## 7. Fora de escopo (fases seguintes)
- Faturas pelos modos novos no F4 + taxas de cartão + parcela com gatilho de entrega → **Financeiro/Operacional**.
- Custos & provisões (input do Financeiro) + resumo por fatura → **Financeiro**.
- Comissão de recorrente (**B3** — regra a definir com John: comissão do Só Mensal sai sobre o quê?) → pendência de negócio, não entra aqui.
- KPIs completos no dashboard + fixes B10/B11 → **Dashboard**.
- Webhook Autentique → **Jurídico**.

## 8. Segurança, testes e prod
- Migrations **só aditivas** (2 tabelas alteradas com defaults seguros; nenhuma coluna existente muda de semântica no banco).
- Retrocompat: approve sem payload = comportamento atual; propostas legadas (`table_value` null) não exibem tabela/margem/desconto.
- RBAC: piso enforça por role (operator × manager/admin); tudo com `log_audit`.
- Testes (pytest ≥70%): criação com tabela/margem/inclusos; semântica por forma (D2); approve com payload (aplica fechado + comissão sobre fechado + piso 403/ok por role); retrocompat sem payload; `discount_pct`; serializer. Frontend: `tsc` + lint; fluxo do modal (forma primeiro) e modal de fechamento.

## 9. Arquivos afetados (estimativa)
**Backend:** `sales/models.py` · `sales/serializers.py` · `sales/views.py` (approve) · migration aditiva · `sales/tests/test_proposta_planejado_realizado.py` (novo).
**Frontend:** `app/(dashboard)/crm/ProposalFormModal.tsx` (reestruturação) · componente novo `FecharNegocioModal` · `FunilTab`/`PropostasTab` (botão + badge).
