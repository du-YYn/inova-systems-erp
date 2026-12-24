'use client';

// Ficha do prospect outbound: tudo o que o pipeline de prospecção coletou da
// empresa (Receita Federal, contato, Google Maps, LinkedIn, Instagram).
// Modelo: página 6 do PDF "Prospecção Fria Outbound" (card da Rodomacro).

import { useCallback, useEffect, useId, useState } from 'react';
import { Star, X, RefreshCw } from 'lucide-react';
import FocusTrap from '@/components/ui/FocusTrap';
import { Badge, type BadgeVariant } from '@/components/ui/Badge';
import { Skeleton } from '@/components/ui/Skeleton';
import { Sensitive } from '@/components/ui/Sensitive';
import { useDemoMode } from '@/components/ui/DemoContext';
import api from '@/lib/api';
import { safeHref } from '@/lib/url';
import {
  readEnrichment, formatDateBR, formatOpening, formatShareCapital, formatRating,
  formatCount, formatYesNo, withAt, shortUrl, phoneDigits, formatPhoneBR,
  EMAIL_STATUS_TONE, EMAIL_STATUS_FALLBACK, EMAIL_TONE_CLASSES,
} from './outbound';

/** Campos do prospect que a ficha usa (subconjunto do ProspectSerializer). */
export interface EnrichmentCardProspect {
  id: number;
  company_name: string;
  contact_name?: string;
  contact_email?: string;
  contact_phone?: string;
  cnpj?: string;
  segment?: string;
  city?: string;
  state?: string;
  website?: string;
  opt_out_requested?: boolean;
  opt_out_at?: string | null;
  enriched_at?: string | null;
  enrichment_data?: unknown;
}

interface ProspectEnrichmentCardProps {
  /** Dado que a tela já tem (lista/kanban): aparece na hora, enquanto o detalhe atualiza. */
  prospect: EnrichmentCardProspect;
  onClose: () => void;
}

type LoadState = 'loading' | 'ready' | 'error';

// ─── Peças pequenas ──────────────────────────────────────────────────────────

/** Vazio = "não encontrado" em itálico discreto (gray-500/400: contraste AA). */
function NotFound() {
  return <span className="italic text-gray-500 dark:text-gray-400">não encontrado</span>;
}

function Value({ text, sensitive = false }: { text?: string | null; sensitive?: boolean }) {
  if (!text) return <NotFound />;
  return sensitive ? <Sensitive>{text}</Sensitive> : <>{text}</>;
}

/** Endereço sem esquema ("empresa.com.br") vira https:// antes do safeHref. */
const withScheme = (url: string) => (!url || /^[a-z][a-z0-9+.-]*:/i.test(url) ? url : `https://${url}`);

/**
 * Link externo: só via safeHref (barra javascript: e afins), nova aba. Dado
 * pessoal no modo demo vira placeholder sem o href no DOM.
 */
function ExtLink({ href, text, sensitive = false }: { href: string; text: string; sensitive?: boolean }) {
  const { isDemoMode } = useDemoMode();
  const safe = safeHref(withScheme(href));
  const label = text || (safe ? shortUrl(safe) : '');
  if (!label) return <NotFound />;
  if (sensitive && isDemoMode) return <Sensitive>{label}</Sensitive>;
  if (!safe) return <>{label}</>;
  return (
    <a
      href={safe}
      target="_blank"
      rel="noopener noreferrer"
      className="underline underline-offset-2 decoration-gray-400 dark:decoration-gray-500 hover:text-accent-gold hover:decoration-accent-gold rounded-sm focus:outline-none focus-visible:ring-2 focus-visible:ring-accent-gold/50 break-words"
    >
      {label}
      <span className="sr-only"> (abre em nova aba)</span>
    </a>
  );
}

/** Linha "rótulo | valor" das seções de 2 colunas (dentro de um <dl>). */
function Row({ label, indent = false, children }: { label: string; indent?: boolean; children: React.ReactNode }) {
  return (
    <>
      <dt className={`text-gray-500 dark:text-gray-400 ${indent ? 'pl-3' : ''}`}>{label}</dt>
      <dd className="text-gray-900 dark:text-gray-100 min-w-0 break-words">{children}</dd>
    </>
  );
}

/** Campo empilhado (rótulo em cima, valor embaixo) da grade "Empresa". */
function Field({ label, className = '', children }: { label: string; className?: string; children: React.ReactNode }) {
  return (
    <div className={`min-w-0 ${className}`}>
      <dt className="text-xs text-gray-500 dark:text-gray-400">{label}</dt>
      <dd className="text-sm text-gray-900 dark:text-gray-100 mt-0.5 break-words">{children}</dd>
    </div>
  );
}

