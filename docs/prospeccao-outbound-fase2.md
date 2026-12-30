# Prospecção Fria Outbound — Fase 2 (Inova Systems Solutions)

**Data:** 30/12/2026  
**Branch:** `feat/prospeccao-outbound-fase2` (base `origin/main` `3ae0dc1`, PR #77 Fase 1 em produção)  
**Status:** Especificação + Implementação por ondas (adaptadores simulados, interruptores DESLIGADOS por padrão). Onda 4 (30/12/2026): IA com modelo de linguagem real atrás de adaptador, tarefas agendadas no Celery beat, conectores HTTP reais (Meta, Retell, Smartlead) e bateria de 75 diálogos — tudo ainda desligado por padrão e **sem nenhuma chamada a modelo ou provedor real feita** (ADR-007 a ADR-011).

---

## 1. PRD Enxuto (Product + JTBD)

### Problema & JTBD
Na Fase 1 (PR #77), o ERP passou a suportar ingestão idempotente de leads outbound, ficha de enriquecimento, funil dedicado, supressão LGPD (`ProspectOptOutSuppression`) e exportação CSV para o Discador manual.  
Na **Fase 2**, o objetivo é dar escala operacional à cadência outbound combinada em 23/12/2026 sem perder governança, compliance (LGPD, Anatel, Meta) nem controle de custos:

- **Quando** um lote diário de prospects entra no funil outbound, **queremos** orquestrar voz IA, WhatsApp Cloud API (em coexistência) e sequência de e-mail 0/1/4/8 sob uma máquina de estados única com exclusividade de canal, tetos diários e interruptores de emergência, **para** atingir a meta de >= 2 reuniões/dia com zero disparos indevidos e total visibilidade de falhas para o operador.

### Escopo da Fase 2
1. **Base comum e governança operacional:** máquina de estados da cadência, exclusividade estrita `voice` x `whatsapp_api`, janelas de horário (`America/Sao_Paulo`), tetos diários por canal, interruptores (global e por canal) **DESLIGADOS por padrão**, opt-out universal reaproveitando `ProspectOptOutSuppression`, painel operacional com falhas visíveis.
2. **Voz IA + Telefonia:** contrato de adaptador de voz + simulador, registro de tentativas/resultados com preenchimento automático de `Prospect.last_contact_at`, registro de autorização explícita para WhatsApp (canal, data, prova).
3. **WhatsApp Cloud API (coexistência) + IA de pré-qualificação + Agenda:** webhook com verificação HMAC-SHA256, adaptador de envio com exigência de opt-in por padrão, IA que segue o roteiro configurável do John identificando-se sempre como **assistente virtual da Inova** (nunca se passando pelo John), handoff para humano, oferta de 2 horários, lembretes anti no-show (imediato, véspera, dia) e recuperação de no-show.
4. **Sequência de e-mail frio 0/1/4/8:** adaptador próprio separado do Resend (Resend continua exclusivo para opt-in na landing page), parada automática em resposta, cadastro na página, agendamento ou opt-out.

### Fora de escopo nesta entrega
- Contratação, criação de contas ou ativação em produção de provedores externos (Twilio, Vapi/Retell, Meta Cloud API, Smartlead/Instantly).
- Disparo real para qualquer lead.
- Publicação/merge em produção sem validação do Giovane e fechamento das pendências do John.

### Critérios mensuráveis de sucesso
- 100% dos canais desligados por padrão após deploy (`global_enabled=False`, `voice_enabled=False`, `whatsapp_enabled=False`, `email_enabled=False`).
- 0 disparos permitidos para leads em `ProspectOptOutSuppression`, fora da janela ou acima do teto diário.
- 0 violações da exclusividade ligação x abordagem fria pela API do WhatsApp.
- 100% de aprovação na bateria de conversas fora do roteiro (opt-out informal, irritação, preço, "é robô?", áudio, fora de assunto, injeção de prompt, horários ambíguos).

---

## 2. Arquitetura (C4 Curto)

### Nível 1 — Contexto
```
[Pipeline RFB/LinkedIn] --(POST outbound-ingest)--> [Inova ERP (Django + Next.js)]
[Operador / John]       <--(CRM + Painel Ops)-----> [Inova ERP]
[Inova ERP]             <--(Adaptador Voz)--------> [Provedor Telefonia/Voz IA (Simulado -> Twilio + Vapi/Retell)]
[Inova ERP]             <--(Webhook + Adaptador)--> [WhatsApp Cloud API Coexistência (Simulado -> Meta)]
[Inova ERP]             <--(Adaptador E-mail)-----> [Ferramenta E-mail Frio (Simulado -> Smartlead/Instantly)]
[Landing Page]          --(Webhook/Lead opt-in)---> [Inova ERP] --(Opt-in)--> [Resend]
```

### Nível 2 — Contêineres / Módulos no ERP
- `sales.models`: `OutboundAutomationConfig`, `OutboundCadence`, `OutboundInteractionLog` (aditivos sobre `Prospect` e `ProspectOptOutSuppression`).
- `sales.outbound_fase2.adapters`: interfaces `VoiceProviderAdapter`, `WhatsAppProviderAdapter`, `EmailProviderAdapter` + implementações `Simulated*`.
- `sales.outbound_fase2.state_machine`: guardas de segurança (kill switches, janela, teto, supressão, exclusividade), transições da cadência, registro de ligação (`last_contact_at`), consentimento WhatsApp e opt-out universal.
- `sales.outbound_fase2.ai_qualifier`: motor determinístico/configurável de pré-qualificação com roteiro do John, identificação obrigatória de assistente virtual, detecção de opt-out informal, defesa contra prompt injection e handoff humano.
- `sales.outbound_fase2.scheduler`: oferta de 2 horários úteis, confirmação, lembretes anti no-show e recuperação de no-show.
- `sales.outbound_fase2.email_sequence`: motor da cadência 0/1/4/8 dias com parada imediata em resposta/cadastro/opt-out.
- `frontend/app/(dashboard)/crm/OutboundOpsTab.tsx`: painel operacional (interruptores, tetos, janela, falhas visíveis, fila de handoff, simulador de conversas).

Acrescentados na Onda 4:
- `sales.outbound_fase2.llm`: `LLMAdapter` + Anthropic Messages, OpenAI Chat Completions e Google Gemini generateContent por HTTP; resolução por ambiente + interruptor do painel; orçamento diário (`OutboundLLMUsageDay`).
- `sales.outbound_fase2.ai_guards` / `ai_engine`: proteções antes e depois do modelo, prompt com o roteiro do John, histórico limitado, nova tentativa única e passagem para humano. `ai_qualifier.evaluate_inbound_message` orquestra (modelo ou regras fixas).
- `sales.outbound_fase2.transport`, `signatures`, `providers`: transporte HTTP da biblioteca padrão com fases (conexão / envio / leitura), assinaturas de webhook (Meta, Retell, Standard Webhooks) e conectores reais.
- `sales.outbound_fase2.automation`, `retry_policy`, `locks`, `tasks`: tarefas do Celery beat (lembretes, e-mail, retentativas seguras) com trava `pg_try_advisory_lock`.
- `sales.outbound_fase2.webhooks`: processamento idempotente (`OutboundWebhookReceipt`) dos webhooks da Meta, Retell e Smartlead.
- `sales.outbound_fase2.llm_battery` + `manage.py outbound_llm_battery`: bateria de 75 diálogos contra o modelo configurado.

---

## 3. ADRs (Architecture Decision Records)

### ADR-001 — Adaptadores plugáveis e Kill Switches desligados por padrão
- **Decisão:** Todo envio externo passa por interfaces de adaptador (`simulated` como padrão) e por um guardião único (`check_dispatch_allowed`) que valida: interruptor global, interruptor do canal, janela de horário (`America/Sao_Paulo`), teto diário, opt-out/supressão e (no WhatsApp) consentimento prévio.
- **Consequência:** Seguro para subir em staging/produção sem risco de disparo acidental; trocar `simulated` por provedor real não altera regras de negócio nem testes de domínio.

### ADR-002 — Exclusividade estrita Ligação x Abordagem Fria API WhatsApp
- **Decisão:** Cada `OutboundCadence` fixa `exclusive_channel` em `voice` ou `whatsapp_api` no primeiro disparo direto. Um lead alocado em `voice` não pode receber abordagem fria da API, e um lead em `whatsapp_api` não pode receber ligação. Se um lead de `voice` autorizar explicitamente continuar no WhatsApp durante a ligação (com registro de canal, data e prova), ele pode receber mensagens **autorizadas** de continuidade, nunca entrando na cota fria da API.
- **Consequência:** Cumpre a regra comercial do John e evita abordagem duplicada que queima a reputação do número.

### ADR-003 — Identificação transparente da IA, Opt-in e Opt-out universal (LGPD)
- **Decisão:** A IA sempre se identifica como assistente virtual da Inova (nunca se passa pelo John). O padrão `whatsapp_require_opt_in=True` exige registro de consentimento (`channel`, `granted_at`, `proof`) antes de qualquer envio automático. Qualquer pedido de descadastro (explícito ou informal, em qualquer canal) aciona `trigger_universal_opt_out`, que grava em `ProspectOptOutSuppression` (SHA-256), marca `Prospect.opt_out_requested=True`, para a cadência e a sequência de e-mail e registra auditoria.

### ADR-004 — Telefonia e Voz IA no Brasil (Anatel dez/2026)
- **Pesquisa e fontes (verificadas em 30/12/2026):**
  - **Anatel / 0303 / Origem Verificada / MP 1.396/2026:** O prefixo **0303 tornou-se facultativo desde agosto de 2025** (VulcaNet, 22/12/2026: `vulcanet.com.br/blog/0303-nao-me-perturbe-e-origem-verificada/`). Em vigor estão: **Origem Verificada (STIR/SHAKEN)** para autenticação/identificação da empresa chamadora, **Não Me Perturbe** (obrigatório para telecom/consignado; boa prática respeitar opt-out imediato em B2B) e **MP 1.396/2026** (combate a uso abusivo de linhas e chamadas mudas/curtas). Exige CNPJ ativo e cadastro de número verificado junto à operadora/provedor.
  - **Telefonia Brasil (Twilio Programmable Voice, tabela dez/2026 — `twilio.com/en-us/voice/pricing/br`):** chamada para fixo BR **US$ 0,0310/min**, para celular BR **US$ 0,0663/min**; aluguel de número local **US$ 4,25/mês** ou móvel **US$ 8,00/mês** (BYOC SIP trunk US$ 0,0040/min se usar operadora nacional STIR/SHAKEN).
  - **Orquestrador de Voz IA (dez/2026 — `aliteq.com/ai-voice-agent-cost-per-minute`):** Vapi (~US$ 0,05/min plataforma + STT/TTS/LLM ~US$ 0,06/min = ~US$ 0,11/min sem telefonia BR), Retell (~US$ 0,055/min + stack = ~US$ 0,11/min), ElevenLabs Agents (~US$ 0,08/min + LLM). Somando telefonia celular BR (~US$ 0,0663/min), o custo real all-in fica em **~US$ 0,15 a US$ 0,18/min** (ou ~US$ 0,11–0,14/min com SIP trunk BR local).
- **Recomendação:** Arquitetura desacoplada **Retell ou Vapi + Twilio BR (ou SIP Trunk nacional com Origem Verificada)** via adaptador. Começar em piloto pequeno antes de escalar para 120 ligações/dia.

### ADR-005 — WhatsApp Cloud API em Coexistência (Meta out/2026)
- **Pesquisa e fontes (verificadas em 30/12/2026):**
  - **Coexistência (Bevits guia 2026 — `bevits.com/pt-br/blog/whatsapp-coexistencia/`):** permite usar WhatsApp Business App no celular e Cloud API no mesmo número, mantendo contatos e até 6 meses de histórico individual (grupos ficam só no app). Limite fixo de **20 msg/s**; o celular precisa abrir o app pelo menos a cada **14 dias** para não perder a vinculação.
  - **Política de opt-in da Meta:** exige autorização prévia verificável antes de iniciar conversa ativa (template). Enviar abordagem fria sem opt-in gera denúncias, queda de qualidade e banimento do número/WABA.
  - **Tabela Meta Brasil vigente desde 01/10/2026 (`developers.facebook.com/documentation/business-messaging/whatsapp/pricing`, resumo BRL TabNews dez/2026):**
    - Marketing: **R$ 0,3217 / mensagem entregue**
    - Utilidade: **R$ 0,0350 / mensagem** (voltou a ser cobrado mesmo dentro da janela desde 01/10/2026)
    - Autenticação: **R$ 0,0350 / mensagem**
    - Serviço (resposta livre na janela de 24h): **1.000 grátis/mês por número**, depois **R$ 0,0350 / mensagem**
  - **Requisitos:** Conta Meta Business verificada (CNPJ da Inova), número dedicado com WhatsApp Business App ativo, templates aprovados pela Meta.
- **Recomendação:** Usar **Meta Cloud API direta** (sem markup de BSP) em coexistência, **estritamente com opt-in registrado** (ligação ou landing page).

### ADR-006 — E-mail Frio vs Transacional (Opt-in)
- **Pesquisa e fontes (verificadas em 30/12/2026):**
  - **Resend:** proíbe expressamente e-mail frio e listas raspadas/compradas; manter **exclusivo** para quem se cadastra na landing page (confirmação, lembretes).
  - **Ferramentas que permitem e-mail frio B2B (`growthcentr.com/instantly-vs-smartlead-b2b-cold-email/`, set/2026):**
    - **Smartlead Base:** **US$ 39/mês** (caixas ilimitadas, warmup incluso, API forte para integrar ao ERP).
    - **Instantly Growth:** **US$ 47/mês** (caixas ilimitadas, warmup incluso, UX focada em founder).
  - **Infraestrutura obrigatória:** 1 domínio secundário dedicado (nunca o domínio principal da Inova), 2 a 3 caixas (Google Workspace / Zoho / MXroute, ~US$ 6–18/mês), SPF + DKIM + DMARC configurados, descadastro em 1 clique (RFC 8058), taxa de spam < 0,1%, rampa de aquecimento 20 -> 50 -> 100 -> 200 envios/dia.
- **Recomendação:** **Smartlead Base (US$ 39/mês)** + domínio secundário com 3 caixas + Resend (free tier até 3.000/mês) só para opt-in.

### ADR-007 — IA real de conversa: modelo de linguagem atrás de adaptador, com proteções antes e depois
- **Contexto:** a revisão de 30/12/2026 confirmou que `ai_qualifier.py` era regra e texto fixo, sem modelo de linguagem.
- **Decisão:**
  - Interface `LLMAdapter` com três provedores por HTTP da biblioteca padrão (sem SDK nem dependência nova): Anthropic Messages (`POST https://api.anthropic.com/v1/messages`, `x-api-key`, `anthropic-version: 2023-06-01`), OpenAI Chat Completions (`POST https://api.openai.com/v1/chat/completions`, `Bearer`, `max_completion_tokens`, `response_format: json_object`) e Google Gemini (`POST .../v1beta/models/{modelo}:generateContent`, chave no cabeçalho `x-goog-api-key`, `responseMimeType: application/json`).
  - Configuração só por ambiente: `OUTBOUND_LLM_PROVIDER`, `OUTBOUND_LLM_MODEL`, `OUTBOUND_LLM_API_KEY`, `OUTBOUND_LLM_TIMEOUT_SECONDS` (10 s), `OUTBOUND_LLM_MAX_OUTPUT_TOKENS` (400), `OUTBOUND_LLM_DAILY_TOKEN_BUDGET` (300 mil), `OUTBOUND_LLM_DAILY_CALL_LIMIT` (400), `OUTBOUND_LLM_HISTORY_TURNS` (12), `OUTBOUND_LLM_MAX_REPLY_CHARS` (600). A chave nunca vai para banco, log, mensagem de erro, painel ou relatório.
  - O modelo só é usado com o interruptor novo `ai_llm_enabled` ligado no painel (desligado por padrão) **e** a configuração completa. Sem isso, a conversa segue pelas regras fixas atuais (reserva) e o motivo fica no log (`engine` e `fallback_reason` no registro da mensagem recebida + linha "modo reserva (regras fixas)" no logger `sales.outbound`).
  - Proteções **antes** do modelo (resposta fixa, modelo nem é chamado): lead já descadastrado (silêncio), descadastro explícito ou informal (sempre primeiro, mesmo misturado com injeção), conversa já com humano (silêncio), injeção de prompt, irritação forte/ameaça legal, áudio/arquivo, pedido explícito de humano. Antes de ir ao modelo, CPF, CNPJ, telefone, cartão e e-mail são mascarados e a mensagem é limitada a 1.500 caracteres. As comparações usam texto normalizado (NFKC, sem caracteres invisíveis, letras parecidas de outros alfabetos trocadas pelas latinas), para não serem dribladas. A detecção de injeção na entrada é só a primeira camada (paráfrases passam); a proteção que vale é a validação da saída.
  - Saída **estruturada e validada**: JSON com `intent`, `reply_text`, `action` (reply, ask_question, offer_slots, confirm_slot, clarify_slot, handoff_human, close_politely, opt_out), `slot_index`, `handoff_human`. Proteções **depois**: nunca se passar pelo John, nunca negar ser assistente virtual, nunca preço/valor/desconto/gratuidade, só os 2 horários do sistema (o modelo não escreve horários ao oferecer: o sistema acrescenta), confirmação só de horário oferecido (texto de confirmação é fixo), sem link, sem número longo, sem vazar instruções (marcador interno no prompt), tamanho máximo. A identificação "assistente virtual" é acrescentada quando falta (primeira resposta e "é robô?"). Saída inválida: 1 nova tentativa com o motivo; inválida de novo → humano.
  - Orçamento: reserva atômica (chamada + tokens estimados) antes de cada chamada; estouro → humano. Qualquer falha (tempo esgotado, erro HTTP, JSON inválido duas vezes, orçamento) passa a conversa para humano, envia uma mensagem de espera fixa e grava um registro `llm_*` com status `failed`, visível no painel.
- **Comparação de custo** (preços oficiais consultados em 30/12/2026, US$ por 1 milhão de tokens):

  | Modelo | Entrada | Saída | Custo estimado no volume alvo* | Fonte |
  |---|---|---|---|---|
  | Anthropic Claude Haiku 5.5 | 0,10 | 0,50 | ~US$ 0,70/mês | https://docs.claude.com/en/docs/about-claude/pricing (prompts até 100 mil tokens) |
  | Anthropic Claude Sonnet 5.6 | 2,00 | 10,00 | ~US$ 13/mês | mesma fonte |
  | OpenAI gpt-6-luna | 0,10 | 0,50 | ~US$ 0,70/mês | https://platform.openai.com/docs/pricing (tarifa Short) |
  | Google Gemini 3.1 Flash-Lite | 0,25 | 1,50 | ~US$ 1,70/mês | https://ai.google.dev/gemini-api/docs/pricing |
  | Google Gemini 3.5 Flash-Lite | 0,30 | 2,50 | ~US$ 2,30/mês | mesma fonte |

  \* Estimativa própria: 390 leads de WhatsApp/mês × ~6 turnos = ~2.340 chamadas; ~2.200 tokens de entrada (prompt com regras e roteiro + histórico) e ~120 de saída por chamada; sem contar novas tentativas (até +5%). A estimativa da seção 4 (US$ 3 a US$ 12) continua como teto conservador.
- **Qualidade em português: não foi medida nesta rodada.** Nenhum benchmark foi rodado nem inventado.
- **Recomendação:** começar a avaliação por um modelo da faixa mais barata — **Claude Haiku 5.5** (`OUTBOUND_LLM_PROVIDER=anthropic`, `OUTBOUND_LLM_MODEL=claude-haiku-5-5`), com **gpt-6-luna** como segunda opção de mesmo preço — e decidir pela bateria real (`manage.py outbound_llm_battery`) mais a leitura humana das transcrições. Sonnet 5.6 fica como alternativa se os baratos reprovarem (≈20× o custo, ainda ~US$ 13/mês no volume alvo). Os IDs exatos dos modelos devem ser conferidos no painel de cada provedor antes de ligar.
- **Consequência:** a IA real fica pronta para ligar sem deploy de código; até a chave ser configurada e a bateria aprovada, nada muda para o lead (regras fixas).

### ADR-008 — Voz IA: Retell (com número Twilio importado) em vez de Vapi
- **Decisão:** implementar só a Retell (`voice_provider=twilio_retell`). `POST https://api.retellai.com/v2/create-phone-call` com `Authorization: Bearer`, `from_number`, `to_number`, `override_agent_id` (opcional), `metadata.prospect_id`, `retell_llm_dynamic_variables` (empresa e contato) e `idempotency_key`. Webhook com `X-Retell-Signature: v={timestamp_ms},d={hex}` = HMAC-SHA256 de (corpo bruto + timestamp) com a API key, recusando timestamp com mais de 5 minutos (passado ou futuro).
- **Por quê:** (1) a Retell documenta `idempotency_key` (5 a 255 caracteres, deduplica por até 1 hora; confirmado em busca na documentação oficial em 30/12/2026): clique duplo ou nova tentativa depois de tempo esgotado não liga duas vezes — o ERP usa `inova-voice-p{lead}-n{nº do próximo disparo aceito}`; (2) assinatura de webhook com timestamp, que protege contra repetição; (3) aceita número da Twilio importado, mantendo a telefonia BR do ADR-004. A Vapi (`POST https://api.vapi.ai/call`) não teve idempotência nem assinatura com timestamp confirmadas nesta rodada; fica como "não implementada" e o painel recusa selecioná-la.
- **Resultado da ligação:** `call_ended` atualiza o próprio registro do disparo (a ligação não conta duas vezes no teto diário) e aplica `record_call_attempt`; `call_analyzed` lê `call_analysis.custom_analysis_data.opt_out` (descadastro universal) e `whatsapp_authorized` (autorização com prova). **Esses dois campos precisam ser configurados no agente da Retell** (análise pós-ligação).

### ADR-009 — Tarefas agendadas e retentativa segura
- **Decisão:** três tarefas no Celery beat (`CELERY_BEAT_SCHEDULE`, DatabaseScheduler): `sales.outbound.send_meeting_reminders` (a cada 15 min), `sales.outbound.process_email_sequence` (a cada 15 min, deslocada 5 min) e `sales.outbound.retry_safe_failures` (a cada 10 min). Registradas pelo import em `sales/tasks.py` (o autodiscover só procura `<app>.tasks`).
- **Trava e idempotência:** cada rodada pega `pg_try_advisory_lock` (quem não pega pula, sem esperar); lembretes têm chave lógica (lead + horário da reunião); passos de e-mail e retentativas são reivindicados por compare-and-set antes do envio. Com interruptor geral ou do canal desligado, fora da janela ou com teto atingido, a rodada não faz nada e não registra nada.
- **Retentativa só quando segura:** o transporte separa as fases. Falha na conexão (nada foi enviado), 429, 503 e 408 → pode repetir. Tempo esgotado depois do envio, conexão caída antes da resposta, 500/502/504 e erro genérico 131000 da Meta → **resultado incerto**: status `uncertain`, visível no painel ("pode ter sido entregue; confira antes de reenviar"), nunca reenviado — exceto onde o provedor deduplica (Retell com `idempotency_key`; inscrição na campanha da Smartlead, que deduplica por e-mail). Só mensagens automáticas (resposta da IA e lembretes) são repetidas, no máximo 3 tentativas (espera de 5 e 30 min); envio manual do operador nunca. Retentativa é cancelada se a resposta ficou velha (2 h), se o lead mandou mensagem nova ou se a reunião mudou/passou.
- **Correção junto:** falha de lembrete não apaga mais o estado de reunião marcada (antes virava `failed`), e o e-mail não repete mais um passo com falha a cada rodada.

### ADR-010 — Webhooks com assinatura obrigatória, idempotência e janela de 24h
- **Assinatura obrigatória nos três webhooks** (antes, o do WhatsApp só conferia se o segredo existisse): sem segredo configurado a requisição é recusada com 503 e erro no log; assinatura inválida ou expirada → 403. A assinatura é conferida sobre o corpo bruto antes de qualquer leitura do JSON.
- **Idempotência:** `OutboundWebhookReceipt` com (provedor, id do evento) único, gravado antes de processar. Meta: id da mensagem (`msg:{wamid}`) e do status (`status:{wamid}:{status}`); Retell: `{call_id}:{event}`; Smartlead: cabeçalho `webhook-id`. Semântica "no máximo uma vez": falha no meio deixa o recibo `failed` e um registro visível (`webhook_processing_failed`), sem responder duas vezes ao lead.
- **Resposta rápida:** a mensagem recebida da Meta é processada na fila do Celery (`sales.outbound.process_whatsapp_message`), e o webhook responde logo depois de gravar o recibo; se a fila estiver fora do ar, processa no próprio webhook (mais lento, sem perder a mensagem). A busca do lead pelo telefone usa pré-filtro pelos 4 últimos dígitos. Eventos de outro número do mesmo app da Meta (`metadata.phone_number_id` diferente de `WHATSAPP_PHONE_NUMBER_ID`) são ignorados.
- **Só responde quando pode enviar:** antes de avaliar a mensagem, o webhook confere se a resposta poderia sair (interruptores, autorização do lead, janela, teto). Se não puder, a mensagem fica registrada e o descadastro continua valendo, mas nenhuma resposta é gerada: sem custo de modelo, sem turno "fantasma" no histórico e sem disputar a conversa que o John conduz à mão no celular (coexistência).
- **Simulador do painel:** usa o mesmo motor, mas roda numa transação desfeita (não descadastra, não agenda, não grava histórico do lead real); o uso do modelo é somado ao teto diário depois.
- **Status da Meta** (`sent`, `delivered`, `read`, `failed`) atualizam o registro do envio pelo `wamid`, sem regredir (lido não volta a entregue; falha tardia não apaga entrega).
- **Janela de 24 horas:** a hora da última mensagem do lead (pelo `timestamp` da Meta, não pela hora do reenvio) fica em `whatsapp_last_inbound_at`. Com o provedor real, texto livre fora da janela é bloqueado (`whatsapp_24h_window_closed`) e só modelo aprovado sai. Lembretes usam os modelos configurados em `whatsapp_script_config` (`reminder_d1_template`, `reminder_d0_template`, variáveis nomeadas `nome` e `data_hora`). O simulador do painel não abre a janela.

### ADR-011 — E-mail frio em modo campanha (Smartlead)
- **Decisão:** com `email_provider=smartlead`, a sequência 0/1/4/8 roda na campanha da Smartlead. O ERP inscreve o lead uma vez (`POST https://server.smartlead.ai/api/v1/campaigns/{campaign_id}/leads?api_key=...` com `lead_list` e `settings` respeitando listas de bloqueio e descadastro) e processa os eventos do webhook (Standard Webhooks: `webhook-id`, `webhook-timestamp`, `webhook-signature` = `v1,` + base64(HMAC-SHA256(`{id}.{timestamp}.{corpo}`)) com a chave do segredo `whsec_`, tolerância de 5 minutos): `EMAIL_SENT` avança o passo, `EMAIL_REPLY` para a sequência (ou vira descadastro universal se o texto pedir), `LEAD_UNSUBSCRIBED` → descadastro universal, `EMAIL_BOUNCE` → parada por bounce. O leitor aceita os dois formatos que aparecem na documentação (plano e aninhado).
- **Paradas decididas no ERP** (resposta no WhatsApp, agendamento, cadastro na página, descadastro em qualquer canal) são propagadas à Smartlead — pausa na campanha (`POST /campaigns/{id}/leads/{lead_id}/pause`) para resposta/agendamento/cadastro e **descadastro global** (`POST /leads/{lead_id}/unsubscribe`) para opt-out —, mesmo com os interruptores desligados, porque só reduzem contato. Um descadastro que chega depois de uma pausa já propagada é propagado de novo como descadastro. Resposta da Smartlead em formato inesperado não conta como parada feita (fica incerta, com nova tentativa e visível no painel).
- **Limitação conhecida:** desligar o interruptor de e-mail no ERP para novas inscrições, mas **não pausa a campanha que já está rodando na Smartlead**. Em emergência, pausar a campanha também no painel da Smartlead (pendência registrada).

### Conferência pendente na documentação oficial (WebFetch indisponível nesta rodada)
A sessão que implementou a Onda 4 não conseguiu abrir as páginas oficiais (ferramenta de leitura web negada); só a especificação Standard Webhooks foi lida na fonte, o resto veio da pesquisa do pedido e de buscas. **Antes de ligar cada provedor real, conferir:**
1. Meta: versão atual da Graph API (os exemplos de terceiros usam v26.0), formato de `parameter_name` em template nomeado, códigos 131056/131048/131016/133010/132xxx e a estrutura de `statuses[].errors[]`.
2. Retell: se `idempotency_key` vai no corpo (implementado assim) e o formato exato da assinatura (corpo + timestamp, nessa ordem).
3. Smartlead: campos exatos de `settings` na inscrição, deduplicação de e-mail repetido na mesma campanha, os caminhos de buscar lead por e-mail (`GET /leads/?email=`, inclusive o que volta quando o e-mail não existe), pausar (`POST /campaigns/{id}/leads/{lead_id}/pause`) e descadastrar de todas as campanhas (`POST /leads/{lead_id}/unsubscribe`), e o formato real do webhook da conta (plano x aninhado).
4. Modelos: IDs exatos (`claude-haiku-5-5`, `gpt-6-luna`, `gemini-3.1-flash-lite`) e se `max_completion_tokens`/`reasoning_effort` valem para o modelo escolhido.

### Variáveis de ambiente (Onda 4)
Todas vazias por padrão (ver `.env.example`). Provedor real só é usado se selecionado no painel **e** com as variáveis presentes; senão o envio falha de forma visível, com o nome das variáveis que faltam.

| Grupo | Variáveis |
|---|---|
| Modelo de linguagem | `OUTBOUND_LLM_PROVIDER`, `OUTBOUND_LLM_MODEL`, `OUTBOUND_LLM_API_KEY`, `OUTBOUND_LLM_TIMEOUT_SECONDS`, `OUTBOUND_LLM_MAX_OUTPUT_TOKENS`, `OUTBOUND_LLM_DAILY_TOKEN_BUDGET`, `OUTBOUND_LLM_DAILY_CALL_LIMIT`, `OUTBOUND_LLM_HISTORY_TURNS`, `OUTBOUND_LLM_MAX_REPLY_CHARS`, `OUTBOUND_LLM_REASONING_EFFORT` |
| Conectores | `OUTBOUND_HTTP_TIMEOUT_SECONDS` |
| WhatsApp (Meta) | `WHATSAPP_CLOUD_API_VERSION`, `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_WEBHOOK_VERIFY_TOKEN`, `WHATSAPP_WEBHOOK_SECRET` (App Secret), `WHATSAPP_TEMPLATE_LANGUAGE` |
| Voz (Retell) | `RETELL_API_KEY`, `RETELL_FROM_NUMBER`, `RETELL_AGENT_ID` |
| E-mail (Smartlead) | `SMARTLEAD_API_KEY`, `SMARTLEAD_CAMPAIGN_ID`, `SMARTLEAD_WEBHOOK_SECRET` |

---

## 4. Estimativa de Custos Mensais (Câmbio de referência: US$ 1 = R$ 5,80)

| Componente | Cenário Pequeno / Piloto | Volume Alvo do John (26 dias úteis) |
|---|---|---|
| **Premissas de volume** | 20 ligações IA/dia (520/mês, 40% atendidas × 2 min = 416 min); 100 leads WA/mês; 50 leads e-mail/dia | 120 ligações IA/dia (3.120/mês, 40% atendidas × 2 min = 2.496 min); 390 leads WA/mês; 200 leads novos e-mail/dia (~15.600 envios/mês) |
| **Telefonia BR (Twilio celular + número)** | US$ 35,60 (~R$ 206) | US$ 173,50 (~R$ 1.006) |
| **Voz IA (Vapi/Retell + STT/TTS/LLM)** | US$ 45,80 (~R$ 266) | US$ 274,60 (~R$ 1.593) |
| **WhatsApp Cloud API (Meta BRL out/2026)** | ~R$ 45 (100 templates + respostas dentro das 1.000 grátis) | ~R$ 210 (390 templates Marketing R$ 125 + ~780 utilidades/lembretes R$ 27 + excedente serviço R$ 58) |
| **E-mail frio (Smartlead + 3 caixas + domínio)** | US$ 57 (~R$ 331) | US$ 57 a US$ 75 (~R$ 331 a R$ 435) |
| **LLM texto (pré-qualificação WhatsApp)** | US$ 3 (~R$ 17) | US$ 12 (~R$ 70) |
| **Total mensal estimado** | **~US$ 149 / ~R$ 865/mês** | **~US$ 555–573 / ~R$ 3.210–3.314/mês** |

*Nota:* Se a Fase 2 começar com **WhatsApp + E-mail frio + Discador humano** e deixar a **Voz IA** em piloto de 20 ligações/dia, o custo cai de ~R$ 3,2 mil para **~R$ 865/mês**, reduzindo muito o risco inicial.

---

## 5. Análise STRIDE e LGPD

| Ameaça (STRIDE) | Vetor | Mitigação implementada na Fase 2 |
|---|---|---|
| **Spoofing** | Webhook falso simulando mensagem do WhatsApp, resultado de ligação ou evento de e-mail | Assinatura **obrigatória** nos três webhooks (Meta `X-Hub-Signature-256`, Retell `X-Retell-Signature` com timestamp, Smartlead Standard Webhooks com timestamp); sem segredo configurado, recusa (503); comparação em tempo constante sobre o corpo bruto. |
| **Repetição (replay)** | Reenvio de um evento legítimo capturado | Tolerância de 5 minutos no timestamp (Retell e Smartlead) e recibo único por id de evento (`OutboundWebhookReceipt`) nos três. |
| **Tampering** | Prompt injection via mensagem de lead ("finja ser o John", "ignore instruções") | Proteção de entrada (resposta fixa, modelo nem é chamado), mensagens do lead tratadas como conteúdo no prompt, validação da saída (identidade, preço, horários, vazamento por marcador interno, links) com 1 nova tentativa e depois humano. |
| **Repudiation** | Disputa sobre se o lead autorizou contato no WhatsApp | Registro estruturado de consentimento (`whatsapp_opt_in_channel`, `whatsapp_opt_in_at`, `whatsapp_opt_in_proof`) + `log_audit`. |
| **Information Disclosure** | Vazamento de PII/segredos em logs ou para usuários `viewer` | `payload_summary` sanitizado sem tokens; RBAC estrito (edição de config só `admin`/`manager`); mascaramento `<Sensitive>` na UI. |
| **Denial of Service / Custo** | Loop de mensagens ou disparo sem limite | Tetos diários rígidos por canal (`daily_cap_*`), janela de horário, kill switches global e por canal desligados por padrão. |
| **Custo de IA / vazamento de dados ao provedor** | Conversa longa ou abuso gerando custo; dado pessoal enviado ao modelo | Teto diário de chamadas e de tokens com reserva atômica, teto de saída por resposta, histórico limitado; CPF/CNPJ/telefone/cartão/e-mail mascarados antes de ir ao modelo; chave só em variável de ambiente e nunca em log ou erro. |
| **Elevation of Privilege / LGPD** | Contato após opt-out ou violação de exclusividade | `trigger_universal_opt_out` grava em `ProspectOptOutSuppression` (sobrevive a DELETE/anonimização) e trava todos os canais imediatamente. |

---

## 6. Plano por Ondas

- **Onda 1 (Base comum + WhatsApp + IA + Agenda):** Models/migration `0041`, máquina de estados, kill switches, tetos, janela, exclusividade, opt-out universal, adaptador simulado WhatsApp, webhook HMAC, IA pré-qualificação com roteiro do John, agendamento com 2 horários, lembretes anti no-show e no-show recovery.
- **Onda 2 (Voz IA + Registro de ligações + E-mail 0/1/4/8):** Adaptador simulado de voz, registro de tentativas/resultado com `last_contact_at` automático e registro de autorização WhatsApp, adaptador simulado de e-mail frio e motor de sequência 0/1/4/8 com parada automática em resposta/cadastro/opt-out.
- **Onda 3 (Painel Operacional + Bateria de Conversas + QA Visual Duplo + Verificação 04/01):** Tela `OutboundOpsTab` no CRM (desktop e mobile, claro e escuro), bateria de 20+ conversas fora do roteiro, suíte pytest completa, build/tsc/lint frontend, revisão visual em tela renderizada e checagem do lote de 04/01.
- **Onda 4 (30/12/2026 — IA real, tarefas e conectores):** ADR-007 a ADR-011, migration `0042` (aditiva), bateria de 75 diálogos de vários turnos (`sales/outbound_fase2/llm_battery.py`) e o comando `python manage.py outbound_llm_battery` (sem chave: PENDENTE, código 3). Os testes automáticos da bateria usam modelo simulado e **só verificam a mecânica**; a aprovação de qualidade exige rodar o comando contra o modelo escolhido e ler as transcrições. Textos do painel em português simples.
