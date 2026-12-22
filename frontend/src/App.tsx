import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { browserTimeZone, bulkTag, createTag, deleteFolder, designateSources, exportDocsCsv, exportSearchCsv, fetchBulkZip, getEntitiesSummary, getMyBatches, getSourceParties, getTags, getTagsForDocuments, listDocuments, listFolders, listProductions, removeFromFolder, searchDocuments } from './api/client';
import { entityDisplayName } from './utils/entityDisplay';
import DocumentViewer from './components/DocumentViewer';
import AuthImage from './components/AuthImage';
import AttachmentBadge from './components/AttachmentBadge';
import AuthPage from './components/AuthPage';
import ConnectClaude from './components/ConnectClaude';
import EditableTitle from './components/EditableTitle';
import EntitiesView from './components/EntitiesView';
import AiActivityIndicator from './components/AiActivityIndicator';
import EntityGraphView from './components/EntityGraphView';
import EntityTimelineView from './components/EntityTimelineView';
import IngestWizard from './components/IngestWizard';
import ProductionSetsPanel from './components/ProductionSetsPanel';
import DefensibilityPanel from './components/DefensibilityPanel';
import AuditLog from './components/AuditLog';
import PrivilegeLog from './components/PrivilegeLog';
import ManageAccess from './components/ManageAccess';
import ProductionSettings from './components/ProductionSettings';
import ReviewWorkspace from './components/ReviewWorkspace';
import BatchReview from './components/BatchReview';
import Dashboard from './components/Dashboard';
import AppHeader from './components/AppHeader';
import SearchResults from './components/SearchResults';
import ProductionBrief from './components/ProductionBrief';
import { ToastContainer, showToast } from './components/Toast';
import WelcomePage from './components/WelcomePage';
import ProductionPicker from './components/ProductionPicker';
import OnboardingGuide from './components/OnboardingGuide';
import ContextRail from './components/ContextRail';
import BulkTagDialog, { type BulkTarget } from './components/BulkTagDialog';
import BulkUntagDialog from './components/BulkUntagDialog';
import FolderDialog from './components/FolderDialog';
import { AuthProvider, useAuth } from './hooks/useAuth';
import { getInitialUrlState, useSyncUrl } from './hooks/useUrlState';
import { useOnboarding } from './hooks/useOnboarding';
import { useChat } from './hooks/useChat';
import { useDocColumns } from './hooks/useDocColumns';
import ColumnPicker from './components/ColumnPicker';
import { SLIDES } from './onboarding/slides';
import { detectSearchMode, type SearchMode } from './utils/searchMode';
import type { BatesCandidate, ChipEntity, DocNavContext, DocumentSummary, FolderInfo, ProductionInfo, ReviewBatch, SearchExtras, SearchResult, SearchSort, Tag } from './types';

const COLOR_MAP: Record<string, string> = {
  green: 'badge-green', red: 'badge-red', yellow: 'badge-yellow',
  purple: 'badge-purple', gray: 'badge-gray', blue: 'badge-blue',
};

type ViewMode = 'list' | 'grid';

interface HomeProps {
  production: ProductionInfo;
  productions: ProductionInfo[];
  onSelectProduction: (p: ProductionInfo) => void;
  onSwitchProduction: () => void;
  onIngestComplete: () => void;
  onOpenGuide: () => void;
}