function Sub({ children }: { children: React.ReactNode }) {
  return <span className="block text-xs text-gray-500 dark:text-gray-400 mt-0.5">{children}</span>;
}

const ROW_GRID = 'grid grid-cols-[7rem_minmax(0,1fr)] sm:grid-cols-[8.5rem_minmax(0,1fr)] gap-x-4 gap-y-2.5 text-sm';

function SectionTitle({ id, children }: { id: string; children: React.ReactNode }) {
  return <h3 id={id} className="text-sm font-semibold text-gray-900 dark:text-gray-100 mb-3">{children}</h3>;
}

const registrationVariant = (status: string): BadgeVariant => {
  const s = status.toLowerCase();
  if (s === 'ativa') return 'success';
  if (s === 'suspensa') return 'warning';
  if (['baixada', 'inapta', 'nula'].includes(s)) return 'error';
  return 'neutral';
};

/** "Última em 22/12/2026 — 9 desde setembro" → linha principal + resto em cinza. */
function splitSummary(summary: string): [string, string] {
  const m = /^(.*?)\s+[—–]\s+(.*)$/.exec(summary);
  return m ? [m[1], m[2]] : [summary, ''];
}

function CardSkeleton() {
  return (
    <div className="space-y-6" aria-hidden="true">
      <div className="grid grid-cols-2 lg:grid-cols-4 gap-4">
        {Array.from({ length: 8 }).map((_, i) => (
          <div key={i} className="space-y-1.5">
            <Skeleton className="h-3 w-20" />
            <Skeleton className="h-4 w-32" />
          </div>
        ))}
      </div>
      <div className="grid md:grid-cols-2 gap-6">
        {Array.from({ length: 2 }).map((_, i) => (
          <div key={i} className="space-y-2">
            {Array.from({ length: 5 }).map((__, j) => <Skeleton key={j} className="h-4 w-full" />)}
          </div>
        ))}
      </div>
    </div>
  );
}

// ─── Ficha ───────────────────────────────────────────────────────────────────

