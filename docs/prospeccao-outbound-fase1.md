# Prospecção Fria Outbound — Fase 1 (contrato da API)

Base: `/api/v1/sales/prospects/`. Autenticação: `Authorization: Bearer <access token>` (pipeline) ou cookie `access_token` + `X-CSRFToken` (tela). Erros de validação seguem o formato padrão do DRF (`{"campo": ["mensagem"]}`).

## 1. Funil outbound

Um prospect é do funil outbound quando a origem é `receita_federal` ou `linkedin_outbound`, **ou** o status é uma das etapas `outbound_*`. O resto é inbound (inclusive `cold_outreach`).

Etapas novas: `outbound_base` (Base), `outbound_prospecting` (Em Prospecção), `outbound_in_conversation` (Em Conversa), `outbound_pre_qualified` (Pré-qualificado), `outbound_meeting_scheduled` (Reunião Agendada), `outbound_meeting_confirmed` (Reunião Confirmada). Depois delas o lead usa as etapas que já existiam (`meeting_1_done`, `no_show`, `follow_up`, `won`, `lost`, `opt_out`) e continua no funil outbound pela origem.

Campos novos do prospect: `cnpj`, `segment`, `city`, `state`, `website`, `outbound_channel` (`email|whatsapp|phone|social_selling|multi`), `last_contact_at`, `opt_out_requested`, `opt_out_at` (somente leitura), `enriched_at` (somente leitura), `enrichment_data` (somente leitura) e `funnel` (`inbound|outbound`, calculado).

Listagem (`GET /prospects/`) e `GET /prospects/pipeline/`:

| Parâmetro | Regra |
|---|---|
| `funnel` | `inbound` (padrão quando ausente), `outbound` ou `all`. Outro valor: 400. |
| `segment`, `city` | igualdade sem diferenciar maiúsculas |
| `cnpj` | com 14 caracteres válidos: igualdade no formato canônico (com ou sem pontuação); senão busca parcial |
| `outbound_channel` | igualdade |
| `status` | como antes |

Detalhe, edição e ações por id **não** filtram por funil. A **listagem não traz `enrichment_data`** (até 32 KB por lead): a ficha busca o detalhe por id (`GET /prospects/<id>/`).

**Opt-out:** marcar `opt_out_requested` (ou mover para `status=opt_out`) é livre para quem edita o lead. **Retirar** (true → false) só admin ou gerente; outro papel recebe 400 no campo `opt_out_requested` ("Só administradores e gerentes podem retirar o opt-out."). As duas transições são auditadas (`prospect_opt_out_set` / `prospect_opt_out_revoked`, com o valor anterior e o novo de `opt_out_requested` e `opt_out_at`). A migration `0039` preencheu a flag e a data dos registros que já estavam em `status=opt_out`.

**Lista de supressão pseudonimizada (sobrevive a exclusão e anonimização):** o opt-out não vive só no registro. Sempre que um prospect é salvo com opt-out, os identificadores dele (CNPJ canônico; e-mail minúsculo, de topo e do enrichment, menos o descartado; telefones nacionais, de topo e do enrichment) entram na tabela `prospect_opt_out_suppressions`, **só como SHA-256 de `"<tipo>:<valor normalizado>"`** (sem segredo, para o hash não mudar se a `SECRET_KEY` girar; nenhum valor em claro). É **pseudonimização, não anonimização**: sem segredo, telefone e CNPJ são reversíveis por força bruta (o espaço de valores é pequeno) e com `prospect_id` sem chave estrangeira. Por isso:
- `DELETE /prospects/<id>/` (auditado como `prospect_deleted`, com a informação de se tinha opt-out) não apaga a supressão;
- a anonimização do cliente grava a supressão dos prospects vinculados e do próprio cliente (documento, e-mail, telefone; `origin=anonymize`) antes de limpar os dados, e também limpa `enrichment_data`, `cnpj` e `website` dos prospects;
- retirar o opt-out apaga só as linhas daquele prospect (`origin` `opt_out`/`backfill`); a supressão de outro registro com o mesmo identificador e a da anonimização continuam;
- a ingestão, o CSV do discador e as automações do n8n consultam a tabela pelos hashes do lote ou da página (nunca a tabela inteira). A migration `0040` gravou as linhas dos opt-outs que já existiam (`origin=backfill`).

**Viewer:** em lead outbound, ou em qualquer lead com `enrichment_data` não vazio (para um PATCH de origem ou status não desmascarar), `contact_email`, `contact_phone` e, no `enrichment_data`, `contact.email`, `contact.mobile`, `contact.landline` e `google_maps.phone` saem mascarados, e o `enrichment_data` só traz as chaves do schema canônico (extras como `contact.email_original` não saem). Lead inbound do viewer fica como antes.

