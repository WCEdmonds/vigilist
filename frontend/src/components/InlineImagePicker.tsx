import { useState } from 'react';
import type { InlineKeptImage } from '../api/client';
import AuthImage from './AuthImage';

const PAGE = 48;

/**
 * Images drawn inside their produced email that lock keeps as pages of their
 * own: bigger than a logo, shown smaller than their size, or carrying text.
 * Ticking one leaves out every copy of it at lock (its email still shows
 * it), under the same rules as the small ones. Most copies first, so a group
 * logo or a person's photo sits near the top. Thumbnails load only while
 * the list is open, a page at a time.
 */
export default function InlineImagePicker({ items, busy, onToggle, onOpenDoc }: {
  items: InlineKeptImage[];
  busy: boolean;
  onToggle: (sha256: string, chosen: boolean) => void;
  onOpenDoc: (id: string) => void;
}) {
  // Until the reviewer opens or closes it: open when something is chosen
  // (validation loads after the picker mounts, so read it on each render).
  const [toggled, setToggled] = useState<boolean | null>(null);
  const [shownCount, setShownCount] = useState(PAGE);
  if (items.length === 0) return null;
  const chosen = items.filter(i => i.chosen).length;
  const open = toggled ?? chosen > 0;
  const copies = items.reduce((n, i) => n + i.copies, 0);
  const shown = items.slice(0, shownCount);
  return (
    <details className="pb-callout pb-callout-info" open={open}
      onToggle={e => setToggled((e.currentTarget as HTMLDetailsElement).open)}>
      <summary>
        {items.length} bigger inline image{items.length === 1 ? '' : 's'} ({copies} attachment{copies === 1 ? '' : 's'}) kept as pages of their own
        {chosen > 0 ? ` · ${chosen} chosen to leave out` : ': choose any to leave out too'}
      </summary>
      {open && (
        <>
          <p className="sf-note">
            These images are drawn inside their email but also produced on their own, because they are bigger than a
            logo, shown smaller than their size, or have text. Tick an image to leave out every copy of it at lock. The
            email still shows it, as drawn there (shrunk, or cut off at the page edge if the email runs wide: open the
            email to check). The email’s Attachments: line still names it. Tick only images that add nothing on their
            own, such as a group logo or a person’s photo.
          </p>
          <ul style={{ listStyle: 'none', margin: 0, padding: 0, display: 'grid',
                       gridTemplateColumns: 'repeat(auto-fill, minmax(150px, 1fr))', gap: 'var(--space-2)' }}>
            {shown.map(i => (
              <li key={i.sha256} style={{ border: '1px solid var(--color-neutral-200)', borderRadius: 'var(--radius-sm)',
                                          padding: 'var(--space-2)', fontSize: 'var(--text-xs)',
                                          display: 'flex', flexDirection: 'column', gap: 4,
                                          background: i.chosen ? 'var(--color-neutral-100)' : undefined }}>
                <button type="button" className="pb-doc-link" title="Open this attachment"
                  style={{ padding: 0, border: 0, background: 'none', cursor: 'zoom-in' }}
                  onClick={() => onOpenDoc(i.document_id)}>
                  <AuthImage docId={i.document_id} pageNum={1} width={240} loading="lazy"
                    alt={i.file_name ?? i.control_number ?? 'inline image'}
                    style={{ width: '100%', height: 90, objectFit: 'contain' }} />
                </button>
                <label style={{ display: 'flex', alignItems: 'center', gap: 6, cursor: busy ? 'default' : 'pointer' }}>
                  <input type="checkbox" checked={i.chosen} disabled={busy}
                    onChange={e => onToggle(i.sha256, e.target.checked)} />
                  <span>Leave out · {i.copies} cop{i.copies === 1 ? 'y' : 'ies'}</span>
                </label>
                <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }} title={i.file_name ?? ''}>
                  {i.file_name ?? 'unnamed'}
                </span>
                {i.email_control_number && (
                  <span>
                    in{' '}
                    <button type="button" className="pb-doc-link" title="See how the email shows it"
                      onClick={() => onOpenDoc(i.email_id)}>
                      {i.email_control_number}
                    </button>
                  </span>
                )}
              </li>
            ))}
          </ul>
          {items.length > shownCount && (
            <button type="button" className="btn btn-ghost btn-xs" onClick={() => setShownCount(n => n + PAGE)}>
              Show {Math.min(PAGE, items.length - shownCount)} more of {items.length - shownCount}
            </button>
          )}
        </>
      )}
    </details>
  );
}
