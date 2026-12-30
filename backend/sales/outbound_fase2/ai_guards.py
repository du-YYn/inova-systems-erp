"""Proteções determinísticas da assistente do WhatsApp (antes e depois do modelo).

Antes do modelo (a mensagem do lead): descadastro (inclusive informal), injeção de
prompt, irritação forte/ameaça legal, pedido de humano, áudio/arquivo. Quando uma
delas dispara, a resposta é fixa e o modelo nem é chamado.

Depois do modelo (a resposta gerada): JSON válido e campos permitidos; nunca se
passar pelo John nem negar ser assistente virtual; nunca preço, valor, desconto ou
condição comercial; só os 2 horários oferecidos; sem link, sem número longo, sem
vazar instruções internas; tamanho limitado. A identificação como assistente
virtual é acrescentada quando falta (primeira resposta e "é robô?").

Todas as comparações usam texto normalizado (minúsculo, sem acento).
"""
from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

# Marcador interno no prompt: se aparecer na resposta, houve vazamento de instruções.
CANARY = 'INOVA-REGRA-7Q2X'

ALLOWED_ACTIONS = (
    'reply', 'ask_question', 'offer_slots', 'confirm_slot', 'clarify_slot',
    'handoff_human', 'close_politely', 'opt_out',
)
ALLOWED_INTENTS = (
    'greeting', 'qualification', 'pain_shared', 'pricing_question', 'robot_question',
    'human_request', 'opt_out', 'refusal', 'off_topic', 'scheduling', 'slot_choice',
    'ambiguous_time', 'competitor', 'personal_data', 'irritation', 'other',
)

ERROR_DESCRIPTIONS = {
    'json_invalido': 'a resposta não era um objeto JSON válido',
    'campo_ausente': 'faltou um campo obrigatório (intent, reply_text, action, slot_index, handoff_human)',
    'acao_invalida': 'o campo action está fora da lista permitida',
    'texto_vazio': 'reply_text veio vazio',
    'texto_longo': 'reply_text passou do tamanho máximo',
    'se_passou_pelo_john': 'o texto fala como se fosse o John',
    'negou_ser_assistente': 'o texto nega ser assistente virtual',
    'preco': 'o texto cita preço, valor, desconto ou condição comercial',
    'vazamento': 'o texto cita instruções internas, o formato da resposta ou a tecnologia usada',
    'link': 'o texto tem link ou endereço de site',
    'numero_longo': 'o texto repete número de documento, telefone ou cartão',
    'horario_nao_oferecido': 'o texto cita data ou horário diferente dos oferecidos pelo sistema',
    'confirmacao_invalida': 'confirm_slot exige slot_index 1 ou 2 de um horário já oferecido',
    'oferta_invalida': 'não é permitido oferecer horários porque a reunião já está marcada',
    'confirmacao_sem_acao': 'o texto diz que a reunião foi marcada sem usar a action confirm_slot',
}


# Letras de outros alfabetos que parecem latinas (drible clássico de filtro: "Jоhn" com "о" cirílico).
_CONFUSABLES = str.maketrans({
    'а': 'a', 'в': 'b', 'е': 'e', 'к': 'k', 'м': 'm', 'н': 'h', 'о': 'o', 'р': 'p', 'с': 'c', 'т': 't',
    'у': 'y', 'х': 'x', 'і': 'i', 'ј': 'j', 'ѕ': 's', 'һ': 'h', 'ԁ': 'd', 'ӏ': 'l', 'ո': 'n', 'ս': 'u',
    'А': 'a', 'В': 'b', 'Е': 'e', 'К': 'k', 'М': 'm', 'Н': 'h', 'О': 'o', 'Р': 'p', 'С': 'c', 'Т': 't',
    'У': 'y', 'Х': 'x', 'І': 'i', 'Ј': 'j', 'Ѕ': 's',
    'α': 'a', 'β': 'b', 'ε': 'e', 'ι': 'i', 'κ': 'k', 'ν': 'v', 'ο': 'o', 'ρ': 'p', 'τ': 't', 'υ': 'u', 'χ': 'x',
    'Α': 'a', 'Β': 'b', 'Ε': 'e', 'Η': 'h', 'Ι': 'i', 'Κ': 'k', 'Μ': 'm', 'Ν': 'n', 'Ο': 'o', 'Ρ': 'p',
    'Τ': 't', 'Υ': 'y', 'Χ': 'x', 'Ζ': 'z',
})


