# Prospecção Fria Outbound — Fase 2 (Inova Systems Solutions)

**Data:** 30/12/2026  
**Branch:** `feat/prospeccao-outbound-fase2` (base `origin/main` `3ae0dc1`, PR #77 Fase 1 em produção)  
**Status:** Especificação + Implementação por ondas (adaptadores simulados, interruptores DESLIGADOS por padrão)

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
| **Spoofing** | Webhook falso simulando mensagem do WhatsApp | Verificação de assinatura `X-Hub-Signature-256` (HMAC-SHA256) com segredo configurável e comparação em tempo constante. |
| **Tampering** | Prompt injection via mensagem de lead ("finja ser o John", "ignore instruções") | Detecção explícita de padrões de injeção no `ai_qualifier.py`, resposta neutra sem vazar prompt/dados e escalonamento seguro. |
| **Repudiation** | Disputa sobre se o lead autorizou contato no WhatsApp | Registro estruturado de consentimento (`whatsapp_opt_in_channel`, `whatsapp_opt_in_at`, `whatsapp_opt_in_proof`) + `log_audit`. |
| **Information Disclosure** | Vazamento de PII/segredos em logs ou para usuários `viewer` | `payload_summary` sanitizado sem tokens; RBAC estrito (edição de config só `admin`/`manager`); mascaramento `<Sensitive>` na UI. |
| **Denial of Service / Custo** | Loop de mensagens ou disparo sem limite | Tetos diários rígidos por canal (`daily_cap_*`), janela de horário, kill switches global e por canal desligados por padrão. |
| **Elevation of Privilege / LGPD** | Contato após opt-out ou violação de exclusividade | `trigger_universal_opt_out` grava em `ProspectOptOutSuppression` (sobrevive a DELETE/anonimização) e trava todos os canais imediatamente. |

---

## 6. Plano por Ondas

- **Onda 1 (Base comum + WhatsApp + IA + Agenda):** Models/migration `0041`, máquina de estados, kill switches, tetos, janela, exclusividade, opt-out universal, adaptador simulado WhatsApp, webhook HMAC, IA pré-qualificação com roteiro do John, agendamento com 2 horários, lembretes anti no-show e no-show recovery.
- **Onda 2 (Voz IA + Registro de ligações + E-mail 0/1/4/8):** Adaptador simulado de voz, registro de tentativas/resultado com `last_contact_at` automático e registro de autorização WhatsApp, adaptador simulado de e-mail frio e motor de sequência 0/1/4/8 com parada automática em resposta/cadastro/opt-out.
- **Onda 3 (Painel Operacional + Bateria de Conversas + QA Visual Duplo + Verificação 04/01):** Tela `OutboundOpsTab` no CRM (desktop e mobile, claro e escuro), bateria de 20+ conversas fora do roteiro, suíte pytest completa, build/tsc/lint frontend, revisão visual em tela renderizada e checagem do lote de 04/01.
