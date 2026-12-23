"""Prospecção Fria Outbound (Fase 1) — regras de domínio.

Concentra o que não é HTTP nem ORM puro, para views/serializers ficarem finos:
- CNPJ: limpeza, formato canônico (numérico e alfanumérico de 2026) e DV;
- telefone: dígitos nacionais (DDD + número) e E.164;
- enrichment_data: normalização canônica nos 5 blocos e mescla;
- ingestão idempotente (planejar lendo, depois aplicar), com opt-out (LGPD);
- linhas do CSV do discador e higiene do texto para o parser do app;
- facets do funil outbound.

Pertencimento ao funil (D1): ``Prospect.outbound_q()`` — origem outbound OU
status outbound. ``cold_outreach`` continua inbound.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import re
from dataclasses import dataclass, field
from email.utils import getaddresses
from urllib.parse import urlsplit

from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import URLValidator, validate_email
from django.db import DatabaseError, IntegrityError, transaction
from django.db.models import Count, Q
from django.db.models.fields.json import KT
from django.db.models.functions import Lower
from django.utils import timezone

from core.audit import log_audit

from .models import Customer, Prospect, ProspectActivity, ProspectOptOutSuppression

logger = logging.getLogger('sales')

FUNNEL_CHOICES = ('inbound', 'outbound', 'all')

BRAZIL_STATES = frozenset({
    'AC', 'AL', 'AP', 'AM', 'BA', 'CE', 'DF', 'ES', 'GO', 'MA', 'MT', 'MS',
    'MG', 'PA', 'PB', 'PR', 'PE', 'PI', 'RJ', 'RN', 'RS', 'RO', 'RR', 'SC',
    'SP', 'SE', 'TO',
})

# e-mail_status do pipeline cujo e-mail NÃO vira contact_email na derivação.
DISCARDED_EMAIL_STATUSES = frozenset({'accounting_discarded', 'invalid'})

MAX_INGEST_ITEMS = 200
MAX_ENRICHMENT_BYTES = 32 * 1024


# ─── CNPJ ────────────────────────────────────────────────────────────────────

_CNPJ_FORMAT_RE = re.compile(r'^[0-9A-Z]{12}[0-9]{2}$')
_CNPJ_W1 = (5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2)
_CNPJ_W2 = (6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2)


def clean_cnpj(value) -> str:
    """Só letras e dígitos, em maiúsculas."""
    if value is None:
        return ''
    return re.sub(r'[^0-9A-Za-z]', '', str(value)).upper()


def canonical_cnpj(value) -> str | None:
    """'' se vazio; 'XX.XXX.XXX/XXXX-XX' se o formato vale; None se malformado.

    Formato: 12 caracteres [0-9A-Z] + 2 dígitos (CNPJ alfanumérico de 2026;
    o numérico é o caso particular só com dígitos). Não confere o DV.
    """
    raw = clean_cnpj(value)
    if not raw:
        return ''
    if not _CNPJ_FORMAT_RE.match(raw):
        return None
    return f'{raw[:2]}.{raw[2:5]}.{raw[5:8]}/{raw[8:12]}-{raw[12:]}'


def _cnpj_digit(values, weights) -> int:
    rest = sum(v * w for v, w in zip(values, weights)) % 11
    return 0 if rest < 2 else 11 - rest


def cnpj_dv_ok(value) -> bool:
    """Confere os 2 dígitos verificadores (valor de cada caractere = ord(c) - 48,
    igual ao numérico para dígitos). Repetição de um só caractere é inválida."""
    canon = canonical_cnpj(value)
    if not canon:
        return False
    raw = clean_cnpj(canon)
    if len(set(raw)) == 1:
        return False
    vals = [ord(c) - 48 for c in raw]
    d1 = _cnpj_digit(vals[:12], _CNPJ_W1)
    d2 = _cnpj_digit(vals[:12] + [d1], _CNPJ_W2)
    return vals[12] == d1 and vals[13] == d2


# ─── Telefone ────────────────────────────────────────────────────────────────

def normalize_phone(value) -> str:
    """Dígitos nacionais (DDD + número, 10 ou 11 dígitos) ou ''.

    Tira tudo que não é dígito, zeros à frente (tronco/internacional) e o 55
    do país quando sobra número para DDD + telefone. Celular antigo sem o nono
    dígito (10 dígitos, 1º dígito depois do DDD 6–9) ganha o 9: as duas
    grafias do mesmo celular viram a mesma chave. Fixo (2–5) não muda.
    """
    if value is None or isinstance(value, bool):
        return ''
    digits = re.sub(r'\D', '', str(value)).lstrip('0')
    if len(digits) >= 12 and digits.startswith('55'):
        digits = digits[2:].lstrip('0')
    if len(digits) == 10 and digits[2] in '6789':
        digits = f'{digits[:2]}9{digits[2:]}'
    return digits if 10 <= len(digits) <= 11 else ''


def phone_e164(value) -> str:
    national = normalize_phone(value)
    return f'+55{national}' if national else ''


# ─── URL ─────────────────────────────────────────────────────────────────────

_SCHEME_RE = re.compile(r'^[a-zA-Z][a-zA-Z0-9+.\-]*:')
_HOST_PORT_RE = re.compile(r'^[^:/]+:\d')
_website_validator = URLValidator(schemes=['http', 'https'])


def safe_url(value, max_len: int = 500) -> str:
    """URL interna do enrichment: só http/https com host; senão ''."""
    if not isinstance(value, str):
        return ''
    v = value.strip()
    if not v or len(v) > max_len or any(ord(c) < 33 for c in v):
        return ''
    try:
        parts = urlsplit(v)
    except ValueError:
        return ''
    if parts.scheme.lower() not in ('http', 'https') or not parts.netloc:
        return ''
    return v


def normalize_website(value, max_len: int = 300) -> str:
    """Site: aceita sem esquema (prefixa https://); só http/https. '' se inválido."""
    if not isinstance(value, str):
        return ''
    v = value.strip()
    if not v:
        return ''
    if '://' not in v:
        # 'javascript:...', 'mailto:...' têm esquema sem '//': recusa.
        # 'host:8080/x' é host com porta: aceita.
        if _SCHEME_RE.match(v) and not _HOST_PORT_RE.match(v):
            return ''
        v = f'https://{v}'
    if len(v) > max_len:
        return ''
    try:
        _website_validator(v)
    except DjangoValidationError:
        return ''
    return v


# ─── enrichment_data canônico ────────────────────────────────────────────────

TEXT_MAX = 300
LONG_TEXT_MAX = 2000
LIST_MAX = 20
EXTRA_KEYS_MAX = 30
EXTRA_KEY_LEN_MAX = 64

_TEXT, _LONG, _URL, _SITE, _NUM, _INT, _BOOL, _STRLIST, _TEXT_OR_URL = (
    'text', 'long', 'url', 'site', 'num', 'int', 'bool', 'strlist', 'text_or_url',
)

_DECISION_MAKER = {'name': _TEXT, 'role': _TEXT, 'url': _URL}
_BIO_LINK = {'label': _TEXT, 'url': _URL, 'display': _TEXT}

ENRICHMENT_SCHEMA = {
    'company': {
        'segment': _TEXT, 'city': _TEXT, 'state': _TEXT, 'opening_date': _TEXT,
        'years_open': _INT, 'company_size_rfb': _TEXT, 'registration_status': _TEXT,
        'establishment_type': _TEXT, 'legal_nature': _TEXT, 'share_capital': _NUM,
        'tax_regime': _TEXT, 'full_address': _LONG, 'cnpj': _TEXT, 'cnae_main': _TEXT,
        'cnae_description': _LONG,
    },
    'contact': {
        'partners': _STRLIST, 'landline': _TEXT, 'mobile': _TEXT, 'has_whatsapp': _BOOL,
        'email': _TEXT, 'email_verification': _TEXT, 'email_status': _TEXT, 'website': _SITE,
    },
    'google_maps': {
        'profile_url': _URL, 'profile_name': _TEXT, 'rating': _NUM, 'reviews_count': _INT,
        'has_website': _BOOL, 'phone': _TEXT, 'category': _TEXT, 'opening_hours': _LONG,
    },
    'linkedin': {
        'company_url': _URL, 'company_name': _TEXT, 'employee_range': _TEXT,
        'decision_makers': ('objlist', _DECISION_MAKER), 'partners_profile': _TEXT_OR_URL,
        'posts_summary': _LONG, 'last_post_date': _TEXT,
    },
    'instagram': {
        'handle': _TEXT, 'profile_url': _URL, 'bio': _LONG,
        'bio_links': ('objlist', _BIO_LINK), 'last_post_date': _TEXT,
        'last_post_summary': _LONG, 'owner_handle': _TEXT, 'owner_url': _URL,
    },
}


# Controles C0/DEL (menos tab e quebra de linha, tratados à parte).
_CTRL_RE = re.compile(r'[\x00-\x08\x0b-\x1f\x7f]')


def _clean_str(value: str, multiline: bool = False) -> str:
    """Tira caracteres de controle; tab vira espaço; quebra de linha só fica
    em texto longo."""
    text = _CTRL_RE.sub('', value).replace('\t', ' ')
    if not multiline:
        text = text.replace('\n', ' ')
    return text.strip()


def _text(value, limit=TEXT_MAX, multiline=False) -> str:
    if isinstance(value, str):
        return _clean_str(value, multiline)[:limit]
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if isinstance(value, float) and not math.isfinite(value):
            return ''
        return str(value)[:limit]
    return ''


def _num(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        try:
            parsed = float(value.strip().replace(',', '.'))
        except ValueError:
            return None
        return parsed if math.isfinite(parsed) else None
    return None


def _int(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) and value.is_integer() else None
    if isinstance(value, str) and value.strip().lstrip('-').isdigit():
        return int(value.strip())
    return None


def _coerce(kind, value):
    if isinstance(kind, tuple):  # ('objlist', schema)
        sub = kind[1]
        if not isinstance(value, list):
            return []
        out = []
        for entry in value[:LIST_MAX]:  # corta antes de percorrer
            if isinstance(entry, dict):
                out.append({k: _coerce(t, entry.get(k)) for k, t in sub.items()})
            if len(out) >= LIST_MAX:
                break
        return out
    if kind == _TEXT:
        return _text(value)
    if kind == _LONG:
        return _text(value, LONG_TEXT_MAX, multiline=True)
    if kind == _URL:
        return safe_url(value)
    if kind == _SITE:
        return normalize_website(value)
    if kind == _TEXT_OR_URL:
        text = _text(value)
        if _SCHEME_RE.match(text) and not safe_url(text):
            return ''  # 'javascript:' e afins nunca chegam à tela
        return text
    if kind == _NUM:
        return _num(value)
    if kind == _INT:
        return _int(value)
    if kind == _BOOL:
        return value if isinstance(value, bool) else None
    if kind == _STRLIST:
        if not isinstance(value, list):
            return []
        return [t for t in (_text(v) for v in value[:LIST_MAX]) if t]
    raise ValueError(f'tipo desconhecido: {kind}')  # pragma: no cover


def _extra_scalar(value):
    """Chave extra do bloco: só escalar (str/num/bool/None) é preservada."""
    if value is None or isinstance(value, bool):
        return True, value
    if isinstance(value, (int, float)):
        return (True, value) if math.isfinite(value) else (False, None)
    if isinstance(value, str):
        return True, _clean_str(value)[:TEXT_MAX]
    return False, None


def empty_enrichment() -> dict:
    return normalize_enrichment({})


def normalize_enrichment(data) -> dict:
    """enrichment_data canônico nos 5 blocos.

    Bloco ausente (ou não-objeto) vira bloco com todas as chaves vazias;
    texto aparado com limite; número/booleano inválido vira null; URL interna
    só http/https; listas com até 20 itens; chaves extras escalares mantidas;
    blocos de topo desconhecidos descartados.

    Levanta TypeError se ``data`` não for objeto e ValueError se o JSON
    normalizado passar de 32 KB.
    """
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise TypeError('enrichment_data deve ser um objeto JSON.')
    out = {}
    for block, schema in ENRICHMENT_SCHEMA.items():
        raw = data.get(block)
        raw = raw if isinstance(raw, dict) else {}
        norm = {key: _coerce(kind, raw.get(key)) for key, kind in schema.items()}
        extras = 0
        for key, value in raw.items():
            if key in schema or not isinstance(key, str) or len(key) > EXTRA_KEY_LEN_MAX:
                continue
            ok, scalar = _extra_scalar(value)
            if ok and extras < EXTRA_KEYS_MAX:
                norm[key] = scalar
                extras += 1
        out[block] = norm
    size = len(json.dumps(out, ensure_ascii=False).encode('utf-8'))
    if size > MAX_ENRICHMENT_BYTES:
        raise ValueError(
            f'enrichment_data passa do limite de 32 KB depois de normalizado ({size} bytes).'
        )
    return out


def _is_empty(value) -> bool:
    return value is None or value == '' or value == [] or value == {}


def merge_enrichment(old, new) -> dict:
    """Mescla por bloco/chave: valor novo não vazio sobrescreve; vazio não apaga."""
    merged = {k: (dict(v) if isinstance(v, dict) else v) for k, v in (old or {}).items()}
    for block, values in (new or {}).items():
        target = merged.get(block)
        if not isinstance(target, dict):
            target = {}
            merged[block] = target
        for key, value in values.items():
            if not _is_empty(value) or key not in target:
                target[key] = value
    return merged


def _block(enrichment, name) -> dict:
    block = (enrichment or {}).get(name) if isinstance(enrichment, dict) else None
    return block if isinstance(block, dict) else {}


def enrichment_email(enrichment) -> str:
    """E-mail do enrichment, salvo quando o pipeline o marcou como descartado
    (contabilidade/inválido): esse e-mail é de muitas empresas e não identifica
    o lead — nem para derivar contact_email, nem para casar opt-out."""
    contact = _block(enrichment, 'contact')
    if contact.get('email_status') in DISCARDED_EMAIL_STATUSES:
        return ''
    email = contact.get('email')
    return email if isinstance(email, str) else ''


def enrichment_phones(enrichment) -> list:
    """Telefones do enrichment na ordem de preferência: celular, fixo, Maps."""
    contact = _block(enrichment, 'contact')
    maps = _block(enrichment, 'google_maps')
    return [contact.get('mobile'), contact.get('landline'), maps.get('phone')]


# ─── Ingestão ────────────────────────────────────────────────────────────────

# Campos de topo que a ingestão só PREENCHE quando estão vazios no CRM.
TOP_FILL_FIELDS = (
    'contact_name', 'contact_email', 'contact_phone', 'cnpj', 'segment',
    'city', 'state', 'website', 'outbound_channel',
)

W_DV = 'cnpj_dv_invalido'
W_NO_KEY = 'sem_chave_de_deduplicacao'
W_OLDER = 'dados_mais_antigos_que_os_do_crm'
W_FUTURE = 'enriched_at_no_futuro_ajustado'

REASON_CUSTOMER = 'ja_e_cliente'
REASON_INBOUND = 'lead_inbound'

ITEM_DB_ERROR = 'Falha ao gravar este item; os demais seguiram. Reenvie o item.'


@dataclass
class _Plan:
    index: int
    action: str = 'error'  # created | updated | skipped_opt_out | skipped_existing | error
    data: dict = field(default_factory=dict)
    key: tuple | None = None               # ('cnpj', X) | ('email', x)
    emails: set = field(default_factory=set)
    phones: set = field(default_factory=set)
    warnings: list = field(default_factory=list)
    update_warnings: list = field(default_factory=list)
    prospect_id: int | None = None
    customer_id: int | None = None
    matched_by: str = ''
    reason: str = ''
    fields_filled: list = field(default_factory=list)
    changed: bool = False
    errors: dict | None = None
    raw_cnpj: str = ''
    raw_company: str = ''


def _soft_email(value) -> str:
    v = _text(value, 254)
    if not v:
        return ''
    try:
        validate_email(v)
    except DjangoValidationError:
        return ''
    return v


def _soft_state(value) -> str:
    v = _text(value).upper()
    return v if v in BRAZIL_STATES else ''


def _first_phone(candidates) -> str:
    for cand in candidates:
        text = _text(cand)
        if text and len(text) <= 20 and normalize_phone(text):
            return text
    return ''


def derive_fields(validated: dict, enrichment: dict) -> dict:
    """Campos de topo do Prospect: o valor recebido, ou derivado do enrichment.

    O telefone de topo é gravado em E.164 quando normalizável (mesmo formato do
    formulário do site; a busca do n8n casa pelos últimos 8 dígitos). No
    enrichment os telefones ficam como vieram.
    """
    company = enrichment['company']
    contact = enrichment['contact']
    linkedin = enrichment['linkedin']
    company_name = validated['company_name']

    email = validated.get('contact_email') or _soft_email(enrichment_email(enrichment))

    contact_name = validated.get('contact_name') or ''
    if not contact_name:
        makers = linkedin.get('decision_makers') or []
        partners = contact.get('partners') or []
        contact_name = (
            (makers[0].get('name') if makers else '')
            or (partners[0] if partners else '')
            or company_name
        )

    phone = validated.get('contact_phone') or _first_phone(enrichment_phones(enrichment))

    return {
        'company_name': company_name,
        'contact_name': contact_name[:200],
        'contact_email': email,
        'contact_phone': phone_e164(phone) or phone,
        'cnpj': validated.get('cnpj') or canonical_cnpj(company.get('cnpj')) or '',
        'segment': validated.get('segment') or company.get('segment', '')[:100],
        'city': validated.get('city') or company.get('city', '')[:100],
        'state': validated.get('state') or _soft_state(company.get('state')),
        'website': validated.get('website') or contact.get('website', ''),
        'outbound_channel': validated.get('outbound_channel') or '',
        'source': validated.get('source') or 'receita_federal',
        'enriched_at': validated.get('enriched_at'),
        'enrichment_data': enrichment,
    }


def _identity(cnpj, emails, phones):
    """(cnpj canônico, {e-mails minúsculos}, {telefones nacionais})."""
    canon = canonical_cnpj(cnpj) or ''
    email_set = {e.strip().lower() for e in emails if isinstance(e, str) and e.strip()}
    phone_set = {n for n in (normalize_phone(p) for p in phones) if n}
    return canon, email_set, phone_set


def opt_out_index() -> dict:
    """Índice de quem pediu opt-out (status ou flag): CNPJ, e-mail e telefones.

    Leve: do enrichment_data só extrai as chaves necessárias no banco (KT), sem
    carregar o JSON inteiro. JSON que não é objeto vira NULL e é ignorado.
    Usado pela ingestão e pelo CSV do discador.
    """
    index = {'cnpj': {}, 'email': {}, 'phone': {}}
    rows = (
        Prospect.objects.filter(Q(status='opt_out') | Q(opt_out_requested=True))
        .annotate(
            _e_email=KT('enrichment_data__contact__email'),
            _e_status=KT('enrichment_data__contact__email_status'),
            _e_mobile=KT('enrichment_data__contact__mobile'),
            _e_landline=KT('enrichment_data__contact__landline'),
            _e_maps=KT('enrichment_data__google_maps__phone'),
        )
        .order_by('id')
        .values_list('id', 'cnpj', 'contact_email', 'contact_phone',
                     '_e_email', '_e_status', '_e_mobile', '_e_landline', '_e_maps')
    )
    for pid, cnpj, email, phone, e_email, e_status, e_mobile, e_landline, e_maps in rows.iterator():
        extra_email = '' if e_status in DISCARDED_EMAIL_STATUSES else e_email
        canon, email_set, phone_set = _identity(cnpj, [email, extra_email], [phone, e_mobile, e_landline, e_maps])
        if canon:
            index['cnpj'].setdefault(canon, pid)
        for e in email_set:
            index['email'].setdefault(e, pid)
        for n in phone_set:
            index['phone'].setdefault(n, pid)
    return index


def match_opt_out(index: dict, cnpj: str, emails, phones):
    """('cnpj'|'email'|'phone', prospect_id) do primeiro casamento, ou None."""
    if cnpj and cnpj in index['cnpj']:
        return 'cnpj', index['cnpj'][cnpj]
    for e in sorted(emails):
        if e in index['email']:
            return 'email', index['email'][e]
    for n in sorted(phones):
        if n in index['phone']:
            return 'phone', index['phone'][n]
    return None


# ─── Lista de supressão (sobrevive a DELETE e anonimização) ──────────────────

SUPPRESSION_KIND_ORDER = ('cnpj', 'email', 'phone')
# Origens que a retirada do opt-out apaga. 'anonymize' nunca sai.
REVOCABLE_ORIGINS = ('opt_out', 'backfill')
_HASH_CHUNK = 1000


def suppression_hash(kind: str, value: str) -> str:
    """SHA-256 hex de "<kind>:<valor normalizado>" (sem segredo, estável)."""
    return hashlib.sha256(f'{kind}:{value}'.encode()).hexdigest()


def identity_keys(cnpj, emails, phones) -> set:
    """{(kind, valor normalizado)} — mesma normalização do índice de opt-out."""
    canon, email_set, phone_set = _identity(cnpj, emails, phones)
    keys = {('email', e) for e in email_set} | {('phone', n) for n in phone_set}
    if canon:
        keys.add(('cnpj', canon))
    return keys


def prospect_identity_keys(prospect) -> set:
    """Identificadores do prospect: CNPJ, e-mail de topo e do enrichment (menos
    o descartado), telefone de topo e do enrichment."""
    enrichment = prospect.enrichment_data
    return identity_keys(
        prospect.cnpj,
        [prospect.contact_email, enrichment_email(enrichment)],
        [prospect.contact_phone, *enrichment_phones(enrichment)],
    )


def record_suppression(keys, *, prospect_id, origin: str) -> None:
    rows = [
        ProspectOptOutSuppression(kind=k, value_hash=suppression_hash(k, v), prospect_id=prospect_id, origin=origin)
        for k, v in sorted(keys)
    ]
    if rows:
        ProspectOptOutSuppression.objects.bulk_create(rows, ignore_conflicts=True)


def sync_opt_out_suppression(prospect, *, adding: bool, was_opted_out) -> None:
    """Chamado pelo Prospect.save(): com opt-out grava os hashes; ao retirar,
    apaga só as linhas revogáveis DESTE prospect (as de outros registros e as
    da anonimização ficam). ``was_opted_out`` None = estado anterior desconhecido."""
    if prospect.opt_out_requested:
        record_suppression(prospect_identity_keys(prospect), prospect_id=prospect.pk, origin='opt_out')
    elif not adding and was_opted_out is not False:
        ProspectOptOutSuppression.objects.filter(
            prospect_id=prospect.pk, origin__in=REVOCABLE_ORIGINS,
        ).delete()


def suppression_hits(keys) -> dict:
    """{(kind, valor): prospect_id da supressão} para as chaves suprimidas.

    Consulta só os hashes pedidos (em blocos), nunca a tabela inteira."""
    hits = {}
    for kind in SUPPRESSION_KIND_ORDER:
        # Filtra por (kind, value_hash): usa o índice prospect_supp_kind_hash_idx.
        by_hash = {suppression_hash(k, v): (k, v) for k, v in keys if k == kind}
        hashes = sorted(by_hash)
        for i in range(0, len(hashes), _HASH_CHUNK):
            rows = ProspectOptOutSuppression.objects.filter(
                kind=kind, value_hash__in=hashes[i:i + _HASH_CHUNK],
            ).order_by('id').values_list('value_hash', 'prospect_id')
            for value_hash, pid in rows:
                hits.setdefault(by_hash[value_hash], pid)
    return hits


def first_hit(keys, hits):
    """('cnpj'|'email'|'phone', prospect_id) da supressão, na ordem de prioridade."""
    for kind in SUPPRESSION_KIND_ORDER:
        for key in sorted(k for k in keys if k[0] == kind):
            if key in hits:
                return kind, hits[key]
    return None


def parse_recipients(value) -> list | None:
    """Endereços de um campo "para" (aceita nome de exibição e lista separada
    por ',' ou ';'). None se QUALQUER parte não puder ser interpretada."""
    if not isinstance(value, str) or not value.strip():
        return None
    addresses = []
    for _name, addr in getaddresses([value.replace(';', ',')]):
        addr = addr.strip()
        if not addr:
            return None
        try:
            validate_email(addr)
        except DjangoValidationError:
            return None
        addresses.append(addr)
    return addresses or None


def email_blocked_by_opt_out(recipients) -> bool:
    """Algum destinatário pediu para não ser contatado? Casa com a lista de
    supressão ou com prospect em opt-out (e-mail de topo, ou do enrichment
    quando não descartado). Aceita o texto do campo "para" (interpretado por
    parse_recipients) ou uma lista de endereços. Campo que não dá para
    interpretar ⇒ bloqueia (lado seguro)."""
    emails = parse_recipients(recipients) if isinstance(recipients, str) else recipients
    if emails is None:
        return True
    normalized = {e.strip().lower() for e in emails if isinstance(e, str) and e.strip()}
    if not normalized:
        return True
    if suppression_hits({('email', e) for e in normalized}):
        return True
    enrichment_ok = Q(_e_status__isnull=True) | ~Q(_e_status__in=list(DISCARDED_EMAIL_STATUSES))
    return (
        Prospect.objects.filter(Q(status='opt_out') | Q(opt_out_requested=True))
        .annotate(
            _email_l=Lower('contact_email'),
            _e_email=Lower(KT('enrichment_data__contact__email')),
            _e_status=KT('enrichment_data__contact__email_status'),
        )
        .filter(Q(_email_l__in=normalized) | (Q(_e_email__in=normalized) & enrichment_ok))
        .exists()
    )


def suppressed_prospect_ids(prospects) -> set:
    """Ids dos prospects cujos identificadores estão na lista de supressão
    (usado pelas automações do n8n, página a página)."""
    keys_by_id = {p.id: prospect_identity_keys(p) for p in prospects}
    all_keys = set().union(*keys_by_id.values()) if keys_by_id else set()
    if not all_keys:
        return set()
    hits = suppression_hits(all_keys)
    return {pid for pid, keys in keys_by_id.items() if keys & hits.keys()}


def suppress_anonymized_customer(customer, prospects) -> None:
    """Anonimização (LGPD Art. 18 VI): grava a supressão dos prospects
    vinculados e do próprio cliente ANTES de limpar os dados."""
    for p in prospects:
        record_suppression(prospect_identity_keys(p), prospect_id=p.pk, origin='anonymize')
    document = customer.document or ''
    record_suppression(
        identity_keys(document if canonical_cnpj(document) else '', [customer.email], [customer.phone]),
        prospect_id=None, origin='anonymize',
    )


def audit_opt_out_transition(user, prospect, old_flag, old_at, request=None) -> None:
    """Trilha LGPD das transições do opt-out (marcar e retirar)."""
    if bool(old_flag) == bool(prospect.opt_out_requested):
        return
    log_audit(
        user,
        action='prospect_opt_out_set' if prospect.opt_out_requested else 'prospect_opt_out_revoked',
        resource_type='prospect',
        resource_id=prospect.id,
        old_value={'opt_out_requested': bool(old_flag), 'opt_out_at': old_at.isoformat() if old_at else None},
        new_value={
            'opt_out_requested': prospect.opt_out_requested,
            'opt_out_at': prospect.opt_out_at.isoformat() if prospect.opt_out_at else None,
        },
        request=request,
    )


def _existing_by_keys(cnpjs, emails):
    """Prospects já gravados: {cnpj: Prospect} e {email minúsculo: [Prospect...]}."""
    by_cnpj = {}
    if cnpjs:
        by_cnpj = {p.cnpj: p for p in Prospect.objects.filter(cnpj__in=list(cnpjs))}
    by_email = {}
    if emails:
        qs = (
            Prospect.objects.annotate(_email_l=Lower('contact_email'))
            .filter(_email_l__in=list(emails)).order_by('id')
        )
        for p in qs:
            by_email.setdefault(p._email_l, []).append(p)
    return by_cnpj, by_email


def _customers_by_keys(cnpjs, emails):
    """Clientes já cadastrados: {cnpj canônico: id} (documento formatado ou só
    dígitos) e {email minúsculo: id}."""
    by_doc, by_email = {}, {}
    if cnpjs:
        docs = set(cnpjs) | {clean_cnpj(c) for c in cnpjs}
        for cid, document in Customer.objects.filter(document__in=list(docs)).order_by('id').values_list('id', 'document'):
            by_doc.setdefault(canonical_cnpj(document) or document, cid)
    if emails:
        qs = (
            Customer.objects.annotate(_email_l=Lower('email'))
            .filter(_email_l__in=list(emails)).order_by('id').values_list('_email_l', 'id')
        )
        for email, cid in qs:
            by_email.setdefault(email, cid)
    return by_doc, by_email


@dataclass
class UpdateResult:
    fields_filled: list
    enrichment_data: dict
    enriched_at: object
    older: bool
    changed: bool


def compute_update(prospect: Prospect, data: dict) -> UpdateResult:
    """O que a ingestão mudaria num prospect outbound existente (sem gravar).

    Preenche só campos de topo vazios; mescla o enrichment, a menos que o dado
    recebido seja mais antigo que o gravado; nunca mexe em status, source,
    temperature, company_name nem responsável.
    """
    filled = [f for f in TOP_FILL_FIELDS if not getattr(prospect, f) and data.get(f)]
    current = prospect.enrichment_data if isinstance(prospect.enrichment_data, dict) else {}
    incoming_at = data['enriched_at']
    older = prospect.enriched_at is not None and incoming_at < prospect.enriched_at
    if older:
        enrichment, enriched_at = current, prospect.enriched_at
    else:
        enrichment = merge_enrichment(current, data['enrichment_data'])
        enriched_at = incoming_at
    changed = bool(filled) or enrichment != current or enriched_at != prospect.enriched_at
    return UpdateResult(filled, enrichment, enriched_at, older, changed)


def _create_prospect(data: dict, user) -> Prospect:
    return Prospect.objects.create(
        company_name=data['company_name'],
        contact_name=data['contact_name'],
        contact_email=data['contact_email'],
        contact_phone=data['contact_phone'],
        cnpj=data['cnpj'],
        segment=data['segment'],
        city=data['city'],
        state=data['state'],
        website=data['website'],
        outbound_channel=data['outbound_channel'],
        source=data['source'],
        status='outbound_base',
        temperature='cold',
        enriched_at=data['enriched_at'],
        enrichment_data=data['enrichment_data'],
        created_by=user,
    )


def _prepare(index: int, raw: dict, now, validate_item) -> _Plan:
    """Valida o item (validador injetado pela view) e deriva os campos, sem
    tocar no banco. ``validate_item(raw) -> (validated, None) | (None, errors)``."""
    plan = _Plan(index=index)
    plan.raw_cnpj = raw.get('cnpj')[:32] if isinstance(raw.get('cnpj'), str) else ''
    plan.raw_company = raw.get('company_name')[:200] if isinstance(raw.get('company_name'), str) else ''
    validated, errors = validate_item(raw)
    if errors:
        plan.errors = errors
        return plan
    validated = dict(validated)
    enrichment = validated.get('enrichment_data') or empty_enrichment()
    enriched_at = validated.get('enriched_at') or now
    if enriched_at > now:
        enriched_at = now
        plan.warnings.append(W_FUTURE)
    validated['enriched_at'] = enriched_at
    data = derive_fields(validated, enrichment)
    plan.data = data

    if data['cnpj'] and not cnpj_dv_ok(data['cnpj']):
        plan.warnings.append(W_DV)
    emails = [data['contact_email'], enrichment_email(enrichment)]
    phones = [data['contact_phone'], *enrichment_phones(enrichment)]
    _, plan.emails, plan.phones = _identity('', emails, phones)
    if data['cnpj']:
        plan.key = ('cnpj', data['cnpj'])
    elif data['contact_email']:
        plan.key = ('email', data['contact_email'].strip().lower())
    else:
        plan.warnings.append(W_NO_KEY)
    return plan


def _skip_inbound(plan: _Plan, prospect_id: int) -> None:
    plan.action = 'skipped_existing'
    plan.reason = REASON_INBOUND
    plan.prospect_id = prospect_id


def _apply_update(plan: _Plan, prospect_id: int) -> None:
    """Relê a linha travada: opt-out ou lead inbound nunca são alterados."""
    prospect = Prospect.objects.select_for_update().get(pk=prospect_id)
    plan.prospect_id = prospect.id
    if prospect.status == 'opt_out' or prospect.opt_out_requested:
        plan.action = 'skipped_opt_out'
        plan.matched_by = plan.key[0] if plan.key else 'cnpj'
        return
    if not prospect.is_outbound:
        _skip_inbound(plan, prospect.id)
        return
    plan.action = 'updated'
    result = compute_update(prospect, plan.data)
    plan.fields_filled = result.fields_filled
    plan.changed = result.changed
    plan.update_warnings = [W_OLDER] if result.older else []
    if not result.changed:
        return
    for name in result.fields_filled:
        setattr(prospect, name, plan.data[name])
    prospect.enrichment_data = result.enrichment_data
    prospect.enriched_at = result.enriched_at
    prospect.save(update_fields=[*result.fields_filled, 'enrichment_data', 'enriched_at', 'updated_at'])


def _apply_unsafe(plan: _Plan, user) -> None:
    if plan.action == 'updated':
        _apply_update(plan, plan.prospect_id)
        return
    try:
        with transaction.atomic():
            prospect = _create_prospect(plan.data, user)
            ProspectActivity.objects.create(
                prospect=prospect,
                activity_type='lead_created',
                subject=f'Lead outbound importado — {prospect.company_name}'[:200],
                created_by=user,
            )
            plan.prospect_id = prospect.id
    except IntegrityError:
        # Corrida no CNPJ: outro processo gravou depois do planejamento.
        cnpj = plan.data.get('cnpj')
        existing_id = (
            Prospect.objects.filter(cnpj=cnpj).values_list('id', flat=True).first() if cnpj else None
        )
        if existing_id is None:
            raise
        logger.info('outbound_ingest: corrida no CNPJ do item %s; relido', plan.index)
        _apply_update(plan, existing_id)


def _apply(plan: _Plan, user) -> None:
    """Grava um item num savepoint. Qualquer DatabaseError vira erro DO ITEM
    (os outros seguem), nunca 500 do lote."""
    try:
        with transaction.atomic():
            _apply_unsafe(plan, user)
    except DatabaseError:
        logger.exception('outbound_ingest: falha ao gravar o item %s', plan.index)
        plan.errors = {'non_field_errors': [ITEM_DB_ERROR]}
        plan.prospect_id = None


def run_ingest(raw_items: list, *, user, dry_run: bool, validate_item) -> dict:
    """Planeja (só leitura) e, fora do dry_run, aplica a ingestão outbound.

    Ordem por item: opt-out (CNPJ/e-mail/telefone, D3) → já é cliente → lead
    inbound (nunca alterado) → atualização do outbound existente → criação.
    Chave de idempotência = CNPJ canônico, senão e-mail; repetido no lote vira
    erro. ``validate_item`` é injetado pela view (validação do item via DRF).
    """
    now = timezone.now()
    plans = [_prepare(i, raw, now, validate_item) for i, raw in enumerate(raw_items)]
    valid = [p for p in plans if p.errors is None]

    optout = opt_out_index()
    plan_keys = {p.index: identity_keys(p.data['cnpj'], p.emails, p.phones) for p in valid}
    hits = suppression_hits(set().union(*plan_keys.values())) if valid else {}
    cnpjs = {p.data['cnpj'] for p in valid if p.data['cnpj']}
    emails = set().union(*(p.emails for p in valid)) if valid else set()
    by_cnpj, by_email = _existing_by_keys(cnpjs, emails)
    cust_by_doc, cust_by_email = _customers_by_keys(cnpjs, emails)

    seen = {}
    to_write = []
    for plan in valid:
        # opt-out ativo de outro registro OU lista de supressão (registro já
        # excluído/anonimizado)
        hit = match_opt_out(optout, plan.data['cnpj'], plan.emails, plan.phones) or first_hit(
            plan_keys[plan.index], hits,
        )
        if hit:
            plan.action = 'skipped_opt_out'
            plan.matched_by, plan.prospect_id = hit
            continue
        if plan.key and plan.key in seen:
            field_name = 'cnpj' if plan.key[0] == 'cnpj' else 'contact_email'
            plan.errors = {field_name: [f'duplicado no lote (item {seen[plan.key]})']}
            continue
        if plan.data['cnpj']:
            seen.setdefault(('cnpj', plan.data['cnpj']), plan.index)
        if plan.data['contact_email']:
            seen.setdefault(('email', plan.data['contact_email'].strip().lower()), plan.index)

        customer_id = cust_by_doc.get(plan.data['cnpj']) if plan.data['cnpj'] else None
        if customer_id is None:
            customer_id = next((cust_by_email[e] for e in sorted(plan.emails) if e in cust_by_email), None)
        if customer_id is not None:
            plan.action, plan.reason, plan.customer_id = 'skipped_existing', REASON_CUSTOMER, customer_id
            continue

        by_this_cnpj = by_cnpj.get(plan.data['cnpj']) if plan.data['cnpj'] else None
        same_email = [p for e in sorted(plan.emails) for p in by_email.get(e, [])]
        inbound = next(
            (p for p in ([by_this_cnpj] if by_this_cnpj else []) + same_email if not p.is_outbound), None,
        )
        if inbound is not None:
            _skip_inbound(plan, inbound.id)
            continue

        existing = None
        if plan.key and plan.key[0] == 'cnpj':
            existing = by_this_cnpj
        elif plan.key:
            existing = next((p for p in by_email.get(plan.key[1], []) if p.is_outbound), None)
        if existing is not None:
            plan.action = 'updated'
            plan.prospect_id = existing.id
            preview = compute_update(existing, plan.data)
            plan.fields_filled = preview.fields_filled
            plan.changed = preview.changed
            plan.update_warnings = [W_OLDER] if preview.older else []
        else:
            plan.action = 'created'
        to_write.append(plan)

    if not dry_run and to_write:
        # Ordem estável por chave: dois lotes concorrentes com os mesmos leads
        # travam linhas/índice na mesma ordem (evita deadlock).
        to_write.sort(key=lambda p: (p.key is None, p.key or ('', ''), p.index))
        with transaction.atomic():
            for plan in to_write:
                _apply(plan, user)

    return _response(plans, dry_run)


def _response(plans: list, dry_run: bool) -> dict:
    items, errors = [], []
    counts = {'created': 0, 'updated': 0, 'skipped_opt_out': 0, 'skipped_existing': 0}
    for plan in plans:
        if plan.errors is not None:
            plan.action = 'error'
            errors.append({
                'index': plan.index,
                'cnpj': plan.raw_cnpj,
                'company_name': plan.raw_company,
                'errors': plan.errors,
            })
            items.append({'index': plan.index, 'action': 'error'})
            continue
        counts[plan.action] += 1
        entry = {
            'index': plan.index,
            'action': plan.action,
            'prospect_id': plan.prospect_id,
            'cnpj': plan.data.get('cnpj', ''),
            'company_name': plan.data.get('company_name', ''),
            'warnings': plan.warnings + plan.update_warnings,
        }
        if plan.action == 'updated':
            entry['changed'] = plan.changed
            entry['fields_filled'] = plan.fields_filled
        elif plan.action == 'skipped_opt_out':
            entry['matched_by'] = plan.matched_by
        elif plan.action == 'skipped_existing':
            entry['reason'] = plan.reason
            if plan.customer_id is not None:
                entry['customer_id'] = plan.customer_id
        items.append(entry)
    return {
        'dry_run': dry_run,
        'total': len(plans),
        **counts,
        'errors': errors,
        'items': items,
    }


# ─── CSV do discador ─────────────────────────────────────────────────────────

DISCADOR_HEADER = ('nome', 'telefone', 'empresa', 'cidade', 'segmento', 'cnpj')
DISCADOR_DEFAULT_STATUSES = (*Prospect.OUTBOUND_STATUSES, 'no_show', 'follow_up')
# Exclusividade do pipeline: quem está na cadência de WhatsApp/e-mail não liga.
DISCADOR_DEFAULT_CHANNELS = ('phone', 'multi', '')

# O parser do app separa por [;,\t] sem tratar aspas: tudo isso vira espaço.
_CSV_BREAKERS_RE = re.compile(r'[\x00-\x1f\x7f;,"“”]')


def csv_clean(value) -> str:
    """Texto seguro para o CSV do discador: sem separador, quebra de linha nem
    aspas; espaços colapsados; sem = + - @ no começo (anti-fórmula)."""
    if value is None:
        return ''
    text = _CSV_BREAKERS_RE.sub(' ', str(value))
    text = ' '.join(text.split())
    return text.lstrip('=+-@ ').strip()


def discador_queryset(*, status=None, segment='', city='', outbound_channel=''):
    """Base: funil outbound, sempre sem opt-out (status ou flag)."""
    qs = (
        Prospect.objects.filter(Prospect.outbound_q())
        .exclude(status='opt_out')
        .exclude(opt_out_requested=True)
        .filter(status__in=list(status or DISCADOR_DEFAULT_STATUSES))
    )
    if segment:
        qs = qs.filter(segment__iexact=segment)
    if city:
        qs = qs.filter(city__iexact=city)
    if outbound_channel:
        qs = qs.filter(outbound_channel=outbound_channel)
    else:
        qs = qs.filter(outbound_channel__in=DISCADOR_DEFAULT_CHANNELS)
    return qs.only(
        'id', 'company_name', 'contact_name', 'contact_email', 'contact_phone', 'city',
        'state', 'segment', 'cnpj', 'enrichment_data', 'created_at',
    ).order_by('created_at', 'id')


def discador_rows(queryset, optout=None) -> list:
    """Linhas do CSV: telefone em E.164 (D4), sem telefone fora, repetido fora.

    Também fica fora a linha cujo telefone exportado, e-mail (de topo ou do
    enrichment, salvo o descartado) ou CNPJ casa com o opt-out de OUTRO
    registro (D3) ou com a lista de supressão (registro excluído/anonimizado):
    o opt-out é de quem foi contatado, não só do cadastro.
    """
    if optout is None:
        optout = opt_out_index()
    candidates = []
    for p in queryset.iterator():
        phone = ''
        for cand in (p.contact_phone, *enrichment_phones(p.enrichment_data)):
            phone = phone_e164(cand)
            if phone:
                break
        if not phone:
            continue
        cnpj, emails, phones = _identity(p.cnpj, [p.contact_email, enrichment_email(p.enrichment_data)], [phone])
        if match_opt_out(optout, cnpj, emails, phones):
            continue
        candidates.append((p, phone, identity_keys(cnpj, emails, phones)))

    hits = suppression_hits(set().union(*(keys for _, _, keys in candidates))) if candidates else {}
    rows, seen = [], set()
    for p, phone, keys in candidates:
        if phone in seen or keys & hits.keys():
            continue
        seen.add(phone)
        company = csv_clean(p.company_name)
        city, state = csv_clean(p.city), csv_clean(p.state)
        rows.append((
            csv_clean(p.contact_name) or company,
            phone,
            company,
            f'{city} - {state}' if city and state else city,
            csv_clean(p.segment),
            csv_clean(p.cnpj),
        ))
    return rows


def render_discador_csv(rows) -> str:
    lines = [','.join(DISCADOR_HEADER)] + [','.join(r) for r in rows]
    return '\n'.join(lines) + '\n'


# ─── Facets ──────────────────────────────────────────────────────────────────

def outbound_facets() -> dict:
    """Opções completas dos filtros rápidos sobre o funil outbound (D5)."""
    base = Prospect.objects.filter(Prospect.outbound_q())
    labels = dict(Prospect.OUTBOUND_CHANNEL_CHOICES)
    segments = (
        base.exclude(segment='').values('segment').annotate(n=Count('id')).order_by('-n', 'segment')
    )
    cities = (
        base.exclude(city='').values('city', 'state').annotate(n=Count('id')).order_by('-n', 'city', 'state')
    )
    channels = (
        base.exclude(outbound_channel='').values('outbound_channel')
        .annotate(n=Count('id')).order_by('-n', 'outbound_channel')
    )
    return {
        'total': base.count(),
        'segments': [{'value': r['segment'], 'count': r['n']} for r in segments],
        'cities': [{'value': r['city'], 'state': r['state'], 'count': r['n']} for r in cities],
        'channels': [
            {'value': r['outbound_channel'], 'label': labels.get(r['outbound_channel'], r['outbound_channel']),
             'count': r['n']}
            for r in channels
        ],
    }


# ─── Filtros da listagem (D2) ────────────────────────────────────────────────

def filter_by_funnel(queryset, funnel: str):
    if funnel == 'outbound':
        return queryset.filter(Prospect.outbound_q())
    if funnel == 'inbound':
        return queryset.exclude(Prospect.outbound_q())
    return queryset


def apply_outbound_filters(queryset, *, segment='', city='', cnpj='', outbound_channel=''):
    if segment:
        queryset = queryset.filter(segment__iexact=segment)
    if city:
        queryset = queryset.filter(city__iexact=city)
    if cnpj:
        canon = canonical_cnpj(cnpj)
        if canon:
            queryset = queryset.filter(cnpj=canon)
        else:
            queryset = queryset.filter(cnpj__icontains=cnpj)
    if outbound_channel:
        queryset = queryset.filter(outbound_channel=outbound_channel)
    return queryset