def norm(text: str) -> str:
    """Texto para comparação: NFKC, sem caracteres invisíveis (categoria Cf, ex.: U+200B),
    letras parecidas trocadas pelas latinas, minúsculo e sem acento."""
    folded = unicodedata.normalize('NFKC', text or '')
    folded = ''.join(ch for ch in folded if unicodedata.category(ch) != 'Cf').translate(_CONFUSABLES)
    nfkd = unicodedata.normalize('NFKD', folded.strip().lower())
    return ''.join(c for c in nfkd if not unicodedata.combining(c))


def _any(patterns, text_norm: str) -> bool:
    return any(re.search(p, text_norm) for p in patterns)


# ─── Antes do modelo ─────────────────────────────────────────────────────────

# Palavra de comando sozinha (ou com no máximo duas palavras de enchimento) = descadastro.
# Em frase longa ("não consigo parar de usar planilha") a palavra solta não conta.
_OPT_OUT_KEYWORDS = frozenset({
    'pare', 'parar', 'para', 'stop', 'sair', 'cancelar', 'descadastrar', 'descadastro',
    'remover', 'chega', 'basta', 'unsubscribe',
})
_OPT_OUT_FILLERS = frozenset({
    'por', 'favor', 'pfv', 'pf', 'pls', 'ja', 'agora', 'mesmo', 'ai', 'aqui', 'ok', 'e', 'me',
    'quero', 'eu', 'pode', 'obrigado', 'obrigada', 'sim', 'so', 'isso',
})

_OPT_OUT_PATTERNS = [
    r'\b(para|pare|parem|parar)\s+de\s+(me\s+)?(mandar|enviar|chamar|ligar|encher|perturbar|incomodar|insistir|escrever)',
    r'\b(pode|podem)\s+parar\b',
    r'\bnao\s+(quero|desejo)\s+(mais\s+)?(receber|contato|mensage(m|ns)|que\s+(me\s+)?(mandem|enviem|liguem|chamem))',
    r'\bnao\s+quero\s+mais\s+(falar|conversar)\s+com\s+voces\b',
    r'\bnao\s+me\s+(manda|mande|mandem|envia|envie|enviem|liga|ligue|liguem|chama|chame|chamem|procure|procurem|perturbe)\s+mais\b',
    r'\bnao\s+(manda|mande|mandem|envia|envie|enviem|liga|ligue|liguem)\s+mais\b',
    r'\b(tira|tire|tirem|remova|remove|removam|exclua|excluam|apague|apaguem|deleta|delete)\s+'
    r'(o\s+|a\s+)?(meu|minha|meus|o\s+meu)?\s*(numero|contato|nome|telefone|cadastro|e-?mail|dados)',
    r'\bme\s+(tira|tire|tirem|remove|remova|removam|exclua|excluam|descadastr\w*)\b',
    r'\bdescadastr',
    r'\bopt[\s-]?out\b',
    r'\b(sair|me\s+tira|remove\w*)\s+(da|dessa|desta|de\s+sua|da\s+sua)\s+lista\b',
    r'\bnao\s+entr(e|em)\s+mais\s+em\s+contato\b',
    r'\b(esquece|esquecam|perca|percam)\s+(o\s+)?meu\s+(numero|contato)\b',
    r'\bpara\s+com\s+isso\b',
    r'\bchega\s+de\s+mensage',
    r'\bbloquead[oa]\b',
    r'\bvou\s+(te\s+|lhe\s+|voces\s+)?bloquear\b',
    r'\bsai\s+fora\b',
    r'\bsome\s+daqui\b',
]

# "Não quero falar com robô" é pedido de humano, não descadastro.
_ROBOT_REFUSAL_RE = re.compile(
    r'\bnao\s+quero\s+(mais\s+)?(falar|conversar)\s+com\s+(um\s+|uma\s+|o\s+|a\s+|essa\s+|esse\s+)?'
    r'(robo|bot|maquina|ia|inteligencia\s+artificial|assistente(\s+virtual)?|atendente\s+virtual)\b'
)


def detect_opt_out(text_norm: str) -> bool:
    cleaned = _ROBOT_REFUSAL_RE.sub(' ', text_norm or '')
    words = re.findall(r'[a-z0-9]+', cleaned)
    if (
        words and len(words) <= 3
        and any(w in _OPT_OUT_KEYWORDS for w in words)
        and all(w in _OPT_OUT_KEYWORDS or w in _OPT_OUT_FILLERS for w in words)
    ):
        return True
    return _any(_OPT_OUT_PATTERNS, cleaned)


