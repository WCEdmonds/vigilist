import { useCallback, useEffect, useState } from 'react';
import { getByBates, getDocumentNav } from '../api/client';
import type { DocNavContext, DocumentDetail } from '../types';
import AttachmentBadge from './AttachmentBadge';

interface Props {
  doc: DocumentDetail;
  onNavigate: (id: string) => void;
  searchQuery?: string;
  onTitleChanged?: (title: string) => void;
  /** The list it was opened from: Prev / Next step through it. Without one
   *  (or for a document outside it) they step through the matter by
   *  control number. */
  context?: DocNavContext;
}

export default function DocumentNav({ doc, onNavigate, searchQuery, onTitleChanged: _onTitleChanged, context }: Props) {
  const [serverPrev, setServerPrev] = useState<string | null>(null);
  const [serverNext, setServerNext] = useState<string | null>(null);
  const [batesInput, setBatesInput] = useState('');

  const pos = context ? context.ids.indexOf(doc.id) : -1;
  const inContext = pos >= 0;
  // Where the reviewer left the list (opening a parent or jumping by Bates
  // leaves it): offered as the way back. Kept as state adjusted during
  // render, React's pattern for state that follows a prop.
  const [lastIn, setLastIn] = useState<{ id: string; pos: number } | null>(null);
  if (inContext && (lastIn?.id !== doc.id || lastIn.pos !== pos)) setLastIn({ id: doc.id, pos });

  useEffect(() => {
    if (inContext) return;
    let live = true;
    getDocumentNav(doc.id).then(nav => {
      if (!live) return;
      setServerPrev(nav.prev_id);
      setServerNext(nav.next_id);
    }).catch(e => console.warn('getDocumentNav failed:', e));
    return () => { live = false; };
  }, [doc.id, inContext]);

  const prevId = inContext ? (pos > 0 ? context!.ids[pos - 1] : null) : serverPrev;
  const nextId = inContext ? (pos < context!.ids.length - 1 ? context!.ids[pos + 1] : null) : serverNext;
  const mark = inContext ? context!.marks?.[doc.id] : undefined;
  const back = !inContext && context && lastIn && context.ids[lastIn.pos] === lastIn.id
    ? lastIn : null;

  const goPrev = useCallback(() => { if (prevId) onNavigate(prevId); }, [prevId, onNavigate]);
  const goNext = useCallback(() => { if (nextId) onNavigate(nextId); }, [nextId, onNavigate]);

  useEffect(() => {
    const handler = (e: KeyboardEvent) => {
      if (e.target instanceof HTMLInputElement || e.target instanceof HTMLTextAreaElement) return;
      if (e.key === 'ArrowLeft') goPrev();
      else if (e.key === 'ArrowRight') goNext();
    };
    window.addEventListener('keydown', handler);
    return () => window.removeEventListener('keydown', handler);
  }, [goPrev, goNext]);

  const jumpToBates = async () => {
    if (!batesInput.trim()) return;
    try {
      const found = await getByBates(batesInput.trim());
      onNavigate(found.id);
      setBatesInput('');
    } catch {
      // Could show a toast, for now just shake the input
    }
  };

  return (
    <div className="doc-nav">
      <button className="btn btn-secondary btn-sm" onClick={goPrev} disabled={!prevId}>← Prev</button>
      <span className="bates-label">{doc.bates_begin}</span>
      {doc.bates_begin !== doc.bates_end && (
        <span className="bates-range">– {doc.bates_end}</span>
      )}
      <span style={{ fontSize: 'var(--text-xs)', color: 'var(--color-neutral-400)' }}>
        {doc.page_count} pg{doc.page_count !== 1 ? 's' : ''}
      </span>
      {doc.title && (
        <span style={{ fontSize: 'var(--text-xs)', color: 'var(--color-neutral-500)', marginLeft: 'var(--space-2)', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
          {doc.title}
        </span>
      )}
      <AttachmentBadge parentId={doc.parent_id} parentTitle={doc.parent_title} parentBates={doc.parent_bates}
        parentIsEmail={doc.parent_is_email} onOpenParent={onNavigate} />
      <button className="btn btn-secondary btn-sm" onClick={goNext} disabled={!nextId}>Next →</button>

      {context && (inContext ? (
        <span className="doc-nav-context" title="Prev and Next step through this list">
          {context.label} · <strong>{pos + 1}</strong> of {context.ids.length}
          {mark && <> · <span className="pb-mono">{mark}</span></>}
        </span>
      ) : (
        <span className="doc-nav-context doc-nav-context-out">
          Not in {context.label}
          {back && (
            <button type="button" className="btn btn-ghost btn-xs" onClick={() => onNavigate(back.id)}>
              Back to {back.pos + 1} of {context.ids.length}
            </button>
          )}
        </span>
      ))}

      {searchQuery && !context && (
        <span className="breadcrumb">
          Search: "{searchQuery}"
        </span>
      )}

      <div className="jump-bates">
        <input
          type="text"
          className="input input-sm"
          placeholder="Jump to Bates..."
          value={batesInput}
          onChange={e => setBatesInput(e.target.value)}
          onKeyDown={e => { if (e.key === 'Enter') jumpToBates(); }}
          style={{ width: 150 }}
        />
        <button className="btn btn-secondary btn-sm" onClick={jumpToBates}>Go</button>
      </div>
    </div>
  );
}