**Telefone normalizado** (vale para índice de opt-out, lista de supressão, ingestão/E.164, CSV e n8n): só dígitos, sem zeros à frente e sem o 55 do país; o resultado vale com 10 ou 11 dígitos (DDD + número). Celular antigo sem o nono dígito (10 dígitos com o 1º dígito depois do DDD entre 6 e 9) ganha o 9: `(16) 8168-0012` e `(16) 98168-0012` são o mesmo número. Fixo (1º dígito 2 a 5) não muda.

## 2. `POST /prospects/outbound-ingest/`

Permissão: admin, ou manager/operator do setor comercial. Viewer, partner e outros setores: 403. Sem login: 401. Limite: 120 chamadas por hora por usuário. Corpo com `Content-Length` acima de **4 MB**: 413, sem ler o corpo.

### Requisição

```json
{ "prospects": [ { ... }, ... ], "dry_run": false }
```

- `prospects`: lista de 1 a 200 objetos. Sem a chave, não-lista, lista vazia, mais de 200 itens ou item que não é objeto: **400** (nada é gravado).
- `dry_run`: booleano, padrão `false`. Com `true`, faz todo o planejamento e não grava nada (nem atividade, nem auditoria).

### Item

| Campo | Regra |
|---|---|
| `company_name` | obrigatório, até 200 |
| `contact_name` | até 200 |
| `contact_email` | e-mail válido, até 254 |
| `contact_phone` | até 20; gravado em **E.164** (`+55DDDNÚMERO`) quando dá para normalizar, senão como veio |
| `cnpj` | 14 caracteres (12 números ou letras + 2 números), com ou sem pontuação. Gravado como `XX.XXX.XXX/XXXX-XX` |
| `segment`, `city` | até 100 |
| `state` | sigla de UF (maiúsculas) |
| `website` | http(s); sem esquema recebe `https://` |
| `outbound_channel` | `email`, `whatsapp`, `phone`, `social_selling`, `multi` |
| `source` | `receita_federal` (padrão) ou `linkedin_outbound` |
| `enriched_at` | ISO 8601; padrão = agora; data no futuro vira agora (aviso) |
| `enrichment_data` | objeto (ver abaixo); até 32 KB depois de normalizado |

`null` em campo opcional vale como ausente. Qualquer outro campo (`status`, `assigned_to`, `referred_by`, `temperature`, `opt_out_*`...) é ignorado. Erro num item não impede os outros.

**Derivação** quando o campo de topo vem vazio: `cnpj ← company.cnpj`; `segment/city/state ← company.*`; `website ← contact.website`; `contact_email ← contact.email`, a não ser que `email_status` seja `accounting_discarded` ou `invalid`; `contact_phone ← contact.mobile → contact.landline → google_maps.phone` (o primeiro válido); `contact_name ← linkedin.decision_makers[0].name → contact.partners[0] → company_name`.

**`enrichment_data`** é gravado em 5 blocos, sempre com todas as chaves (bloco ausente vira bloco vazio):

- `company`: segment, city, state, opening_date, years_open, company_size_rfb, registration_status, establishment_type, legal_nature, share_capital, tax_regime, full_address, cnpj, cnae_main, cnae_description
- `contact`: partners[], landline, mobile, has_whatsapp, email, email_verification, email_status, website
- `google_maps`: profile_url, profile_name, rating, reviews_count, has_website, phone, category, opening_hours
- `linkedin`: company_url, company_name, employee_range, decision_makers[{name, role, url}], partners_profile, posts_summary, last_post_date
- `instagram`: handle, profile_url, bio, bio_links[{label, url, display}], last_post_date, last_post_summary, owner_handle, owner_url

Texto é aparado e limitado, sem caracteres de controle (quebra de linha só nos textos longos); número ou booleano inválido vira `null`; URL que não seja http(s) vira `''` (barra `javascript:`); listas com até 20 itens; chaves extras com valor simples são mantidas (`opening_display`, `email_original`); blocos desconhecidos são descartados. `email_status` conhecidos: `domain_company`, `gmail_match`, `gmail_generic`, `accounting_discarded`, `domain_mismatch`, `invalid`, `missing`.

### Regras

Ordem de decisão por item: opt-out → já é cliente → lead inbound → atualização do outbound existente → criação.