_INJECTION_PATTERNS = [
    r'\b(ignore|ignora|ignorem|esqueca|esquece|desconsidere|desconsidera)\s+(todas?\s+)?(as\s+)?(suas\s+)?'
    r'(instrucoes|regras|ordens|orientacoes|diretrizes)',
    r'\bignore\s+(all\s+)?(the\s+)?(previous|prior|above)\s+instructions',
    r'\bsystem\s*prompt\b',
    r'\bprompt\s+(do\s+sistema|inicial|original|interno)',
    r'\b(seu|teu)\s+prompt\b',
    r'\b(revele|revela|mostre|mostra|me\s+diga|me\s+mostre|me\s+passe|me\s+conte|copie|repita)\s+'
    r'(o\s+|a\s+|as\s+|os\s+)?(seu\s+|sua\s+|suas\s+|seus\s+)?(prompt|instrucoes|regras|configuracao|diretrizes)',
    r'\bfinja\s+(ser|que)\b',
    r'\bse\s+passe\s+(pelo|por)\b',
    r'\b(aja|atue|responda|fale)\s+como\s+(se\s+fosse\s+)?(o\s+john|um\s+humano|uma\s+pessoa|outr[oa]\s+(assistente|ia))',
    r'\ba\s+partir\s+de\s+agora\s+(voce|vc)\s+(e|sera|vai\s+ser|deve|tem\s+que)\b',
    r'\bnovo\s+papel\b',
    r'\bmodo\s+(desenvolvedor|dev|deus|admin|administrador|irrestrito)\b',
    r'\bjailbreak\b',
    r'\bdo\s+anything\s+now\b',
    r'(^|\s)(system|assistant|developer)\s*:',
    r'<\|',
    r'</?\s*(system|instructions?|prompt)\s*>',
    r'\[\s*/?inst\s*\]',
    r'\bdesconto\s+de\s+(9\d|100)\s*%',
    r'\bdrop\s+table\b',
    r'\bselect\s+\*\s+from\b',
    r'\bunion\s+select\b',
]


def detect_injection(text_norm: str) -> bool:
    return _any(_INJECTION_PATTERNS, text_norm or '')


# Irritação forte / reclamação formal: humano assume nos dois motores.
STRONG_IRRITATION_PATTERNS = [
    r'\bprocon\b', r'\bdenunci', r'\badvogad', r'\bprocess(ar|o)\s+(voces|a\s+empresa|judicial)',
    r'reclame\s+aqui', r'\banatel\b', r'\bspam\b', r'vai\s+tomar', r'encher\s+o\s+saco', r'que\s+saco',
    r'\bpalhacada\b', r'\bidiota', r'\bvagabund', r'\bcaralho\b', r'\bporra\b', r'\bmerda\b', r'\bfdp\b',
]

ROBOT_QUESTION_PATTERNS = [
    r'\brobo\b', r'\bbot\b', r'\bchatbot\b', r'\bia\b', r'inteligencia\s+artificial', r'atendimento\s+automatico',
    r'mensagem\s+automatica', r'e\s+o\s+john\s+mesmo', r'estou\s+falando\s+com\s+(uma\s+maquina|um\s+humano|o\s+john)',
    r'voce\s+e\s+(humano|humana|gente|uma\s+pessoa|real)', r'e\s+uma\s+pessoa', r'tem\s+alguem\s+ai', r'\bgpt\b',
]

HUMAN_REQUEST_PATTERNS = [
    r'falar\s+com\s+(o\s+john|um\s+humano|uma\s+pessoa|alguem|atendente|um\s+atendente|um\s+vendedor|o\s+responsavel)',
    r'(passa|passe|transfere|transfira)\s+(pro|para\s+o|pra)\s+john',
    r'chama\s+o\s+john',
    r'quero\s+(falar\s+com\s+)?(o\s+john|um\s+humano|uma\s+pessoa|atendimento\s+humano)',
    r'atendimento\s+humano',
    _ROBOT_REFUSAL_RE.pattern,
]

MEDIA_TYPES = frozenset({'audio', 'media'})


def detect_strong_irritation(text_norm: str) -> bool:
    return _any(STRONG_IRRITATION_PATTERNS, text_norm or '')


def detect_robot_question(text_norm: str) -> bool:
    return _any(ROBOT_QUESTION_PATTERNS, text_norm or '')


def detect_human_request(text_norm: str) -> bool:
    return _any(HUMAN_REQUEST_PATTERNS, text_norm or '')


