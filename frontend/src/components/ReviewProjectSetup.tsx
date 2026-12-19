import { useEffect, useMemo, useRef, useState } from 'react';
import { createReviewProject, getSavedSearches, getTags } from '../api/client';
import type { ReviewCategory, ReviewProject, ReviewScopeInput, SavedSearch, Tag } from '../types';

interface Props {
  productionId: number;
  /** Documents in the production — bounds the sample-size slider. */
  docCount: number;
  onCreated: (project: ReviewProject) => void;
  onCancel: () => void;
}

type ScopeMode = 'all' | 'saved_search' | 'query';

/** A category row being edited; uid keeps React keys stable while rows move. */
interface DraftCategory extends Required<ReviewCategory> {
  uid: number;
}

const DEFAULT_CATEGORIES: ReviewCategory[] = [
  { name: 'relevant', color: 'green', description: 'Supports our case theory or relates to key issues' },
  { name: 'key_document', color: 'blue', description: 'Particularly significant, needs attorney attention' },
  { name: 'not_relevant', color: 'gray', description: 'Not useful to our case' },
  { name: 'needs_review', color: 'yellow', description: 'Ambiguous, attorney should examine manually' },
];

const COLOR_OPTIONS = ['green', 'blue', 'red', 'yellow', 'gray'];

const SWATCH_COLORS: Record<string, string> = {
  green: 'var(--color-success-600)',
  blue: 'var(--color-brand-600)',
  red: 'var(--color-danger-600)',
  yellow: 'var(--color-warning-600)',
  gray: 'var(--color-neutral-500)',
};

const CATEGORY_NAME_RE = /^[a-z][a-z0-9_]{0,19}$/;
const CATEGORY_NAME_MAX = 20;

/** What the name input keeps of a keystroke: lowercase, underscores, max 20. */
function normalizeCategoryName(raw: string): string {
  return raw.toLowerCase().replace(/\s+/g, '_').replace(/[^a-z0-9_]/g, '').slice(0, CATEGORY_NAME_MAX);
}

const LABEL_STYLE: React.CSSProperties = {
  display: 'block', fontSize: 'var(--text-xs)', fontWeight: 600, color: 'var(--color-neutral-500)',
  marginBottom: 'var(--space-1)', textTransform: 'uppercase', letterSpacing: '0.06em',
};
const HINT_STYLE: React.CSSProperties = {
  fontSize: 'var(--text-xs)', color: 'var(--color-neutral-400)', marginTop: 'var(--space-1)',
};
const OPTION_STYLE: React.CSSProperties = {
  display: 'flex', alignItems: 'center', gap: 'var(--space-2)', fontSize: 'var(--text-sm)', cursor: 'pointer',
};
// Width of the colour swatches, so the tag picker lines up under the name input.
const SWATCH_COLUMN = COLOR_OPTIONS.length * 18 + (COLOR_OPTIONS.length - 1) * 4;

const tagLabel = (t: Tag) => `${t.category}: ${t.name}`;