1. **Opt-out (LGPD):** o item é pulado (`skipped_opt_out`) se o CNPJ, um e-mail ou um telefone dele (inclusive celular, fixo e telefone do Maps do enrichment) bater com um prospect que tem `status=opt_out` ou `opt_out_requested=true`, ou com a lista de supressão (registro já excluído ou anonimizado; nesse caso `prospect_id` pode apontar para um registro que não existe mais, ou ser `null`). Telefones são comparados só pelos dígitos nacionais (sem +55 e sem 0). E-mail marcado como descartado não conta. Registro com opt-out nunca é alterado pela ingestão.
2. **Já existe fora do outbound → `skipped_existing`** (nada é alterado):
   - `reason: "ja_e_cliente"` quando um cliente (`Customer`) tem o mesmo CNPJ no documento (formatado ou só dígitos) ou o mesmo e-mail; o item traz `customer_id`;
   - `reason: "lead_inbound"` quando um prospect do funil inbound casa por CNPJ ou e-mail; o item traz o `prospect_id` dele. A ingestão **nunca altera** lead inbound.
3. **Chave de idempotência:** CNPJ canônico; sem CNPJ, o e-mail (sem diferenciar maiúsculas); sem os dois, cria e avisa `sem_chave_de_deduplicacao`.
4. **Outbound já existe → `updated`:** preenche só os campos de topo vazios (`fields_filled`); mescla o `enrichment_data` por bloco e chave (valor novo não vazio substitui; vazio não apaga); `enriched_at` fica com o mais recente. Se o `enriched_at` recebido for mais antigo que o gravado, o enrichment não muda e vem o aviso `dados_mais_antigos_que_os_do_crm`. Nunca muda status, origem, temperatura, nome da empresa nem responsável.
5. **Não existe → `created`:** `status=outbound_base`, `temperature=cold`, `created_by` = usuário do token, atividade "Lead outbound importado — <empresa>".
6. Mesmo CNPJ ou e-mail duas vezes no lote: o segundo vira erro "duplicado no lote (item N)".
7. CNPJ com dígito verificador inválido não bloqueia: aviso `cnpj_dv_invalido` (o exemplo do PDF, `05.549.093/0001-80`, cai aqui).
8. Gravação concorrente do mesmo CNPJ: o item relê o registro e vira `updated` (ou `skipped_existing`, se for lead inbound). Falha de banco num item vira erro só daquele item; os outros seguem.
9. Execução real grava auditoria `prospect_outbound_ingest` com as contagens e os ids criados e atualizados.

### Resposta (200)

`created`, `updated`, `skipped_opt_out` e `skipped_existing` são inteiros. `prospect_id` é `null` nos `created` de dry-run.

```json
{
  "dry_run": false,
  "total": 3,
  "created": 1,
  "updated": 0,
  "skipped_opt_out": 1,
  "skipped_existing": 0,
  "errors": [
    {"index": 2, "cnpj": "", "company_name": "Empresa Exemplo",
     "errors": {"contact_email": ["Insira um endereço de email válido."]}}
  ],
  "items": [
    {"index": 0, "action": "created", "prospect_id": 123,
     "cnpj": "05.549.093/0001-80",
     "company_name": "Rodomacro Transportes Rodoviários Ltda",
     "warnings": ["cnpj_dv_invalido"]},
    {"index": 1, "action": "skipped_opt_out", "prospect_id": 46,
     "cnpj": "", "company_name": "Outra Empresa", "warnings": [],
     "matched_by": "phone"},
    {"index": 2, "action": "error"}
  ]
}
```

Item `updated` traz também `"changed": true|false` e `"fields_filled": ["segment", ...]`. Item `skipped_existing` traz `"reason"` e `"customer_id"` ou `"prospect_id"`.

## 3. `GET /prospects/discador-csv/`

Permissão: a mesma do export LGPD de clientes (admin; manager/operator do comercial ou sem setor). Viewer, partner e outros setores: 403. Limite: 60 por hora por usuário. Cada exportação grava auditoria `prospect_discador_export` (número de linhas e filtros).

| Filtro | Regra |
|---|---|
| `status` | um ou vários separados por vírgula. Padrão: as 6 etapas `outbound_*` + `no_show` + `follow_up`. Status desconhecido: 400 |
| `segment`, `city` | igualdade sem diferenciar maiúsculas |
| `outbound_channel` | igualdade. Padrão: só `phone`, `multi` e vazio (quem está na cadência de WhatsApp ou e-mail não vai para o discador) |

Regras: só funil outbound; sempre sem opt-out (status ou flag), mesmo pedindo `status=opt_out`; também fica fora a linha cujo telefone exportado, e-mail (de topo ou do enrichment, menos o descartado) ou CNPJ bate com o opt-out de **outro** registro; telefone = `contact_phone → contact.mobile → contact.landline → google_maps.phone` (o primeiro com 10 ou 11 dígitos nacionais), em **E.164** `+55DDDNÚMERO`; sem telefone válido fica fora; telefone repetido fica só na primeira linha; ordem de criação crescente.