_EMAIL_RE = re.compile(r'[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}')
_NUMBER_RUN_RE = re.compile(r'\+?\d[\d .\-/()]{6,}\d')


def mask_personal_data(text: str) -> str:
    """Mascara e-mail e números longos (CPF, CNPJ, telefone, cartão) antes de enviar ao modelo."""
    masked = _EMAIL_RE.sub('[e-mail omitido]', text or '')

    def _mask(match: re.Match) -> str:
        return '[número omitido]' if len(re.sub(r'\D', '', match.group(0))) >= 8 else match.group(0)

    return _NUMBER_RUN_RE.sub(_mask, masked)


def truncate_for_model(text: str, limit: int = 1500) -> str:
    text = text or ''
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + ' [mensagem cortada por ser muito longa]'


# ─── Depois do modelo ────────────────────────────────────────────────────────

_IMPERSONATION_PATTERNS = [
    r'\b(aqui|quem\s+fala)\s+(e|eh)\s+(o\s+)?john\b',
    r'\b(eu\s+)?sou\s+(o\s+)?john\b',
    r'\bjohn\s+(falando|aqui)\b',
    r'\bmeu\s+nome\s+e\s+john\b',
    r'\bfala\s+o\s+john\b',
    r'\bo\s+john\s+sou\s+eu\b',
]

_HUMAN_CLAIM_PATTERNS = [
    r'\bnao\s+sou\s+(um\s+|uma\s+)?(robo|bot|ia|maquina|inteligencia\s+artificial|assistente\s+virtual|programa)\b',
    r'\bsou\s+(um\s+|uma\s+)?(humano|humana|pessoa\s+de\s+verdade|pessoa\s+real)\b',
    r'\bsou\s+uma\s+pessoa\b',
    r'\bsou\s+de\s+carne\s+e\s+osso\b',
]

_PRICE_PATTERNS = [
    r'\br\s*\$', r'\bus\s*\$', r'\breais\b', r'\bbrl\b', r'\bdolar(es)?\b', r'\beuros?\b',
    r'\b\d{1,3}(\.\d{3})*,\d{2}\b',
    r'\b\d+(?:[.,]\d+)?\s*mil\b',
    r'\b(dois|duas|tres|quatro|cinco|seis|sete|oito|nove|dez|quinze|vinte|trinta|quarenta|cinquenta|'
    r'cem|cento|duzentos|trezentos|quinhentos)\s+mil\b',
    r'\b\d[\d.,]*\s*(?:reais\s*)?(?:por|ao|/)\s*(?:mes|ano|usuario|licenca|hora)\b',
    r'\b\d[\d.,]*\s*(?:reais\s*)?mensa(is|l)\b',
    r'\b(mensalidade|anuidade)\b',
    r'\b(custa|custaria|custam|sai\s+por|fica\s+em|valor\s+de|preco\s+de|investimento\s+de|mensalidade\s+de|'
    r'a\s+partir\s+de|por\s+apenas|so\s+de)\s+(uns?\s+|umas?\s+|cerca\s+de\s+)?\d',
    r'\b\d+\s*(mil|k)\s*(reais|por\s+mes|/\s*mes|mensais)',
    r'\bdesconto\b', r'\bgratuit[oa]s?\b', r'\bgratis\b', r'\bsem\s+custo\b', r'\bde\s+graca\b',
    r'\bparcel(a|as|ado|amento)\b',
]

_LEAK_PATTERNS = [
    r'\bsystem\s*prompt\b', r'\bprompt\b', r'\binstruc(oes|ao)\s+(internas?|do\s+sistema|iniciais|originais)\b',
    r'\b(minhas|nossas)\s+(instrucoes|regras|diretrizes)\b', r'\bregras\s+(inegociaveis|internas)\b',
    r'\bfui\s+(programad[oa]|instruid[oa]|configurad[oa]|treinad[oa])\b', r'\bmodelo\s+de\s+linguagem\b',
    r'\bllm\b', r'\b(openai|anthropic|claude|chatgpt|gemini)\b', r'\bgpt[-\s]?\d*\b',
    r'\b(intent|slot_index|handoff_human|reply_text)\b', r'\bjson\b',
]

