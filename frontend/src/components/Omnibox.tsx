import { useEffect, useRef, useState, type FormEvent } from 'react';
import { createSavedSearch, deleteSavedSearch, getMetadataKeys, getSavedSearches } from '../api/client';
import { detectSearchMode, type SearchMode } from '../utils/searchMode';
import { showToast } from './Toast';
import SearchFiltersPanel from './SearchFiltersPanel';
import type { EmailScope, SavedSearch, SearchExtras } from '../types';

interface Props {
  onSearch: (query: string, metadata?: Record<string, string>, forceMode?: SearchMode, extras?: SearchExtras) => void;
  initialQuery?: string;
  onAsk?: (question: string) => void;
  /** Current production; used to suggest metadata field names in Filters. */
  productionId?: number;
}

/**
 * Header search-or-ask box. Auto-detects full-text vs semantic ("ask") mode
 * as the user types and shows it as a clickable pill so the choice is
 * visible and overridable — the override applies to the next submit only.
 */
export default function Omnibox({ onSearch, initialQuery = '', onAsk, productionId }: Props) {
  const [query, setQuery] = useState(initialQuery);
  const [modeOverride, setModeOverride] = useState<SearchMode | null>(null);
  const [savedSearches, setSavedSearches] = useState<SavedSearch[]>([]);
  const [menu, setMenu] = useState<'none' | 'saved' | 'filters'>('none');
  const [saveName, setSaveName] = useState<string | null>(null);
  const [metadataFilters, setMetadataFilters] = useState<Record<string, string>>({});
  const [emailAddress, setEmailAddress] = useState('');
  const [emailScope, setEmailScope] = useState<EmailScope>('from');
  const [dateFrom, setDateFrom] = useState('');
  const [dateTo, setDateTo] = useState('');
  const [prevInitialQuery, setPrevInitialQuery] = useState(initialQuery);
  // Metadata field names, fetched the first time Filters opens per production.
  const [metadataKeys, setMetadataKeys] = useState<{ productionId: number; keys: string[] } | null>(null);
  const rootRef = useRef<HTMLDivElement>(null);
  const filtersBtnRef = useRef<HTMLButtonElement>(null);

  if (initialQuery !== prevInitialQuery) {
    setPrevInitialQuery(initialQuery);
    setQuery(initialQuery);
    setModeOverride(null);
  }

  const loadSaved = () => { getSavedSearches().then(setSavedSearches).catch(() => {}); };
  useEffect(loadSaved, []);

  useEffect(() => {
    const handler = (e: MouseEvent) => {
      if (rootRef.current && !rootRef.current.contains(e.target as Node)) {
        setMenu('none');
        setSaveName(null);
      }
    };
    document.addEventListener('mousedown', handler);
    return () => document.removeEventListener('mousedown', handler);
  }, []);

  // Esc closes whichever menu is open. Only listens while a menu is open.
  useEffect(() => {
    if (menu === 'none') return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== 'Escape') return;
      // Hand focus back to the button that opened the filters panel so
      // keyboard users are not dropped at the top of the page.
      if (menu === 'filters') filtersBtnRef.current?.focus();
      setMenu('none');
      setSaveName(null);
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [menu]);

  const mode: SearchMode = modeOverride ?? detectSearchMode(query);
  const metadataCount = Object.keys(metadataFilters).length;
  const emailActive = emailAddress.trim().length > 0;
  const filterCount = metadataCount + (emailActive ? 1 : 0) + (dateFrom || dateTo ? 1 : 0);

  const runSearch = (metadata: Record<string, string>) => {
    const metaCount = Object.keys(metadata).length;
    const extras: SearchExtras = {};
    if (emailActive) extras.email = { address: emailAddress.trim(), scope: emailScope };
    if (dateFrom) extras.dateFrom = dateFrom;
    if (dateTo) extras.dateTo = dateTo;
    const hasExtras = !!(extras.email || extras.dateFrom || extras.dateTo);
    if (!query.trim() && !hasExtras && metaCount === 0) { setMenu('none'); return; }
    if (dateFrom && dateTo && dateFrom > dateTo) {
      showToast('The "from" date is after the "to" date', 'error');
      return;
    }
    setMenu('none');
    // Email/date filters always run full-text server-side; say so up front so
    // the results header and bulk selection agree with what the server did.
    // A filters-only search (no query text) is a full-text listing too.
    onSearch(query.trim(), metaCount > 0 ? metadata : undefined,
      hasExtras || !query.trim() ? 'fulltext' : mode, hasExtras ? extras : undefined);
    setModeOverride(null);
  };

  const submit = (e: FormEvent) => {
    e.preventDefault();
    runSearch(metadataFilters);
  };

  const toggleFilters = () => {
    if (menu === 'filters') { setMenu('none'); return; }
    setMenu('filters');
    if (productionId != null && metadataKeys?.productionId !== productionId) {
      const pid = productionId;
      getMetadataKeys(pid)
        .then(keys => setMetadataKeys({ productionId: pid, keys }))
        .catch(() => {}); // suggestions only; the field stays free-text
    }
  };

  const clearFilters = () => {
    setEmailAddress('');
    setDateFrom('');
    setDateTo('');
    setMetadataFilters({});
  };

  const handleSave = async () => {
    if (!saveName?.trim() || !query.trim()) return;
    try {
      await createSavedSearch(saveName.trim(), query.trim());
      setSaveName(null);
      loadSaved();
      showToast('Saved search created', 'success');
    } catch (e: unknown) {
      showToast(e instanceof Error ? e.message : 'Could not save search', 'error');
    }
  };

  return (
    <div className="omnibox" ref={rootRef}>
      <form onSubmit={submit} className="omnibox-row">
        <input
          type="text"
          className="omnibox-input"
          value={query}
          onChange={e => { setQuery(e.target.value); setModeOverride(null); }}
          placeholder="Search, or ask a question…"
          aria-label="Search or ask a question"
        />
        {query.trim() && (
          <button
            type="button"
            className={`omnibox-mode ${mode === 'semantic' ? 'is-ask' : ''}`}
            onClick={() => setModeOverride(mode === 'semantic' ? 'fulltext' : 'semantic')}
            title="Toggle between full-text search and asking the production"
          >
            {mode === 'semantic' ? '✦ Ask' : 'Text'}
          </button>
        )}
        {mode === 'semantic' && onAsk && query.trim() && (
          <button
            type="button"
            className="omnibox-tool omnibox-ask"
            onClick={() => { onAsk(query.trim()); setModeOverride(null); }}
            title="Send this question to the AI chat"
          >
            ✦ Ask AI
          </button>
        )}
        <button
          type="button"
          ref={filtersBtnRef}
          className={`omnibox-tool ${filterCount > 0 ? 'is-active' : ''}`}
          onClick={toggleFilters}
          aria-expanded={menu === 'filters'}
          aria-controls="omnibox-filters"
          title="Filter by date, email address or metadata"
        >
          Filters{filterCount > 0 ? ` (${filterCount})` : ''}
        </button>
        <button
          type="button"
          className="omnibox-tool"
          onClick={() => setMenu(menu === 'saved' ? 'none' : 'saved')}
          title="Saved searches"
        >
          Saved
        </button>
      </form>

      {menu === 'saved' && (
        <div className="dropdown omnibox-menu">
          {query.trim() && (
            saveName === null ? (
              <button type="button" className="dropdown-item" onClick={() => setSaveName(query)}>
                ＋ Save current search
              </button>
            ) : (
              <form
                className="omnibox-save-row"
                onSubmit={e => { e.preventDefault(); handleSave(); }}
              >
                <input
                  className="input input-sm"
                  value={saveName}
                  onChange={e => setSaveName(e.target.value)}
                  autoFocus
                  aria-label="Saved search name"
                />
                <button type="submit" className="btn btn-primary btn-xs">Save</button>
              </form>
            )
          )}
          {savedSearches.length === 0 && !query.trim() && (
            <div className="dropdown-item omnibox-empty">No saved searches yet.</div>
          )}
          {savedSearches.map(ss => (
            <div key={ss.id} className="omnibox-saved-item">
              <button
                type="button"
                className="dropdown-item"
                style={{ flex: 1 }}
                onClick={() => { setQuery(ss.query); setMenu('none'); setModeOverride(null); onSearch(ss.query); }}
              >
                <div className="omnibox-saved-text">
                  <div className="omnibox-saved-name">{ss.name}</div>
                  <div className="omnibox-saved-query">{ss.query}</div>
                </div>
              </button>
              <button
                type="button"
                className="btn btn-ghost btn-xs"
                aria-label={`Delete saved search ${ss.name}`}
                onClick={async e => {
                  e.stopPropagation();
                  try {
                    await deleteSavedSearch(ss.id);
                    loadSaved();
                    showToast('Saved search deleted', 'success');
                  } catch (err: unknown) {
                    showToast(err instanceof Error ? err.message : 'Could not delete saved search', 'error');
                  }
                }}
              >×</button>
            </div>
          ))}
        </div>
      )}

      {menu === 'filters' && (
        <SearchFiltersPanel
          id="omnibox-filters"
          emailAddress={emailAddress}
          onEmailAddressChange={setEmailAddress}
          emailScope={emailScope}
          onEmailScopeChange={setEmailScope}
          dateFrom={dateFrom}
          onDateFromChange={setDateFrom}
          dateTo={dateTo}
          onDateToChange={setDateTo}
          metadataFilters={metadataFilters}
          onMetadataFiltersChange={setMetadataFilters}
          metadataKeys={metadataKeys && metadataKeys.productionId === productionId ? metadataKeys.keys : []}
          onApply={runSearch}
          onClearAll={clearFilters}
        />
      )}
    </div>
  );
}
