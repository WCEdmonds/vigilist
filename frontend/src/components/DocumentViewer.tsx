import { useCallback, useEffect, useRef, useState } from 'react';
import { createAnnotation, deleteAnnotation, findSimilar, getDocument, getDocumentDuplicates, getDocumentFamily, getDocumentEntities, getDocumentNav, listAnnotations, summarizeDocument, updateAnnotation } from '../api/client';
import type { Annotation, DocEntity, DocNavContext, DocumentDetail, DocumentTagEntry, DuplicateEntry } from '../types';
import DocumentNav from './DocumentNav';
import ImagePanel from './ImagePanel';
import NativeViewer, { type MediaPlayerHandle } from './NativeViewer';
import EmailViewer from './EmailViewer';
import MetadataPanel from './MetadataPanel';
import NotesPanel from './NotesPanel';
import TagBar from './TagBar';
import PreparePages from './PreparePages';
import RedactionToolbar from './RedactionToolbar';
import RedactionsPanel from './RedactionsPanel';
import { useRedactions } from '../hooks/useRedactions';
import { useStoredFlag } from '../hooks/useStoredFlag';
import TextPanel from './TextPanel';
import AnnotationPopover from './AnnotationPopover';
import AnnotationSidebar from './AnnotationSidebar';
import EntityPanel from './EntityPanel';


interface Props {
  docId: string;
  onNavigate: (id: string) => void;
  onBack: () => void;
  searchQuery?: string;
  onSearch?: (query: string) => void;
  onSimilarResults?: (label: string, results: import('../types').SearchResult[]) => void;
  docIds?: string[];
  /** The ordered list it was opened from (a production set, search results):
   *  Prev / Next step through it. Without one, through the matter. */
  navContext?: DocNavContext;
  /** "View all N documents" in the entity panel: open the review list filtered to this entity. */
  onViewEntityDocuments?: (entityId: string, name: string, documentCount: number) => void;
}

type RightTab = 'text' | 'metadata' | 'summary' | 'redactions';
type CenterTab = 'images' | 'native';

