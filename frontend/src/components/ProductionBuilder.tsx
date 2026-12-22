import { useCallback, useEffect, useState, type FormEvent } from 'react';
import {
  addProductionSetDocuments, createProductionSet, deleteProductionSet, getProducedPdfLink,
  getProductionPackageLink, getProductionSet, getProductionSetManifest, getProductionSetMembers,
  createTag, getProductionSetValidation, lockProductionSet, packageProductionSet, preparePagesBulk,
  REPREPARE_BATCH, renderProductionSet, reprepareEmailPages, chooseInlineImages, startDownload,
  unlockProductionSet,
  type ManifestReport, type ProductionSetInfo, type ProductionSetMember,
  type ValidationConflict, type ValidationReport,
} from '../api/client';
import type { DocNavContext, Tag } from '../types';
import EmailPageCheck from './EmailPageCheck';
import InlineImagePicker from './InlineImagePicker';
import PrivilegeLog from './PrivilegeLog';

interface Props {
  productionId: number;
  setId: number | 'new';
  tags: Tag[];
  selectedIds: Set<string>;
  /** "Select all N documents" is on: the selection is a query, not these ids. */
  selectionIsAll?: boolean;
  existingSets: ProductionSetInfo[];
  onOpenDoc: (id: string) => void;
  /** Opens the viewer at startId, Prev / Next stepping through the context. */
  onReview: (context: DocNavContext, startId: string) => void;
  /** A new set was created: the caller keeps its id, so the builder reopens
   *  on it (not on an empty create form) after a document is viewed. */
  onCreated?: (id: number) => void;
  onClose: () => void;
}

const CONFLICT_LABELS: Record<string, string> = {
  qc_pending: 'Redaction QC not approved',
  privilege_produce: 'Privileged document would be produced unredacted',
  no_images: 'No page images, and it can\'t be produced natively',
  received_document: 'Received from another party',
  needs_pages: 'Needs pages prepared',
  redactions_overridden: 'Has redactions but set to Produce (would ship unredacted)',
  attachment_names_redacted: 'Attachment names are redacted on the parent email, but this attachment ships its filename',
  inline_withheld: 'Image shown inside a produced email is privileged, redacted or withheld',
  inline_designation: 'Image shown inside a produced email carries a legend the email doesn\'t',
  inline_outdated: 'Email laid out before inline images were drawn: its small images would be produced as pages of their own',
};

// Validation lists that inform rather than conflict: shown as their own
// callouts, never counted toward the conflicts that block the lock.
const INFORMATIONAL = new Set(['auto_native', 'inline_omitted', 'inline_kept']);

const plural = (n: number, word: string) => `${n} ${word}${n === 1 ? '' : 's'}`;

/** Manifest counts, with the per-legend designation counts spelled out. */
function countsLine(counts: Record<string, number | Record<string, number>>): string {
  return Object.entries(counts).map(([k, v]) => (typeof v === 'number'
    ? `${k}: ${v}`
    : Object.entries(v).map(([legend, n]) => `${legend}: ${n}`).join(' · ')))
    .filter(Boolean).join(' · ');
}

const NATIVE_LABELS: Record<string, string> = {
  spreadsheet: 'Spreadsheets', presentation: 'Presentations', audio: 'Audio', video: 'Video',
};

/** The output options chosen at create, for the draft and locked facts. */
function OutputFacts({ set }: { set: ProductionSetInfo }) {
  return (
    <>
      <div><dt>Format</dt><dd>{(set.image_format || 'pdf').toUpperCase()}</dd></div>
      {set.designation && <div><dt>Legend</dt><dd>{set.designation}</dd></div>}
      {set.volume_max_mb ? <div><dt>Volumes</dt><dd>≤ {set.volume_max_mb} MB</dd></div> : null}
      {set.native_file_types && set.native_file_types.length > 0 && (
        <div><dt>Native</dt><dd>{set.native_file_types.join(', ')}</dd></div>
      )}
    </>
  );
}

/** An informational validation list (not a conflict): a count that opens
 *  into the documents it covers. */
function InfoCallout({ kind, items, summary, onOpenDoc }: {
  kind: string;
  items: ValidationConflict[];
  summary: string;
  onOpenDoc: (id: string) => void;
}) {
  if (items.length === 0) return null;
  return (
    <details className="pb-callout pb-callout-info">
      <summary>{summary}</summary>
      <ul className="pb-conflict-list">
        {items.slice(0, 25).map(c => (
          <li key={`${kind}-${c.document_id}`}>
            <button type="button" className="pb-doc-link" onClick={() => onOpenDoc(c.document_id)}>
              {c.control_number}
            </button>
            <span>{c.detail}</span>
          </li>
        ))}
      </ul>
      {items.length > 25 && <p className="sf-note">…and {items.length - 25} more</p>}
    </details>
  );
}

/** The set's documents in production order; a control number opens the
 *  viewer there, stepping through the set. */