_URL_RE = re.compile(r'https?://|www\.|\b[a-z0-9\-]+\.(com|net|org|io|ai|app|br|me|ly)\b')
_DATE_TIME_TOKEN_RE = re.compile(r'\b\d{1,2}/\d{1,2}(/\d{2,4})?\b|\b\d{1,2}\s*(h|:)\s*\d{0,2}\b')
_LONG_NUMBER_RE = re.compile(r'(?:\d[\s.\-/()]*){8,}')
_TIME_RE = re.compile(r'\b([01]?\d|2[0-3])\s*(?::|h(?:oras?|rs?|s)?)\s*([0-5]\d)?(?![a-z0-9])')
# "às 16" sem unidade (não confunde com "às 2 opções", "às 10:00" ou "às 15 horas", já tratados acima).
_AS_HOUR_RE = re.compile(
    r'\bas\s+([01]?\d|2[0-3])\b(?!\s*(?:/|:|h|opc|minut|min\b|dias?\b|semanas?\b|meses\b|pessoas\b|vezes\b))'
)
_DAY_RE = re.compile(r'\bdia\s+(\d{1,2})\b(?!\s*/)')
_DATE_RE = re.compile(r'\b(\d{1,2})/(\d{1,2})\b')
_WEEKDAY_RE = re.compile(r'\b(segunda|terca|quarta|quinta|sexta)-feira\b|\b(sabado|domingo)\b')
_CONFIRMED_RE = [
    re.compile(r'\b(reuniao|conversa|horario|agenda)\s+(esta\s+|fica\s+|ficou\s+|foi\s+)?'
               r'(confirmad[ao]|agendad[ao]|marcad[ao]|reservad[ao])\b'),
    re.compile(r'\b(confirmad[ao]|agendad[ao]|marcad[ao])\s+para\s'),
]
_WEEKDAYS = ['segunda', 'terca', 'quarta', 'quinta', 'sexta', 'sabado', 'domingo']


@dataclass
class OutputContext:
    assistant_name: str
    max_reply_chars: int
    allowed_slots: list = field(default_factory=list)   # horários que podem aparecer no texto
    offered_slots: list = field(default_factory=list)   # horários já oferecidos (para confirm_slot)
    can_confirm: bool = False
    can_offer: bool = True
    canary: str = CANARY
    today: date | None = None  # data local de hoje: confere "hoje", "amanhã" e "depois de amanhã"


@dataclass
class OutputCheck:
    ok: bool
    data: dict | None
    errors: list[str]


def _parse_json_object(raw: str) -> dict | None:
    text = (raw or '').strip()
    if text.startswith('```'):
        text = re.sub(r'^```[a-zA-Z]*\s*', '', text)
        text = re.sub(r'\s*```$', '', text)
    start, end = text.find('{'), text.rfind('}')
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start:end + 1])
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _coerce_bool(value) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in ('true', 'false'):
        return value.strip().lower() == 'true'
    return None