export default function ProspectEnrichmentCard({ prospect: initial, onClose }: ProspectEnrichmentCardProps) {
  const uid = useId();
  const titleId = `${uid}-title`;
  const [prospect, setProspect] = useState<EnrichmentCardProspect>(initial);
  const [loadState, setLoadState] = useState<LoadState>('loading');
  // A listagem não traz enrichment_data (só o detalhe): sem ele, a ficha
  // mostra o esqueleto até o GET /prospects/{id}/ responder. Se um dia vier
  // junto, aparece na hora e o detalhe só atualiza.
  const hasInitialData = initial.enrichment_data !== undefined;

  const load = useCallback(async () => {
    setLoadState('loading');
    try {
      const fresh = await api.get<EnrichmentCardProspect>(`/sales/prospects/${initial.id}/`);
      setProspect(fresh);
      setLoadState('ready');
    } catch {
      setLoadState('error');
    }
  }, [initial.id]);

  useEffect(() => { load(); }, [load]);

  const e = readEnrichment(prospect.enrichment_data);
  const { company, contact, google_maps: maps, linkedin, instagram } = e;

  // Campos de topo (editáveis no CRM) valem primeiro; o enrichment completa.
  const segment = prospect.segment || company.segment;
  const city = prospect.city || company.city;
  const state = prospect.state || company.state;
  const cnpj = prospect.cnpj || company.cnpj;
  const email = contact.email || prospect.contact_email || '';
  const website = contact.website || prospect.website || '';
  // Lead manual não tem "celular" no enrichment: mostra o telefone do lead,
  // desde que não seja o mesmo número já exibido como fixo/Maps.
  const topPhone = prospect.contact_phone || '';
  const shownPhones = [contact.landline, maps.phone].filter(Boolean).map(phoneDigits);
  const mobile = contact.mobile || (topPhone && !shownPhones.includes(phoneDigits(topPhone)) ? topPhone : '');

  const subtitle = [segment, city, state].filter(Boolean).join(', ');
  const emailTone = EMAIL_STATUS_TONE[contact.email_status] ?? 'neutral';
  const emailVerification = contact.email_verification || EMAIL_STATUS_FALLBACK[contact.email_status] || '';
  const [firstBioLink, ...otherBioLinks] = instagram.bio_links;
  const [postsMain, postsRest] = splitSummary(linkedin.posts_summary);
  const collectedAt = formatDateBR(prospect.enriched_at);

  const showSkeleton = loadState === 'loading' && !hasInitialData;
  const showFullError = loadState === 'error' && !hasInitialData;

  return (
    <FocusTrap onClose={onClose}>
      <div className="fixed inset-0 z-[60] flex items-stretch sm:items-center justify-center sm:p-4">
        <div className="absolute inset-0 bg-black/40 backdrop-blur-sm animate-fade-in" onClick={onClose} aria-hidden="true" />
        <div
          role="dialog"
          aria-modal="true"
          aria-labelledby={titleId}
          className="relative flex flex-col w-full h-full sm:h-auto sm:max-h-[90vh] sm:max-w-5xl bg-white dark:bg-gray-800 sm:rounded-2xl shadow-modal overflow-hidden animate-modal-in"
        >
          {/* ── Cabeçalho (fixo): faixa azul-clara ─────────────────────────── */}
          <header className="shrink-0 flex items-start gap-3 px-5 sm:px-6 py-4 bg-blue-50 dark:bg-slate-900 border-b border-blue-100 dark:border-slate-700">
            <div className="flex-1 min-w-0 flex flex-col sm:flex-row sm:items-start sm:justify-between gap-3">
              <div className="min-w-0">
                <h2 id={titleId} className="text-lg sm:text-xl font-semibold text-gray-900 dark:text-gray-100 break-words">
                  <Sensitive>{prospect.company_name}</Sensitive>
                </h2>
                <p className="text-sm text-gray-600 dark:text-gray-300 mt-0.5">
                  {subtitle || <NotFound />}
                </p>
                <p className="text-xs text-gray-600 dark:text-gray-400 mt-1 tabular-nums">
                  CNPJ {cnpj ? <Sensitive>{cnpj}</Sensitive> : <NotFound />}
                </p>
              </div>
              <div className="flex flex-wrap items-center gap-2 sm:justify-end">
                {company.registration_status && (
                  <Badge variant={registrationVariant(company.registration_status)} size="md">
                    <span className="sr-only">Situação cadastral: </span>{company.registration_status}
                  </Badge>
                )}
                {company.establishment_type && (
                  <Badge variant="neutral" size="md">
                    <span className="sr-only">Estabelecimento: </span>{company.establishment_type}
                  </Badge>
                )}
                {prospect.opt_out_requested && (
                  <Badge variant="error" size="md">
                    Opt-out{prospect.opt_out_at ? ` em ${formatDateBR(prospect.opt_out_at)}` : ''}
                    <span className="sr-only">: pediu para não ser contatado</span>
                  </Badge>
                )}
              </div>
            </div>
            <button
              type="button"
              onClick={onClose}
              className="shrink-0 p-2 -mr-2 -mt-1 rounded-xl text-gray-500 dark:text-gray-400 hover:bg-blue-100 dark:hover:bg-slate-800 focus:outline-none focus-visible:ring-2 focus-visible:ring-accent-gold/50"
              aria-label="Fechar ficha"
            >
              <X className="w-5 h-5" />
            </button>
          </header>

          {/* ── Corpo (só ele rola) ──────────────────────────────────────── */}
          <div className="flex-1 overflow-y-auto px-5 sm:px-6 py-5">
            {showSkeleton ? (
              <>
                <p role="status" className="sr-only">Carregando a ficha…</p>
                <CardSkeleton />
              </>
            ) : showFullError ? (
              <div role="alert" className="py-10 text-center">
                <p className="text-sm font-medium text-gray-900 dark:text-gray-100">Não foi possível carregar a ficha deste lead.</p>
                <p className="text-sm text-gray-600 dark:text-gray-400 mt-1">Confira a conexão e tente de novo.</p>
                <button
                  type="button"
                  onClick={load}
                  className="mt-4 inline-flex items-center gap-1.5 px-3 py-2 rounded-lg text-sm font-medium border border-gray-200 dark:border-gray-600 text-gray-700 dark:text-gray-200 hover:bg-gray-50 dark:hover:bg-gray-700 focus:outline-none focus-visible:ring-2 focus-visible:ring-accent-gold/50"
                >
                  <RefreshCw className="w-4 h-4" aria-hidden="true" /> Tentar novamente
                </button>
              </div>
            ) : (
              <div className="space-y-6">
                {loadState === 'error' && (
                  <div role="status" className="flex flex-wrap items-center gap-2 text-xs text-amber-800 dark:text-amber-300 bg-amber-50 dark:bg-amber-900/20 border border-amber-200 dark:border-amber-800/40 rounded-lg px-3 py-2">
                    Não foi possível atualizar a ficha; mostrando os dados da lista.
                    <button type="button" onClick={load} className="font-semibold underline underline-offset-2 focus:outline-none focus-visible:ring-2 focus-visible:ring-accent-gold/50 rounded-sm">
                      Tentar novamente
                    </button>
                  </div>
                )}

                {/* Empresa */}
                <section aria-labelledby={`${uid}-empresa`}>
                  <SectionTitle id={`${uid}-empresa`}>Empresa</SectionTitle>
                  <dl className="grid grid-cols-2 lg:grid-cols-4 gap-x-6 gap-y-4">
                    <Field label="Segmento"><Value text={segment} /></Field>
                    <Field label="Cidade"><Value text={[city, state].filter(Boolean).join(', ')} /></Field>
                    <Field label="Tempo de abertura"><Value text={formatOpening(company)} /></Field>
                    <Field label="Porte"><Value text={company.company_size_rfb} /></Field>
                    <Field label="Situação cadastral"><Value text={company.registration_status} /></Field>
                    <Field label="Estabelecimento"><Value text={company.establishment_type} /></Field>
                    <Field label="Natureza jurídica"><Value text={company.legal_nature} /></Field>
                    <Field label="Capital social"><Value text={formatShareCapital(company.share_capital)} /></Field>
                    <Field label="Regime tributário"><Value text={company.tax_regime} /></Field>
                    <Field label="Endereço completo" className="col-span-2 lg:col-span-3">
                      <Value text={company.full_address} sensitive />
                    </Field>
                  </dl>
                </section>

                {/* Contato | Google Maps */}
                <div className="grid gap-6 md:grid-cols-2 md:gap-0 border-t border-gray-200 dark:border-gray-700 pt-6">
                  <section aria-labelledby={`${uid}-contato`} className="md:pr-6">
                    <SectionTitle id={`${uid}-contato`}>Contato</SectionTitle>
                    <dl className={ROW_GRID}>
                      <Row label="Sócios">
                        {contact.partners.length > 0 ? (
                          <ul className="space-y-0.5">
                            {contact.partners.map((p, i) => <li key={i}><Sensitive>{p}</Sensitive></li>)}
                          </ul>
                        ) : <NotFound />}
                      </Row>
                      <Row label="Telefone fixo"><Value text={formatPhoneBR(contact.landline)} sensitive /></Row>
                      <Row label="Celular">
                        {mobile ? (
                          <span className="inline-flex flex-wrap items-center gap-1.5">
                            <Sensitive>{formatPhoneBR(mobile)}</Sensitive>
                            {/* WhatsApp só vale para o celular coletado, não para o telefone do lead */}
                            {contact.mobile && contact.has_whatsapp && <Badge variant="success">WhatsApp</Badge>}
                          </span>
                        ) : <NotFound />}
                      </Row>
                      <Row label="E-mail"><Value text={email} sensitive /></Row>
                      <Row label="Verificação">
                        {emailVerification ? (
                          <span className={`inline-flex items-center px-2 py-0.5 rounded-full border text-xs font-medium ${EMAIL_TONE_CLASSES[emailTone]}`}>
                            {emailVerification}
                          </span>
                        ) : <NotFound />}
                      </Row>
                      <Row label="Site">
                        {website ? <ExtLink href={website} text={shortUrl(website)} /> : <NotFound />}
                      </Row>
                    </dl>
                  </section>

                  <section aria-labelledby={`${uid}-maps`} className="md:pl-6 md:border-l border-gray-200 dark:border-gray-700">
                    <SectionTitle id={`${uid}-maps`}>Google Maps</SectionTitle>
                    <dl className={ROW_GRID}>
                      <Row label="Link do perfil">
                        {maps.profile_url ? <ExtLink href={maps.profile_url} text={maps.profile_name} /> : <Value text={maps.profile_name} />}
                      </Row>
                      <Row label="Nota">
                        {maps.rating != null ? (
                          <span className="inline-flex items-center gap-1 tabular-nums">
                            <Star className="w-3.5 h-3.5 fill-amber-400 text-amber-500" aria-hidden="true" />
                            {formatRating(maps.rating)}
                          </span>
                        ) : <NotFound />}
                      </Row>
                      <Row label="Avaliações"><span className="tabular-nums"><Value text={formatCount(maps.reviews_count)} /></span></Row>
                      <Row label="Tem site"><Value text={formatYesNo(maps.has_website)} /></Row>
                      <Row label="Telefone"><Value text={formatPhoneBR(maps.phone)} sensitive /></Row>
                      <Row label="Categoria"><Value text={maps.category} /></Row>
                      <Row label="Horário"><Value text={maps.opening_hours} /></Row>
                    </dl>
                  </section>
                </div>

                {/* LinkedIn | Instagram */}
                <div className="grid gap-6 md:grid-cols-2 md:gap-0 border-t border-gray-200 dark:border-gray-700 pt-6">
                  <section aria-labelledby={`${uid}-linkedin`} className="md:pr-6">
                    <SectionTitle id={`${uid}-linkedin`}>LinkedIn</SectionTitle>
                    <dl className={ROW_GRID}>
                      <Row label="Perfil da empresa">
                        {linkedin.company_url
                          ? <ExtLink href={linkedin.company_url} text={linkedin.company_name} />
                          : <Value text={linkedin.company_name} />}
                      </Row>
                      <Row label="Funcionários"><Value text={linkedin.employee_range} /></Row>
                      {linkedin.decision_makers.length > 0 ? (
                        linkedin.decision_makers.map((d, i) => (
                          <Row key={i} label={`Decisor ${i + 1}`}>
                            {d.url ? <ExtLink href={d.url} text={d.name} sensitive /> : <Value text={d.name} sensitive />}
                            {d.role && <Sub>{d.role}</Sub>}
                          </Row>
                        ))
                      ) : (
                        <Row label="Decisor"><NotFound /></Row>
                      )}
                      <Row label="Perfil dos sócios">
                        {safeHref(withScheme(linkedin.partners_profile))
                          ? <ExtLink href={linkedin.partners_profile} text="" sensitive />
                          : <Value text={linkedin.partners_profile} sensitive />}
                      </Row>
                      <Row label="Postagens">
                        {linkedin.posts_summary ? (
                          <>{postsMain}{postsRest && <Sub>{postsRest}</Sub>}</>
                        ) : linkedin.last_post_date ? (
                          <>Última em {formatDateBR(linkedin.last_post_date)}</>
                        ) : <NotFound />}
                      </Row>
                    </dl>
                  </section>

                  <section aria-labelledby={`${uid}-instagram`} className="md:pl-6 md:border-l border-gray-200 dark:border-gray-700">
                    <SectionTitle id={`${uid}-instagram`}>Instagram</SectionTitle>
                    <dl className={ROW_GRID}>
                      <Row label="Perfil da empresa">
                        {instagram.profile_url
                          ? <ExtLink href={instagram.profile_url} text={withAt(instagram.handle)} />
                          : <Value text={withAt(instagram.handle)} />}
                      </Row>
                      <Row label="Bio"><Value text={instagram.bio} /></Row>
                      <Row label="Links da bio">
                        {firstBioLink ? (
                          <>
                            <ExtLink href={firstBioLink.url} text={firstBioLink.display || shortUrl(firstBioLink.url)} />
                            {firstBioLink.url && firstBioLink.display && shortUrl(firstBioLink.url) !== firstBioLink.display && (
                              <Sub>{shortUrl(firstBioLink.url)}</Sub>
                            )}
                          </>
                        ) : <NotFound />}
                      </Row>
                      {otherBioLinks.map((l, i) => (
                        <Row key={i} label={l.label || 'Link'} indent>
                          <ExtLink href={l.url} text={l.display || shortUrl(l.url)} />
                          {l.url && l.display && shortUrl(l.url) !== l.display && <Sub>{shortUrl(l.url)}</Sub>}
                        </Row>
                      ))}
                      <Row label="Última publicação">
                        {instagram.last_post_date || instagram.last_post_summary ? (
                          <>
                            {formatDateBR(instagram.last_post_date) || <NotFound />}
                            {instagram.last_post_summary && <Sub>{instagram.last_post_summary}</Sub>}
                          </>
                        ) : <NotFound />}
                      </Row>
                      <Row label="Proprietário">
                        {instagram.owner_url
                          ? <ExtLink href={instagram.owner_url} text={withAt(instagram.owner_handle)} sensitive />
                          : <Value text={withAt(instagram.owner_handle)} sensitive />}
                      </Row>
                    </dl>
                  </section>
                </div>
              </div>
            )}
          </div>

          {/* ── Rodapé (fixo) ───────────────────────────────────────────── */}
          <footer className="shrink-0 border-t border-gray-200 dark:border-gray-700 px-5 sm:px-6 py-3 text-xs text-gray-600 dark:text-gray-400">
            {collectedAt
              ? <>Dados coletados em <span className="tabular-nums">{collectedAt}</span>. </>
              : <>Sem data de coleta (lead cadastrado no CRM). </>}
            Em itálico, o que não foi encontrado.
          </footer>
        </div>
      </div>
    </FocusTrap>
  );
}