function MembersTable({ members, draft, leftOut, spotCheck, busy, onOpen, onSpotCheck }: {
  members: ProductionSetMember[];
  draft: boolean;
  leftOut: Set<string>;
  spotCheck: boolean;
  busy: boolean;
  onOpen: (id: string) => void;
  onSpotCheck: (m: ProductionSetMember) => void;
}) {
  // Position in the production, counting only what lock keeps.
  const shown = members.slice(0, 100);
  const position = shown.reduce<number[]>(
    (acc, m) => [...acc, (acc.length ? acc[acc.length - 1] : 0) + (leftOut.has(m.document_id) ? 0 : 1)], []);
  return (
    <div className="pb-members">
      <table className="pb-members-table">
        <thead>
          <tr>
            <th scope="col">{draft ? '#' : 'Bates'}</th>
            <th scope="col">Control no.</th>
            {!draft && <th scope="col">Disposition</th>}
            {!draft && <th scope="col">Pages</th>}
            {spotCheck && <th scope="col"><span className="visually-hidden">Spot check</span></th>}
          </tr>
        </thead>
        <tbody>
          {shown.map((m, i) => {
            const out = leftOut.has(m.document_id);
            return (
              <tr key={m.document_id} className={out ? 'pb-member-out' : undefined}>
                <td className="pb-mono">{draft ? (out ? '—' : position[i]) : m.bates_begin}</td>
                <td>
                  <button type="button" className="pb-doc-link" onClick={() => onOpen(m.document_id)}>
                    {m.control_number}
                  </button>
                  {out && <span className="pb-member-note">left out at lock (shown inside its email)</span>}
                </td>
                {!draft && <td>{m.disposition}</td>}
                {!draft && <td>{m.pages}</td>}
                {spotCheck && (
                  <td><button type="button" className="btn btn-ghost btn-xs" disabled={busy} onClick={() => onSpotCheck(m)}>PDF</button></td>
                )}
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

// The customer's pair: some documents Confidential, some AEO, some both.
const STANDARD_DESIGNATIONS = [
  { name: 'Confidential', designation: 'CONFIDENTIAL', color: 'yellow' },
  { name: "Attorneys' Eyes Only", designation: "ATTORNEYS' EYES ONLY", color: 'red' },
];

export default function ProductionBuilder({ productionId, setId, tags, selectedIds, selectionIsAll, existingSets, onOpenDoc: openPlain, onReview, onCreated, onClose }: Props) {
  const [set, setSet] = useState<ProductionSetInfo | null>(null);
  const [members, setMembers] = useState<ProductionSetMember[]>([]);
  const [validation, setValidation] = useState<ValidationReport | null>(null);
  const [manifest, setManifest] = useState<ManifestReport | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);

  // create form
  const [name, setName] = useState('');
  const [prefix, setPrefix] = useState('PROD');
  const [padding, setPadding] = useState(6);
  const [startNumber, setStartNumber] = useState(1);
  // Typed here: from then on the continue-from suggestion leaves it alone.
  const [startEdited, setStartEdited] = useState(false);
  const [sortKey, setSortKey] = useState('control_number');
  const [designation, setDesignation] = useState('');
  // Designation tags made here, until the parent's tag list next reloads.
  const [createdTags, setCreatedTags] = useState<Tag[]>([]);
  const [designationError, setDesignationError] = useState<string | null>(null);
  const designationTags = [...tags, ...createdTags].filter(t => t.designation);

  const handleCreateDesignationTags = async () => {
    setDesignationError(null);
    try {
      const made = await Promise.all(STANDARD_DESIGNATIONS.map(d =>
        createTag(productionId, { name: d.name, category: 'confidentiality', color: d.color, designation: d.designation })));
      setCreatedTags(made);
    } catch (e) {
      setDesignationError(e instanceof Error ? e.message : 'Could not create the tags');
    }
  };
  const [imageFormat, setImageFormat] = useState<'pdf' | 'tiff'>('pdf');
  const [nativeTypes, setNativeTypes] = useState<string[]>([]);
  const [volumeCap, setVolumeCap] = useState('');
  // On by default: a signature logo drawn in its email shouldn't also take
  // a Bates-stamped page of its own.
  const [omitInline, setOmitInline] = useState(true);

  // draft controls
  const [addTagId, setAddTagId] = useState<number | ''>('');
  const [includeFamilies, setIncludeFamilies] = useState(true);
  const [excludeDuplicates, setExcludeDuplicates] = useState(true);
  const [excludeReceived, setExcludeReceived] = useState(true);
  const [lastAdd, setLastAdd] = useState('');
  const [overrideConflicts, setOverrideConflicts] = useState(false);
  // Progress, then what the last "Re-prepare N emails" did.
  const [reprepareNote, setReprepareNote] = useState('');
  const [showPrivilegeLog, setShowPrivilegeLog] = useState(false);

  const currentSetId = set?.id ?? (typeof setId === 'number' ? setId : null);

  // Locked sets sharing this prefix, with the numeric part of their range.
  const lockedRanges = existingSets
    .filter(s => s.status === 'locked' && s.prefix === prefix && s.bates_end)
    .map(s => ({
      set: s,
      begin: parseInt((s.bates_begin ?? '').slice(prefix.length), 10),
      end: parseInt(s.bates_end!.slice(prefix.length), 10),
    }));
  const lastEnd = Math.max(0, ...lockedRanges.map(r => r.end).filter(n => Number.isFinite(n) && n > 0));

  // Continue-from-previous: until a number is typed, start after the last
  // locked set sharing this prefix, so volumes keep one continuous Bates
  // sequence. Derived, not set by an effect: a prefix no locked set uses
  // starts at 1 again, and a typed number survives prefix and digit edits.
  const start = startEdited ? startNumber : lastEnd + 1;
  const startHint = lastEnd && start === lastEnd + 1
    ? `continues from ${prefix}${String(lastEnd).padStart(padding, '0')}` : '';

  // Only the first number is known before lock; if it falls inside a locked
  // set's range, those numbers may already have been served.
  const overlap = lockedRanges.find(r => start >= r.begin && start <= r.end)?.set;

  const refresh = useCallback(async (id: number) => {
    const s = await getProductionSet(id);
    setSet(s);
    getProductionSetMembers(id).then(setMembers).catch(() => {});
    if (s.status === 'draft') {
      getProductionSetValidation(id).then(setValidation).catch(() => {});
    } else {
      getProductionSetManifest(id).then(setManifest).catch(() => {});
    }
    return s;
  }, []);

  useEffect(() => {
    if (typeof setId === 'number') {
      refresh(setId).catch(e => setError(e instanceof Error ? e.message : String(e)));
    }
  }, [setId, refresh]);

  // Poll while a render or package job runs.
  useEffect(() => {
    const active = set && (set.render_status === 'rendering' || set.package_status === 'packaging');
    if (!active || !currentSetId) return;
    const t = window.setInterval(() => { refresh(currentSetId).catch(() => {}); }, 3000);
    return () => window.clearInterval(t);
  }, [set, currentSetId, refresh]);

  const run = async (fn: () => Promise<unknown>) => {
    setBusy(true);
    setError('');
    try {
      await fn();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  const handleCreate = () => run(async () => {
    const s = await createProductionSet(productionId, {
      name, prefix, padding, start_number: start, sort_key: sortKey,
      designation: designation || null,
      image_format: imageFormat,
      native_file_types: nativeTypes,
      volume_max_mb: volumeCap ? Number(volumeCap) : null,
      omit_inline_attachments: omitInline,
    });
    setSet(s);
    onCreated?.(s.id);
    setValidation({ qc_pending: [], privilege_produce: [], no_images: [], received_document: [],
                    needs_pages: [], redactions_overridden: [], attachment_names_redacted: [],
                    inline_withheld: [], inline_designation: [], auto_native: [],
                    inline_omitted: [], inline_outdated: [], inline_kept: [], total: 0 });
  });

  const handleAdd = (body: { document_ids?: string[]; tag_id?: number }) => run(async () => {
    if (!currentSetId) return;
    const r = await addProductionSetDocuments(currentSetId, {
      ...body,
      include_families: includeFamilies,
      exclude_duplicates: excludeDuplicates,
      exclude_received: excludeReceived,
    });
    setLastAdd(`Added ${r.added} (skipped ${r.skipped_existing} existing, ${r.skipped_duplicates} duplicates, ${r.skipped_received} received; +${r.families_added} family members)`);
    await refresh(currentSetId);
  });

  const needsPages = validation?.needs_pages ?? [];
  const noImages = validation?.no_images ?? [];
  // Informational, not a conflict: these ship as natives with a slip sheet.
  const autoNative = validation?.auto_native ?? [];
  // Informational too: attachments drawn inside their email, left out at
  // lock. Only said when the set has the option on.
  const inlineOmitted = set?.omit_inline_attachments ? validation?.inline_omitted ?? [] : [];
  // Bigger images drawn in their email: the reviewer may choose to leave
  // any of them out too (a group logo, a person's photo).
  const inlineKept = set?.status === 'draft' && set.omit_inline_attachments ? validation?.inline_kept ?? [] : [];

  const handleChooseInlineImage = (sha256: string, chosen: boolean) => run(async () => {
    if (!set) return;
    // Sent as a change: another reviewer's picks since this page loaded stay.
    await chooseInlineImages(set.id, [sha256], chosen);
    // Wait for both, so the ticks never show the list from before.
    const [s, v] = await Promise.all([getProductionSet(set.id), getProductionSetValidation(set.id)]);
    setSet(s);
    setValidation(v);
  });

  // "Prepare pages" state comes from the server per document, not from a
  // flag set on click: a failed email stays in needs_pages, so spinning until
  // the list emptied meant one failure spun forever with no way to retry.
  const pagesInProgress = needsPages.filter(c => c.imaging === 'in_progress');
  const pagesFailed = needsPages.filter(c => c.imaging === 'failed');
  const pagesToStart = needsPages.filter(c => c.imaging !== 'in_progress');
  const preparing = pagesInProgress.length > 0;
  const commonError = (() => {
    const counts = new Map<string, number>();
    for (const c of pagesFailed) if (c.error) counts.set(c.error, (counts.get(c.error) ?? 0) + 1);
    return [...counts.entries()].sort((a, b) => b[1] - a[1])[0]?.[0];
  })();

  const handlePreparePages = () => run(async () => {
    await preparePagesBulk(productionId, { doc_ids: pagesToStart.map(c => c.document_id) });
    if (currentSetId) setValidation(await getProductionSetValidation(currentSetId));
  });

  // Poll while anything is being prepared; stops by itself once every job
  // has finished or failed.
  useEffect(() => {
    if (!preparing || !currentSetId) return;
    const timer = window.setInterval(() => {
      getProductionSetValidation(currentSetId)
        .then(setValidation)
        .catch(e => console.warn('validation poll failed:', e));
    }, 5000);
    return () => window.clearInterval(timer);
  }, [preparing, currentSetId]);

  // Emails laid out before inline images were drawn: queue new pages for
  // them straight from validation's list. Nothing is laid out in the request
  // (the worker does it), so no email can outlast the proxy here. The server
  // refuses any it may not re-prepare and says why; the rest join "needs
  // pages" until their jobs finish.
  const handleReprepareOutdated = async (items: ValidationConflict[]) => {
    if (!currentSetId || items.length === 0 || busy) return;
    const noted = items.filter(c => (c.annotations ?? 0) > 0).length;
    if (!window.confirm(
      `Lay out ${plural(items.length, 'email')} again, drawing their inline images?\n\n`
      + 'Their page images are replaced; sets already packaged keep the pages they delivered. '
      + 'This draft can be locked once the new pages are prepared. An email that can’t be laid '
      + 'out again shows as failed: retry it or take it out of the set before locking.'
      + (noted ? `\n\n${plural(noted, 'email')} ${noted === 1 ? 'has' : 'have'} reviewer notes pinned to pages. `
        + 'The notes keep their old page number and position, so they may land on the wrong page or on none.' : ''),
    )) return;
    const ids = items.map(c => c.document_id);
    setBusy(true);
    setError('');
    let sent = 0;
    let queued = 0;
    let failed = 0;
    let stopped = '';
    const refused = new Map<string, number>();
    setReprepareNote(`Queuing 0/${ids.length}…`);
    try {
      for (let i = 0; i < ids.length; i += REPREPARE_BATCH) {
        const batch = ids.slice(i, i + REPREPARE_BATCH);
        const r = await reprepareEmailPages(currentSetId, batch);
        sent += batch.length;
        queued += r.queued;
        failed += r.failed_to_start;
        for (const x of r.refused) refused.set(x.reason, (refused.get(x.reason) ?? 0) + 1);
        setReprepareNote(`Queuing ${sent}/${ids.length}…`);
      }
    } catch (e) {
      stopped = e instanceof Error ? e.message : String(e);
    }
    const parts = [`Queued ${plural(queued, 'email')} for new pages.`];
    if (failed) parts.push(`${failed} couldn’t be started.`);
    for (const [reason, n] of [...refused.entries()].sort((a, b) => b[1] - a[1])) {
      parts.push(`${n} refused: ${reason}.`);
    }
    if (stopped) {
      parts.push(`Stopped after ${sent} of ${ids.length} (${stopped}); the request that failed may `
        + 'have queued some. Click Re-prepare again for the rest.');
    }
    setReprepareNote(parts.join(' '));
    try {
      setValidation(await getProductionSetValidation(currentSetId));
    } catch (e) {
      console.warn('validation refresh failed:', e);
    }
    setBusy(false);
  };

  const handleUnlock = () => run(async () => {
    if (!currentSetId) return;
    setReprepareNote('');
    const omitted = set?.omitted_count ?? 0;
    if (!window.confirm('Unlocking releases the Bates numbers and discards rendered pages.'
      + (omitted ? ` The ${plural(omitted, 'attachment')} left out (shown inside their email) go back into the set.` : '')
      + ' Continue?')) return;
    await unlockProductionSet(currentSetId);
    await refresh(currentSetId);
  });

  const handleLock = () => run(async () => {
    if (!currentSetId) return;
    setReprepareNote('');
    await lockProductionSet(currentSetId, overrideConflicts);
    await refresh(currentSetId);
  });

  const handleDelete = () => run(async () => {
    if (!currentSetId) return;
    await deleteProductionSet(currentSetId);
    onClose();
  });

  const handleRender = () => run(async () => {
    if (!currentSetId) return;
    await renderProductionSet(currentSetId);
    await refresh(currentSetId);
  });

  const handlePackage = () => run(async () => {
    if (!currentSetId) return;
    await packageProductionSet(currentSetId);
    await refresh(currentSetId);
  });

  const handleDownloadPackage = () => run(async () => {
    if (!currentSetId || !set) return;
    startDownload((await getProductionPackageLink(currentSetId)).url);
  });

  const handleSpotCheck = (m: ProductionSetMember) => run(async () => {
    if (!currentSetId) return;
    startDownload((await getProducedPdfLink(currentSetId, m.document_id)).url);
  });

  // Review in production order: the members as the server lists them (a
  // draft in the order lock will number it), less what lock will leave out.
  const draft = set?.status === 'draft';
  const leftOut = new Set(draft && set?.omit_inline_attachments
    ? (validation?.inline_omitted ?? []).map(c => c.document_id) : []);
  const reviewMembers = members.filter(m => !leftOut.has(m.document_id));
  const startReview = (startId?: string) => {
    if (!set || reviewMembers.length === 0) return;
    const marks: Record<string, string> = {};
    if (!draft) {
      for (const m of reviewMembers) {
        if (m.bates_begin) {
          marks[m.document_id] = m.bates_end && m.bates_end !== m.bates_begin
            ? `${m.bates_begin}–${m.bates_end}` : m.bates_begin;
        }
      }
    }
    onReview({
      ids: reviewMembers.map(m => m.document_id),
      label: draft ? `Proposed production “${set.name}”` : `Production “${set.name}”`,
      marks,
    }, startId ?? reviewMembers[0].document_id);
  };
  // A document of the set opens in the set's order, wherever it's listed here.
  const onOpenDoc = (id: string) => {
    if (reviewMembers.some(m => m.document_id === id)) startReview(id);
    else openPlain(id);
  };
  const reviewButton = reviewMembers.length > 0 && (
    <button type="button" className="btn btn-secondary btn-sm" onClick={() => startReview()}
      title="Opens the first document; Prev and Next step through the set in production order">
      Review in production order
    </button>
  );

  const conflictEntries: [string, ValidationConflict[]][] = validation
    ? (Object.entries(validation).filter(([k, v]) => !INFORMATIONAL.has(k) && Array.isArray(v) && v.length > 0) as [string, ValidationConflict[]][])
    : [];
  const conflictTotal = validation?.total ?? 0;

  // Esc closes, as the overlay click does — but not mid-request, and not
  // while the privilege log is open on top (its own Esc closes just it).
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !busy && !showPrivilegeLog) onClose();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [busy, onClose, showPrivilegeLog]);

  const firstBates = `${prefix}${String(start).padStart(padding, '0')}`;
  // Why "Create draft" is unavailable, said next to it rather than left as a grey bar.
  const createBlocker = !name.trim()
    ? 'Name the set to continue'
    : !prefix.trim() ? 'Add a Bates prefix to continue' : '';
  const lockBlocker = members.length === 0
    ? 'Add documents to lock'
    : needsPages.length > 0
      ? 'Prepare pages first; this cannot be overridden'
      : noImages.length > 0
        ? 'Some documents have nothing to produce; this cannot be overridden'
        : conflictTotal > 0 && !overrideConflicts ? 'Resolve or override the conflicts to lock' : '';

  const submitCreate = (e: FormEvent) => {
    e.preventDefault();
    if (busy || createBlocker) return;
    handleCreate();
  };

  const title = set ? set.name : setId === 'new' ? 'New production set' : 'Production set';
  const statusLine = set
    ? (set.status === 'draft'
      ? 'Draft. Bates numbers are assigned when you lock.'
      : `Locked, ${set.bates_begin} – ${set.bates_end}`)
    : setId === 'new'
      ? 'Starts as a draft. Next: add documents and validate; Bates numbers are only assigned when you lock.'
      : '';

  return (
    <div className="modal-overlay" onClick={() => { if (!busy) onClose(); }}>
      <div className="modal-panel pb-panel" role="dialog" aria-modal="true"
        aria-labelledby="pb-title" aria-describedby={statusLine ? 'pb-status' : undefined}
        onClick={e => e.stopPropagation()}>
        <div className="modal-header pb-header">
          <div className="pb-heading">
            <h2 className="modal-title" id="pb-title">{title}</h2>
            {statusLine && <p className="pb-status" id="pb-status">{statusLine}</p>}
          </div>
          <button type="button" className="modal-close-btn" aria-label="Close" onClick={onClose} disabled={busy}>&times;</button>
        </div>

        {/* ── Create ── */}
        {!set && setId === 'new' && (
          <form className="pb-form" onSubmit={submitCreate} noValidate>
            <div className="pb-body">
              {error && <div className="pb-alert" role="alert">{error}</div>}

              <section className="sf-section" aria-labelledby="pb-name-title">
                <div className="sf-head">
                  <h3 className="sf-title" id="pb-name-title"><label htmlFor="pb-name">Name</label></h3>
                </div>
                <p className="sf-hint" id="pb-name-hint">How this set is listed under Productions.</p>
                <input id="pb-name" className="input input-sm" value={name} autoFocus
                  aria-describedby="pb-name-hint"
                  onChange={e => setName(e.target.value)} placeholder="e.g. Volume 1" maxLength={255} />
              </section>

              <section className="sf-section" aria-labelledby="pb-bates-title">
                <div className="sf-head">
                  <h3 className="sf-title" id="pb-bates-title">Bates numbering</h3>
                </div>
                <p className="sf-hint">Stamped on every produced page, counting up from the start number.</p>
                <div className="pb-bates">
                  <div className="pb-bates-grid">
                    <div className="pb-bates-prefix">
                      <label className="input-label" htmlFor="pb-prefix">Prefix</label>
                      <input id="pb-prefix" className="input input-sm pb-mono" value={prefix}
                        aria-invalid={!prefix.trim() || undefined}
                        onChange={e => setPrefix(e.target.value.toUpperCase())} maxLength={50} />
                    </div>
                    <div>
                      <label className="input-label" htmlFor="pb-digits">Digits</label>
                      <input id="pb-digits" className="input input-sm" type="number" min={1} max={12} value={padding}
                        onChange={e => setPadding(Number(e.target.value))} />
                    </div>
                    <div>
                      <label className="input-label" htmlFor="pb-start">Start at</label>
                      <input id="pb-start" className="input input-sm" type="number" min={1} value={start}
                        aria-describedby={[startHint && 'pb-start-hint', overlap && 'pb-start-overlap'].filter(Boolean).join(' ') || undefined}
                        onChange={e => { setStartNumber(Number(e.target.value)); setStartEdited(true); }} />
                    </div>
                  </div>
                  <div className="pb-stamp-wrap">
                    <span className="pb-stamp-label" id="pb-stamp-label">First page</span>
                    <output className="pb-stamp" aria-labelledby="pb-stamp-label" htmlFor="pb-prefix pb-digits pb-start">{firstBates}</output>
                  </div>
                </div>
                {startHint && <p className="sf-note" id="pb-start-hint">Start number {startHint}.</p>}
                {overlap && (
                  <p className="sf-note pb-warn-text" id="pb-start-overlap" role="status">
                    {firstBates} is already used by “{overlap.name}” ({overlap.bates_begin}–{overlap.bates_end}).
                    Reuse those numbers only if that set was never served.
                  </p>
                )}
              </section>

              <section className="sf-section" aria-labelledby="pb-order-title">
                <div className="sf-head">
                  <h3 className="sf-title" id="pb-order-title"><label htmlFor="pb-sort">Order</label></h3>
                </div>
                <p className="sf-hint" id="pb-sort-hint">The sequence Bates numbers follow through the set.</p>
                <select id="pb-sort" className="input input-sm pb-narrow" value={sortKey}
                  aria-describedby="pb-sort-hint" onChange={e => setSortKey(e.target.value)}>
                  <option value="control_number">Control number (load order)</option>
                  <option value="custodian_date">Custodian, then date</option>
                </select>
              </section>

              <section className="sf-section" aria-labelledby="pb-conf-title">
                <div className="sf-head">
                  <h3 className="sf-title" id="pb-conf-title">Confidentiality</h3>
                </div>
                <p className="sf-hint">
                  {designationTags.length > 0
                    ? 'Documents with a designation tag get that tag’s legend (both tags, both legends). Every other document gets the default legend.'
                    : 'Stamp one legend on the whole set, or code documents with designation tags to mark some Confidential and others Attorneys’ Eyes Only.'}
                </p>
                <label className="input-label" htmlFor="pb-designation">Default legend <span className="pb-optional">optional</span></label>
                <input id="pb-designation" className="input input-sm pb-narrow" value={designation}
                  onChange={e => setDesignation(e.target.value)} placeholder="e.g. CONFIDENTIAL" maxLength={100} />
                <div className="pb-tags">
                  {designationTags.length > 0 ? (
                    <>
                      <span className="input-label" id="pb-dtags-label">Designation tags</span>
                      <ul className="pb-tag-list" aria-labelledby="pb-dtags-label">
                        {designationTags.map(t => (
                          <li key={t.id} className="pb-tag">
                            <span className="pb-tag-name">{t.name}</span>
                            <span className="pb-tag-legend">{t.designation}</span>
                          </li>
                        ))}
                      </ul>
                    </>
                  ) : (
                    <div className="pb-tags-empty">
                      <span>No designation tags in this matter yet.</span>
                      <button type="button" className="btn btn-secondary btn-sm" onClick={handleCreateDesignationTags}>
                        Create Confidential &amp; AEO tags
                      </button>
                    </div>
                  )}
                </div>
                {designationError && <p className="sf-error" role="alert">{designationError}</p>}
              </section>

              <section className="sf-section" aria-labelledby="pb-output-title">
                <div className="sf-head">
                  <h3 className="sf-title" id="pb-output-title">Output</h3>
                </div>
                <p className="sf-hint">How the documents are delivered.</p>
                <span className="input-label" id="pb-format-label">Image format</span>
                <div className="sf-scope pb-scope" role="radiogroup" aria-labelledby="pb-format-label">
                  {([
                    ['pdf', 'PDF per document'],
                    ['tiff', 'Single-page TIFF'],
                  ] as const).map(([value, label]) => (
                    <label key={value} className="sf-seg">
                      <input type="radio" name="pb-format" value={value}
                        checked={imageFormat === value} onChange={() => setImageFormat(value)} />
                      <span>{label}</span>
                    </label>
                  ))}
                </div>
                <p className="sf-note">
                  {imageFormat === 'pdf'
                    ? 'One multi-page PDF for each document.'
                    : 'The classic load-file format: one TIFF image per page.'}
                </p>

                <fieldset className="pb-fieldset">
                  <legend className="input-label">Produce natively</legend>
                  <p className="sf-hint" id="pb-native-hint">
                    Ship the original file instead of page images for these types. Applies only to documents set to Produce.
                  </p>
                  <div className="pb-chips">
                    {['spreadsheet', 'presentation', 'audio', 'video'].map(t => (
                      <label key={t} className="pb-check-chip">
                        <input
                          type="checkbox"
                          aria-describedby="pb-native-hint"
                          checked={nativeTypes.includes(t)}
                          onChange={e => setNativeTypes(prev => e.target.checked ? [...prev, t] : prev.filter(x => x !== t))}
                        />
                        <span>{NATIVE_LABELS[t]}</span>
                      </label>
                    ))}
                  </div>
                </fieldset>

                <fieldset className="pb-fieldset">
                  <legend className="input-label">Inline images</legend>
                  <label className="pb-check">
                    <input type="checkbox" checked={omitInline} aria-describedby="pb-inline-hint"
                      onChange={e => setOmitInline(e.target.checked)} />
                    Leave out small inline images already shown inside their email
                  </label>
                  <p className="sf-note" id="pb-inline-hint">
                    Inline images are drawn in the email’s pages. With this on, the small ones ingest never OCR’d (under 20 KB or under 150 px on a side), with one frame and drawn at full resolution, are not also produced as pages of their own: logos and icons, and any screenshot that small. Larger images, multi-page images and anything with OCR text are produced as well; once documents are added, you can pick bigger ones to leave out too (a group logo, a person’s photo). Applied at lock; unlocking puts them back.
                  </p>
                </fieldset>

                <label className="input-label" htmlFor="pb-volume">Volume size cap <span className="pb-optional">optional</span></label>
                <div className="pb-unit-input">
                  <input id="pb-volume" className="input input-sm" type="number" min={50} value={volumeCap}
                    aria-describedby="pb-volume-hint"
                    onChange={e => setVolumeCap(e.target.value)} placeholder="No cap" />
                  <span className="pb-unit" aria-hidden="true">MB</span>
                </div>
                <p className="sf-note" id="pb-volume-hint">Splits the package into volumes no larger than this. Empty means one volume.</p>
              </section>
            </div>

            <div className="sf-footer pb-footer">
              <button type="button" className="btn btn-ghost btn-sm" onClick={onClose} disabled={busy}>Cancel</button>
              <div className="pb-footer-end">
                {createBlocker && <span className="pb-blocker" id="pb-create-why">{createBlocker}</span>}
                <button type="submit" className="btn btn-primary btn-sm" disabled={busy || !!createBlocker}
                  aria-describedby={createBlocker ? 'pb-create-why' : undefined}>
                  {busy ? 'Creating…' : 'Create draft'}
                </button>
              </div>
            </div>
          </form>
        )}

        {/* ── Draft: build + validate ── */}
        {set && set.status === 'draft' && (
          <>
            <div className="pb-body">
              {error && <div className="pb-alert" role="alert">{error}</div>}

              <section className="sf-section" aria-labelledby="pb-settings-title">
                <div className="sf-head">
                  <h3 className="sf-title" id="pb-settings-title">Settings</h3>
                </div>
                <dl className="pb-facts">
                  <OutputFacts set={set} />
                  <div>
                    <dt>Inline images</dt>
                    <dd>{set.omit_inline_attachments
                      ? `Small inline images left out at lock${(set.omit_inline_images?.length ?? 0) > 0
                        ? `, and ${plural(set.omit_inline_images!.length, 'chosen image')}` : ''}`
                      : 'Attachments produced as well'}</dd>
                  </div>
                </dl>
              </section>

              <section className="sf-section" aria-labelledby="pb-docs-title">
                <div className="sf-head">
                  <h3 className="sf-title" id="pb-docs-title">Documents</h3>
                  <span className="pb-count"><strong>{members.length}</strong> in this set</span>
                </div>
                <p className="sf-hint">Add everything carrying a tag, or the documents selected in the list.</p>
                <div className="pb-add-row">
                  <div className="pb-add-tag">
                    <label className="input-label" htmlFor="pb-add-tag">Tag</label>
                    <select id="pb-add-tag" className="input input-sm" value={addTagId}
                      onChange={e => setAddTagId(e.target.value ? Number(e.target.value) : '')}>
                      <option value="">Choose a tag…</option>
                      {tags.map(t => <option key={t.id} value={t.id}>{t.category}: {t.name}</option>)}
                    </select>
                  </div>
                  <button type="button" className="btn btn-secondary btn-sm" disabled={busy || addTagId === ''}
                    onClick={() => addTagId !== '' && handleAdd({ tag_id: addTagId })}>
                    Add tagged
                  </button>
                  {/* Adding takes explicit ids, so an "all N" selection can't be
                      sent as-is: tag them in one go, then use Add tagged. */}
                  <button type="button" className="btn btn-secondary btn-sm" disabled={busy || selectedIds.size === 0 || selectionIsAll}
                    title={selectionIsAll ? 'With all documents selected, tag them first (Tag all…), then use Add tagged' : undefined}
                    onClick={() => handleAdd({ document_ids: Array.from(selectedIds) })}>
                    {selectionIsAll ? 'Add selected (tag first)' : `Add ${selectedIds.size} selected`}
                  </button>
                </div>
                <fieldset className="pb-fieldset pb-options">
                  <legend className="visually-hidden">When adding</legend>
                  <label className="pb-check"><input type="checkbox" checked={includeFamilies} onChange={e => setIncludeFamilies(e.target.checked)} /> Include families</label>
                  <label className="pb-check"><input type="checkbox" checked={excludeDuplicates} onChange={e => setExcludeDuplicates(e.target.checked)} /> Exclude duplicates</label>
                  <label className="pb-check"><input type="checkbox" checked={excludeReceived} onChange={e => setExcludeReceived(e.target.checked)} /> Exclude received documents</label>
                </fieldset>
                {lastAdd && <p className="sf-note" role="status">{lastAdd}</p>}
                {reviewButton && (
                  <div className="pb-review-row">
                    {reviewButton}
                    <span className="sf-note">
                      In the order lock will number them{leftOut.size > 0 && `, without the ${plural(leftOut.size, 'inline image')} left out at lock`}.
                      {members.length > 100 && ` First 100 of ${members.length} listed below.`}
                    </span>
                  </div>
                )}
                {members.length > 0 && (
                  <MembersTable members={members} draft leftOut={leftOut} spotCheck={false}
                    busy={busy} onOpen={onOpenDoc} onSpotCheck={handleSpotCheck} />
                )}
              </section>

              <section className="sf-section" aria-labelledby="pb-val-title">
                <div className="sf-head">
                  <h3 className="sf-title" id="pb-val-title">Validation</h3>
                  <button type="button" className="sf-clear" disabled={busy || !currentSetId}
                    onClick={() => currentSetId && run(() => getProductionSetValidation(currentSetId).then(setValidation))}>
                    Re-check
                  </button>
                </div>
                <p className="sf-hint">Pages that need preparing, and documents with nothing to produce, block the lock; other conflicts can be overridden.</p>
                {needsPages.length > 0 && (
                  <div role="status" className="pb-callout pb-callout-warn">
                    {preparing ? (
                      <>
                        <span className="spinner spinner-sm" /> Preparing pages for {pagesInProgress.length} document{pagesInProgress.length === 1 ? '' : 's'}…
                        {pagesFailed.length > 0 && <span> {pagesFailed.length} failed so far.</span>}
                      </>
                    ) : pagesFailed.length > 0 ? (
                      <>
                        <span>
                          {pagesFailed.length} document{pagesFailed.length === 1 ? '' : 's'} couldn't be prepared
                          {commonError ? <>: <em>{commonError}</em></> : ''}.
                          {pagesToStart.length > pagesFailed.length && ` ${pagesToStart.length - pagesFailed.length} not started yet.`}
                        </span>
                        <button type="button" className="btn btn-secondary btn-xs" disabled={busy} onClick={handlePreparePages}>Retry</button>
                      </>
                    ) : (
                      <>
                        <span>{needsPages.length} document{needsPages.length === 1 ? ' needs' : 's need'} pages prepared before lock.</span>
                        <button type="button" className="btn btn-secondary btn-xs" disabled={busy} onClick={handlePreparePages}>Prepare pages</button>
                      </>
                    )}
                  </div>
                )}
                <InfoCallout kind="auto_native" items={autoNative} onOpenDoc={onOpenDoc}
                  summary={`${plural(autoNative.length, 'document')} will be produced natively: no page images`} />
                <InfoCallout kind="inline_omitted" items={inlineOmitted} onOpenDoc={onOpenDoc}
                  summary={`${plural(inlineOmitted.length, 'attachment')} shown inside their email will be left out at lock`} />
                <InlineImagePicker items={inlineKept} busy={busy} onToggle={handleChooseInlineImage} onOpenDoc={onOpenDoc} />
                {conflictTotal === 0 ? (
                  <div className="pb-callout pb-callout-ok">No conflicts. Ready to lock.</div>
                ) : (
                  <div className="pb-conflicts">
                    {conflictEntries.map(([category, items]) => (
                      <div key={category} className="pb-conflict">
                        <div className="pb-conflict-title">
                          {CONFLICT_LABELS[category] ?? category} <span className="pb-conflict-n">{items.length}</span>
                        </div>
                        {category === 'inline_outdated' && (
                          <div className="pb-actions">
                            <button type="button" className="btn btn-secondary btn-xs" disabled={busy}
                              onClick={() => handleReprepareOutdated(items)}>
                              Re-prepare {plural(items.length, 'email')}
                            </button>
                          </div>
                        )}
                        <ul className="pb-conflict-list">
                          {items.slice(0, 25).map(c => (
                            <li key={`${category}-${c.document_id}-${c.attachment_document_id ?? ''}`}>
                              <button type="button" className="pb-doc-link" onClick={() => onOpenDoc(c.document_id)}>
                                {c.control_number}
                              </button>
                              <span>{c.detail}</span>
                            </li>
                          ))}
                        </ul>
                        {items.length > 25 && <p className="sf-note">…and {items.length - 25} more</p>}
                      </div>
                    ))}
                    <label className="pb-check pb-override">
                      <input type="checkbox" checked={overrideConflicts} onChange={e => setOverrideConflicts(e.target.checked)} />
                      {' '}Override conflicts. This is recorded with my name.
                    </label>
                  </div>
                )}
                {/* Outside the conflict list: once queued, those emails move to
                    "needs pages" and their category is gone. */}
                {reprepareNote && <p className="sf-note" role="status">{reprepareNote}</p>}
              </section>

              {/* Before lock is where a new set's emails get fresh pages: a
                  re-prepared email joins "needs pages" until its job is done. */}
              <EmailPageCheck setId={set.id} name={set.name} prefix={set.prefix} draft
                batesBegin={null} onOpenDoc={onOpenDoc}
                onReprepared={() => getProductionSetValidation(set.id).then(setValidation)
                  .catch(e => console.warn('validation refresh failed:', e))} />
            </div>

            <div className="sf-footer pb-footer">
              <button type="button" className="btn btn-ghost btn-sm pb-danger-text" disabled={busy} onClick={handleDelete}>Delete draft</button>
              <div className="pb-footer-end">
                {lockBlocker && <span className="pb-blocker" id="pb-lock-why">{lockBlocker}</span>}
                <button type="button" className="btn btn-primary btn-sm"
                  disabled={busy || members.length === 0 || needsPages.length > 0 || noImages.length > 0 || (conflictTotal > 0 && !overrideConflicts)}
                  aria-describedby={lockBlocker ? 'pb-lock-why' : undefined}
                  onClick={handleLock}>
                  Lock &amp; assign Bates
                </button>
              </div>
            </div>
          </>
        )}

        {/* ── Locked: render / package ── */}
        {set && set.status === 'locked' && (
          <div className="pb-body">
            {error && <div className="pb-alert" role="alert">{error}</div>}
            {showPrivilegeLog && (
              <PrivilegeLog
                productionId={productionId}
                productionSet={{ id: set.id, name: set.name, prefix: set.prefix }}
                onClose={() => setShowPrivilegeLog(false)}
                onOpenDocument={id => { setShowPrivilegeLog(false); onOpenDoc(id); }}
              />
            )}

            <section className="sf-section" aria-labelledby="pb-sum-title">
              <div className="sf-head">
                <h3 className="sf-title" id="pb-sum-title">Summary</h3>
                <button type="button" className="sf-clear" onClick={() => setShowPrivilegeLog(true)}
                  title="The privilege log to serve with this production, by produced Bates number">
                  Privilege log
                </button>
                {(set.package_status === 'not_started' || set.package_status === 'error') && set.render_status !== 'rendering' && (
                  <button type="button" className="sf-clear" disabled={busy} onClick={handleUnlock}
                    title="Back to draft: releases the Bates numbers and discards rendered pages">
                    Unlock
                  </button>
                )}
              </div>
              <div className="pb-bates-range">
                <span className="pb-stamp">{set.bates_begin}</span>
                <span className="pb-range-sep">to</span>
                <span className="pb-stamp">{set.bates_end}</span>
              </div>
              <dl className="pb-facts">
                <div><dt>Documents</dt><dd>{set.doc_count}</dd></div>
                <div><dt>Pages</dt><dd>{set.page_count ?? '—'}</dd></div>
                <OutputFacts set={set} />
                {set.omitted_count > 0 && (
                  <div>
                    <dt>Inline images</dt>
                    <dd>{plural(set.omitted_count, 'attachment')} left out (shown inside their email)</dd>
                  </div>
                )}
              </dl>
              {set.conflicts_overridden_by && (
                <p className="sf-note pb-warn-text">Conflicts overridden by {set.conflicts_overridden_by}</p>
              )}
              {manifest && (
                <>
                  <p className="sf-note">{countsLine(manifest.counts)}</p>
                  <p className={manifest.continuity.ok ? 'sf-note pb-ok-text' : 'sf-error'}>
                    {manifest.continuity.ok ? 'Bates continuity verified: no gaps or overlaps.' : `Continuity errors: ${manifest.continuity.errors.join('; ')}`}
                  </p>
                </>
              )}
            </section>

            <EmailPageCheck setId={set.id} name={set.name} prefix={set.prefix} draft={false}
              batesBegin={set.bates_begin} onOpenDoc={onOpenDoc} />

            <section className="sf-section" aria-labelledby="pb-render-title">
              <div className="sf-head">
                <h3 className="sf-title" id="pb-render-title">Render and package</h3>
              </div>
              <p className="sf-hint">Rendering burns in redactions and stamps Bates numbers. Packaging builds the load files, images and manifest into one ZIP.</p>
              {set.render_status === 'not_started' && (
                <button type="button" className="btn btn-primary btn-sm" disabled={busy} onClick={handleRender}>
                  Render production (burn redactions + stamp Bates)
                </button>
              )}
              {set.render_status === 'rendering' && (
                <div className="pb-progress" role="status">
                  <span>Rendering… {set.rendered_count}/{set.doc_count}</span>
                  <div className="pb-progress-track">
                    <div className="pb-progress-bar" style={{ width: `${set.doc_count ? Math.round((set.rendered_count / set.doc_count) * 100) : 0}%` }} />
                  </div>
                </div>
              )}
              {set.render_status === 'error' && (
                <div className="pb-actions">
                  <span className="sf-error" role="alert">Render failed: {set.render_error}</span>
                  <button type="button" className="btn btn-secondary btn-sm" disabled={busy} onClick={handleRender}>Re-render</button>
                </div>
              )}
              {set.render_status === 'rendered' && (
                <div className="pb-actions">
                  {set.package_status === 'not_started' && (
                    <button type="button" className="btn btn-primary btn-sm" disabled={busy} onClick={handlePackage}>
                      Package (DAT/OPT + PDFs + manifest ZIP)
                    </button>
                  )}
                  {set.package_status === 'packaging' && <span className="pb-muted" role="status"><span className="spinner spinner-sm" /> Packaging…</span>}
                  {set.package_status === 'error' && (
                    <>
                      <span className="sf-error" role="alert">Packaging failed: {set.package_error}</span>
                      <button type="button" className="btn btn-secondary btn-sm" disabled={busy} onClick={handlePackage}>Retry</button>
                    </>
                  )}
                  {set.package_status === 'packaged' && (
                    <>
                      <button type="button" className="btn btn-primary btn-sm" disabled={busy} onClick={handleDownloadPackage}>Download package</button>
                      <button type="button" className="btn btn-ghost btn-sm" disabled={busy} onClick={handlePackage}>Re-package</button>
                    </>
                  )}
                </div>
              )}
            </section>

            {members.length > 0 && (
              <section className="sf-section" aria-labelledby="pb-members-title">
                <div className="sf-head">
                  <h3 className="sf-title" id="pb-members-title">Documents</h3>
                  {members.length > 100 && <span className="pb-count">first 100 of {members.length}</span>}
                  {reviewButton}
                </div>
                <MembersTable members={members} draft={false} leftOut={leftOut}
                  spotCheck={set.render_status === 'rendered'} busy={busy}
                  onOpen={onOpenDoc} onSpotCheck={handleSpotCheck} />
              </section>
            )}
          </div>
        )}

        {!set && setId !== 'new' && (
          <div className="pb-body">
            {error
              ? <div className="pb-alert" role="alert">{error}</div>
              : <p className="pb-loading">Loading…</p>}
          </div>
        )}
      </div>
    </div>
  );
}
