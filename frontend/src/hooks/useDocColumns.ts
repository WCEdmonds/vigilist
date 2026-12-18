import { useCallback, useState } from 'react';

/** Columns of the main document list. Bates is the row's identifier and
 *  always shown; the rest can be toggled. */
export const DOC_COLUMNS = [
  { key: 'bates', label: 'Bates Range', locked: true },
  { key: 'title', label: 'Title' },
  { key: 'filename', label: 'File Name', defaultHidden: true },
  { key: 'date', label: 'Date' },
  { key: 'type', label: 'Type' },
  { key: 'people', label: 'People/Orgs' },
  { key: 'pages', label: 'Pages' },
  { key: 'tags', label: 'Tags' },
  { key: 'notes', label: 'Notes' },
] as const;

export type DocColumnKey = (typeof DOC_COLUMNS)[number]['key'];

const STORAGE_KEY = 'vigilist.docColumns.hidden';

function defaultHidden(): DocColumnKey[] {
  return DOC_COLUMNS.filter(c => 'defaultHidden' in c && c.defaultHidden).map(c => c.key);
}

function loadHidden(): DocColumnKey[] {
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    if (raw === null) return defaultHidden();
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return defaultHidden();
    const known = new Set<string>(DOC_COLUMNS.map(c => c.key));
    return parsed.filter((k): k is DocColumnKey => typeof k === 'string' && known.has(k));
  } catch {
    return defaultHidden();
  }
}

/** Which document-list columns are shown; remembered per browser. */
export function useDocColumns() {
  const [hidden, setHidden] = useState<DocColumnKey[]>(loadHidden);
  const toggle = useCallback((key: DocColumnKey) => {
    setHidden(prev => {
      const next = prev.includes(key) ? prev.filter(k => k !== key) : [...prev, key];
      try { window.localStorage.setItem(STORAGE_KEY, JSON.stringify(next)); } catch { /* storage unavailable */ }
      return next;
    });
  }, []);
  const reset = useCallback(() => {
    setHidden(defaultHidden());
    try { window.localStorage.removeItem(STORAGE_KEY); } catch { /* storage unavailable */ }
  }, []);
  const show = (key: DocColumnKey) => !hidden.includes(key);
  return { show, toggle, reset };
}
