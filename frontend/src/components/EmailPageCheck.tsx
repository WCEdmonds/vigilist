import { useEffect, useRef, useState } from 'react';
import {
  checkEmailPages, reprepareEmailPages,
  type EmailPageCheckResult, type EmailPageCheckRow, type EmailPageImaging, type ReprepareResult,
} from '../api/client';

interface Props {
  setId: number;
  /** Name the CSV download. */
  name: string;
  prefix: string;
  /** A draft set: nothing produced yet, so fresh pages simply go into it. */
  draft: boolean;
  /** Where a replacement set could start, for the next-step note. */
  batesBegin: string | null;
  onOpenDoc: (id: string) => void;
  /** Emails were queued for new pages (a draft's validation now waits on them). */
  onReprepared?: () => void;
}

// Each request is also time-boxed server side (Firebase Hosting's proxy cuts
// requests at 60 s), so a chunk can come back with fewer checked.
const CHUNK = 50;
// The re-prepare endpoint creates an imaging task per email before it
// answers: keep each request well inside the proxy's 60 s.
const REPREPARE_BATCH = 100;
const SHOWN = 100;

type Phase = 'idle' | 'running' | 'stopped' | 'error' | 'done';

const errorText = (e: unknown) => (e instanceof Error ? e.message : String(e));
const plural = (n: number, word: string) => `${n} ${word}${n === 1 ? '' : 's'}`;

function producedRange(r: EmailPageCheckRow): string {
  if (!r.produced_begin) return '—';
  return r.produced_end && r.produced_end !== r.produced_begin
    ? `${r.produced_begin}–${r.produced_end}`
    : r.produced_begin;
}

/** How the inline images drawn in the email's pages would change, or null
 *  when they wouldn't (or the layout failed). Never recorded counts as none. */
function inlineChange(r: EmailPageCheckRow): string | null {
  if (r.inline_expected == null) return null;
  const now = r.inline_now ?? 0;
  if (now !== r.inline_expected) return `inline images: ${now} → ${r.inline_expected}`;
  // Same count, same pages: listed only because it draws different images.
  if (r.inline_now != null && !r.error && r.pages_expected === r.pages_now) return 'different inline images';
  return null;
}