export default function DocumentViewer({ docId, onNavigate, onBack, searchQuery, onSearch, onSimilarResults, docIds: listIds, navContext, onViewEntityDocuments }: Props) {
  const docIds = navContext?.ids ?? listIds;
  const [doc, setDoc] = useState<DocumentDetail | null>(null);
  const [error, setError] = useState('');
  const [rightTab, setRightTab] = useState<RightTab>('text');
  const [centerTab, setCenterTab] = useState<CenterTab>('images');
  // Pages were just prepared here: show them instead of the email view.
  const [justPrepared, setJustPrepared] = useState(false);
  // The user asked to redact a document that has no page images yet: show
  // the "prepare it as pages first" notice. Reset on every navigation so
  // prev/next never surfaces it on its own.
  const [redactRequested, setRedactRequested] = useState(false);
  // Right info sidebar (Text / Metadata / Summary / Redactions) is a popout,
  // closed by default; the user's choice is remembered in this browser.
  const [infoOpen, setInfoOpen] = useStoredFlag('vigilist.viewer.infoOpen', false);
  const [nextId, setNextId] = useState<string | null>(null);
  const [summary, setSummary] = useState<string | null>(null);
  const [summaryLoading, setSummaryLoading] = useState(false);
  const [similarLoading, setSimilarLoading] = useState(false);
  const [annotations, setAnnotations] = useState<Annotation[]>([]);
  const [duplicates, setDuplicates] = useState<DuplicateEntry[]>([]);
  const [entities, setEntities] = useState<DocEntity[]>([]);
  // This document plus its family members (parent email + attachments).
  const [familySize, setFamilySize] = useState(1);
  const [openEntityId, setOpenEntityId] = useState<string | null>(null);
  const [focusEntityId, setFocusEntityId] = useState<string | null>(null);
  const [imageRotation, setImageRotation] = useState(0);
  // Redaction: boxes, Redact mode, and the as-produced preview.
  const [redactionVersion, setRedactionVersion] = useState(0);
  const bumpRedactions = useCallback(() => setRedactionVersion(v => v + 1), []);
  const red = useRedactions(docId, bumpRedactions);
  const [redactMode, setRedactMode] = useState(false);
  const [redactPreview, setRedactPreview] = useState(false);
  const [mediaTime, setMediaTime] = useState<number | null>(null);
  const mediaRef = useRef<MediaPlayerHandle>(null);
  // Tracks an entity focus that is *about to* land on the next docId change because
  // EntityPanel's onOpenDocument just triggered it — lets the docId-reset effect
  // distinguish "navigated here to show a focused mention" from ordinary navigation
  // (next/prev/duplicate/etc), which should clear any stale focus instead.
  const pendingFocusRef = useRef<string | null>(null);
  const [mobileTab, setMobileTab] = useState<'view' | 'notes' | 'text'>('view');
  const [isMobile] = useState(() => typeof window !== 'undefined' && window.innerWidth < 768);
  const [popover, setPopover] = useState<{
    mode: 'color-picker' | 'create' | 'view';
    position: { top: number; left: number };
    annotation?: Annotation;
    pendingPin?: { pageNum: number; xPct: number; yPct: number };
    selectedColor?: string;
  } | null>(null);

  useEffect(() => {
    // Clear any focused entity left over from a previous EntityPanel deep-link,
    // unless this very docId change is the navigation that deep-link just initiated.
    if (pendingFocusRef.current) {
      pendingFocusRef.current = null;
    } else {
      setFocusEntityId(null);
    }
    setError('');
    setSummary(null);
    setCenterTab('images');
    setJustPrepared(false);
    setRedactRequested(false);
    setRedactMode(false);
    setRedactPreview(false);
    setAnnotations([]);
    setDuplicates([]);
    setEntities([]);
    setFamilySize(1);
    setPopover(null);
    getDocument(docId).then(d => {
      setDoc(d);
      if (d.summary) setSummary(d.summary);
    }).catch(e => setError(e.message));
    getDocumentNav(docId).then(nav => setNextId(nav.next_id)).catch(e => console.warn('getDocumentNav failed:', e));
    listAnnotations(docId).then(setAnnotations).catch(e => console.warn('listAnnotations failed:', e));
    getDocumentDuplicates(docId).then(setDuplicates).catch(e => console.warn('getDocumentDuplicates failed:', e));
    getDocumentEntities(docId).then(r => setEntities(r.entities)).catch(e => console.warn('getDocumentEntities failed:', e));
    getDocumentFamily(docId).then(f => setFamilySize(f.family.length + 1)).catch(e => console.warn('getDocumentFamily failed:', e));
  }, [docId]);

  const handleTagsChanged = useCallback((tags: DocumentTagEntry[]) => {
    if (doc) setDoc({ ...doc, tags });
  }, [doc]);

  const handleDownload = async () => {
    if (!doc) return;
    try {
      if (doc.native_path) {
        const { getNativeUrl } = await import('../api/client');
        const { url, filename } = await getNativeUrl(doc.id, true);
        const a = document.createElement('a');
        a.href = url; a.download = filename; a.click();
      } else if (doc.image_paths.length > 0) {
        const { fetchDocumentPdf } = await import('../api/client');
        const blob = await fetchDocumentPdf(doc.id);
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url; a.download = `${doc.bates_begin}.pdf`; a.click();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
      } else {
        window.alert('Nothing to download — this document has no native file or page images.');
      }
    } catch (e) {
      window.alert(`Download failed: ${e instanceof Error ? e.message : 'unknown error'}`);
    }
  };

  const handleAutoAdvance = useCallback(() => {
    if (nextId) onNavigate(nextId);
  }, [nextId, onNavigate]);

  const handleSummarize = async () => {
    setSummaryLoading(true);
    setRightTab('summary');
    setInfoOpen(true);
    try {
      const res = await summarizeDocument(docId);
      setSummary(res.summary);
      if (doc) setDoc({ ...doc, summary: res.summary });
    } catch (e) {
      setSummary(`Error: ${e instanceof Error ? e.message : 'unknown error'}`);
    } finally {
      setSummaryLoading(false);
    }
  };

  const handleFindSimilar = async () => {
    setSimilarLoading(true);
    try {
      const res = await findSimilar(docId);
      if (onSimilarResults && res.results?.length > 0) {
        // Backend returned actual similarity results — show them directly
        onSimilarResults(`Similar to ${doc?.bates_begin || 'document'}`, res.results);
      } else if (onSearch) {
        // Fallback: search with extracted terms
        onSearch(res.search_terms);
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : 'unknown error');
    } finally {
      setSimilarLoading(false);
    }
  };

  const handlePageClick = (pageNum: number, xPct: number, yPct: number, rect: DOMRect) => {
    setPopover({
      mode: 'color-picker',
      position: { top: rect.top + (yPct / 100) * rect.height, left: rect.left + (xPct / 100) * rect.width + 16 },
      pendingPin: { pageNum, xPct, yPct },
    });
  };

  const handleColorSelect = async (color: string) => {
    if (!popover?.pendingPin || !doc) return;
    const { pageNum, xPct, yPct } = popover.pendingPin;
    try {
      const ann = await createAnnotation(doc.id, pageNum, xPct, yPct, color);
      setAnnotations(prev => [...prev, ann]);
      setPopover({
        mode: 'create',
        position: popover.position,
        annotation: ann,
        selectedColor: color,
      });
    } catch {
      setPopover(null);
    }
  };

  const handleAnnotationSave = async (content: string) => {
    if (!popover?.annotation) { setPopover(null); return; }
    if (content) {
      try {
        const updated = await updateAnnotation(popover.annotation.id, { content });
        setAnnotations(prev => prev.map(a => a.id === updated.id ? updated : a));
      } catch { /* pin stays without content */ }
    }
    setPopover(null);
  };

  const handlePinClick = (ann: Annotation, rect: DOMRect) => {
    setPopover({
      mode: 'view',
      position: { top: rect.top, left: rect.right + 8 },
      annotation: ann,
    });
  };

  const handleAnnotationUpdate = async (data: { content?: string; color?: string }) => {
    if (!popover?.annotation) return;
    try {
      const updated = await updateAnnotation(popover.annotation.id, data);
      setAnnotations(prev => prev.map(a => a.id === updated.id ? updated : a));
      setPopover(null);
    } catch { /* ignore */ }
  };

  const handleAnnotationDelete = async () => {
    if (!popover?.annotation) return;
    try {
      await deleteAnnotation(popover.annotation.id);
      setAnnotations(prev => prev.filter(a => a.id !== popover.annotation!.id));
      setPopover(null);
    } catch { /* ignore */ }
  };

  const handleSidebarSelect = (ann: Annotation) => {
    const el = document.getElementById(`page-${ann.page_num}`);
    if (el) el.scrollIntoView({ behavior: 'smooth', block: 'center' });
  };

  const hasNative = !!doc?.native_path;
  const hasImages = (doc?.page_count ?? 0) > 0 && (doc?.image_paths?.length ?? 0) > 0;

  // Auto-default to native tab when doc has native but no real images
  const isEmail = doc?.file_type === 'email';
  useEffect(() => {
    // For emails the 'native' tab is the email view; pages are for redaction.
    if (isEmail) setCenterTab(hasImages && justPrepared ? 'images' : 'native');
    else if (hasNative && !hasImages) setCenterTab('native');
    else setCenterTab('images');
  }, [docId, hasNative, hasImages, isEmail, justPrepared]);

  const pagesShown = hasImages && (centerTab === 'images' || !(isEmail || hasNative));
  const redactBlocked = imageRotation !== 0 ? 'Rotate back to 0° to redact' : null;

  const redactPageNearestCentre = useCallback(() => {
    let best: { page: number; dist: number } | null = null;
    for (let n = 1; ; n++) {
      const el = document.getElementById(`page-${n}`);
      if (!el) break;
      const r = el.getBoundingClientRect();
      const dist = Math.abs(r.top + r.height / 2 - window.innerHeight / 2);
      if (!best || dist < best.dist) best = { page: n, dist };
    }
    if (best) {
      red.create({ page_num: best.page, x_pct: 0, y_pct: 0, w_pct: 100, h_pct: 100, reason_code: red.reason });
    }
  }, [red]);

  // Shift+R toggles Redact mode; in it, Esc leaves, Delete removes the
  // selected box and the arrow keys nudge it 0.2 %.
  useEffect(() => {
    if (!pagesShown) return;
    const onKey = (e: KeyboardEvent) => {
      const t = e.target as HTMLElement | null;
      if (t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.tagName === 'SELECT' || t.isContentEditable)) return;
      if (e.key === 'R' && e.shiftKey && !e.ctrlKey && !e.metaKey) {
        e.preventDefault();
        setRedactMode(m => !m);
        return;
      }
      if (!redactMode) return;
      if (e.key === 'Escape') { setRedactMode(false); red.select(null); return; }
      const sel = red.redactions.find(r => r.id === red.selectedId);
      if (!sel) return;
      if (e.key === 'Delete' || e.key === 'Backspace') {
        e.preventDefault();
        red.remove(sel.id);
        return;
      }
      const step = 0.2;
      const d = { ArrowLeft: [-step, 0], ArrowRight: [step, 0], ArrowUp: [0, -step], ArrowDown: [0, step] }[e.key];
      if (d) {
        e.preventDefault();
        red.update(sel.id, {
          x_pct: Math.max(0, Math.min(100 - sel.w_pct, sel.x_pct + d[0])),
          y_pct: Math.max(0, Math.min(100 - sel.h_pct, sel.y_pct + d[1])),
        });
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [pagesShown, redactMode, red]);

  const handlePagesReady = useCallback((fresh: DocumentDetail) => {
    setDoc(prev => (prev ? { ...fresh, tags: prev.tags } : fresh));
    setJustPrepared(true);
  }, []);

  if (error) return <div style={{ padding: 32, color: 'var(--color-danger-600)' }}>Error: {error}</div>;
  if (!doc) return (
    <div className="loading-fullscreen">
      <span className="spinner" />
      <div>Loading document…</div>
    </div>
  );

  const showCenterTabs = hasImages && (hasNative || isEmail);
  // Imaging already under way (or failed) is real status, so always show it;
  // the idle "prepare it as pages first" notice only after the user asks to redact.
  const imagingActive = ['queued', 'running', 'failed'].includes(doc.imaging_status ?? '');
  const canPreparePages = !hasImages && !!doc.imageable;
  const showPreparePages = !hasImages && (imagingActive || (canPreparePages && redactRequested));
  const showRedactButton = canPreparePages && !showPreparePages;

  const isProcessing = doc.processing_status !== 'complete';

  const renderCenterPanel = () => {
    const panel = renderCenterContent();
    if (!showPreparePages) return panel;
    return (
      <div style={{ flex: 1, display: 'flex', flexDirection: 'column', minHeight: 0 }}>
        <PreparePages
          key={doc.id} doc={doc} onReady={handlePagesReady}
          onDismiss={imagingActive ? undefined : () => setRedactRequested(false)}
        />
        {panel}
      </div>
    );
  };

  const renderCenterContent = () => {
    // Email messages render as an email; their native_path is the whole
    // mbox/pst container they came from, which the native viewer can't show.
    // Once imaged for redaction they also have a Pages view.
    if (isEmail && !(hasImages && centerTab === 'images')) {
      return <EmailViewer key={doc.id} docId={doc.id} onOpenAttachment={onNavigate} />;
    }

    // Native tab selected, or native-only doc
    if (!isEmail && hasNative && (centerTab === 'native' || !hasImages)) {
      const viewer = <NativeViewer ref={mediaRef} docId={doc.id} nativePath={doc.native_path!} onTimeUpdate={setMediaTime} />;
      if (hasImages || doc.imageable || showPreparePages) return viewer;
      return (
        <div style={{ flex: 1, display: 'flex', flexDirection: 'column', minHeight: 0 }}>
          <div style={{ padding: '4px var(--space-3)', fontSize: 'var(--text-xs)', color: 'var(--color-neutral-500)' }}>
            This file type can't be imaged or redacted. It is produced natively, or withheld.
          </div>
          {viewer}
        </div>
      );
    }

    // Images still being converted (Phase B pending)
    if (isProcessing && doc.image_paths.length === 0) {
      return (
        <div className="viewer-main">
          <div className="empty-state" style={{ flex: 1, gap: 'var(--space-2)' }}>
            <span className="spinner spinner-md" />
            <div style={{ fontSize: 'var(--text-lg)', fontFamily: 'var(--font-serif)' }}>Images Processing</div>
            <div style={{ fontSize: 'var(--text-sm)', color: 'var(--color-neutral-400)' }}>
              Document text and metadata are available. Page images are being converted and will appear automatically.
            </div>
          </div>
        </div>
      );
    }

    // Has images (default)
    if (hasImages) {
      return (
        <div style={{ flex: 1, display: 'flex', flexDirection: 'column', minHeight: 0 }}>
          <RedactionToolbar
            active={redactMode}
            onToggle={() => { setRedactMode(m => !m); red.select(null); }}
            reason={red.reason}
            onReason={r => {
              red.setReason(r);
              if (red.selectedId !== null) red.update(red.selectedId, { reason_code: r });
            }}
            onRedactPage={redactPageNearestCentre}
            preview={redactPreview}
            onPreview={on => { setRedactPreview(on); if (on) setRedactMode(false); }}
            blockedBy={redactMode ? redactBlocked : null}
          />
          <ImagePanel
            docId={doc.id} pageCount={doc.image_count || doc.page_count} annotations={annotations}
            onPinClick={handlePinClick} onPageClick={handlePageClick} onRotationChange={setImageRotation}
            preview={redactPreview}
            previewVersion={redactionVersion}
            redaction={{
              redactions: red.redactions,
              mode: redactMode && !redactBlocked ? 'redact' : 'view',
              reason: red.reason,
              selectedId: red.selectedId,
              onSelect: red.select,
              onCreate: red.create,
              onUpdate: (id, b) => red.update(id, { x_pct: b.x, y_pct: b.y, w_pct: b.w, h_pct: b.h }),
            }}
          />
        </div>
      );
    }

    return (
      <div className="viewer-main">
        <div className="empty-state" style={{ flex: 1 }}>
          <div>No viewable content for this document.</div>
        </div>
      </div>
    );
  };

  if (isMobile) {
    // Find prev/next from docIds
    const curIdx = docIds?.indexOf(doc.id) ?? -1;
    const mobilePrev = curIdx > 0 ? docIds![curIdx - 1] : null;
    const mobileNext = curIdx >= 0 && curIdx < (docIds?.length ?? 0) - 1 ? docIds![curIdx + 1] : null;

    const sheetOpen = mobileTab !== 'view';

    return (
      <div style={{ display: 'flex', flexDirection: 'column', height: '100dvh', background: 'var(--color-neutral-50)', position: 'relative', overflow: 'hidden' }}>
        {/* Compact top bar */}
        <div style={{ display: 'flex', alignItems: 'center', gap: 'var(--space-2)', padding: '8px 12px', background: 'var(--color-ink)', color: '#fff', flexShrink: 0, zIndex: 10 }}>
          <button onClick={onBack} style={{ background: 'none', border: 'none', color: '#fff', fontSize: 16, cursor: 'pointer', padding: '4px' }}>←</button>
          <div style={{ flex: 1, minWidth: 0 }}>
            <div style={{ fontSize: 13, fontWeight: 600, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{doc.bates_begin}</div>
            {doc.title && <div style={{ fontSize: 11, opacity: 0.6, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{doc.title}</div>}
            {doc.parent_id && (
              <button type="button" onClick={() => onNavigate(doc.parent_id!)}
                style={{ display: 'block', maxWidth: '100%', fontSize: 11, color: '#fff', opacity: 0.75, background: 'none', border: 'none', padding: 0, cursor: 'pointer', textDecoration: 'underline dotted', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                {doc.parent_is_email === false ? '📦 From' : '📎 Attachment to'} {doc.parent_title || doc.parent_bates}
              </button>
            )}
          </div>
          <div style={{ display: 'flex', gap: 4, alignItems: 'center' }}>
            {showRedactButton && (
              <button
                onClick={() => setRedactRequested(true)}
                style={{ background: 'rgba(255,255,255,0.15)', border: 'none', color: '#fff', borderRadius: 4, padding: '6px 10px', cursor: 'pointer', fontSize: 12, lineHeight: 1 }}
              >
                Redact
              </button>
            )}
            <button
              onClick={handleDownload}
              aria-label="Download"
              title="Download"
              style={{ background: 'rgba(255,255,255,0.15)', border: 'none', color: '#fff', borderRadius: 4, padding: '6px 10px', cursor: 'pointer', fontSize: 14, lineHeight: 1 }}
            >
              ↓
            </button>
            <button disabled={!mobilePrev} onClick={() => mobilePrev && onNavigate(mobilePrev)} style={{ background: 'rgba(255,255,255,0.15)', border: 'none', color: '#fff', borderRadius: 4, padding: '6px 10px', cursor: 'pointer', opacity: mobilePrev ? 1 : 0.3 }}>←</button>
            {docIds && curIdx >= 0 && <span style={{ fontSize: 11, opacity: 0.5, alignSelf: 'center' }}>{curIdx + 1}/{docIds.length}</span>}
            <button disabled={!mobileNext} onClick={() => mobileNext && onNavigate(mobileNext)} style={{ background: 'rgba(255,255,255,0.15)', border: 'none', color: '#fff', borderRadius: 4, padding: '6px 10px', cursor: 'pointer', opacity: mobileNext ? 1 : 0.3 }}>→</button>
          </div>
        </div>

        {/* Document always visible behind sheets */}
        <div style={{ flex: 1, overflow: 'auto' }}>
          {renderCenterPanel()}
        </div>

        {/* Bottom sheet overlay */}
        {sheetOpen && (
          <div
            onClick={() => setMobileTab('view')}
            style={{ position: 'absolute', inset: 0, top: 44, background: 'rgba(0,0,0,0.3)', zIndex: 20 }}
          />
        )}

        {/* Bottom sheet */}
        <div style={{
          position: 'absolute', left: 0, right: 0, bottom: 0, zIndex: 30,
          transform: sheetOpen ? 'translateY(0)' : 'translateY(calc(100% - 48px))',
          transition: 'transform 0.25s ease',
          display: 'flex', flexDirection: 'column',
          maxHeight: '70dvh',
          background: '#fff',
          borderRadius: '16px 16px 0 0',
          boxShadow: '0 -4px 24px rgba(0,0,0,0.12)',
        }}>
          {/* Tab bar (always visible as the sheet handle) */}
          <div style={{ display: 'flex', flexShrink: 0, borderBottom: sheetOpen ? '1px solid rgba(44,62,107,0.1)' : 'none' }}>
            {/* Drag handle */}
            <div style={{ position: 'absolute', top: 8, left: '50%', transform: 'translateX(-50%)', width: 32, height: 4, borderRadius: 2, background: 'rgba(44,62,107,0.15)' }} />
            {(['notes', 'text'] as const).map(tab => (
              <button
                key={tab}
                onClick={() => setMobileTab(mobileTab === tab ? 'view' : tab)}
                style={{
                  flex: 1, padding: '14px 0 10px', border: 'none', cursor: 'pointer',
                  background: 'transparent',
                  color: mobileTab === tab ? 'var(--color-ink)' : 'rgba(44,62,107,0.4)',
                  fontWeight: mobileTab === tab ? 700 : 500,
                  fontSize: 12,
                }}
              >
                {tab === 'notes' ? 'Notes & Tags' : 'Text'}
              </button>
            ))}
          </div>

          {/* Sheet content */}
          {sheetOpen && (
            <div style={{ flex: 1, overflow: 'hidden', display: 'flex', flexDirection: 'column', minHeight: 0 }}>
              {mobileTab === 'notes' && (
                <>
                  <div style={{ flexShrink: 0 }}>
                    <TagBar docId={doc.id} productionId={doc.production_id} tags={doc.tags} onTagsChanged={handleTagsChanged} onAutoAdvance={handleAutoAdvance} familySize={familySize} />
                  </div>
                  <div style={{ flex: 1, overflow: 'auto', display: 'flex', flexDirection: 'column', minHeight: 0 }}>
                    <NotesPanel docId={doc.id} mediaTime={mediaTime} onSeek={(t) => mediaRef.current?.seekTo(t)} />
                  </div>
                </>
              )}
              {mobileTab === 'text' && (
                <div style={{ flex: 1, overflow: 'auto' }}>
                  <TextPanel
                    text={doc.text_content}
                    searchQuery={searchQuery}
                    entities={entities}
                    onEntityClick={id => setOpenEntityId(id)}
                    focusEntityId={focusEntityId}
                  />
                </div>
              )}
            </div>
          )}
        </div>

        {openEntityId && (
          <EntityPanel
            entityId={openEntityId}
            onClose={() => setOpenEntityId(null)}
            onOpenEntity={id => setOpenEntityId(id)}
            onOpenDocument={(targetDocId, entityId) => {
              setFocusEntityId(entityId);
              setMobileTab('text');
              if (targetDocId !== docId) {
                pendingFocusRef.current = entityId;
                onNavigate(targetDocId);
              }
            }}
            onViewAllDocuments={onViewEntityDocuments}
          />
        )}
      </div>
    );
  }

  return (
    <div style={{ display: 'flex', flexDirection: 'column', height: '100vh', position: 'relative' }}>
      {/* Header */}
      <div className="viewer-bar">
        <button className="cb-action" onClick={onBack}>← Back</button>
        <span className="viewer-bar-logo">Vigilist</span>
        <div className="cb-actions">
          {showRedactButton && (
            <button className="cb-action" onClick={() => setRedactRequested(true)} title="Redact this document">Redact</button>
          )}
          <button className="cb-action" onClick={handleDownload}>Download File</button>
          <button
            className="cb-action"
            aria-pressed={infoOpen}
            aria-controls="viewer-info-sidebar"
            title={infoOpen ? 'Hide text, metadata and summary' : 'Show text, metadata and summary'}
            onClick={() => setInfoOpen(o => !o)}
          >
            Details
          </button>
        </div>
      </div>

      {/* Nav bar */}
      <DocumentNav doc={doc} onNavigate={onNavigate} searchQuery={searchQuery} onTitleChanged={(title) => setDoc(prev => prev ? { ...prev, title } : prev)} context={navContext} />

      {/* Main content — three-column layout */}
      <div className="viewer-layout viewer-layout-with-drawer">
        {/* LEFT SIDEBAR — Actions */}
        <div className="viewer-left-sidebar">
          {/* Tags */}
          <div className="sidebar-section">
            <TagBar docId={doc.id} productionId={doc.production_id} tags={doc.tags} onTagsChanged={handleTagsChanged} onAutoAdvance={handleAutoAdvance} familySize={familySize} />
          </div>

          {/* Notes & Pins — split evenly */}
          <div style={{ flex: 1, display: 'flex', flexDirection: 'column', overflow: 'hidden' }}>
            <div style={{ flex: 1, display: 'flex', flexDirection: 'column', minHeight: 0, borderBottom: doc.page_count > 0 ? '1px solid rgba(44,62,107,0.08)' : undefined }}>
              <div className="panel-header">Notes</div>
              <div style={{ flex: 1, overflowY: 'auto', display: 'flex', flexDirection: 'column' }}>
                <NotesPanel docId={doc.id} mediaTime={mediaTime} onSeek={(t) => mediaRef.current?.seekTo(t)} />
              </div>
            </div>

            {doc.page_count > 0 && (
              <div style={{ flex: 1, display: 'flex', flexDirection: 'column', minHeight: 0 }}>
                <div className="panel-header">Pins{annotations.length > 0 ? ` (${annotations.length})` : ''}</div>
                <div style={{ flex: 1, overflowY: 'auto' }}>
                  <AnnotationSidebar
                    annotations={annotations}
                    rotation={imageRotation}
                    pageCount={doc.page_count}
                    onSelect={handleSidebarSelect}
                  />
                </div>
              </div>
            )}

            {duplicates.length > 0 && (
              <div style={{ flex: 0, minHeight: 60, display: 'flex', flexDirection: 'column', overflow: 'hidden', borderTop: '1px solid rgba(44,62,107,0.08)' }}>
                <div className="panel-header">Duplicates ({duplicates.length})</div>
                <div style={{ flex: 1, overflowY: 'auto', padding: 'var(--space-2)' }}>
                  {duplicates.map(d => (
                    <div
                      key={d.document_id}
                      onClick={() => onNavigate(d.document_id)}
                      style={{ padding: 'var(--space-1-5)', cursor: 'pointer', fontSize: 'var(--text-xs)', borderBottom: '1px solid rgba(44,62,107,0.06)' }}
                    >
                      <div style={{ fontWeight: 600 }}>{d.bates_begin}</div>
                      <div style={{ color: 'rgba(44,62,107,0.5)' }}>{d.title || 'No title'}</div>
                      <span className="badge badge-gray" style={{ fontSize: 9 }}>
                        {d.type === 'exact' ? 'Exact' : 'Similar'} · {Math.round(d.similarity * 100)}%
                      </span>
                    </div>
                  ))}
                </div>
              </div>
            )}

            {entities.length > 0 && (
              <div className="sidebar-section">
                <div className="panel-header">People &amp; Orgs ({entities.length})</div>
                {entities
                  .slice()
                  .sort((a, b) => b.mentions.length - a.mentions.length)
                  .map(e => (
                    <button
                      key={e.id}
                      className="btn btn-ghost btn-xs"
                      style={{ display: 'block', width: '100%', textAlign: 'left' }}
                      onClick={() => setOpenEntityId(e.id)}
                    >
                      <span className={`entity-dot entity-${e.entity_type}`} style={{ marginRight: 6 }}>●</span>
                      {e.canonical_name}
                      <span style={{ opacity: 0.6 }}> ({e.mentions.length})</span>
                    </button>
                  ))}
              </div>
            )}
          </div>
        </div>

        {/* CENTER — Document viewer */}
        <div style={{ flex: 1, display: 'flex', flexDirection: 'column', minWidth: 0 }}>
          {showCenterTabs && (
            <div className="viewer-center-tabs">
              {isEmail && (
                <button
                  className={`viewer-center-tab ${centerTab === 'native' ? 'active' : ''}`}
                  onClick={() => setCenterTab('native')}
                >
                  Email
                </button>
              )}
              <button
                className={`viewer-center-tab ${centerTab === 'images' ? 'active' : ''}`}
                onClick={() => setCenterTab('images')}
              >
                {isEmail ? 'Pages' : 'Images'}
              </button>
              {!isEmail && (
                <button
                  className={`viewer-center-tab ${centerTab === 'native' ? 'active' : ''}`}
                  onClick={() => setCenterTab('native')}
                >
                  Native
                </button>
              )}
            </div>
          )}
          {renderCenterPanel()}
        </div>

        {/* RIGHT SIDEBAR — Info (read-only), a popout opened from "Details" */}
        {infoOpen && (
        <div className="viewer-sidebar viewer-sidebar-drawer" id="viewer-info-sidebar" role="complementary" aria-label="Document details">
          <div className="tabs">
            <button className={`tab ${rightTab === 'text' ? 'active' : ''}`} onClick={() => setRightTab('text')}>
              Text
            </button>
            <button className={`tab ${rightTab === 'metadata' ? 'active' : ''}`} onClick={() => setRightTab('metadata')}>
              Metadata
            </button>
            <button className={`tab ${rightTab === 'summary' ? 'active' : ''}`} onClick={() => { setRightTab('summary'); if (!summary && !summaryLoading) handleSummarize(); }}>
              Summary
            </button>
            {(hasImages || red.redactions.length > 0) && (
              <button className={`tab ${rightTab === 'redactions' ? 'active' : ''}`} onClick={() => setRightTab('redactions')}>
                Redactions{red.redactions.length ? ` (${red.redactions.length})` : ''}
              </button>
            )}
            <button type="button" className="viewer-sidebar-close" aria-label="Close details" title="Close" onClick={() => setInfoOpen(false)}>
              ×
            </button>
          </div>

          <div style={{ flex: 1, overflow: 'hidden', display: 'flex', flexDirection: 'column' }}>
            {rightTab === 'text' && (
              <TextPanel
                text={doc.text_content}
                searchQuery={searchQuery}
                entities={entities}
                onEntityClick={id => setOpenEntityId(id)}
                focusEntityId={focusEntityId}
              />
            )}
            {rightTab === 'redactions' && (
              <RedactionsPanel
                docId={doc.id}
                redactions={red.redactions}
                version={redactionVersion}
                selectedId={red.selectedId}
                onSelect={r => {
                  if (isEmail || hasNative) setCenterTab('images');
                  red.select(r.id);
                  document.getElementById(`page-${r.page_num}`)?.scrollIntoView({ behavior: 'smooth', block: 'center' });
                }}
              />
            )}
            {rightTab === 'metadata' && (
              <MetadataPanel
                doc={doc}
                onSummarize={handleSummarize}
                onFindSimilar={onSearch ? handleFindSimilar : undefined}
                summarizing={summaryLoading}
                findingSimilar={similarLoading}
                hasSummary={!!doc.summary}
              />
            )}
            {rightTab === 'summary' && (
              <div style={{ padding: 'var(--space-4)', overflow: 'auto', flex: 1, fontSize: 'var(--text-sm)', lineHeight: 'var(--leading-relaxed)' }}>
                {summaryLoading ? (
                  <div className="loading-center"><span className="spinner spinner-sm" /> Generating summary...</div>
                ) : summary ? (
                  <p style={{ whiteSpace: 'pre-wrap', color: 'var(--color-neutral-700)' }}>{summary}</p>
                ) : (
                  <p style={{ color: 'var(--color-neutral-400)', fontStyle: 'italic' }}>No summary yet.</p>
                )}
              </div>
            )}
          </div>
        </div>
        )}
      </div>

      {popover && (
        <AnnotationPopover
          mode={popover.mode}
          position={popover.position}
          annotation={popover.annotation}
          selectedColor={popover.selectedColor}
          canDelete={true}
          onColorSelect={handleColorSelect}
          onSave={handleAnnotationSave}
          onUpdate={handleAnnotationUpdate}
          onDelete={handleAnnotationDelete}
          onCancel={() => setPopover(null)}
        />
      )}

      {openEntityId && (
        <EntityPanel
          entityId={openEntityId}
          onClose={() => setOpenEntityId(null)}
          onOpenEntity={id => setOpenEntityId(id)}
          onOpenDocument={(targetDocId, entityId) => {
            setFocusEntityId(entityId);
            setRightTab('text');
            setInfoOpen(true);
            if (targetDocId !== docId) {
              pendingFocusRef.current = entityId;
              onNavigate(targetDocId);
            }
          }}
          onViewAllDocuments={onViewEntityDocuments}
        />
      )}
    </div>
  );
}