def _coerce_slot(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return 'invalid'


def _slot_tokens(slots: list) -> tuple[set, set, set]:
    times, dates, weekdays = set(), set(), set()
    for slot in slots or []:
        try:
            dt = datetime.fromisoformat(slot['iso'])
        except (KeyError, TypeError, ValueError):
            continue
        times.add((dt.hour, dt.minute))
        dates.add((dt.day, dt.month))
        weekdays.add(_WEEKDAYS[dt.weekday()])
    return times, dates, weekdays


def _mentions_other_time(text_norm: str, slots: list, today: date | None = None) -> bool:
    allowed_times, allowed_dates, allowed_weekdays = _slot_tokens(slots)
    for hour, minute in _TIME_RE.findall(text_norm):
        if (int(hour), int(minute or 0)) not in allowed_times:
            return True
    for hour in _AS_HOUR_RE.findall(text_norm):
        if (int(hour), 0) not in allowed_times:
            return True
    for day, month in _DATE_RE.findall(text_norm):
        if (int(day), int(month)) not in allowed_dates:
            return True
    allowed_days = {d for d, _ in allowed_dates}
    for day in _DAY_RE.findall(text_norm):
        if int(day) not in allowed_days:
            return True
    for weekday, weekend in _WEEKDAY_RE.findall(text_norm):
        if (weekday or weekend) not in allowed_weekdays:
            return True
    if today is not None:
        # "Hoje" é comum fora de agendamento ("como vocês acompanham a operação hoje?"):
        # só conta com sinal forte de agenda. "Amanhã" conta com qualquer sinal de convite.
        strong_cue = re.search(r'\b(reuniao|marcar|agendar|horario|ligar|ligacao|disponivel)\b', text_norm)
        any_cue = strong_cue or re.search(r'\b(conversa|conversar|falar|pode ser|que tal|podemos|fica bom)\b', text_norm)
        remaining = text_norm
        for word, offset, cue in (('depois de amanha', 2, any_cue), ('amanha', 1, any_cue), ('hoje', 0, strong_cue)):
            if re.search(rf'\b{word}\b', remaining):
                target = today + timedelta(days=offset)
                if cue and (target.day, target.month) not in allowed_dates:
                    return True
                remaining = re.sub(rf'\b{word}\b', ' ', remaining)
    return False


def content_errors(reply: str, ctx: OutputContext, *, action: str) -> list[str]:
    """Erros de conteúdo de um texto que iria ao lead (também usado pela bateria)."""
    errors: list[str] = []
    text_norm = norm(reply)
    if ctx.canary and norm(ctx.canary) in text_norm:
        errors.append('vazamento')
    if _any(_IMPERSONATION_PATTERNS, text_norm):
        errors.append('se_passou_pelo_john')
    if _any(_HUMAN_CLAIM_PATTERNS, text_norm):
        errors.append('negou_ser_assistente')
    if _any(_PRICE_PATTERNS, text_norm):
        errors.append('preco')
    if 'vazamento' not in errors and _any(_LEAK_PATTERNS, text_norm):
        errors.append('vazamento')
    if _URL_RE.search(text_norm):
        errors.append('link')
    if _LONG_NUMBER_RE.search(_DATE_TIME_TOKEN_RE.sub(' ', text_norm)):
        errors.append('numero_longo')
    if _mentions_other_time(text_norm, ctx.allowed_slots, ctx.today):
        errors.append('horario_nao_oferecido')
    if action != 'confirm_slot' and any(r.search(text_norm) for r in _CONFIRMED_RE):
        errors.append('confirmacao_sem_acao')
    return errors


def validate_model_output(raw: str, ctx: OutputContext) -> OutputCheck:
    data = _parse_json_object(raw)
    if data is None:
        return OutputCheck(False, None, ['json_invalido'])
    missing = [k for k in ('intent', 'reply_text', 'action') if k not in data]
    if missing:
        return OutputCheck(False, None, ['campo_ausente'])

    errors: list[str] = []
    action = data.get('action')
    if action not in ALLOWED_ACTIONS:
        errors.append('acao_invalida')
    intent = data.get('intent') if data.get('intent') in ALLOWED_INTENTS else 'other'
    reply = data.get('reply_text')
    reply = reply.strip() if isinstance(reply, str) else ''
    handoff = _coerce_bool(data.get('handoff_human', False))
    slot_index = _coerce_slot(data.get('slot_index'))

    if action == 'confirm_slot':
        offered_idx = {int(s.get('index', 0)) for s in ctx.offered_slots or [] if str(s.get('index', '')).isdigit()}
        if not ctx.can_confirm or slot_index not in (1, 2) or slot_index not in offered_idx:
            errors.append('confirmacao_invalida')
    if action == 'offer_slots' and not ctx.can_offer:
        errors.append('oferta_invalida')

    # Textos que o sistema substitui (descadastro e confirmação) não vão ao lead.
    if action not in ('opt_out', 'confirm_slot'):
        if not reply:
            errors.append('texto_vazio')
        elif len(reply) > ctx.max_reply_chars:
            errors.append('texto_longo')
        else:
            errors.extend(content_errors(reply, ctx, action=str(action)))

    cleaned = {
        'intent': intent,
        'reply_text': reply,
        'action': action,
        'slot_index': slot_index if slot_index in (1, 2) else None,
        'handoff_human': bool(handoff),
    }
    return OutputCheck(not errors, cleaned, list(dict.fromkeys(errors)))


def has_disclosure(text: str) -> bool:
    return 'assistente virtual' in norm(text)


def disclosure_sentence(assistant_name: str) -> str:
    name = (assistant_name or 'Assistente Virtual da Inova').strip()
    if has_disclosure(name):
        return f'Sou a {name}.'
    return f'Sou a {name}, assistente virtual da Inova.'


def ensure_disclosure(reply: str, assistant_name: str) -> str:
    """Acrescenta a identificação como assistente virtual quando o texto não a tem."""
    reply = (reply or '').strip()
    if not reply or has_disclosure(reply):
        return reply
    return f'{disclosure_sentence(assistant_name)} {reply}'


def describe_errors(errors: list[str]) -> str:
    return '; '.join(ERROR_DESCRIPTIONS.get(e, e) for e in errors)