/** RFC 4180: quote when needed, double the quotes. */
function csvCell(v: string | number | null): string {
  const s = v == null ? '' : String(v);
  return /[",\r\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
}

function downloadCsv(rows: (string | number | null)[][], filename: string) {
  // BOM + CRLF, as the load files are written, so Excel reads it as UTF-8.
  const text = '\ufeff' + rows.map(cells => cells.map(csvCell).join(',')).join('\r\n') + '\r\n';
  const url = URL.createObjectURL(new Blob([text], { type: 'text/csv;charset=utf-8' }));
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

/**
 * Lays a set's prepared emails out again with the current renderer and lists
 * those that would land on a different number of pages or show their inline
 * images differently, so their pages can be re-prepared: in a draft, before
 * it locks; in a locked set, for a new production set. The check runs in
 * small chunks: one request for a whole set would outlive the hosting proxy.
 */
export default function EmailPageCheck({ setId, name, prefix, draft, batesBegin, onOpenDoc, onReprepared }: Props) {
  const [phase, setPhase] = useState<Phase>('idle');
  const [progress, setProgress] = useState<{ done: number; total: number } | null>(null);
  const [rows, setRows] = useState<EmailPageCheckRow[]>([]);
  // Offset of the next request: where Resume and Skip one pick up.
  const [resumeAt, setResumeAt] = useState(0);
  const [skipped, setSkipped] = useState(0);
  const [checkError, setCheckError] = useState('');
  const [imaging, setImaging] = useState<EmailPageImaging | null>(null);
  // Re-prepared pages were asked for (or found in progress) this session.
  const [watching, setWatching] = useState(false);
  // Per document, what re-prepare said: overrides the row's status.
  const [sent, setSent] = useState<Record<string, string>>({});
  const [reprepared, setReprepared] = useState<ReprepareResult | null>(null);
  const [acting, setActing] = useState(false);
  const [queuing, setQueuing] = useState<{ done: number; total: number } | null>(null);
  const [actionError, setActionError] = useState('');
  // The running loop's controller: Stop and unmount abort it, and while it
  // is set no second loop starts.
  const abortRef = useRef<AbortController | null>(null);
  // After a request fails, check one email per request up to this offset (the
  // rest of that chunk): the server starts a new email at any point in its
  // budget, so the one that outlived the proxy can sit anywhere in the chunk.
  // Every error shown then comes from a single email, the one Skip one skips.
  const narrowUntilRef = useRef(0);

  useEffect(() => () => abortRef.current?.abort(), []);

  const runCheck = async (from: number) => {
    if (abortRef.current) return;
    const ctrl = new AbortController();
    abortRef.current = ctrl;
    setPhase('running');
    setCheckError('');
    setResumeAt(from);
    let offset: number | null = from;
    try {
      while (offset !== null) {
        const limit = offset < narrowUntilRef.current ? 1 : CHUNK;
        let r: EmailPageCheckResult;
        try {
          r = await checkEmailPages(setId, offset, limit, ctrl.signal);
        } catch (e) {
          if (limit === 1 || ctrl.signal.aborted) throw e;
          narrowUntilRef.current = offset + CHUNK;
          continue;
        }
        if (ctrl.signal.aborted) return;
        // The candidate list can shift under a running check (pages being
        // prepared elsewhere), so a row may come back twice.
        setRows(prev => {
          const seen = new Set(prev.map(x => x.document_id));
          return [...prev, ...r.mismatched.filter(x => !seen.has(x.document_id))];
        });
        setProgress({ done: r.offset + r.checked, total: r.total });
        setImaging(r.imaging);
        if (r.imaging.queued + r.imaging.running > 0) setWatching(true);
        offset = r.next_offset;
        setResumeAt(offset ?? r.total);
      }
      setPhase('done');
    } catch (e) {
      if (ctrl.signal.aborted) return;
      setCheckError(errorText(e));
      setPhase('error');
    } finally {
      if (abortRef.current === ctrl) abortRef.current = null;
    }
  };

  const startCheck = () => {
    if (abortRef.current) return;
    setRows([]);
    setProgress(null);
    setSkipped(0);
    setSent({});
    setReprepared(null);
    setActionError('');
    setWatching(false);
    narrowUntilRef.current = 0;
    runCheck(0);
  };

  const stop = () => {
    abortRef.current?.abort();
    abortRef.current = null;
    setPhase('stopped');
  };

  // One email can take longer to lay out than the proxy allows; step past it
  // (the failed request checked that email alone).
  const skipOne = () => {
    const next = resumeAt + 1;
    setSkipped(n => n + 1);
    if (progress && next >= progress.total) {
      setProgress({ done: progress.total, total: progress.total });
      setResumeAt(progress.total);
      setPhase('done');
    } else {
      runCheck(next);
    }
  };

  const reprepare = async (ids: string[]) => {
    setActing(true);
    setActionError('');
    setQueuing({ done: 0, total: ids.length });
    const result: ReprepareResult = { queued: 0, refused: [], failed_to_start: 0 };
    const status: Record<string, string> = {};
    try {
      for (let i = 0; i < ids.length; i += REPREPARE_BATCH) {
        const batch = ids.slice(i, i + REPREPARE_BATCH);
        const r = await reprepareEmailPages(setId, batch);
        setQueuing({ done: i + batch.length, total: ids.length });
        result.queued += r.queued;
        result.refused.push(...r.refused);
        result.failed_to_start += r.failed_to_start;
        const refused = new Map(r.refused.map(x => [x.document_id, x.reason]));
        for (const id of batch) {
          status[id] = refused.get(id) ?? (r.failed_to_start ? 'Couldn’t start' : 'Queued for new pages');
        }
      }
    } catch (e) {
      setActionError(errorText(e));
    }
    setQueuing(null);
    setSent(prev => ({ ...prev, ...status }));
    setReprepared(result);
    // Ones that couldn't start show up as failed, watched or not. Until the
    // status below answers, what was just queued counts as pending, so a
    // failed status call can't read as "Pages prepared."
    if (result.queued > 0) {
      setWatching(true);
      setImaging(prev => ({
        queued: result.queued,
        running: 0,
        failed: (prev?.failed ?? []).filter(f => !(f.document_id in status)),
      }));
    }
    // Always: a batch the server took then failed to start (or that threw
    // after the server cleared pages) still changed what lock may do.
    onReprepared?.();
    try {
      setImaging((await checkEmailPages(setId, 0, 0)).imaging);
    } catch (e) {
      console.warn('email pages status failed:', e);
    }
    setActing(false);
  };

  const ready = rows.filter(r => r.can_reprepare && !r.error && !(r.document_id in sent));
  const statusOf = (r: EmailPageCheckRow) => sent[r.document_id] ?? r.error ?? r.reason
    ?? (r.annotations ? `Ready; ${plural(r.annotations, 'note')} on its pages` : 'Ready');

  const handleReprepare = () => {
    const k = ready.length;
    // Notes are pinned to a page number and a spot on it; nothing moves them.
    const noted = ready.filter(r => r.annotations > 0).length;
    if (!window.confirm(
      `Replace the page images of ${plural(k, 'email')} with a fresh layout?\n\n`
      + (draft
        ? 'This draft can be locked once the new pages are prepared. Sets already packaged keep the pages they delivered.'
        : 'This set’s rendered pages and package are kept exactly as delivered, but these documents will no longer match them. '
          + 'To produce the corrected pages, build a new production set.')
      + (noted ? `\n\n${plural(noted, 'email')} ${noted === 1 ? 'has' : 'have'} reviewer notes pinned to pages. `
        + 'The notes keep their old page number and position, so they may land on the wrong page or on none.' : ''),
    )) return;
    reprepare(ready.map(r => r.document_id));
  };

  // A draft has produced nothing: no produced range, and its pages are as prepared.
  const stored = draft ? 'Prepared' : 'Produced';
  const handleCsv = () => downloadCsv([
    [...(draft ? [] : ['Produced Begin', 'Produced End']), 'Control Number', 'Disposition',
      `Pages ${stored}`, 'Pages Now', `Inline Images ${stored}`, 'Inline Images Now', 'Status'],
    ...rows.map(r => [...(draft ? [] : [r.produced_begin, r.produced_end]), r.control_number, r.disposition,
      r.pages_now, r.pages_expected, r.inline_now, r.inline_expected, statusOf(r)]),
  ], `email_pages_${(name || prefix).replace(/[^\w.-]+/g, '_')}.csv`);

  const left = imaging ? imaging.queued + imaging.running : 0;
  const preparing = left > 0 && phase !== 'running';

  // Poll while re-prepared pages are being made; stops by itself once every
  // job has finished or failed, and on unmount.
  useEffect(() => {
    if (!preparing) return;
    const timer = window.setInterval(() => {
      checkEmailPages(setId, 0, 0)
        .then(r => setImaging(r.imaging))
        .catch(e => console.warn('email pages poll failed:', e));
    }, 5000);
    return () => window.clearInterval(timer);
  }, [preparing, setId]);

  const done = progress?.done ?? 0;
  const total = progress?.total ?? 0;
  const differ = rows.filter(r => !r.error);
  const unlaid = rows.length - differ.length;
  const pagesNow = differ.reduce((n, r) => n + r.pages_now, 0);
  const pagesExpected = differ.reduce((n, r) => n + (r.pages_expected ?? 0), 0);
  const inlineDiffer = differ.filter(r => inlineChange(r) !== null).length;
  const asStored = draft ? 'as prepared' : 'as produced';
  const notChecked = skipped > 0 ? ` ${skipped} not checked.` : '';
  const failed = imaging?.failed ?? [];
  const showImaging = phase !== 'running' && (watching || failed.length > 0);
  const showNext = showImaging && watching && left === 0;
  const settled = phase === 'done' || phase === 'stopped' || phase === 'error';

  const summary = (() => {
    if (total === 0) return 'No prepared emails in this set.';
    if (rows.length === 0) {
      if (skipped === 0) return `All ${total} prepared emails lay out ${asStored}: same number of pages, same inline images.`;
      return total > skipped
        ? `All ${total - skipped} emails checked lay out ${asStored}: same number of pages, same inline images.${notChecked}`
        : `No emails could be checked.${notChecked}`;
    }
    const parts: string[] = [];
    if (differ.length > 0) {
      const inline = inlineDiffer > 0 ? `; ${inlineDiffer} with different inline images` : '';
      parts.push(`${differ.length} of ${total} emails would lay out differently now (${pagesNow} pages → ${pagesExpected} pages${inline}).`);
    }
    if (unlaid > 0) parts.push(`${unlaid} of ${total} couldn’t be laid out.`);
    return parts.join(' ') + notChecked;
  })();

  return (
    <section className="sf-section" aria-labelledby="pb-email-title">
      <div className="sf-head">
        <h3 className="sf-title" id="pb-email-title">Email pages</h3>
        {settled && !showNext && (
          <button type="button" className="sf-clear" disabled={acting} onClick={startCheck}>Check again</button>
        )}
      </div>
      <p className="sf-hint">
        Lay this set’s emails out again with the current renderer and list any that would land on a different number of pages or show their inline images differently.
      </p>

      <div className="pb-stack">
        {phase === 'idle' && (
          <button type="button" className="btn btn-secondary btn-sm" onClick={startCheck}>Check email pages</button>
        )}

        {phase === 'running' && (
          <div className="pb-progress-row">
            <div className="pb-progress" role="status">
              <span>Checking emails… {progress ? `${done}/${total}` : ''}</span>
              <div className="pb-progress-track">
                <div className="pb-progress-bar" style={{ width: `${total ? Math.round((done / total) * 100) : 0}%` }} />
              </div>
            </div>
            <button type="button" className="btn btn-ghost btn-sm" onClick={stop}>Stop</button>
          </div>
        )}

        {phase === 'error' && (
          <div className="pb-actions">
            <span className="sf-error" role="alert">
              Checking stopped{progress ? ` at ${done}/${total}` : ''}: {checkError}
            </span>
            <button type="button" className="btn btn-secondary btn-sm" onClick={() => runCheck(resumeAt)}>Resume</button>
            <button type="button" className="btn btn-ghost btn-sm" onClick={skipOne}
              title="Leave this email unchecked and carry on">
              Skip one
            </button>
          </div>
        )}

        {phase === 'stopped' && (
          <div className="pb-actions">
            <span className="sf-note" role="status">
              Stopped{progress ? ` at ${done}/${total}` : ''}.{rows.length > 0 ? ` ${plural(rows.length, 'email')} found so far.` : ''}{notChecked}
            </span>
            <button type="button" className="btn btn-secondary btn-sm" onClick={() => runCheck(resumeAt)}>Resume</button>
          </div>
        )}

        {phase === 'done' && (
          <p className={rows.length === 0 && total > 0 && skipped === 0 ? 'sf-note pb-ok-text'
            : skipped > 0 ? 'sf-note pb-warn-text' : 'sf-note'} role="status">{summary}</p>
        )}

        {rows.length > 0 && (
          <>
            <div className="pb-members">
              <table className="pb-members-table" aria-label="Emails that would lay out differently">
                <thead>
                  <tr>
                    {!draft && <th scope="col">Produced</th>}
                    <th scope="col">Control no.</th>
                    <th scope="col">Pages</th>
                    <th scope="col">Status</th>
                  </tr>
                </thead>
                <tbody>
                  {rows.slice(0, SHOWN).map(r => {
                    const inline = inlineChange(r);
                    return (
                      <tr key={r.document_id}>
                        {!draft && <td className="pb-mono">{producedRange(r)}</td>}
                        <td>
                          <button type="button" className="pb-doc-link" onClick={() => onOpenDoc(r.document_id)}>
                            {r.control_number}
                          </button>
                        </td>
                        <td>
                          {r.pages_now} → {r.pages_expected ?? '—'}
                          {inline && <div className="sf-note">{inline}</div>}
                        </td>
                        <td className={r.error && !sent[r.document_id] ? 'pb-warn-text' : undefined}>{statusOf(r)}</td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
            {rows.length > SHOWN && <p className="sf-note">First {SHOWN} of {rows.length}; the CSV lists them all.</p>}
          </>
        )}

        {rows.length > 0 && phase !== 'running' && (
          <div className="pb-actions">
            <button type="button" className="btn btn-ghost btn-sm" onClick={handleCsv}>Download list (CSV)</button>
            {/* Only once the whole set is checked: re-prepared emails leave the
                list being paged through, so a Resume after them would skip as many. */}
            {ready.length > 0 && phase === 'done' && (
              <button type="button" className="btn btn-primary btn-sm" disabled={acting} onClick={handleReprepare}>
                Re-prepare {plural(ready.length, 'email')}
              </button>
            )}
          </div>
        )}

        {queuing && (
          <span className="pb-muted" role="status">
            <span className="spinner spinner-sm" /> Queuing new pages… {queuing.done}/{queuing.total}
          </span>
        )}

        {actionError && <p className="sf-error" role="alert">{actionError}</p>}

        {reprepared && (
          <div>
            <p className="sf-note" role="status">
              Queued {reprepared.queued} for new pages.
              {reprepared.failed_to_start > 0 && ` ${reprepared.failed_to_start} couldn’t be started.`}
              {reprepared.refused.length > 0 && ` ${reprepared.refused.length} refused:`}
            </p>
            {reprepared.refused.length > 0 && (
              <ul className="pb-conflict-list">
                {reprepared.refused.slice(0, 25).map(x => (
                  <li key={x.document_id}>
                    {x.control_number ? (
                      <button type="button" className="pb-doc-link" onClick={() => onOpenDoc(x.document_id)}>
                        {x.control_number}
                      </button>
                    ) : <span className="pb-mono">{x.document_id}</span>}
                    <span>{x.reason}</span>
                  </li>
                ))}
              </ul>
            )}
            {reprepared.refused.length > 25 && <p className="sf-note">…and {reprepared.refused.length - 25} more</p>}
          </div>
        )}

        {showImaging && (
          left > 0 ? (
            <span className="pb-muted" role="status">
              <span className="spinner spinner-sm" /> Preparing pages… {left} left
            </span>
          ) : (
            <>
              {watching && <p className="sf-note pb-ok-text" role="status">Pages prepared.</p>}
              {failed.length > 0 && (
                <div>
                  <div className="pb-actions">
                    <span className="sf-error" role="alert">{plural(failed.length, 'email')} couldn’t be prepared:</span>
                    <button type="button" className="btn btn-secondary btn-xs" disabled={acting}
                      onClick={() => reprepare(failed.map(f => f.document_id))}>
                      Retry {failed.length}
                    </button>
                  </div>
                  <ul className="pb-conflict-list">
                    {failed.slice(0, 25).map(f => (
                      <li key={f.document_id}>
                        <button type="button" className="pb-doc-link" onClick={() => onOpenDoc(f.document_id)}>
                          {f.control_number}
                        </button>
                        <span>{f.error}</span>
                      </li>
                    ))}
                  </ul>
                  {failed.length > 25 && <p className="sf-note">…and {failed.length - 25} more</p>}
                </div>
              )}
            </>
          )
        )}

        {showNext && (
          <div className="pb-actions">
            <p className="sf-note">
              {draft ? (
                'Next: check again to confirm the new pages, then lock this set.'
              ) : (
                <>
                  Next: build a new production set with the same tag and options.
                  It can start at {batesBegin ?? 'this set’s first number'} only if this set was never served; otherwise continue after it.
                </>
              )}
            </p>
            <button type="button" className="btn btn-secondary btn-xs" disabled={acting} onClick={startCheck}>Check again</button>
          </div>
        )}
      </div>
    </section>
  );
}