export default function ReviewProjectSetup({ productionId, docCount, onCreated, onCancel }: Props) {
  const sampleMin = Math.min(10, Math.max(1, docCount));
  const sampleMax = Math.max(docCount, sampleMin);
  const nextUid = useRef(DEFAULT_CATEGORIES.length);
  const [name, setName] = useState('');
  const [prompt, setPrompt] = useState('');
  const [sampleSize, setSampleSize] = useState(() => Math.min(50, sampleMax));
  const [categories, setCategories] = useState<DraftCategory[]>(
    () => DEFAULT_CATEGORIES.map((c, i) => ({ ...c, tag_ids: [], uid: i })),
  );
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');

  // Documents to review
  const [scopeMode, setScopeMode] = useState<ScopeMode>('all');
  const [savedSearches, setSavedSearches] = useState<SavedSearch[] | null>(null);
  const [savedSearchId, setSavedSearchId] = useState<number | null>(null);
  const [scopeQuery, setScopeQuery] = useState('');
  const [includeFamily, setIncludeFamily] = useState(false);

  // The matter's tags, for "Tags on accept".
  const [tags, setTags] = useState<Tag[]>([]);

  // Loaded once when the modal opens.
  useEffect(() => {
    getSavedSearches().then(setSavedSearches).catch(() => setSavedSearches([]));
    getTags(productionId).then(setTags).catch(() => {});
  }, [productionId]);

  const sortedTags = useMemo(
    () => [...tags].sort((a, b) => a.category.localeCompare(b.category) || a.name.localeCompare(b.name)),
    [tags],
  );
  const tagsById = useMemo(() => new Map(tags.map(t => [t.id, t])), [tags]);

  const updateCategory = (i: number, patch: Partial<DraftCategory>) => {
    setCategories(prev => prev.map((c, j) => (j === i ? { ...c, ...patch } : c)));
  };

  const moveCategory = (i: number, delta: -1 | 1) => {
    setCategories(prev => {
      const j = i + delta;
      if (j < 0 || j >= prev.length) return prev;
      const next = [...prev];
      [next[i], next[j]] = [next[j], next[i]];
      return next;
    });
  };

  const toggleCategoryTag = (i: number, tagId: number) => {
    setCategories(prev => prev.map((c, j) => {
      if (j !== i) return c;
      const has = c.tag_ids.includes(tagId);
      return { ...c, tag_ids: has ? c.tag_ids.filter(id => id !== tagId) : [...c.tag_ids, tagId] };
    }));
  };

  const named = categories.filter(c => c.name.trim());
  const badNames = named.filter(c => !CATEGORY_NAME_RE.test(c.name)).map(c => c.name);
  const duplicateNames = named
    .map(c => c.name)
    .filter((n, i, all) => all.indexOf(n) !== i);
  const categoryError = badNames.length > 0
    ? `Invalid category name${badNames.length > 1 ? 's' : ''}: ${badNames.join(', ')}. Start with a letter; use only lowercase letters, digits and underscores.`
    : duplicateNames.length > 0
      ? `Each category needs its own name (${[...new Set(duplicateNames)].join(', ')} is used twice).`
      : named.length < 2
        ? 'Name at least two categories.'
        : '';

  const scopeError = scopeMode === 'saved_search' && savedSearchId == null
    ? 'Choose a saved search.'
    : scopeMode === 'query' && !scopeQuery.trim()
      ? 'Enter a search query.'
      : '';

  const isScoped = scopeMode !== 'all';
  const canCreate = !!name.trim() && !!prompt.trim() && !categoryError && !scopeError && !loading;

  const handleCreate = async () => {
    if (!canCreate) return;
    setLoading(true);
    setError('');
    let scope: ReviewScopeInput | undefined;
    if (scopeMode === 'saved_search' && savedSearchId != null) {
      scope = { saved_search_id: savedSearchId, include_family: includeFamily };
    } else if (scopeMode === 'query') {
      scope = { query: scopeQuery.trim(), include_family: includeFamily };
    }
    try {
      const project = await createReviewProject(productionId, {
        name: name.trim(),
        prompt_text: prompt.trim(),
        sample_size: sampleSize,
        categories: named.map(({ name: catName, color, description, tag_ids }) => ({
          name: catName,
          color,
          description,
          ...(tag_ids.length > 0 ? { tag_ids } : {}),
        })),
        ...(scope ? { scope } : {}),
      });
      onCreated(project);
    } catch (e: unknown) {
      setError(e instanceof Error ? e.message : 'Failed to create project');
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="modal-overlay" onClick={onCancel}>
      <div className="modal-panel" style={{ width: 640, maxWidth: '95vw' }} onClick={e => e.stopPropagation()}>
        <div className="modal-header">
          <h3 style={{ margin: 0, fontFamily: 'var(--font-serif)', fontSize: 'var(--text-lg)' }}>
            New AI Review Project
          </h3>
          <button className="btn btn-ghost btn-sm" onClick={onCancel}>Close</button>
        </div>

        <div style={{ padding: 'var(--space-4)', display: 'flex', flexDirection: 'column', gap: 'var(--space-4)', overflowY: 'auto', minHeight: 0 }}>
          <div>
            <label htmlFor="review-project-name" style={LABEL_STYLE}>
              Project Name
            </label>
            <input id="review-project-name" className="input" value={name} onChange={e => setName(e.target.value)}
              placeholder="e.g., Responsiveness Review" />
          </div>

          <div>
            <label htmlFor="review-project-criteria" style={LABEL_STYLE}>
              Review Criteria
            </label>
            <textarea
              id="review-project-criteria"
              className="input"
              value={prompt}
              onChange={e => setPrompt(e.target.value)}
              placeholder="Describe what makes a document responsive. Be specific about parties, topics, date ranges, and document types..."
              rows={8}
              style={{ resize: 'vertical', fontFamily: 'inherit' }}
            />
            <div style={HINT_STYLE}>
              The AI will use these criteria to classify each document into the categories below.
            </div>
          </div>

          <div>
            <label style={LABEL_STYLE}>
              Categories
            </label>
            <div style={{ display: 'flex', flexDirection: 'column', gap: 'var(--space-3)' }}>
              {categories.map((cat, i) => {
                const nameInvalid = !!cat.name && !CATEGORY_NAME_RE.test(cat.name);
                const chosen = cat.tag_ids.map(id => tagsById.get(id)).filter((t): t is Tag => !!t);
                return (
                  <div key={cat.uid} style={{ display: 'flex', flexDirection: 'column', gap: 'var(--space-1)' }}>
                    <div style={{ display: 'flex', gap: 'var(--space-2)', alignItems: 'center' }}>
                      <div role="radiogroup" aria-label="Category color" style={{ display: 'flex', gap: 4, flexShrink: 0 }}>
                        {COLOR_OPTIONS.map(c => (
                          <button
                            key={c}
                            type="button"
                            role="radio"
                            aria-checked={cat.color === c}
                            aria-label={c}
                            title={c}
                            onClick={() => updateCategory(i, { color: c })}
                            style={{
                              width: 18, height: 18, borderRadius: '50%', cursor: 'pointer', padding: 0,
                              background: SWATCH_COLORS[c],
                              border: cat.color === c ? '2px solid var(--color-ink)' : '2px solid transparent',
                              boxShadow: cat.color === c ? '0 0 0 2px var(--color-card), 0 0 0 3px var(--color-ink)' : 'none',
                            }}
                          />
                        ))}
                      </div>
                      <input className="input" value={cat.name} placeholder="category_name" style={{
                        width: 150,
                        ...(nameInvalid ? { borderColor: 'var(--color-danger-500)' } : {}),
                      }}
                        maxLength={CATEGORY_NAME_MAX}
                        aria-label="Category name"
                        aria-invalid={nameInvalid}
                        onChange={e => updateCategory(i, { name: normalizeCategoryName(e.target.value) })} />
                      <input className="input" value={cat.description} placeholder="Description" style={{ flex: 1 }}
                        aria-label="Category description"
                        onChange={e => updateCategory(i, { description: e.target.value })} />
                      <div style={{ display: 'flex', flexShrink: 0 }}>
                        <button type="button" className="btn btn-ghost btn-xs" style={{ padding: '0 4px' }}
                          aria-label="Move category up" title="Move up (higher precedence)"
                          onClick={() => moveCategory(i, -1)} disabled={i === 0}>
                          ↑
                        </button>
                        <button type="button" className="btn btn-ghost btn-xs" style={{ padding: '0 4px' }}
                          aria-label="Move category down" title="Move down (lower precedence)"
                          onClick={() => moveCategory(i, 1)} disabled={i === categories.length - 1}>
                          ↓
                        </button>
                        <button type="button" className="btn btn-ghost btn-xs" style={{ color: 'var(--color-danger-500)', padding: '0 4px' }}
                          aria-label="Remove category" title="Remove"
                          onClick={() => setCategories(categories.filter((_, j) => j !== i))}
                          disabled={categories.length <= 2}>
                          x
                        </button>
                      </div>
                    </div>
                    <details style={{ marginLeft: `calc(${SWATCH_COLUMN}px + var(--space-2))`, fontSize: 'var(--text-xs)' }}>
                      <summary style={{ cursor: 'pointer', color: 'var(--color-neutral-500)' }}>
                        Tags on accept:{' '}
                        {chosen.length > 0
                          ? <span style={{ color: 'var(--color-ink)' }}>{chosen.map(tagLabel).join(', ')}</span>
                          : <span style={{ color: 'var(--color-neutral-400)' }}>none</span>}
                      </summary>
                      <div role="group" aria-label={`Tags applied when a ${cat.name || 'category'} decision is accepted`} style={{
                        marginTop: 'var(--space-1)', maxHeight: 160, overflowY: 'auto',
                        padding: 'var(--space-2)', border: '1px solid var(--color-neutral-200)', borderRadius: 'var(--radius-md)',
                        display: 'flex', flexDirection: 'column', gap: 2,
                      }}>
                        {sortedTags.length === 0 ? (
                          <span style={{ color: 'var(--color-neutral-400)' }}>This matter has no tags yet.</span>
                        ) : sortedTags.map(t => (
                          <label key={t.id} style={{ ...OPTION_STYLE, fontSize: 'var(--text-xs)' }}>
                            <input type="checkbox" checked={cat.tag_ids.includes(t.id)}
                              onChange={() => toggleCategoryTag(i, t.id)}
                              style={{ accentColor: 'var(--color-ink)' }} />
                            {tagLabel(t)}
                          </label>
                        ))}
                      </div>
                    </details>
                  </div>
                );
              })}
              <button type="button" className="btn btn-ghost btn-sm" style={{ alignSelf: 'flex-start' }}
                onClick={() => {
                  const uid = nextUid.current++;
                  setCategories([...categories, { name: '', color: 'gray', description: '', tag_ids: [], uid }]);
                }}>
                + Add category
              </button>
            </div>
            <div style={HINT_STYLE}>
              Names are identifiers: start with a letter, then lowercase letters, digits or underscores (up to {CATEGORY_NAME_MAX} characters).
              Order is precedence — when more than one category applies, the AI picks the one listed first; use ↑ ↓ to reorder.
              Tags on accept are applied to a document when you accept its AI decision in that category (optional).
            </div>
            {categoryError && (
              <div role="alert" style={{ ...HINT_STYLE, color: 'var(--color-danger-600)' }}>{categoryError}</div>
            )}
          </div>

          <div>
            <label style={LABEL_STYLE}>
              Documents to review
            </label>
            <div role="group" aria-label="Documents to review" style={{ display: 'flex', flexDirection: 'column', gap: 'var(--space-2)' }}>
              <label style={OPTION_STYLE}>
                <input type="radio" name="review-scope" checked={scopeMode === 'all'}
                  onChange={() => setScopeMode('all')} style={{ accentColor: 'var(--color-ink)' }} />
                Whole matter
                <span style={{ color: 'var(--color-neutral-400)', fontSize: 'var(--text-xs)' }}>({docCount.toLocaleString()} documents)</span>
              </label>

              <label style={OPTION_STYLE}>
                <input type="radio" name="review-scope" checked={scopeMode === 'saved_search'}
                  onChange={() => setScopeMode('saved_search')} style={{ accentColor: 'var(--color-ink)' }} />
                A saved search
              </label>
              {scopeMode === 'saved_search' && (
                <div style={{ marginLeft: 'var(--space-6)' }}>
                  {savedSearches == null ? (
                    <span style={{ fontSize: 'var(--text-xs)', color: 'var(--color-neutral-400)' }}>Loading saved searches…</span>
                  ) : savedSearches.length === 0 ? (
                    <span style={{ fontSize: 'var(--text-xs)', color: 'var(--color-neutral-400)' }}>
                      No saved searches yet. Save one from the search bar, or use a search query instead.
                    </span>
                  ) : (
                    <select className="input" aria-label="Saved search" value={savedSearchId ?? ''}
                      onChange={e => setSavedSearchId(e.target.value ? Number(e.target.value) : null)}>
                      <option value="">Choose a saved search…</option>
                      {savedSearches.map(s => (
                        <option key={s.id} value={s.id} title={s.query}>{s.name}</option>
                      ))}
                    </select>
                  )}
                </div>
              )}

              <label style={OPTION_STYLE}>
                <input type="radio" name="review-scope" checked={scopeMode === 'query'}
                  onChange={() => setScopeMode('query')} style={{ accentColor: 'var(--color-ink)' }} />
                A search query
              </label>
              {scopeMode === 'query' && (
                <div style={{ marginLeft: 'var(--space-6)' }}>
                  <input className="input" aria-label="Search query" value={scopeQuery}
                    onChange={e => setScopeQuery(e.target.value)}
                    placeholder='e.g., "supply agreement" AND invoice' />
                </div>
              )}

              {isScoped && (
                <label style={{ ...OPTION_STYLE, marginLeft: 'var(--space-6)', fontSize: 'var(--text-xs)' }}>
                  <input type="checkbox" checked={includeFamily} onChange={e => setIncludeFamily(e.target.checked)}
                    style={{ accentColor: 'var(--color-ink)' }} />
                  Also review family members of matching documents
                </label>
              )}
            </div>
            <div style={HINT_STYLE}>
              {isScoped
                ? 'The matching documents are fixed when the project is created; documents added later are not included.'
                : 'The AI reviews every document in the matter.'}
            </div>
          </div>

          <div>
            <label htmlFor="sample-size" style={LABEL_STYLE}>
              Sample Size
            </label>
            <div style={{ display: 'flex', alignItems: 'center', gap: 'var(--space-3)' }}>
              <input
                id="sample-size"
                type="range"
                min={sampleMin}
                max={sampleMax}
                value={sampleSize}
                onChange={e => setSampleSize(Number(e.target.value))}
                style={{ flex: 1, accentColor: 'var(--color-ink)' }}
              />
              <span style={{ fontSize: 'var(--text-sm)', fontVariantNumeric: 'tabular-nums', whiteSpace: 'nowrap' }}>
                <strong>{sampleSize}</strong>
                <span style={{ color: 'var(--color-neutral-500)' }}>
                  {isScoped ? ' documents' : ` of ${docCount} documents`}
                </span>
              </span>
            </div>
            <div style={HINT_STYLE}>
              The AI classifies this many documents first so you can vet its judgment before running the full set.
              {isScoped && ' The sample is drawn from the documents chosen above; how many match is known once the project is created.'}
            </div>
          </div>

          {error && (
            <div style={{ padding: 'var(--space-2) var(--space-3)', fontSize: 'var(--text-sm)', color: 'var(--color-danger-700)', background: 'var(--color-danger-50)', border: '1px solid var(--color-danger-100)', borderRadius: 'var(--radius-md)' }}>
              {error}
            </div>
          )}

          <button className="btn btn-primary" onClick={handleCreate}
            disabled={!canCreate} title={scopeError || categoryError || undefined} style={{ width: '100%' }}>
            {loading ? 'Creating...' : 'Create Project & Run Sample'}
          </button>
        </div>
      </div>
    </div>
  );
}
