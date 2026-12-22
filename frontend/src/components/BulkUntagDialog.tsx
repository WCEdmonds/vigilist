import { useRef, useState } from 'react';
import { bulkUntagApply, bulkUntagDryRun } from '../api/client';
import type { BulkUntagByQueryBody, BulkUntagDryRun, Tag } from '../types';
import type { BulkTarget } from './BulkTagDialog';

interface Props {
  target: BulkTarget;
  tags: Tag[];
  onClose: () => void;
  onApplied: (message: string) => void;
}

const tagRank = (t: Tag) => (t.category === 'responsiveness' ? 0 : t.is_privilege ? 1 : 2);
const n = (v: number) => v.toLocaleString();
const docs = (v: number) => `${n(v)} document${v === 1 ? '' : 's'}`;

/**
 * Take one tag off a selection or off every document matching the current
 * search. Always counts first (dry run) so the reviewer sees how many
 * documents carry the tag and will lose it; documents without it are left
 * alone. Each removal is audited per document on the server.
 */
export default function BulkUntagDialog({ target, tags, onClose, onApplied }: Props) {
  const [tagId, setTagId] = useState<number | null>(null);
  const [includeAttachments, setIncludeAttachments] = useState(true);
  const [preview, setPreview] = useState<BulkUntagDryRun | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  // Only the latest count may land: changing the tag mid-request must not
  // let a stale response overwrite the new one. Touched only in handlers.
  const requestSeq = useRef(0);

  const sortedTags = [...tags].sort((a, b) => tagRank(a) - tagRank(b) || a.name.localeCompare(b.name));
  const tag = tags.find(t => t.id === tagId) ?? null;

  const baseBody = (forTagId: number, withAttachments: boolean): Omit<BulkUntagByQueryBody, 'dry_run'> => ({
    ...(target.kind === 'ids' ? { doc_ids: target.docIds } : { query: target.query }),
    tag_id: forTagId,
    include_attachments: withAttachments,
  });

  const runPreview = async (forTagId: number | null, withAttachments: boolean) => {
    const seq = ++requestSeq.current;
    setPreview(null);
    setError(null);
    if (forTagId === null) return;
    try {
      const res = await bulkUntagDryRun(baseBody(forTagId, withAttachments));
      if (seq === requestSeq.current) setPreview(res);
    } catch (e) {
      if (seq === requestSeq.current) setError(e instanceof Error ? e.message : 'Could not count documents');
    }
  };

  const apply = async () => {
    if (!tag || !preview || busy || preview.tagged === 0) return;
    setBusy(true);
    setError(null);
    try {
      const res = await bulkUntagApply(baseBody(tag.id, includeAttachments));
      onApplied(res.removed
        ? `Removed "${tag.name}" from ${docs(res.removed)}`
        : `None of these documents had "${tag.name}" any more`);
    } catch (e) {
      setError(`Could not remove tag: ${e instanceof Error ? e.message : 'unknown error'}`);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="modal-overlay" onClick={() => { if (!busy) onClose(); }}>
      <div className="modal-panel" onClick={e => e.stopPropagation()} role="dialog" aria-modal="true" aria-labelledby="bulk-untag-title">
        <div className="modal-header">
          <h2 className="modal-title" id="bulk-untag-title">
            {target.kind === 'query' ? 'Remove a tag from all matching documents' : 'Remove a tag from selected documents'}
          </h2>
          <button className="modal-close-btn" aria-label="Close" onClick={onClose} disabled={busy}>&times;</button>
        </div>

        <div className="modal-body" style={{ display: 'flex', flexDirection: 'column', gap: 'var(--space-3)' }}>
          <label style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
            <span style={{ fontSize: 'var(--text-sm)', fontWeight: 600 }}>Tag to remove</span>
            <select
              className="input"
              value={tagId ?? ''}
              onChange={e => {
                const next = e.target.value ? Number(e.target.value) : null;
                setTagId(next);
                runPreview(next, includeAttachments);
              }}
              disabled={busy}
            >
              <option value="">Choose a tag…</option>
              {sortedTags.map(t => (
                <option key={t.id} value={t.id}>{t.name}{t.is_privilege ? ' (privilege)' : ''}</option>
              ))}
            </select>
          </label>

          <label style={{ display: 'flex', alignItems: 'center', gap: 'var(--space-2)', fontSize: 'var(--text-sm)' }}>
            <input
              type="checkbox"
              checked={includeAttachments}
              onChange={e => {
                setIncludeAttachments(e.target.checked);
                runPreview(tagId, e.target.checked);
              }}
              disabled={busy}
            />
            Include family members (parent email and attachments)
          </label>

          {tagId !== null && !preview && !error && (
            <div style={{ fontSize: 'var(--text-sm)', color: 'rgba(44,62,107,0.6)' }}>Counting documents…</div>
          )}

          {preview && tag && (
            <div style={{ fontSize: 'var(--text-sm)' }}>
              {preview.tagged
                ? <><strong>{docs(preview.tagged)}</strong> of {n(preview.total)} {preview.tagged === 1 ? 'has' : 'have'} “{tag.name}” and will lose it</>
                : <>None of these {n(preview.total)} documents has “{tag.name}”</>}
              {' '}({n(preview.matched)} matched
              {includeAttachments ? ` + ${n(preview.attachments_added)} family members` : ''})
            </div>
          )}

          {preview && tag && preview.tagged_family > 0 && (
            <div role="note" style={{ fontSize: 'var(--text-sm)', color: 'var(--color-warning-700, #b54708)' }}>
              {docs(preview.tagged_family)} of these {preview.tagged_family === 1 ? 'is a family member' : 'are family members'} you
              did not select. Untick “Include family members” to leave {preview.tagged_family === 1 ? 'it' : 'them'} tagged.
            </div>
          )}

          {preview && preview.privilege_entries_kept > 0 && (
            <div role="note" style={{ fontSize: 'var(--text-sm)', color: 'var(--color-warning-700, #b54708)' }}>
              {docs(preview.privilege_entries_kept)} of these {preview.privilege_entries_kept === 1 ? 'has' : 'have'} a privilege
              log entry (disposition or description) written on {preview.privilege_entries_kept === 1 ? 'it' : 'them'}.
              That entry stays, and a disposition in it still applies, until it is cleared on the privilege log.
            </div>
          )}

          {error && <div role="alert" style={{ color: 'var(--color-danger, #b42318)', fontSize: 'var(--text-sm)' }}>{error}</div>}
        </div>

        <div className="modal-footer" style={{ display: 'flex', justifyContent: 'flex-end', gap: 'var(--space-2)' }}>
          <button className="btn btn-secondary btn-sm" onClick={onClose} disabled={busy}>Cancel</button>
          <button className="btn btn-danger btn-sm" onClick={apply} disabled={!preview || busy || preview.tagged === 0}>
            {busy ? 'Removing…' : preview ? `Remove from ${docs(preview.tagged)}` : 'Remove'}
          </button>
        </div>
      </div>
    </div>
  );
}