function Home({ production, productions, onSelectProduction, onSwitchProduction, onIngestComplete, onOpenGuide }: HomeProps) {
  const initialUrl = useMemo(() => getInitialUrlState(), []);
  const [viewDocId, setViewDocId] = useState<string | null>(initialUrl.doc ?? null);
  // A list the viewer was opened to step through (a production set, in
  // production order): it lasts while the viewer is open.
  const [reviewContext, setReviewContext] = useState<DocNavContext | null>(null);
  // The production set open in the builder: kept here, so coming back from
  // a document opened from it returns to it.
  const [openSetId, setOpenSetId] = useState<number | 'new' | null>(null);
  // However the viewer closes, the list it stepped through goes with it.
  if (viewDocId === null && reviewContext !== null) setReviewContext(null);
  const [searchQuery, setSearchQuery] = useState(initialUrl.q ?? '');
  const [searchResults, setSearchResults] = useState<SearchResult[]>([]);
  const [searchTotal, setSearchTotal] = useState(0);
  // A query shaped like a document number resolves to jump targets, offered
  // above the results rather than navigated to. The same string is often a
  // legitimate full-text query too, so the jump stays the user's choice — and
  // a bare number can legitimately match several documents across prefixes,
  // so this is a list rather than one hit.
  const [batesHits, setBatesHits] = useState<BatesCandidate[]>([]);
  const [documents, setDocuments] = useState<DocumentSummary[]>([]);
  const [docTotal, setDocTotal] = useState(0);
  const [docPage, setDocPage] = useState(1);
  const [loading, setLoading] = useState(false);
  const [hasSearched, setHasSearched] = useState(!!initialUrl.q);
  const [lastSearchMode, setLastSearchMode] = useState<SearchMode>('fulltext');
  const [selectedIds, setSelectedIds] = useState<Set<string>>(new Set());
  // "Select all N matching": the selection becomes the search (or the browse
  // list's filters) itself, so a bulk action reaches every hit, not just the
  // page on screen. Holds the selection scope it was chosen under (see
  // selectionScope below): once the view's filters change, it lapses on its
  // own rather than acting on a set the reviewer no longer sees.
  const [allMatchingScope, setAllMatchingScope] = useState<string | null>(null);
  const [showBulkDialog, setShowBulkDialog] = useState(false);
  const [showBulkUntagDialog, setShowBulkUntagDialog] = useState(false);
  const [allTags, setAllTags] = useState<Tag[]>([]);
  const [showBulkTagPicker, setShowBulkTagPicker] = useState(false);
  const [viewMode, setViewMode] = useState<ViewMode>('list');
  const docCols = useDocColumns();
  const [filterTagId, setFilterTagId] = useState<number | null>(null);
  const [filterFileType, setFilterFileType] = useState<string>('');
  const [sortBy, setSortBy] = useState<string>('bates');
  const [filterSourceParty, setFilterSourceParty] = useState<string>('');
  // Folders: named subsets of the matter (e.g. one time period).
  const [folders, setFolders] = useState<FolderInfo[]>([]);
  const [filterFolderId, setFilterFolderId] = useState<number | null>(null);
  // "View all N documents" from an entity panel: every document mentioning
  // one person/org. Like the folder filter it narrows the browse list, search,
  // select-all-matching bulk actions and the CSV exports alike.
  // total = the entity's distinct document count (N) when the filter was set.
  const [filterEntity, setFilterEntity] = useState<{ id: string; name: string; total: number } | null>(null);
  // The entity filter each result set was actually computed with, as echoed by
  // the server. Select-all-matching and filtered export under the chip are
  // enabled only when this matches: a server that doesn't know the filter
  // (mid-deploy) would otherwise silently act on the whole matter.
  const [listEntityEcho, setListEntityEcho] = useState<string | null>(null);
  const [searchEntityEcho, setSearchEntityEcho] = useState<string | null>(null);
  const [searchTagEcho, setSearchTagEcho] = useState<number | null>(null);
  // "Similar documents" results are AI-ranked, not entity-filtered.
  const [similarMode, setSimilarMode] = useState(false);
  const [showFolderDialog, setShowFolderDialog] = useState(false);
  const [sourceParties, setSourceParties] = useState<string[]>([]);
  const [undesignatedCount, setUndesignatedCount] = useState(0);
  const [workMode, setWorkModeState] = useState<'all' | 'incoming' | 'outgoing'>(
    () => (localStorage.getItem(`vigilist:mode:${production.id}`) as 'all' | 'incoming' | 'outgoing') || 'all',
  );
  const setWorkMode = (m: 'all' | 'incoming' | 'outgoing') => {
    setWorkModeState(m);
    localStorage.setItem(`vigilist:mode:${production.id}`, m);
  };
  const sourceTypeParam = workMode === 'incoming' ? 'received' : workMode === 'outgoing' ? 'collection' : undefined;

  const [showManageAccess, setShowManageAccess] = useState(false);
  const [showSettings, setShowSettings] = useState(false);
  const [showAuditLog, setShowAuditLog] = useState(false);
  const [showPrivilegeLog, setShowPrivilegeLog] = useState(false);
  const [showIngestWizard, setShowIngestWizard] = useState(false);
  const [resumeIngestJobId, setResumeIngestJobId] = useState<string | undefined>(undefined);
  const [showDashboard, setShowDashboard] = useState(false);
  const [activeBatchId, setActiveBatchId] = useState<number | null>(
    initialUrl.batch ? Number(initialUrl.batch) : null,
  );
  const [myBatches, setMyBatches] = useState<ReviewBatch[]>([]);
  const [showReview, setShowReview] = useState(initialUrl.view === 'review' || initialUrl.view === 'ai');
  const [showEntities, setShowEntities] = useState(initialUrl.view === 'entities');
  const [showTimeline, setShowTimeline] = useState(initialUrl.view === 'timeline');
  const [showGraph, setShowGraph] = useState(initialUrl.view === 'graph');
  const [entityPanelId, setEntityPanelId] = useState<string | null>(initialUrl.entity ?? null);

  // Ambient entity chips shown on doc-list/search rows — a cache keyed by
  // document id, populated one batch call per newly-seen page of rows.
  const [entityChips, setEntityChips] = useState<Record<string, ChipEntity[]>>({});
  // Ids already requested (or in flight), so a re-render with the same page
  // doesn't refire the batch call. Not state — it never drives a render.
  const chipsFetched = useRef<Set<string>>(new Set());

  // Deep-link into an entity's profile panel from anywhere (chip clicks,
  // timeline participants, graph nodes, etc.) — closes other full-screen
  // views/the doc viewer and opens the Entities workspace with the panel seeded.
  const navigateToEntity = (id: string) => {
    setShowReview(false);
    setViewDocId(null);
    setEntityPanelId(id);
    setShowEntities(true);
  };

  // AI chat, docked in the context rail (session-only conversation). The
  // production id lets doc-less questions be grounded in the production
  // ("ask the production") via server-side retrieval.
  const chat = useChat(production.id);
  const [railCollapsed, setRailCollapsed] = useState(() => {
    try {
      // Below 1025px the rail is an overlay drawer — starting it open would
      // hide the whole page, so the stored desktop preference doesn't apply.
      if (window.innerWidth < 1025) return true;
      const stored = window.localStorage.getItem('vigilist.rail.collapsed');
      if (stored !== null) return stored === '1';
      return false;
    } catch { return false; }
  });
  const toggleRail = useCallback(() => {
    setRailCollapsed(prev => {
      const next = !prev;
      try { window.localStorage.setItem('vigilist.rail.collapsed', next ? '1' : '0'); } catch { /* storage unavailable */ }
      return next;
    });
  }, []);
  const [askFocusToken, setAskFocusToken] = useState(0);
  const focusChat = useCallback(() => {
    setRailCollapsed(prev => {
      if (prev) {
        try { window.localStorage.setItem('vigilist.rail.collapsed', '0'); } catch { /* storage unavailable */ }
      }
      return false;
    });
    setAskFocusToken(t => t + 1);
  }, []);

  const handleAsk = useCallback((question: string) => {
    focusChat();
    chat.send(question);
  }, [chat, focusChat]);

  // Mirror the key bits of state back into the URL so a refresh lands
  // the user on the same page (doc viewer, batch review, search, etc.).
  useSyncUrl({
    prod: String(production.id),
    doc: viewDocId ?? undefined,
    q: hasSearched ? searchQuery || undefined : undefined,
    batch: activeBatchId ? String(activeBatchId) : undefined,
    view: showReview ? 'review' : showEntities ? 'entities' : showTimeline ? 'timeline' : showGraph ? 'graph' : undefined,
    entity: (showEntities || showTimeline || showGraph) && entityPanelId ? entityPanelId : undefined,
  });

  // If a search query was in the URL on mount, run the search once.
  useEffect(() => {
    if (initialUrl.q && !searchResults.length) {
      handleSearch(initialUrl.q);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const [perPage, setPerPage] = useState(50);

  useEffect(() => {
    loadDocuments();
    getTags(production.id).then(setAllTags).catch(e => console.warn('getTags failed:', e));
    getMyBatches(production.id).then(setMyBatches).catch(e => console.warn('getMyBatches failed:', e));
    getSourceParties(production.id).then(r => { setSourceParties(r.source_parties); setUndesignatedCount(r.undesignated); }).catch(e => console.warn('getSourceParties failed:', e));
    listFolders(production.id).then(setFolders).catch(e => console.warn('listFolders failed:', e));
  }, [production.id, perPage, filterTagId, filterFileType, sortBy, filterSourceParty, workMode, filterFolderId, filterEntity?.id]);

  const loadDocuments = async (page = 1) => {
    setLoading(true);
    try {
      const res = await listDocuments(page, perPage, production.id, filterTagId ?? undefined, filterFileType || undefined, sortBy, undefined, undefined, filterSourceParty || undefined, sourceTypeParam, filterFolderId ?? undefined, filterEntity?.id);
      setDocuments(res.documents);
      setDocTotal(res.total);
      setListEntityEcho(res.entity_id ?? null);
      setDocPage(page);
    } catch (e) {
      showToast(`Could not load documents: ${e instanceof Error ? e.message : 'unknown error'}`, 'error');
    } finally {
      setLoading(false);
    }
  };

  const [lastMetadata, setLastMetadata] = useState<Record<string, string> | undefined>(undefined);
  const [lastExtras, setLastExtras] = useState<SearchExtras | undefined>(undefined);
  const [searchSort, setSearchSort] = useState<SearchSort>('relevance');
  const hasExtras = (x?: SearchExtras) => !!(x && (x.email || x.dateFrom || x.dateTo));

  // "Find similar" swaps in an AI-ranked list that no query can reproduce:
  // drop any selection (especially "all matching", which would otherwise
  // re-resolve the label text as a full-text search) and the old filters.
  const showSimilarResults = (label: string, results: SearchResult[]) => {
    setSimilarMode(true);
    setSearchEntityEcho(null);
    setSearchTagEcho(null);
    setSelectedIds(new Set());
    setAllMatchingScope(null);
    setLastExtras(undefined);
    setLastMetadata(undefined);
    setLastSearchMode('semantic');
    setSearchQuery(label);
    setHasSearched(true);
    setSearchResults(results);
    setSearchTotal(results.length);
  };

  const handleSearch = async (query: string, metadata?: Record<string, string>, forceMode?: SearchMode, extras?: SearchExtras) => {
    const trimmed = query.trim();

    setLoading(true);
    setSearchQuery(query);
    setHasSearched(true);
    setSimilarMode(false);
    setSelectedIds(new Set());
    setAllMatchingScope(null);
    setLastMetadata(metadata);
    setLastExtras(extras);
    setBatesHits([]);

    // Resolve a document-number-shaped query alongside the search rather than
    // ahead of it: bare digits ("000123") or digits behind a Bates prefix
    // ("SCHLEGEL 000068", "BOE Docs 1234"). The server matches the trailing
    // number too, so typing the digits alone finds "SCHLEGELPROD 000009" —
    // every document in a matter shares its prefix, so typing it is noise.
    // Deliberately not awaited: the search runs at full speed and the offer
    // appears above the results whenever the lookup lands.
    if (!metadata && !hasExtras(extras) && /^(?:[A-Za-z][A-Za-z\s\-_.]{0,30})?\d{1,}$/.test(trimmed)) {
      import('./api/client')
        .then(({ getBatesCandidates }) => getBatesCandidates(trimmed, production.id))
        .then(r => setBatesHits(r.candidates))
        .catch(e => console.warn('Document-number lookup failed:', e));
    }

    const mode = hasExtras(extras) ? 'fulltext' : (forceMode ?? detectSearchMode(query));
    setLastSearchMode(mode);

    try {
      const res = await searchDocuments(
        query, 1, perPage, searchSort, production.id,
        metadata, mode, filterFileType || undefined,
        filterSourceParty || undefined, sourceTypeParam, extras, filterFolderId ?? undefined,
        filterEntity?.id, filterTagId ?? undefined,
      );
      setSearchResults(res.results);
      setSearchTotal(res.total);
      setSearchEntityEcho(res.entity_id ?? null);
      setSearchTagEcho(res.tag_id ?? null);
    } catch (e) {
      showToast(`Search failed: ${e instanceof Error ? e.message : 'unknown error'}`, 'error');
    } finally {
      setLoading(false);
    }
  };

  // Re-run the active search whenever the file-type filter changes.
  useEffect(() => {
    if (hasSearched) handleSearch(searchQuery, lastMetadata, lastSearchMode, lastExtras);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [filterFileType, filterSourceParty, workMode, searchSort, filterFolderId, filterEntity?.id, filterTagId]);

  // Back from the viewer: tagging there (a whole family by default) may have
  // changed any row on screen, so refresh the chips of the visible page.
  const lastViewDocId = useRef(viewDocId);
  useEffect(() => {
    const wasViewing = lastViewDocId.current !== null;
    lastViewDocId.current = viewDocId;
    if (!wasViewing || viewDocId !== null) return;
    // Filtered by tag, a retag can take rows out of (or into) the set: re-run
    // the search so the rows and the count match what select-all would act on.
    if (hasSearched && !similarMode && filterTagId !== null) {
      handleSearch(searchQuery, lastMetadata, lastSearchMode, lastExtras);
      return;
    }
    const ids = hasSearched ? searchResults.map(r => r.id) : documents.map(d => d.id);
    if (ids.length === 0) return;
    getTagsForDocuments(ids)
      .then(({ tags }) => {
        const fresh = <T extends { id: string; tags: Tag[] }>(rows: T[]) =>
          rows.map(r => (r.id in tags ? { ...r, tags: tags[r.id] } : r));
        if (hasSearched) setSearchResults(fresh);
        else setDocuments(fresh);
      })
      .catch(e => console.warn('Refreshing tags failed:', e));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [viewDocId]);

  // Ambient entity chips: batch-fetch summaries for whichever page of rows
  // is currently on screen (doc list or search results), one call per newly
  // seen id set. Mirrors ProductionBrief's expand-effect ref-guard pattern.
  useEffect(() => {
    const rowIds = hasSearched ? searchResults.map(r => r.id) : documents.map(d => d.id);
    const toFetch = rowIds.filter(id => !chipsFetched.current.has(id));
    if (toFetch.length === 0) return;
    toFetch.forEach(id => chipsFetched.current.add(id));

    // Chunk into batches of ≤100 to respect backend cap.
    const BATCH_SIZE = 100;
    const chunks = [];
    for (let i = 0; i < toFetch.length; i += BATCH_SIZE) {
      chunks.push(toFetch.slice(i, i + BATCH_SIZE));
    }

    // Fire one request per chunk; on failure, unmark ids for retry-on-next-render.
    chunks.forEach(chunk => {
      getEntitiesSummary(chunk)
        .then(r => setEntityChips(prev => ({ ...prev, ...r.summaries })))
        .catch(e => {
          console.warn('getEntitiesSummary chunk failed:', e);
          chunk.forEach(id => chipsFetched.current.delete(id));
        });
    });
  }, [hasSearched, documents, searchResults]);

  const handleDesignateAll = async (sourceType: 'collection' | 'received') => {
    try {
      const r = await designateSources(production.id, sourceType);
      showToast(`Marked ${r.updated} document${r.updated === 1 ? '' : 's'} as ${sourceType === 'received' ? 'received' : 'our collection'}`, 'success');
      getSourceParties(production.id).then(x => { setSourceParties(x.source_parties); setUndesignatedCount(x.undesignated); }).catch(() => {});
      if (hasSearched) handleSearch(searchQuery, lastMetadata, lastSearchMode, lastExtras);
      else loadDocuments(docPage);
    } catch (e) {
      showToast(`Could not designate: ${e instanceof Error ? e.message : 'unknown error'}`, 'error');
    }
  };

  const clearSearch = () => {
    setHasSearched(false);
    setSearchQuery('');
    setSearchResults([]);
    setBatesHits([]);
    setSelectedIds(new Set());
    setAllMatchingScope(null);
    setLastExtras(undefined);
    loadDocuments();
  };

  const toggleSelect = useCallback((id: string) => {
    setAllMatchingScope(null);
    setSelectedIds(prev => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }, []);

  const [newTagName, setNewTagName] = useState('');
  const [bulkDownloading, setBulkDownloading] = useState(false);
  const [bulkTagging, setBulkTagging] = useState(false);

  const handleBulkTag = async (tagId: number) => {
    if (selectedIds.size === 0 || bulkTagging) return;
    setBulkTagging(true);
    try {
      await bulkTag(Array.from(selectedIds), [tagId]);
      setSelectedIds(new Set());
      setShowBulkTagPicker(false);
      showToast(`Tagged ${selectedIds.size} document${selectedIds.size === 1 ? '' : 's'}`, 'success');
      if (hasSearched) handleSearch(searchQuery, lastMetadata, lastSearchMode, lastExtras);
      else loadDocuments(docPage);
    } catch (e) {
      showToast(`Could not apply tag: ${e instanceof Error ? e.message : 'unknown error'}`, 'error');
    } finally {
      setBulkTagging(false);
    }
  };

  const handleBulkCreateTag = async () => {
    const name = newTagName.trim();
    if (!name || bulkTagging) return;
    setBulkTagging(true);
    try {
      const tag = await createTag(production.id, { name, category: 'custom', color: 'blue' });
      setAllTags(prev => [...prev, tag]);
      await bulkTag(Array.from(selectedIds), [tag.id]);
      setSelectedIds(new Set());
      setShowBulkTagPicker(false);
      setNewTagName('');
      showToast(`Created tag "${name}" and applied to ${selectedIds.size} document${selectedIds.size === 1 ? '' : 's'}`, 'success');
      if (hasSearched) handleSearch(searchQuery, lastMetadata, lastSearchMode, lastExtras);
      else loadDocuments(docPage);
    } catch (e) {
      showToast(`Could not create tag: ${e instanceof Error ? e.message : 'unknown error'}`, 'error');
    } finally {
      setBulkTagging(false);
    }
  };

  const handleBulkDownload = async () => {
    if (selectedIds.size === 0 || bulkDownloading) return;
    setBulkDownloading(true);
    try {
      const blob = await fetchBulkZip(Array.from(selectedIds));
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = 'vigilist_documents.zip';
      a.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      showToast(`Downloaded ${selectedIds.size} document${selectedIds.size === 1 ? '' : 's'}`, 'success');
    } catch (e) {
      showToast(`Could not build download: ${e instanceof Error ? e.message : 'unknown error'}`, 'error');
    } finally {
      setBulkDownloading(false);
    }
  };

  const handleRandomDoc = async () => {
    try {
      const { getRandomDocument } = await import('./api/client');
      const { id } = await getRandomDocument(production.id);
      setViewDocId(id);
    } catch (e) {
      showToast(
        e instanceof Error && e.message.includes('404')
          ? 'No documents in this production yet.'
          : `Could not pick a random document: ${e instanceof Error ? e.message : 'unknown error'}`,
        'error',
      );
    }
  };


  // Ambient entity chip — clicking retargets the (possibly already-open)
  // Entities panel via navigateToEntity rather than bubbling into the row's
  // own click handler (which opens the document).
  const entityChip = (c: ChipEntity) => (
    <button key={c.entity_id} className="entity-chip"
            onClick={ev => { ev.stopPropagation(); navigateToEntity(c.entity_id); }}>
      <span className={`entity-dot entity-${c.entity_type}`}>●</span>
      {entityDisplayName(c.canonical_name, c.entity_type)}
    </button>
  );

  // Re-fetch the doc list (or re-run the active search) after leaving the
  // review workspace, since markers/tags may have changed there. Called from
  // event handlers only — never from a render-time effect.
  // Leave whatever full-screen view hosted the entity panel and land on the
  // browse list filtered to that entity (the list effect reloads on the change).
  // Every other list filter is cleared so the list shows exactly the N the
  // button promised. Incoming/outgoing is a remembered preference with no
  // "temporary view" notion in the app, so it is switched to All (visibly, in
  // the mode toggle) rather than silently narrowing the count.
  const showEntityDocuments = (entityId: string, name: string, documentCount: number) => {
    setFilterTagId(null);
    setFilterFileType('');
    setFilterSourceParty('');
    setFilterFolderId(null);
    if (workMode !== 'all') setWorkMode('all');
    setShowEntities(false);
    setShowTimeline(false);
    setShowGraph(false);
    setShowReview(false);
    setViewDocId(null);
    setEntityPanelId(null);
    setHasSearched(false);
    setSearchQuery('');
    setSearchResults([]);
    setBatesHits([]);
    setSelectedIds(new Set());
    setAllMatchingScope(null);
    setLastExtras(undefined);
    setDocPage(1);
    setFilterEntity({ id: entityId, name, total: documentCount });
  };

  const refreshList = () => {
    if (hasSearched) handleSearch(searchQuery, lastMetadata, lastSearchMode, lastExtras);
    else loadDocuments(docPage);
  };

  // Review workspace full-screen mode (AI lane + human queue/batch lane)
  if (showReview) {
    return (
      <ReviewWorkspace
        production={production}
        onViewDocument={(id) => { setShowReview(false); setViewDocId(id); refreshList(); }}
        onBack={() => { setShowReview(false); refreshList(); }}
      />
    );
  }

  // Entities view full-screen mode (key players + merge suggestion queue)
  // Leaving via Back has no deep-link intent, so the panel id is cleared
  // before the view flag flips — otherwise a stale id from this visit would
  // auto-open a panel the next time a full-screen view mounts. (This is
  // defense-in-depth: exclusivity between full-screen views is already
  // guaranteed structurally by the if-return branch order below.)
  if (showEntities) {
    return (
      <EntitiesView
        productionId={production.id}
        onViewDocument={(id) => { setShowEntities(false); setViewDocId(id); refreshList(); }}
        onViewEntityDocuments={showEntityDocuments}
        onBack={() => { setEntityPanelId(null); setShowEntities(false); refreshList(); }}
        openEntityId={entityPanelId}
        onOpenEntityChange={setEntityPanelId}
      />
    );
  }

  // Timeline view full-screen mode (chronological case events)
  // Same rationale as the Entities onBack above — Back has no deep-link
  // intent, so clear the stale panel id first.
  if (showTimeline) {
    return (
      <EntityTimelineView
        productionId={production.id}
        onViewDocument={(id) => { setShowTimeline(false); setViewDocId(id); refreshList(); }}
        onViewEntityDocuments={showEntityDocuments}
        onBack={() => { setEntityPanelId(null); setShowTimeline(false); refreshList(); }}
        openEntityId={entityPanelId}
        onOpenEntityChange={setEntityPanelId}
      />
    );
  }

  // Graph view full-screen mode (relationship graph)
  // Same rationale as the Entities/Timeline onBack above — Back has no
  // deep-link intent, so clear the stale panel id first.
  if (showGraph) {
    return (
      <EntityGraphView
        productionId={production.id}
        onViewDocument={(id) => { setShowGraph(false); setViewDocId(id); refreshList(); }}
        onViewEntityDocuments={showEntityDocuments}
        onBack={() => { setEntityPanelId(null); setShowGraph(false); refreshList(); }}
        openEntityId={entityPanelId}
        onOpenEntityChange={setEntityPanelId}
      />
    );
  }

  // Batch review full-screen mode
  if (activeBatchId) {
    return (
      <BatchReview
        batchId={activeBatchId}
        onClose={() => setActiveBatchId(null)}
        onComplete={() => {
          setActiveBatchId(null);
          getMyBatches(production.id).then(setMyBatches).catch(e => console.warn('getMyBatches failed:', e));
        }}
      />
    );
  }

  // Build the current doc ID list for nav (search results or filtered docs)
  const currentDocIds = hasSearched
    ? searchResults.map(r => r.id)
    : documents.map(d => d.id);
  // What Prev / Next step through: the list the viewer was opened to review,
  // else the search results on screen. Without either (the plain document
  // list), the matter by control number.
  const navContext: DocNavContext | undefined = reviewContext ?? (hasSearched && searchResults.length > 0
    ? {
        ids: currentDocIds,
        label: searchTotal > searchResults.length
          ? `Search results (first ${searchResults.length} of ${searchTotal.toLocaleString()})`
          : 'Search results',
      }
    : undefined);

  // Document viewer mode
  if (viewDocId) {
    const closeViewer = () => { setViewDocId(null); setReviewContext(null); };
    return (
      <DocumentViewer
        docId={viewDocId}
        onNavigate={setViewDocId}
        onBack={closeViewer}
        searchQuery={searchQuery}
        onSearch={(q) => { closeViewer(); handleSearch(q); }}
        onSimilarResults={(label, results) => {
          closeViewer();
          showSimilarResults(label, results);
        }}
        docIds={currentDocIds}
        navContext={navContext}
        onViewEntityDocuments={(...a) => { setReviewContext(null); showEntityDocuments(...a); }}
      />
    );
  }

  const displayDocs = documents;
  // The server runs full-text whenever any filter is set (semantic ignores
  // filters). Only a full-text result set can be re-resolved as a query, so
  // "select all matching" is offered only then.
  const searchUsedFulltext = lastSearchMode === 'fulltext' || !!lastMetadata || hasExtras(lastExtras)
    || !!filterFileType || !!filterSourceParty || !!sourceTypeParam || filterFolderId !== null
    || (filterTagId !== null && !similarMode) || (filterEntity !== null && !similarMode);
  const pageAllSelected = hasSearched && searchResults.length > 0
    && searchResults.every(r => selectedIds.has(r.id));
  // The browse list narrowed by any filter or the Incoming/Outgoing mode.
  const listFiltered = filterTagId !== null || !!filterFileType || !!filterSourceParty
    || !!sourceTypeParam || filterFolderId !== null || filterEntity !== null;
  const listPageAllSelected = !hasSearched && displayDocs.length > 0
    && displayDocs.every(d => selectedIds.has(d.id));
  // What "all" means right now. Every search change resets the selection in
  // handleSearch, so one key covers it; the browse list keeps its selection
  // across filter changes, so its key is the filters themselves (sort and
  // page size don't change the set).
  const selectionScope = hasSearched
    ? 'search'
    : `list|${filterTagId ?? ''}|${filterFileType}|${filterSourceParty}|${sourceTypeParam ?? ''}|${filterFolderId ?? ''}|${filterEntity?.id ?? ''}`;
  const allMatching = allMatchingScope !== null && allMatchingScope === selectionScope;
  const bulkTarget: BulkTarget = allMatching && !hasSearched
    ? {
        // The browse list as filtered on screen — the same filters
        // listDocuments sends, so the server resolves exactly docTotal.
        kind: 'query',
        query: {
          q: '',
          production_id: production.id,
          whole_production: true,
          tag_id: filterTagId,
          file_type: filterFileType || null,
          source_party: filterSourceParty || null,
          source_type: sourceTypeParam ?? null,
          folder_id: filterFolderId,
          entity_id: filterEntity?.id ?? null,
        },
      }
    : allMatching
    ? {
        kind: 'query',
        query: {
          q: searchQuery,
          production_id: production.id,
          metadata: lastMetadata ?? null,
          file_type: filterFileType || null,
          source_party: filterSourceParty || null,
          source_type: sourceTypeParam ?? null,
          email_address: lastExtras?.email?.address ?? null,
          email_scope: lastExtras?.email?.scope ?? 'from',
          date_from: lastExtras?.dateFrom ?? null,
          date_to: lastExtras?.dateTo ?? null,
          tz: browserTimeZone(),
          folder_id: filterFolderId,
          entity_id: similarMode ? null : filterEntity?.id ?? null,
          tag_id: similarMode ? null : filterTagId,
        },
      }
    : { kind: 'ids', docIds: Array.from(selectedIds) };
  const activeFolder = folders.find(f => f.id === filterFolderId) ?? null;

  const refreshAfterFolderChange = () => {
    listFolders(production.id).then(setFolders).catch(e => console.warn('listFolders failed:', e));
    if (hasSearched) handleSearch(searchQuery, lastMetadata, lastSearchMode, lastExtras);
    else loadDocuments(docPage);
  };

  const handleRemoveFromFolder = async () => {
    if (!activeFolder || selectedIds.size === 0) return;
    try {
      const res = await removeFromFolder(activeFolder.id, Array.from(selectedIds));
      setSelectedIds(new Set());
      showToast(`Removed ${res.removed.toLocaleString()} from “${activeFolder.name}” (the documents stay in the matter)`, 'success');
      refreshAfterFolderChange();
    } catch (e) {
      showToast(`Could not remove: ${e instanceof Error ? e.message : 'unknown error'}`, 'error');
    }
  };

  const handleDeleteFolder = async () => {
    if (!activeFolder) return;
    if (!window.confirm(`Delete the folder “${activeFolder.name}”? Its ${activeFolder.document_count.toLocaleString()} documents stay in the matter.`)) return;
    try {
      await deleteFolder(activeFolder.id);
      showToast(`Deleted folder “${activeFolder.name}”`, 'success');
      setFilterFolderId(null);
      listFolders(production.id).then(setFolders).catch(e => console.warn('listFolders failed:', e));
    } catch (e) {
      showToast(`Could not delete the folder: ${e instanceof Error ? e.message : 'unknown error'}`, 'error');
    }
  };

  // A server that predates a filter ignores it: never act on (select all,
  // export) a set it did not apply. Covers the "Mentions" and tag filters.
  const searchEntityOk = (!filterEntity || similarMode || searchEntityEcho === filterEntity.id)
    && (filterTagId === null || similarMode || searchTagEcho === filterTagId);
  const listEntityOk = !filterEntity || listEntityEcho === filterEntity.id;
  // The entity check for whichever set select-all acts on.
  const allEntityOk = hasSearched ? searchEntityOk : listEntityOk;
  const ENTITY_UPDATING = 'Updating… refresh in a minute';

  // Shown on the browse list and on (non-"similar") search results: the
  // filter applies to both, and to select-all-matching and the exports.
  // "X of N" once anything else (a query, another filter) narrows it further.
  const mentionsChip = (shown: number) => filterEntity && (
    <span className="filter-chip" style={{ marginLeft: 'var(--space-2)' }}>
      {shown === filterEntity.total
        ? <>Mentions: {filterEntity.name}</>
        : <>{shown.toLocaleString()} of {filterEntity.total.toLocaleString()} mentioning {filterEntity.name}</>}
      <button type="button" className="remove" aria-label={`Remove filter: mentions ${filterEntity.name}`}
              title="Remove this filter"
              onClick={() => { setFilterEntity(null); setDocPage(1); setSelectedIds(new Set()); setAllMatchingScope(null); }}>
        ✕
      </button>
    </span>
  );

  const folderFilter = folders.length > 0 && (
    <>
      <select
        aria-label="Filter by folder"
        className="input input-sm"
        style={{ width: 'auto', minWidth: 120 }}
        value={filterFolderId ?? ''}
        onChange={e => { setFilterFolderId(e.target.value ? Number(e.target.value) : null); setDocPage(1); setSelectedIds(new Set()); setAllMatchingScope(null); }}
      >
        <option value="">All folders</option>
        {folders.map(f => (
          <option key={f.id} value={f.id}>📁 {f.name} ({f.document_count.toLocaleString()})</option>
        ))}
      </select>
      {activeFolder && (
        <button type="button" className="btn btn-ghost btn-xs" onClick={handleDeleteFolder}
                title="Delete this folder (its documents stay in the matter)">
          Delete folder
        </button>
      )}
    </>
  );
  const allCount = hasSearched ? searchTotal : docTotal;
  const selectedCount = allMatching ? allCount : selectedIds.size;
  const totalPages = Math.ceil(docTotal / perPage);

  return (
    <div style={{ minHeight: '100vh', background: 'var(--color-neutral-50)' }}>
      <AppHeader
        production={production}
        productions={productions}
        onSelectProduction={onSelectProduction}
        onShowAllProductions={onSwitchProduction}
        onSearch={handleSearch}
        onLogoClick={clearSearch}
        initialQuery={searchQuery}
        onAsk={handleAsk}
        /* entityPanelId is cleared before each target view flag flips —
           these are plain nav clicks, not deep links, so no panel should
           carry over from whatever view was open before. Defense-in-depth
           only: view exclusivity is already structural (branch order above). */
        onOpenReview={() => { setEntityPanelId(null); setShowReview(true); }}
        onOpenEntities={() => { setEntityPanelId(null); setShowTimeline(false); setShowGraph(false); setShowEntities(true); }}
        onOpenTimeline={() => { setEntityPanelId(null); setShowEntities(false); setShowGraph(false); setShowTimeline(true); }}
        onOpenGraph={() => { setEntityPanelId(null); setShowEntities(false); setShowTimeline(false); setShowGraph(true); }}
        onOpenDashboard={() => { setEntityPanelId(null); setShowDashboard(true); }}
        onOpenShare={production.is_owner ? () => setShowManageAccess(true) : undefined}
        onOpenSettings={production.is_owner ? () => setShowSettings(true) : undefined}
        onOpenAudit={production.is_owner ? () => setShowAuditLog(true) : undefined}
        onOpenPrivilegeLog={() => setShowPrivilegeLog(true)}
        onOpenIngest={() => setShowIngestWizard(true)}
        onOpenGuide={onOpenGuide}
        onRandomDoc={handleRandomDoc}
      />

      {/* Content */}
      <div className={`home-shell${railCollapsed ? '' : ' rail-open'}`}>
        <div className="content-area" style={{ paddingTop: 'var(--space-4)', paddingBottom: 'var(--space-8)' }}>
        {/* Workspace mode: presets the source_type filter; never hides anything a direct link reaches */}
        <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 4, marginBottom: 'var(--space-2)' }}>
          {(['all', 'incoming', 'outgoing'] as const).map(m => (
            <button
              key={m}
              type="button"
              className={workMode === m ? 'btn btn-primary btn-xs' : 'btn btn-ghost btn-xs'}
              onClick={() => setWorkMode(m)}
              title={m === 'incoming' ? 'Focus on received productions' : m === 'outgoing' ? 'Focus on our collection' : 'All documents'}
            >
              {m === 'all' ? 'All' : m === 'incoming' ? 'Incoming' : 'Outgoing'}
            </button>
          ))}
        </div>
        {undesignatedCount > 0 && workMode !== 'all' && (
          <div style={{
            display: 'flex', alignItems: 'center', gap: 'var(--space-2)', flexWrap: 'wrap',
            fontSize: 'var(--text-xs)', color: 'var(--color-neutral-600)',
            background: 'rgba(154,103,0,0.06)', border: '1px solid rgba(154,103,0,0.25)',
            borderRadius: 'var(--radius-md)', padding: 'var(--space-2) var(--space-3)',
            marginBottom: 'var(--space-2)',
          }}>
            <span>
              <strong>{undesignatedCount}</strong> document{undesignatedCount === 1 ? '' : 's'} in this matter
              {' '}ha{undesignatedCount === 1 ? 's' : 've'} no source designation (ingested before sources existed).
              Mark them all as:
            </span>
            <button className="btn btn-secondary btn-xs" onClick={() => handleDesignateAll('received')}>Received production</button>
            <button className="btn btn-secondary btn-xs" onClick={() => handleDesignateAll('collection')}>Our collection</button>
          </div>
        )}
        {workMode === 'outgoing' && (
          <ProductionSetsPanel
            productionId={production.id}
            tags={allTags}
            selectedIds={selectedIds}
            selectionIsAll={allMatching}
            onOpenDoc={(id) => { setReviewContext(null); setViewDocId(id); }}
            onReview={(context, startId) => { setReviewContext(context); setViewDocId(startId); }}
            openSetId={openSetId}
            onOpenSetChange={setOpenSetId}
          />
        )}
        <ProductionBrief
          production={production}
          onViewDocument={setViewDocId}
          onOpenEntity={navigateToEntity}
          onOpenEntities={() => setShowEntities(true)}
          onOpenGraph={() => setShowGraph(true)}
          onOpenTimeline={() => setShowTimeline(true)}
          onResumeIngest={(jobId) => { setResumeIngestJobId(jobId); setShowIngestWizard(true); }}
        />

        {/* My Review Batches */}
        {myBatches.length > 0 && (
          <div style={{ marginBottom: 'var(--space-4)' }}>
            <h3 style={{ fontSize: 'var(--text-sm)', fontWeight: 600, marginBottom: 'var(--space-2)', color: 'var(--color-neutral-600)' }}>
              My Review Batches
            </h3>
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: 'var(--space-2)' }}>
              {myBatches.map(b => (
                <div
                  key={b.id}
                  className="card"
                  style={{ padding: 'var(--space-3)', cursor: 'pointer', minWidth: 200 }}
                  onClick={() => setActiveBatchId(b.id)}
                >
                  <div style={{ fontWeight: 600, fontSize: 'var(--text-sm)' }}>{b.queue_name}</div>
                  <div style={{ fontSize: 'var(--text-xs)', color: 'var(--color-neutral-500)', marginTop: 'var(--space-1)' }}>
                    {b.reviewed_count}/{b.size} reviewed
                  </div>
                  <progress value={b.reviewed_count} max={b.size} style={{ width: '100%', marginTop: 'var(--space-1)' }} />
                </div>
              ))}
            </div>
          </div>
        )}

        {loading && (
          <div className="loading-center">
            <span className="spinner spinner-md" />
            <span>{hasSearched ? 'Searching…' : 'Loading documents…'}</span>
          </div>
        )}

        {/* Search results */}
        {hasSearched && !loading && (
          <>
            <div className="section-header">
              <h2 className="section-title">
                <button className="btn btn-ghost btn-sm" onClick={clearSearch} style={{ marginRight: 'var(--space-2)' }}>
                  ←
                </button>
                Search results
                <span className="section-count">{searchTotal}</span>
                {!similarMode && mentionsChip(searchTotal)}
                {lastExtras?.email && (
                  <span className="badge badge-blue" style={{ marginLeft: 'var(--space-2)', fontWeight: 400 }}>
                    {lastExtras.email.scope === 'from' ? 'From' : 'Involving'} {lastExtras.email.address}
                  </span>
                )}
                {(lastExtras?.dateFrom || lastExtras?.dateTo) && (
                  <span className="badge badge-gray" style={{ marginLeft: 'var(--space-2)', fontWeight: 400 }}>
                    {lastExtras.dateFrom ?? '…'} – {lastExtras.dateTo ?? '…'}
                  </span>
                )}
              </h2>
              <div style={{ display: 'flex', alignItems: 'center', gap: 'var(--space-2)' }}>
                <span style={{ fontSize: 'var(--text-xs)', color: 'rgba(44,62,107,0.5)', padding: '2px 8px', background: 'rgba(44,62,107,0.04)', borderRadius: 'var(--radius-sm)' }}>
                  {lastSearchMode === 'semantic' ? 'Semantic' : 'Full-text'}
                </span>
                <button
                  className="btn btn-ghost btn-xs"
                  onClick={() => handleSearch(searchQuery, lastMetadata, lastSearchMode === 'semantic' ? 'fulltext' : 'semantic', lastExtras)}
                  style={{ fontSize: 'var(--text-xs)' }}
                >
                  Try {lastSearchMode === 'semantic' ? 'full-text' : 'semantic'}
                </button>
                <label htmlFor="search-sort" className="visually-hidden">Sort results</label>
                <select
                  id="search-sort"
                  className="input input-sm"
                  style={{ width: 'auto', minWidth: 100 }}
                  value={searchSort}
                  onChange={e => setSearchSort(e.target.value as SearchSort)}
                >
                  <option value="relevance">Sort: Relevance</option>
                  <option value="bates">Sort: Bates #</option>
                  <option value="date_asc">Sort: Date (oldest)</option>
                  <option value="date_desc">Sort: Date (newest)</option>
                </select>
                <label htmlFor="search-filter-type" className="visually-hidden">Filter by file type</label>
                <select
                  id="search-filter-type"
                  className="input input-sm"
                  style={{ width: 'auto', minWidth: 140 }}
                  value={filterFileType}
                  onChange={e => setFilterFileType(e.target.value)}
                >
                  <option value="">All types</option>
                  <option value="images_only">Documents (images)</option>
                  <option value="video">Video</option>
                  <option value="audio">Audio</option>
                  <option value="pdf">PDF</option>
                  <option value="office">Office (Word/Excel/PPT)</option>
                  <option value="email">Email (.msg/.eml)</option>
                  <option value="image">Image (PNG/JPG)</option>
                  <option value="native">All native files</option>
                </select>
                <select
                  aria-label="Filter by source"
                  className="input input-sm"
                  style={{ width: 'auto', minWidth: 120 }}
                  value={filterSourceParty}
                  onChange={e => { setFilterSourceParty(e.target.value); setDocPage(1); }}
                >
                  <option value="">All sources</option>
                  {sourceParties.map(sp => (
                    <option key={sp} value={sp}>{sp}</option>
                  ))}
                </select>
                {/* Hidden for "similar" results, which no tag narrows (same as the entity chip). */}
                {!similarMode && (<>
                  <label htmlFor="search-filter-tag" className="visually-hidden">Filter by tag</label>
                  <select
                    id="search-filter-tag"
                    className="input input-sm"
                    style={{ width: 'auto', minWidth: 120 }}
                    value={filterTagId ?? ''}
                    onChange={e => setFilterTagId(e.target.value ? Number(e.target.value) : null)}
                  >
                    <option value="">All tags</option>
                    {allTags.map(t => (
                      <option key={t.id} value={t.id}>{t.category}: {t.name}</option>
                    ))}
                  </select>
                </>)}
                {folderFilter}
                <button className="btn btn-ghost btn-sm desktop-only" onClick={() => exportSearchCsv(searchQuery, production.id, {
                  sort: searchSort, metadata: lastMetadata, fileType: filterFileType || undefined,
                  sourceParty: filterSourceParty || undefined, sourceType: sourceTypeParam, extras: lastExtras,
                  folderId: filterFolderId ?? undefined,
                  entityId: similarMode ? undefined : filterEntity?.id,
                  tagId: similarMode ? undefined : filterTagId ?? undefined,
                })} disabled={!searchEntityOk}
                title={searchEntityOk ? 'Bates, family, date, from, to, cc, subject and tags for every result' : ENTITY_UPDATING}>
                  Export metadata (CSV)
                </button>
              </div>
            </div>
            {batesHits.length > 0 && (
              <div style={{
                marginBottom: 'var(--space-3)',
                background: 'rgba(44,62,107,0.04)',
                border: '1px solid rgba(44,62,107,0.25)',
                borderRadius: 'var(--radius-md)', overflow: 'hidden',
              }}>
                <div style={{
                  padding: 'var(--space-2) var(--space-4)',
                  fontSize: 'var(--text-xs)', color: 'var(--color-neutral-500)',
                  borderBottom: '1px solid rgba(44,62,107,0.12)',
                }}>
                  {batesHits.length === 1
                    ? 'Document number match'
                    : `${batesHits.length} documents carry this number`}
                </div>
                {batesHits.map(hit => (
                  <button
                    key={hit.id}
                    type="button"
                    onClick={() => setViewDocId(hit.id)}
                    style={{
                      display: 'flex', alignItems: 'center', gap: 'var(--space-3)',
                      width: '100%', textAlign: 'left', cursor: 'pointer', font: 'inherit',
                      padding: 'var(--space-3) var(--space-4)',
                      background: 'transparent', border: 0, color: 'inherit',
                    }}
                  >
                    <span style={{ fontSize: 18, color: 'var(--color-primary-600)', flexShrink: 0 }}>↳</span>
                    <span style={{ minWidth: 0 }}>
                      <span style={{ display: 'block', fontFamily: 'var(--font-mono)', fontWeight: 600 }}>
                        {hit.bates_begin}
                        {hit.bates_end !== hit.bates_begin && (
                          <span style={{ fontWeight: 400, color: 'var(--color-neutral-400)' }}>
                            {' – '}{hit.bates_end}
                          </span>
                        )}
                      </span>
                      {hit.title && (
                        <span style={{
                          display: 'block', fontSize: 'var(--text-xs)', color: 'var(--color-neutral-600)',
                          overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap',
                        }}>
                          {hit.title}
                        </span>
                      )}
                    </span>
                    <span style={{
                      marginLeft: 'auto', flexShrink: 0, fontWeight: 600,
                      fontSize: 'var(--text-xs)', color: 'var(--color-primary-600)',
                    }}>
                      Open →
                    </span>
                  </button>
                ))}
              </div>
            )}

            {searchResults.length > 0 && (
              <div style={{ display: 'flex', alignItems: 'center', gap: 'var(--space-2)', padding: 'var(--space-2) 0', fontSize: 'var(--text-sm)' }}>
                {allMatching ? (
                  <>
                    <span>All <strong>{searchTotal.toLocaleString()}</strong> matching documents are selected.</span>
                    <button className="btn btn-ghost btn-xs" onClick={() => { setAllMatchingScope(null); setSelectedIds(new Set()); }}>
                      Clear selection
                    </button>
                  </>
                ) : pageAllSelected ? (
                  <>
                    <span>All {searchResults.length} on this page are selected.</span>
                    {searchUsedFulltext && searchTotal > searchResults.length && (
                      <button className="btn btn-ghost btn-xs" onClick={() => setAllMatchingScope(selectionScope)}
                              disabled={!searchEntityOk} title={searchEntityOk ? undefined : ENTITY_UPDATING}>
                        Select all {searchTotal.toLocaleString()} matching
                      </button>
                    )}
                  </>
                ) : (
                  <button className="btn btn-ghost btn-xs" onClick={() => setSelectedIds(new Set(searchResults.map(r => r.id)))}>
                    Select all on this page
                  </button>
                )}
              </div>
            )}
            <div className="card">
              <SearchResults
                results={searchResults}
                total={searchTotal}
                onSelect={setViewDocId}
                selectedIds={selectedIds}
                onToggleSelect={toggleSelect}
                entityChips={entityChips}
                onOpenEntity={navigateToEntity}
              />
            </div>
          </>
        )}

        {/* Document browse list */}
        {!hasSearched && !loading && (docTotal > 0 || filterTagId || filterFileType || filterSourceParty || workMode !== 'all' || filterEntity) && (
          <div>
            <div className="section-header">
              <h2 className="section-title">
                All Documents
                <span className="section-count">{docTotal}</span>
                {mentionsChip(docTotal)}
              </h2>
              <div style={{ display: 'flex', alignItems: 'center', gap: 'var(--space-3)' }}>
                <label htmlFor="filter-tag" className="visually-hidden">Filter by tag</label>
                <select
                  id="filter-tag"
                  className="input input-sm"
                  style={{ width: 'auto', minWidth: 120 }}
                  value={filterTagId ?? ''}
                  onChange={e => { setFilterTagId(e.target.value ? Number(e.target.value) : null); setDocPage(1); }}
                >
                  <option value="">All tags</option>
                  {allTags.map(t => (
                    <option key={t.id} value={t.id}>{t.category}: {t.name}</option>
                  ))}
                </select>
                <label htmlFor="filter-type" className="visually-hidden">Filter by file type</label>
                <select
                  id="filter-type"
                  className="input input-sm"
                  style={{ width: 'auto', minWidth: 120 }}
                  value={filterFileType}
                  onChange={e => { setFilterFileType(e.target.value); setDocPage(1); }}
                >
                  <option value="">All types</option>
                  <option value="images_only">Documents (images)</option>
                  <option value="video">Video</option>
                  <option value="audio">Audio</option>
                  <option value="pdf">PDF</option>
                  <option value="office">Office (Word/Excel/PPT)</option>
                  <option value="email">Email (.msg/.eml)</option>
                  <option value="image">Image (PNG/JPG)</option>
                  <option value="native">All native files</option>
                </select>
                <select
                  aria-label="Filter by source"
                  className="input input-sm"
                  style={{ width: 'auto', minWidth: 120 }}
                  value={filterSourceParty}
                  onChange={e => { setFilterSourceParty(e.target.value); setDocPage(1); }}
                >
                  <option value="">All sources</option>
                  {sourceParties.map(sp => (
                    <option key={sp} value={sp}>{sp}</option>
                  ))}
                </select>
                {folderFilter}
                <label htmlFor="sort-by" className="visually-hidden">Sort order</label>
                <select
                  id="sort-by"
                  className="input input-sm"
                  style={{ width: 'auto', minWidth: 100 }}
                  value={sortBy}
                  onChange={e => { setSortBy(e.target.value); setDocPage(1); }}
                >
                  <option value="bates">Sort: Bates #</option>
                  <option value="recent">Sort: Recent</option>
                  <option value="size">Sort: Size</option>
                  <option value="date_asc">Sort: Date (oldest)</option>
                  <option value="date_desc">Sort: Date (newest)</option>
                </select>
                {(filterTagId || filterFileType) && (
                  <button className="btn btn-ghost btn-xs" onClick={() => { setFilterTagId(null); setFilterFileType(''); setDocPage(1); }}>
                    Clear filters
                  </button>
                )}
                <button className="btn btn-ghost btn-sm desktop-only" onClick={() => exportDocsCsv(production.id, undefined, filterEntity?.id)}
                        disabled={!listEntityOk} title={listEntityOk ? undefined : ENTITY_UPDATING}>
                  Export CSV
                </button>
{viewMode === 'list' && <ColumnPicker {...docCols} />}
                <div className="view-toggle">
                  <button
                    className={`view-toggle-btn ${viewMode === 'list' ? 'active' : ''}`}
                    onClick={() => setViewMode('list')}
                    title="List view"
                  >
                    List
                  </button>
                  <button
                    className={`view-toggle-btn ${viewMode === 'grid' ? 'active' : ''}`}
                    onClick={() => setViewMode('grid')}
                    title="Grid view"
                  >
                    Grid
                  </button>
                </div>
              </div>
            </div>

            {(allMatching || listPageAllSelected) && (
              <div className="select-all-banner" role="status">
                {allMatching ? (
                  <>
                    <span>All <strong>{docTotal.toLocaleString()}</strong> documents{listFiltered ? ' in this view' : ''} are selected.</span>
                    <button type="button" className="btn btn-ghost btn-xs" onClick={() => { setAllMatchingScope(null); setSelectedIds(new Set()); }}>
                      Clear selection
                    </button>
                  </>
                ) : (
                  <>
                    <span>All <strong>{displayDocs.length.toLocaleString()}</strong> documents on this page are selected.</span>
                    {docTotal > displayDocs.length && (
                      <button type="button" className="btn btn-ghost btn-xs" onClick={() => setAllMatchingScope(selectionScope)}
                              disabled={!listEntityOk} title={listEntityOk ? undefined : ENTITY_UPDATING}>
                        Select all {docTotal.toLocaleString()} documents{listFiltered ? ' in this view' : ''}
                      </button>
                    )}
                  </>
                )}
              </div>
            )}
            {viewMode === 'list' ? (
              <div className="card" style={{ overflowX: 'auto', overflowY: 'hidden' }}>
                <table className="doc-table">
                  <thead>
                    <tr>
                      <th style={{ width: 40 }}>
                        <div className="checkbox-wrapper">
                          <input
                            type="checkbox"
                            aria-label={allMatching ? 'Clear selection' : 'Select all on this page'}
                            checked={allMatching || listPageAllSelected}
                            onChange={() => {
                              // Ticking selects the page and offers "Select all N"
                              // in the banner above; unticking clears everything.
                              if (allMatching || listPageAllSelected) {
                                setSelectedIds(new Set());
                                setAllMatchingScope(null);
                              } else {
                                setSelectedIds(new Set(displayDocs.map(d => d.id)));
                              }
                            }}
                          />
                        </div>
                      </th>
                      <th>Bates Range</th>
                      {docCols.show('title') && <th>Title</th>}
                      {docCols.show('filename') && <th>File Name</th>}
                      {docCols.show('date') && <th style={{ width: 100 }}>Date</th>}
                      {docCols.show('type') && <th style={{ width: 80 }}>Type</th>}
                      {docCols.show('people') && <th>People/Orgs</th>}
                      {docCols.show('pages') && <th>Pages</th>}
                      {docCols.show('tags') && <th>Tags</th>}
                      {docCols.show('notes') && <th>Notes</th>}
                    </tr>
                  </thead>
                  <tbody>
                    {displayDocs.map(d => (
                      <tr key={d.id} onClick={() => setViewDocId(d.id)}>
                        <td onClick={e => e.stopPropagation()}>
                          <div className="checkbox-wrapper">
                            <input
                              type="checkbox"
                              checked={allMatching || selectedIds.has(d.id)}
                              onChange={() => {
                                // Unticking one row while "all N" is on drops back
                                // to this page, minus that row (as Gmail does).
                                if (allMatching) {
                                  setAllMatchingScope(null);
                                  setSelectedIds(new Set(displayDocs.filter(x => x.id !== d.id).map(x => x.id)));
                                } else {
                                  toggleSelect(d.id);
                                }
                              }}
                            />
                          </div>
                        </td>
                        <td className="bates-cell">
                          {d.bates_begin}
                          {d.bates_begin !== d.bates_end && (
                            <span style={{ fontWeight: 'normal', color: 'var(--color-neutral-400)', marginLeft: 'var(--space-2)' }}>
                              – {d.bates_end}
                            </span>
                          )}
                        </td>
                        {docCols.show('title') && <td style={{ fontSize: 'var(--text-xs)', color: 'var(--color-neutral-600)', maxWidth: 340, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                          {d.processing_status !== 'complete' && (
                            <span className="badge badge-yellow" style={{ marginRight: 6, fontSize: 9 }}>Processing</span>
                          )}
                          <EditableTitle
                            docId={d.id}
                            title={d.title}
                            onUpdated={(newTitle) => {
                              setDocuments(prev => prev.map(doc => doc.id === d.id ? { ...doc, title: newTitle } : doc));
                            }}
                          />
                          <div>
                            <AttachmentBadge parentId={d.parent_id} parentTitle={d.parent_title} parentBates={d.parent_bates}
                              parentIsEmail={d.parent_is_email} onOpenParent={setViewDocId} />
                          </div>
                        </td>}
                        {docCols.show('filename') && <td className="meta-cell" title={d.original_filename ?? undefined}
                          style={{ maxWidth: 220, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                          {d.original_filename ?? '—'}
                        </td>}
                        {docCols.show('date') && <td className="meta-cell" style={{ whiteSpace: 'nowrap' }}>
                          {d.doc_date ? new Date(d.doc_date).toLocaleDateString('en-CA') : '—'}
                        </td>}
                        {docCols.show('type') && <td className="meta-cell">
                          <span className={`badge badge-${
                            d.file_type === 'video' ? 'purple' :
                            d.file_type === 'audio' ? 'blue' :
                            d.file_type === 'email' ? 'yellow' :
                            d.file_type === 'pdf' ? 'red' :
                            d.file_type === 'spreadsheet' ? 'green' :
                            d.file_type === 'presentation' ? 'yellow' :
                            d.file_type === 'image' ? 'blue' :
                            'gray'
                          }`} style={{ fontSize: 10, textTransform: 'capitalize' }}>
                            {d.file_type === 'document' ? 'DOC' : d.file_type === 'pdf' ? 'PDF' : d.file_type}
                          </span>
                        </td>}
                        {docCols.show('people') && <td className="meta-cell"><div className="entity-chip-row">{(entityChips[d.id] || []).slice(0, 3).map(entityChip)}</div></td>}
                        {docCols.show('pages') && <td className="meta-cell">{d.page_count}</td>}
                        {docCols.show('tags') && <td>
                          <div className="tags-cell">
                            {d.tags?.map(tag => (
                              <span key={tag.id} className={`badge ${COLOR_MAP[tag.color] || 'badge-gray'}`}>
                                {tag.name}
                              </span>
                            ))}
                          </div>
                        </td>}
                        {docCols.show('notes') && <td className="meta-cell">
                          {d.note_count > 0 && (
                            <span className="badge badge-blue">{d.note_count}</span>
                          )}
                        </td>}
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : (
              /* Grid view */
              <div className="doc-grid">
                {displayDocs.map(d => (
                  <div key={d.id} className="doc-grid-card card" onClick={() => setViewDocId(d.id)}>
                    <div className="doc-grid-thumb">
                      {d.processing_status !== 'complete' ? (
                        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'center', height: '100%', background: 'var(--color-neutral-100)', color: 'var(--color-neutral-400)', fontSize: 'var(--text-xs)' }}>
                          <span className="spinner spinner-sm" style={{ marginRight: 6 }} />Processing
                        </div>
                      ) : d.page_count > 0 ? (
                        <AuthImage docId={d.id} pageNum={1} width={300} alt={d.bates_begin} loading="lazy" style={{ width: '100%', height: '100%', objectFit: 'cover' }} />
                      ) : (
                        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'center', height: '100%', background: 'var(--color-neutral-100)', color: 'rgba(44,62,107,0.35)', fontSize: 28, flexDirection: 'column', gap: 4 }}>
                          {d.has_native ? '◉' : '○'}
                          <span style={{ fontSize: 'var(--text-xs)' }}>{d.title || 'Native'}</span>
                        </div>
                      )}
                    </div>
                    <div className="doc-grid-info">
                      <div className="doc-grid-bates">{d.bates_begin}</div>
                      {d.title && <div className="doc-grid-title">{d.title}</div>}
                      <AttachmentBadge parentId={d.parent_id} parentTitle={d.parent_title} parentBates={d.parent_bates}
                        parentIsEmail={d.parent_is_email} onOpenParent={setViewDocId} />
                      <div className="doc-grid-meta">
                        {d.page_count} pg{d.page_count !== 1 ? 's' : ''}
                        {d.tags?.map(tag => (
                          <span key={tag.id} className={`badge ${COLOR_MAP[tag.color] || 'badge-gray'}`} style={{ marginLeft: 4 }}>
                            {tag.name}
                          </span>
                        ))}
                        <span className="entity-chip-row" style={{ display: 'inline-flex' }}>{(entityChips[d.id] || []).slice(0, 3).map(entityChip)}</span>
                      </div>
                    </div>
                  </div>
                ))}
              </div>
            )}

            {displayDocs.length === 0 && (
              <div style={{ padding: 'var(--space-8)', textAlign: 'center', color: 'var(--color-neutral-400)' }}>
                No documents match the current filters.
              </div>
            )}

            {/* Pagination */}
            <div className="pagination">
              <button
                className="btn btn-secondary btn-sm"
                disabled={docPage <= 1}
                onClick={() => loadDocuments(docPage - 1)}
              >
                ← Prev
              </button>
              <span className="page-info">
                Page {docPage} of {totalPages || 1}
              </span>
              <button
                className="btn btn-secondary btn-sm"
                disabled={docPage >= totalPages}
                onClick={() => loadDocuments(docPage + 1)}
              >
                Next →
              </button>
              <select
                value={perPage}
                onChange={e => { const v = Number(e.target.value); setPerPage(v); }}
                style={{
                  marginLeft: 'var(--space-3)', padding: '3px var(--space-2)', fontSize: 'var(--text-xs)',
                  border: '1px solid var(--color-neutral-300)', borderRadius: 'var(--radius-sm)',
                  color: 'var(--color-neutral-600)', background: 'white', cursor: 'pointer',
                }}
              >
                {[25, 50, 100, 200].map(n => (
                  <option key={n} value={n}>{n} per page</option>
                ))}
              </select>
            </div>
          </div>
        )}

        {!hasSearched && !loading && displayDocs.length === 0 && (
          <div className="empty-state">
            <div style={{ fontSize: 'var(--text-lg)', fontFamily: 'var(--font-serif)', color: 'var(--color-neutral-500)' }}>No documents yet</div>
            <div>Ingest a production to get started</div>
            <button className="btn btn-primary" onClick={() => setShowIngestWizard(true)}>
              Ingest a Production
            </button>
          </div>
        )}

        {/* Defensibility tools live at the foot of the matter view — reach
            for them when you need the record, not on every visit. */}
        <DefensibilityPanel productionId={production.id} tags={allTags} />
        </div>
        <ContextRail
          production={production}
          chat={chat}
          collapsed={railCollapsed}
          onToggleCollapsed={toggleRail}
          autoFocusToken={askFocusToken}
          selectedIds={selectedIds}
          documents={documents}
          searchResults={searchResults}
          onViewDocument={setViewDocId}
          onSimilarResults={showSimilarResults}
          onAttached={focusChat}
          onOpenEntity={navigateToEntity}
        />
      </div>

      {/* Manage access modal */}
      {showManageAccess && (
        <ManageAccess
          productionId={production.id}
          onClose={() => setShowManageAccess(false)}
        />
      )}

      {/* Audit log modal */}
      {showAuditLog && (
        <AuditLog
          productionId={production.id}
          onClose={() => setShowAuditLog(false)}
        />
      )}

      {/* Privilege log modal */}
      {showPrivilegeLog && (
        <PrivilegeLog
          productionId={production.id}
          onClose={() => setShowPrivilegeLog(false)}
          onOpenDocument={(id) => { setShowPrivilegeLog(false); setViewDocId(id); }}
        />
      )}

      {showSettings && (
        <ProductionSettings
          production={production}
          onClose={() => setShowSettings(false)}
          onSaved={(updated) => { onSelectProduction(updated); setShowSettings(false); }}
        />
      )}

      {/* Ingest wizard modal */}
      {showIngestWizard && (
        <IngestWizard
          existingProduction={{ id: production.id, name: production.name }}
          resumeJobId={resumeIngestJobId}
          onClose={() => { setShowIngestWizard(false); setResumeIngestJobId(undefined); }}
          onComplete={() => { setShowIngestWizard(false); setResumeIngestJobId(undefined); onIngestComplete(); }}
        />
      )}

      {/* Dashboard modal */}
      {showDashboard && (
        <Dashboard productionId={production.id} onClose={() => setShowDashboard(false)} />
      )}

      {/* Footer */}
      <div style={{ textAlign: 'center', padding: 'var(--space-6) 0 var(--space-4)', fontSize: 11, color: 'rgba(44,62,107,0.3)' }}>
        Built by <a href="https://qndary.com" target="_blank" rel="noopener noreferrer" style={{ color: 'rgba(44,62,107,0.45)', textDecoration: 'none', fontWeight: 600 }}>QNDARY</a>
      </div>

      {/* Floating bulk action bar */}
      {selectedIds.size > 0 && (
        <div className="floating-bar">
          <span style={{ fontFamily: 'var(--font-mono)', fontSize: 'var(--text-xs)' }}>
            {selectedCount.toLocaleString()} selected
          </span>
          <div className="divider" style={{ background: 'rgba(255,255,255,0.15)', height: 20 }} />
          {!allMatching && (<>
          <button
            className="btn btn-sm btn-secondary"
            onClick={handleBulkDownload}
            disabled={bulkDownloading}
          >
            {bulkDownloading ? 'Preparing…' : 'Download'}
          </button>
          <div style={{ position: 'relative' }}>
            <button
              className="btn btn-sm btn-secondary"
              onClick={() => setShowBulkTagPicker(!showBulkTagPicker)}
              disabled={bulkTagging}
            >
              Tag
            </button>
            {showBulkTagPicker && (
              <div className="dropdown" style={{ bottom: '100%', left: 0, marginBottom: 8, minWidth: 260, maxHeight: 320, overflowY: 'auto' }}>
                <div style={{ padding: 'var(--space-2)', borderBottom: '1px solid var(--color-neutral-100)' }}>
                  <form
                    onSubmit={(e) => { e.preventDefault(); handleBulkCreateTag(); }}
                    style={{ display: 'flex', gap: 'var(--space-1)' }}
                  >
                    <label htmlFor="bulk-new-tag" className="visually-hidden">New tag name</label>
                    <input
                      id="bulk-new-tag"
                      className="input input-sm"
                      placeholder="+ New tag…"
                      value={newTagName}
                      onChange={e => setNewTagName(e.target.value)}
                      style={{ flex: 1 }}
                      disabled={bulkTagging}
                    />
                    <button
                      type="submit"
                      className="btn btn-primary btn-xs"
                      disabled={!newTagName.trim() || bulkTagging}
                    >
                      Add
                    </button>
                  </form>
                </div>
                {allTags.length === 0 ? (
                  <div className="empty-state" style={{ padding: 'var(--space-3)', fontSize: 'var(--text-xs)' }}>
                    No tags yet — type above to create one.
                  </div>
                ) : (
                  allTags.map(tag => (
                    <button
                      key={tag.id}
                      type="button"
                      className="dropdown-item"
                      onClick={() => handleBulkTag(tag.id)}
                      disabled={bulkTagging}
                      style={{ background: 'transparent', border: 'none', width: '100%', textAlign: 'left', cursor: 'pointer', font: 'inherit' }}
                    >
                      <span className={`badge ${COLOR_MAP[tag.color] || 'badge-gray'}`}>{tag.name}</span>
                    </button>
                  ))
                )}
              </div>
            )}
          </div>
          </>)}
          <button
            className="btn btn-sm btn-secondary"
            onClick={() => { setShowBulkTagPicker(false); setShowFolderDialog(true); }}
            disabled={allMatching && !allEntityOk}
            title={allMatching && !allEntityOk ? ENTITY_UPDATING : undefined}
          >
            {allMatching ? `Add all ${selectedCount.toLocaleString()} to folder…` : 'Add to folder…'}
          </button>
          {activeFolder && !allMatching && (
            <button className="btn btn-sm btn-secondary" onClick={handleRemoveFromFolder}
                    title={`Take the selected documents out of “${activeFolder.name}”`}>
              Remove from folder
            </button>
          )}
          <button
            className="btn btn-sm btn-primary"
            onClick={() => { setShowBulkTagPicker(false); setShowBulkDialog(true); }}
            disabled={allMatching && !allEntityOk}
            title={allMatching && !allEntityOk ? ENTITY_UPDATING : undefined}
          >
            {allMatching ? `Tag all ${selectedCount.toLocaleString()}…` : 'Tag with options…'}
          </button>
          <button
            className="btn btn-sm btn-secondary"
            onClick={() => { setShowBulkTagPicker(false); setShowBulkUntagDialog(true); }}
            disabled={allMatching && !allEntityOk}
            title={allMatching && !allEntityOk ? ENTITY_UPDATING : undefined}
          >
            {allMatching ? `Untag all ${selectedCount.toLocaleString()}…` : 'Remove tag…'}
          </button>
          <button
            className="btn btn-sm btn-ghost"
            onClick={() => { setSelectedIds(new Set()); setAllMatchingScope(null); setShowBulkTagPicker(false); setNewTagName(''); }}
          >
            Clear
          </button>
        </div>
      )}
      {showFolderDialog && (
        <FolderDialog
          productionId={production.id}
          target={bulkTarget}
          count={selectedCount}
          folders={folders}
          onClose={() => setShowFolderDialog(false)}
          onAdded={(message) => {
            setShowFolderDialog(false);
            setSelectedIds(new Set());
            setAllMatchingScope(null);
            showToast(message, 'success');
            refreshAfterFolderChange();
          }}
        />
      )}
      {showBulkDialog && (
        <BulkTagDialog
          target={bulkTarget}
          tags={allTags}
          onClose={() => setShowBulkDialog(false)}
          onApplied={(message) => {
            setShowBulkDialog(false);
            setSelectedIds(new Set());
            setAllMatchingScope(null);
            showToast(message, 'success');
            if (hasSearched) handleSearch(searchQuery, lastMetadata, lastSearchMode, lastExtras);
            else loadDocuments(docPage);
          }}
        />
      )}
      {showBulkUntagDialog && (
        <BulkUntagDialog
          target={bulkTarget}
          tags={allTags}
          onClose={() => setShowBulkUntagDialog(false)}
          onApplied={(message) => {
            setShowBulkUntagDialog(false);
            setSelectedIds(new Set());
            setAllMatchingScope(null);
            showToast(message, 'success');
            if (hasSearched) handleSearch(searchQuery, lastMetadata, lastSearchMode, lastExtras);
            else loadDocuments(docPage);
          }}
        />
      )}

    </div>
  );
}

function AppRouter() {
  const [productions, setProductions] = useState<ProductionInfo[]>([]);
  const [activeProduction, setActiveProduction] = useState<ProductionInfo | null>(null);
  const [prodLoading, setProdLoading] = useState(true);
  const [showIngestWizard, setShowIngestWizard] = useState(false);

  const loadProductions = async () => {
    setProdLoading(true);
    try {
      const prods = await listProductions();
      setProductions(prods);
      // Restore the active production from the URL if one was set
      // (so refresh lands you back on the same production), otherwise
      // auto-select when there's only one.
      const urlProd = getInitialUrlState().prod;
      const fromUrl = urlProd ? prods.find(p => String(p.id) === urlProd) : undefined;
      if (fromUrl) setActiveProduction(fromUrl);
      else if (prods.length === 1) setActiveProduction(prods[0]);
      else if (prods.length === 0) setActiveProduction(null);
    } catch (e) {
      showToast(`Could not load productions: ${e instanceof Error ? e.message : 'unknown error'}`, 'error');
    } finally {
      setProdLoading(false);
    }
  };

  useEffect(() => { loadProductions(); }, []);

  const handleIngestComplete = () => {
    setActiveProduction(null);
    loadProductions();
  };

  const { user } = useAuth();
  const { open: guideOpen, close: closeGuide, dismissForever, reopen: openGuide } = useOnboarding(user?.uid);

  // Someone with zero productions is about to ingest and become an owner —
  // they are exactly who needs the owner slide.
  const showOwnerSlides = productions.length === 0 || productions.some(p => p.is_owner);
  const slides = useMemo(
    () => SLIDES.filter(s => showOwnerSlides || !s.ownerOnly),
    [showOwnerSlides],
  );

  // Don't show the guide over a loading spinner.
  if (prodLoading) {
    return (
      <div className="loading-fullscreen">
        <span className="spinner" />
        <div>Loading productions…</div>
      </div>
    );
  }

  let content: ReactNode;
  if (productions.length === 0) {
    content = <WelcomePage onIngest={() => setShowIngestWizard(true)} />;
  } else if (!activeProduction) {
    content = (
      <ProductionPicker
        productions={productions}
        onSelect={setActiveProduction}
        onIngest={() => setShowIngestWizard(true)}
        onDeleted={loadProductions}
      />
    );
  } else {
    content = (
      <>
        <Home
          key={activeProduction.id}
          production={activeProduction}
          productions={productions}
          onSelectProduction={setActiveProduction}
          onSwitchProduction={() => setActiveProduction(null)}
          onIngestComplete={handleIngestComplete}
          onOpenGuide={openGuide}
        />
        {/* Outside Home's early-return branches so it shows on every screen of the matter. */}
        <AiActivityIndicator key={`ai-${activeProduction.id}`} productionId={activeProduction.id} />
      </>
    );
  }

  return (
    <>
      {content}
      {/* Only the WelcomePage and ProductionPicker branches ever rendered this
          wizard. `Home` renders its own from its own state, so guarding on
          !activeProduction keeps a minimized in-flight ingest from surviving into
          Home and doubling up with Home's instance. */}
      {showIngestWizard && !activeProduction && (
        <IngestWizard onClose={() => setShowIngestWizard(false)} onComplete={handleIngestComplete} />
      )}
      {guideOpen && (
        <OnboardingGuide
          slides={slides}
          onClose={closeGuide}
          onDismissForever={dismissForever}
        />
      )}
      <ToastContainer />
    </>
  );
}

export default function App() {
  return (
    <AuthProvider>
      <AppContent />
    </AuthProvider>
  );
}

function AppContent() {
  const { user, loading, error } = useAuth();

  if (error) {
    return (
      <div style={{ padding: 40, fontFamily: 'sans-serif', textAlign: 'center', maxWidth: 480, margin: '80px auto' }}>
        <h2 style={{ marginBottom: 8, color: '#b91c1c' }}>Unable to connect</h2>
        <p style={{ color: '#6b7280', marginBottom: 16 }}>
          The app couldn't initialize authentication. This usually means Firebase
          is misconfigured or unreachable.
        </p>
        <pre style={{ background: '#f3f4f6', padding: 12, borderRadius: 8, fontSize: 13, textAlign: 'left', overflowX: 'auto', color: '#991b1b' }}>
          {error}
        </pre>
        <button
          onClick={() => window.location.reload()}
          style={{ marginTop: 20, padding: '8px 20px', cursor: 'pointer', border: '1px solid #d1d5db', borderRadius: 6, background: 'white' }}
        >
          Retry
        </button>
      </div>
    );
  }

  if (loading) return (
    <div className="loading-fullscreen">
      <span className="spinner" />
      <div>Signing you in…</div>
      <div className="loading-sub">Verifying your Vigilist session</div>
    </div>
  );
  if (!user) return <AuthPage />;
  // Claude connector consent (the backend's /oauth/authorize lands here).
  if (window.location.pathname === '/connect/claude') return <ConnectClaude />;
  return <AppRouter key={user.uid} />;
}