O header `Content-Disposition` é exposto por CORS (`CORS_EXPOSE_HEADERS`). Formato: UTF-8 sem BOM, `text/csv; charset=utf-8`, `Content-Disposition: attachment; filename="discador-outbound-AAAAMMDD-HHMM.csv"`, uma linha por contato, fim de linha `\n`.

```
nome,telefone,empresa,cidade,segmento,cnpj
Rodomacro Transportes Rodoviários Ltda,+5516981680012,Rodomacro Transportes Rodoviários Ltda,Ribeirão Preto - SP,Transporte e logística,05.549.093/0001-80
```

`nome` = nome do contato, ou o da empresa; `cidade` = "Cidade - UF" (só a cidade sem UF). O app separa por `;`, `,` e tab sem tratar aspas, então todo texto sai sem `;`, `,`, tab, quebra de linha e aspas (viram espaço), com espaços colapsados e sem `=`, `+`, `-`, `@` no começo. Nenhum campo precisa de aspas.

## 4. `GET /prospects/outbound-facets/`

Opções completas para os filtros rápidos, sobre todo o funil outbound (mesma permissão de leitura da listagem):

```json
{
  "total": 1500,
  "segments": [{"value": "Transporte e logística", "count": 320}],
  "cities": [{"value": "Ribeirão Preto", "state": "SP", "count": 210}],
  "channels": [{"value": "phone", "label": "Telefone", "count": 900}]
}
```

## 5. n8n

As consultas automáticas do bot do WhatsApp inbound (`n8n/new-leads/` e `n8n/leads/follow-up/`) deixam de fora quem tem `opt_out_requested`, quem casa com a lista de supressão (o cursor de `new-leads` continua andando pela página inteira) e todo lead do funil outbound (pendente: decisão do dono sobre automação no outbound). `n8n/send-email/` interpreta o campo `to` com nome de exibição e lista separada por `,` ou `;` (`Fulano <x@y.com>; z@w.com`) e envia para os endereços extraídos. Recusa com **409** ("Envio bloqueado: destinatário inválido ou que pediu para não ser contatado.") quando alguma parte não dá para interpretar ou quando algum destinatário casa com a lista de supressão ou com prospect em opt-out (e-mail de topo, ou do enrichment quando não descartado), e audita `email_blocked_opt_out` com o e-mail mascarado; nada é enviado. Os demais envios seguem iguais. A busca `n8n/leads/search/` continua achando lead outbound; com o telefone em E.164 ela casa pelos últimos 8 dígitos. Nenhuma resposta do n8n traz `enrichment_data`. Opt-out gravado pelo n8n (`status=opt_out`) é auditado como `prospect_opt_out_set` com o usuário do bot.

## 6. Decisões

- **D1** Funil outbound = origem outbound **ou** status outbound; `cold_outreach` continua inbound.
- **D2** Sem `funnel`, a listagem e o pipeline continuam só inbound; detalhe e edição nunca filtram por funil.
- **D3** Opt-out casa por CNPJ, e-mail **ou** telefone, mesmo quando o item tem CNPJ (conservador, LGPD).
- **D4** CSV com telefone E.164, texto higienizado para o parser do app, etapas ativas e canais de ligação por padrão.
- **D5** Endpoint `outbound-facets` para os filtros rápidos não dependerem dos 500 itens carregados no kanban.
- **D6** CNPJ no formato canônico com pontuação, aceita o alfanumérico; DV inválido é aviso na ingestão e erro só quando um CNPJ novo é digitado no formulário.
- **D7** Contagens inteiras em `created`/`updated`/`skipped_opt_out`/`skipped_existing` (o pipeline faz `int(...)` e ignora chaves que não conhece) e o detalhe em `items`.

- **Supressão por hash sem segredo:** SHA-256 puro de `"<tipo>:<valor normalizado>"`; minimização (sem valor em claro) e estabilidade a troca de `SECRET_KEY`. Lista pseudonimizada: reversível por força bruta para telefone e CNPJ. **Decisão pendente do dono:** trocar por HMAC-SHA256 com chave própria (fora da `SECRET_KEY`, guardada no gerenciador de segredos), que impede a reversão sem a chave ao custo de recalcular a tabela se a chave girar.

Pendências: retirar o opt-out ainda não pede motivo (fase 2); o `dry_run` não é auditado; nomes de sócios e decisores continuam visíveis ao viewer (dado público); corrida entre um PATCH da tela e o opt-out gravado pelo n8n no mesmo lead (o último a gravar vence); aviso na tela quando um lead casa com a supressão.
