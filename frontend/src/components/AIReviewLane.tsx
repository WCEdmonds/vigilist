import { useCallback, useEffect, useRef, useState } from 'react';
import {
  bulkAcceptResults, createQueue, deleteReviewProject, exportReviewResultsCsv, getClassifyEstimate, getProjectStatus,
  getReviewProjectEstimate, listReviewProjects, listReviewResults, pauseRun, recordDecision, runFull, runSample,
  startAutoClassification, updateReviewProject,
} from '../api/client';
import type {
  AIReviewResult, ClassifyEstimate, PaginatedReviewResults, ReviewProject, ReviewProjectEstimate, ReviewProjectScope,
} from '../types';
import ReviewProjectSetup from './ReviewProjectSetup';
import { showToast } from './Toast';

interface Props {
  productionId: number;
  /** Documents in the production — bounds the setup form's sample slider. */
  docCount: number;
  /** The production's case description; enables the one-click relevance pass. */
  caseContext?: string | null;
  onViewDocument: (docId: string, excerpts?: string[]) => void;
  /** Called after a queue is successfully created from a results slice. */
  onQueueCreated?: () => void;
}

const CAT_COLORS: Record<string, string> = {
  green: 'var(--color-success-600)',
  blue: 'var(--color-brand-600)',
  red: 'var(--color-danger-600)',
  yellow: 'var(--color-warning-600)',
  gray: 'var(--color-neutral-500)',
};

const PROCESSING_STATUSES = ['sampling', 'running'];
const RESULTS_PER_PAGE = 200;
/** Progress poll while the server classifies in-process. */
const POLL_MS = 3000;
/** Calmer poll while AI batches are out (results take minutes). */
const BATCH_POLL_MS = 15000;
/** Stop polling after this long with no progress and nothing pending. */
const STALL_MS = 5 * 60 * 1000;

/** "Saved search: Name · 4,200 documents" — the documents a scoped project covers. */
function describeScope(scope: ReviewProjectScope): string {
  const what = scope.kind === 'saved_search'
    ? `Saved search: ${scope.name || scope.query}`
    : `Search: ${scope.query}`;
  const count = `${scope.document_count.toLocaleString()} document${scope.document_count === 1 ? '' : 's'}`;
  return `${what} · ${count}${scope.include_family ? ' (with family members)' : ''}`;
}

function csvFilename(projectName: string): string {
  const base = projectName.trim().replace(/[^\w-]+/g, '_').replace(/^_+|_+$/g, '');
  return `${base || 'review'}_results.csv`;
}

function getCategoryStyle(categories: { name: string; color: string; description: string }[], decision: string) {
  const cat = categories.find(c => c.name === decision);
  return {
    color: CAT_COLORS[cat?.color || 'gray'] || 'var(--color-neutral-500)',
    label: cat?.name.replace(/_/g, ' ').replace(/\b\w/g, c => c.toUpperCase()) || decision,
  };
}

export default function AIReviewLane({ productionId, docCount, caseContext, onViewDocument, onQueueCreated }: Props) {
  const [projects, setProjects] = useState<ReviewProject[]>([]);
  const [activeProjectId, setActiveProjectId] = useState<number | null>(null);
  const [activeProject, setActiveProject] = useState<ReviewProject | null>(null);
  const [showSetup, setShowSetup] = useState(false);
  const [results, setResults] = useState<PaginatedReviewResults | null>(null);
  const [selectedResult, setSelectedResult] = useState<AIReviewResult | null>(null);
  const [loading, setLoading] = useState(false);
  const [sort, setSort] = useState('confidence_asc');
  const [decisionNote, setDecisionNote] = useState('');
  const fetchSeq = useRef(0);

  // Results filter + paging. The page belongs to one view (project, status,
  // sort, filter) and falls back to 1 whenever that view changes.
  const [decisionFilterRaw, setDecisionFilter] = useState('');
  const [pageState, setPageState] = useState({ key: '', page: 1 });

  // Polling gave up (no progress for a while, nothing pending) on this project.
  const [stalledProjectId, setStalledProjectId] = useState<number | null>(null);

  // Bulk accept
  const [bulkThreshold, setBulkThreshold] = useState(80);
  const [bulkDecisionRaw, setBulkDecision] = useState('');
  const [bulkAccepting, setBulkAccepting] = useState(false);

  // Run full review / export
  const [startingRun, setStartingRun] = useState(false);
  const [exporting, setExporting] = useState(false);

  // One-click initial relevance pass (empty state): cost estimate + starter.
  const [estimate, setEstimate] = useState<ClassifyEstimate | null>(null);
  const [startingPass, setStartingPass] = useState(false);

  // Queue from this slice
  const [showQueueForm, setShowQueueForm] = useState(false);
  const [queueDecision, setQueueDecision] = useState('relevant');
  const [queueName, setQueueName] = useState('AI relevant ≥80%');
  const [queueCreating, setQueueCreating] = useState(false);

  // Load projects
  useEffect(() => {
    listReviewProjects(productionId).then(setProjects).catch(() => {});
  }, [productionId]);

  // Fetch the classification cost estimate for the empty-state offer. Only
  // relevant while there are no projects and a case description exists.
  useEffect(() => {
    if (projects.length > 0 || !caseContext) return;
    getClassifyEstimate(productionId).then(setEstimate).catch(() => {});
  }, [productionId, projects.length, caseContext]);

  const handleStartRelevancePass = async () => {
    setStartingPass(true);
    try {
      await startAutoClassification(productionId);
      const updated = await listReviewProjects(productionId);
      setProjects(updated);
      if (updated.length > 0) setActiveProjectId(updated[0].id);
    } catch (e) {
      showToast(`Could not start the relevance pass: ${e instanceof Error ? e.message : 'unknown error'}`, 'error');
    } finally {
      setStartingPass(false);
    }
  };

  // Sync activeProject from projects list when activeProjectId changes
  useEffect(() => {
    if (!activeProjectId) { setActiveProject(null); return; }
    const proj = projects.find(p => p.id === activeProjectId);
    if (proj) setActiveProject(proj);
  }, [activeProjectId, projects]);

  // Primitive views of the active project, so effects re-run on real changes only.
  const activeId = activeProject?.id ?? null;
  const activeStatus = activeProject?.status ?? null;
  const pendingBatches = activeProject?.pending_batches ?? 0;
  const waitingOnBatches = pendingBatches > 0;
  const pollStalled = activeId != null && stalledProjectId === activeId;
  const categoryNames = activeProject?.categories.map(c => c.name) ?? [];
  // A filter or bulk-accept category left over from another project means "all".
  const decisionFilter = categoryNames.includes(decisionFilterRaw) ? decisionFilterRaw : '';
  const bulkDecision = categoryNames.includes(bulkDecisionRaw) ? bulkDecisionRaw : '';
  const viewKey = `${activeId}|${activeStatus}|${sort}|${decisionFilter}`;
  const page = pageState.key === viewKey ? pageState.page : 1;
  const setPage = (p: number) => setPageState({ key: viewKey, page: p });

  // Load results when the project, its status, the sort, filter or page changes.
  const fetchResults = useCallback(async () => {
    if (activeId == null) { setResults(null); return; }
    const seq = ++fetchSeq.current;
    setLoading(true);
    try {
      const res = await listReviewResults(
        productionId, activeId, page, RESULTS_PER_PAGE, sort,
        { sample_only: activeStatus === 'reviewing_sample', decision_filter: decisionFilter || undefined },
      );
      if (seq === fetchSeq.current) setResults(res);
    } catch (e) {
      if (seq === fetchSeq.current) showToast(e instanceof Error ? e.message : 'Could not load results', 'error');
    } finally {
      if (seq === fetchSeq.current) setLoading(false);
    }
  }, [activeId, activeStatus, page, sort, decisionFilter, productionId]);

  useEffect(() => { fetchResults(); }, [fetchResults]);

  // Poll status while sampling/running. Each poll also lets the server apply
  // any finished AI batch. Every 3s for in-process runs; every 15s while
  // batches are out. Stops once the status is no longer sampling/running, or
  // when nothing is pending and nothing has moved for STALL_MS.
  useEffect(() => {
    if (activeId == null || !activeStatus || !PROCESSING_STATUSES.includes(activeStatus) || pollStalled) return;

    const projectId = activeId;
    let cancelled = false;
    let timer: number | undefined;
    let delay = waitingOnBatches ? BATCH_POLL_MS : POLL_MS;
    let lastSignature = '';
    let lastChangeAt = Date.now();

    const tick = async () => {
      try {
        const status = await getProjectStatus(productionId, projectId);
        if (cancelled) return;
        const pending = status.pending_batches ?? 0;
        const stillProcessing = PROCESSING_STATUSES.includes(status.status);

        if (!stillProcessing) {
          // Finished (or paused/failed): refresh the list before the status
          // change below ends this effect.
          try {
            const updated = await listReviewProjects(productionId);
            if (!cancelled) setProjects(updated);
          } catch { /* the progress fields below still update */ }
          if (cancelled) return;
        }

        // Only update the progress fields, don't replace the whole object
        setActiveProject(prev => prev && prev.id === projectId ? {
          ...prev,
          status: status.status,
          processed_documents: status.processed_documents,
          total_documents: status.total_documents,
          total_cost_tokens: status.total_cost_tokens,
          pending_batches: pending,
        } : prev);
        if (!stillProcessing) return;

        const signature = `${status.status}:${status.processed_documents}:${pending}`;
        if (signature !== lastSignature) {
          lastSignature = signature;
          lastChangeAt = Date.now();
        } else if (pending === 0 && Date.now() - lastChangeAt > STALL_MS) {
          setStalledProjectId(projectId);
          return;
        }
        delay = pending > 0 ? BATCH_POLL_MS : POLL_MS;
      } catch { /* transient — try again next tick */ }
      if (!cancelled) timer = window.setTimeout(tick, delay);
    };

    // First check soon after opening, then at the calm pace.
    timer = window.setTimeout(tick, POLL_MS);
    return () => { cancelled = true; window.clearTimeout(timer); };
  }, [activeId, activeStatus, waitingOnBatches, pollStalled, productionId]);

  const handleSelectProject = (p: ReviewProject) => {
    setActiveProjectId(p.id);
    setSelectedResult(null);
    setStalledProjectId(null);
  };

  const handleProjectCreated = async (project: ReviewProject) => {
    setShowSetup(false);
    setProjects(prev => [project, ...prev]);
    setActiveProjectId(project.id);
    setActiveProject(project);
    setStalledProjectId(null);
    // Auto-run sample
    try {
      await runSample(productionId, project.id);
      setActiveProject(prev => prev && prev.id === project.id ? { ...prev, status: 'sampling' } : prev);
    } catch (e) {
      showToast(`Could not start the sample: ${e instanceof Error ? e.message : 'unknown error'}`, 'error');
    }
  };

  const startFullRun = async (projectId: number) => {
    setStartingRun(true);
    try {
      await runFull(productionId, projectId);
      setStalledProjectId(null);
      setActiveProject(prev => prev && prev.id === projectId ? { ...prev, status: 'running' } : prev);
    } catch (e) {
      // The request may have been cut off while the run did start: pick up
      // whatever the server now says before reporting a failure.
      try {
        const updated = await listReviewProjects(productionId);
        setProjects(updated);
        const fresh = updated.find(p => p.id === projectId);
        // Only a run that did start: a sample still running means it did not.
        if (fresh && fresh.status === 'running') {
          setStalledProjectId(null);
          setActiveProject(prev => prev && prev.id === projectId ? { ...prev, ...fresh } : prev);
          return;
        }
      } catch { /* fall through to the error */ }
      showToast(`Could not start the review: ${e instanceof Error ? e.message : 'unknown error'}`, 'error');
    } finally {
      setStartingRun(false);
    }
  };

  const handleRunFull = async () => {
    if (!activeProject) return;
    const project = activeProject;
    if (project.scope) {
      // Scoped projects run through the batch API: confirm with the estimate.
      setStartingRun(true);
      let est: ReviewProjectEstimate | null = null;
      try {
        est = await getReviewProjectEstimate(productionId, project.id);
      } catch { /* no estimate — confirm without it */ }
      setStartingRun(false);
      const lines = ['Run the full review?', describeScope(project.scope)];
      if (est) {
        lines.push(
          `${est.doc_count.toLocaleString()} document${est.doc_count === 1 ? '' : 's'} to classify · estimated cost $${est.est_usd.toFixed(2)}`
          + (est.model ? ` (${est.model})` : ''),
        );
        if (est.no_text > 0) {
          lines.push(`${est.no_text.toLocaleString()} document${est.no_text === 1 ? ' has' : 's have'} no extracted text.`);
        }
      }
      lines.push('Results come back from the AI in batches; you can leave this page and come back.');
      if (!window.confirm(lines.join('\n\n'))) return;
    }
    await startFullRun(project.id);
  };

  const handleResume = async () => {
    if (!activeProject) return;
    await startFullRun(activeProject.id);
  };

  const handleExportCsv = async () => {
    if (!activeProject) return;
    setExporting(true);
    try {
      await exportReviewResultsCsv(productionId, activeProject.id, csvFilename(activeProject.name));
    } catch (e) {
      showToast(e instanceof Error ? e.message : 'Export failed', 'error');
    } finally {
      setExporting(false);
    }
  };

  const handlePause = async () => {
    if (!activeProject) return;
    await pauseRun(productionId, activeProject.id);
    setActiveProject(prev => prev ? { ...prev, status: 'paused' } : prev);
  };

  const handleDecision = async (decision: string) => {
    if (!selectedResult) return;
    try {
      const updated = await recordDecision(selectedResult.id, decision, decisionNote || undefined);
      setResults(prev => prev ? {
        ...prev,
        results: prev.results.map(r => r.id === updated.id ? updated : r),
      } : prev);
      setSelectedResult(updated);
      setDecisionNote('');
      // Auto-advance to next unreviewed
      if (results) {
        const nextIdx = results.results.findIndex(r => r.id === selectedResult.id) + 1;
        const next = results.results.slice(nextIdx).find(r => !r.attorney_decision);
        if (next) setSelectedResult(next);
      }
    } catch {
      showToast('Could not record decision', 'error');
    }
  };

  const handleMakePrimary = async (e: React.MouseEvent, id: number) => {
    e.stopPropagation();
    try {
      await updateReviewProject(productionId, id, { is_primary: true });
      const updated = await listReviewProjects(productionId);
      setProjects(updated);
      showToast('Primary project updated', 'success');
    } catch (err) {
      showToast(err instanceof Error ? err.message : 'Could not update primary project', 'error');
    }
  };

  const handleDelete = async (id: number) => {
    await deleteReviewProject(productionId, id);
    setProjects(prev => prev.filter(p => p.id !== id));
    if (activeProjectId === id) { setActiveProjectId(null); setResults(null); setSelectedResult(null); }
  };

  const handleBulkAccept = async () => {
    if (!activeProject) return;
    setBulkAccepting(true);
    try {
      const { accepted } = await bulkAcceptResults(productionId, activeProject.id, bulkThreshold, bulkDecision || undefined);
      showToast(`Accepted ${accepted} suggestions`, 'success');
      await fetchResults();
      const updated = await listReviewProjects(productionId);
      setProjects(updated);
    } catch (e) {
      showToast(e instanceof Error ? e.message : 'Bulk accept failed', 'error');
    } finally {
      setBulkAccepting(false);
    }
  };

  const openQueueForm = () => {
    const decision = queueDecision || 'relevant';
    setQueueName(`AI ${decision} ≥80%`);
    setShowQueueForm(true);
  };

  const handleQueueDecisionChange = (decision: string) => {
    setQueueDecision(decision);
    setQueueName(`AI ${decision} ≥80%`);
  };

  const handleCreateQueueFromSlice = async () => {
    if (!activeProject) return;
    setQueueCreating(true);
    try {
      await createQueue(productionId, queueName.trim() || `AI ${queueDecision} ≥80%`, '', '', {
        ai: { project_id: activeProject.id, decision: queueDecision, min_confidence: 80, exclude_decided: true },
      });
      showToast(`Queue "${queueName.trim() || queueDecision}" created`, 'success');
      setShowQueueForm(false);
      onQueueCreated?.();
    } catch (e) {
      showToast(e instanceof Error ? e.message : 'Could not create queue', 'error');
    } finally {
      setQueueCreating(false);
    }
  };

  const isProcessing = activeProject && PROCESSING_STATUSES.includes(activeProject.status);
  const progressPct = activeProject && activeProject.total_documents > 0
    ? Math.round((activeProject.processed_documents / activeProject.total_documents) * 100) : 0;

  // Compute agreement rate from all results (not just current page)
  const agreementRate = results?.agreement_rate;
  const totalPages = results ? Math.max(1, Math.ceil(results.total / (results.per_page || RESULTS_PER_PAGE))) : 1;

  const pager = results && results.total > 0 && (
    <div style={{ display: 'flex', alignItems: 'center', gap: 'var(--space-2)', fontSize: 'var(--text-xs)', color: 'var(--color-neutral-500)' }}>
      <span>{results.total.toLocaleString()} result{results.total === 1 ? '' : 's'}</span>
      {totalPages > 1 && (
        <>
          <button type="button" className="btn btn-ghost btn-xs" disabled={loading || page <= 1}
            onClick={() => setPage(page - 1)}>
            &larr; Prev
          </button>
          <span style={{ fontVariantNumeric: 'tabular-nums' }}>Page {page} of {totalPages}</span>
          <button type="button" className="btn btn-ghost btn-xs" disabled={loading || page >= totalPages}
            onClick={() => setPage(page + 1)}>
            Next &rarr;
          </button>
        </>
      )}
    </div>
  );

  return (
    <div className="review-lane" style={{ display: 'flex', flexDirection: 'column', height: '100%' }}>
      {/* Lane toolbar */}
      <div style={{
        display: 'flex', alignItems: 'center', justifyContent: 'space-between',
        padding: 'var(--space-2) var(--space-3)', borderBottom: '1px solid var(--color-neutral-200)',
      }}>
        <span style={{ fontSize: 'var(--text-sm)', fontWeight: 600, color: 'var(--color-neutral-500)' }}>Smart Review</span>
        <button className="btn btn-primary btn-sm" onClick={() => setShowSetup(true)}>
          + New Review Project
        </button>
      </div>

      <div style={{ display: 'flex', flex: 1, overflow: 'hidden' }}>
        {/* Left: Project list */}
        <div style={{ width: 280, borderRight: '1px solid var(--color-neutral-200)', overflow: 'auto', padding: 'var(--space-3)' }}>
          <div style={{ fontSize: 'var(--text-xs)', fontWeight: 600, color: 'var(--color-neutral-500)', textTransform: 'uppercase', letterSpacing: '0.06em', marginBottom: 'var(--space-2)' }}>
            Review Projects
          </div>
          {projects.map(p => (
            <div key={p.id} onClick={() => handleSelectProject(p)} style={{
              padding: 'var(--space-2) var(--space-3)', borderRadius: 'var(--radius-md)', cursor: 'pointer',
              background: activeProjectId === p.id ? 'var(--color-neutral-100)' : 'transparent',
              marginBottom: 'var(--space-1)',
            }}>
              <div style={{ fontSize: 'var(--text-sm)', fontWeight: 600, display: 'flex', alignItems: 'center', gap: 'var(--space-2)' }}>
                {p.name}
                {p.is_primary && <span className="badge badge-blue">Primary</span>}
              </div>
              <div style={{ fontSize: 'var(--text-xs)', color: 'var(--color-neutral-400)', display: 'flex', alignItems: 'center', gap: 'var(--space-2)' }}>
                <span style={{ textTransform: 'capitalize' }}>{p.status.replace(/_/g, ' ')}</span>
                {p.decision_breakdown && (
                  <span>{Object.values(p.decision_breakdown).reduce((a, b) => a + b, 0)} docs</span>
                )}
                {!p.is_primary && (
                  <button type="button" className="btn btn-ghost btn-xs" onClick={e => handleMakePrimary(e, p.id)}>
                    Make primary
                  </button>
                )}
              </div>
            </div>
          ))}
          {projects.length === 0 && (
            <div style={{ fontSize: 'var(--text-sm)', color: 'var(--color-neutral-400)', padding: 'var(--space-4)', textAlign: 'center' }}>
              No review projects yet
            </div>
          )}
        </div>

        {/* Center: Results queue */}
        <div style={{ flex: 1, overflow: 'auto', padding: 'var(--space-3)' }}>
          {!activeProject ? (
            projects.length === 0 && caseContext ? (
              <div style={{ maxWidth: 480, margin: 'var(--space-8) auto', textAlign: 'center' }}>
                <div style={{ fontSize: 'var(--text-xl)', marginBottom: 'var(--space-2)' }}>
                  <span className="brief-ai-mark">✦</span>
                </div>
                <h2 style={{ margin: '0 0 var(--space-2)', fontFamily: 'var(--font-serif)', fontSize: 'var(--text-lg)' }}>
                  Run the initial relevance pass
                </h2>
                <p style={{ fontSize: 'var(--text-sm)', color: 'var(--color-neutral-600)', marginBottom: 'var(--space-3)' }}>
                  The AI classifies every document against your case description — relevant,
                  key document, not relevant, or needs review. You vet each call, and accepted
                  suggestions become ordinary tags.
                </p>
                {estimate && (
                  <p style={{ fontSize: 'var(--text-xs)', color: 'var(--color-neutral-500)', marginBottom: 'var(--space-3)' }}>
                    {estimate.doc_count} documents · estimated cost ${estimate.est_usd.toFixed(2)}
                  </p>
                )}
                <button className="btn btn-primary" onClick={handleStartRelevancePass} disabled={startingPass}>
                  {startingPass ? 'Starting…' : '✦ Start relevance pass'}
                </button>
                <p style={{ fontSize: 'var(--text-xs)', color: 'var(--color-neutral-400)', marginTop: 'var(--space-3)' }}>
                  Or create a custom review project with your own criteria and categories.
                </p>
              </div>
            ) : (
              <div style={{ textAlign: 'center', padding: 'var(--space-8)', color: 'var(--color-neutral-400)' }}>
                Select a review project or create a new one
              </div>
            )
          ) : (
            <>
              {/* Project header */}
              <div style={{ display: 'flex', alignItems: 'center', gap: 'var(--space-3)', marginBottom: 'var(--space-3)' }}>
                <div style={{ flex: 1 }}>
                  <h2 style={{ margin: 0, fontFamily: 'var(--font-serif)', fontSize: 'var(--text-lg)' }}>{activeProject.name}</h2>
                  {activeProject.scope && (
                    <div style={{ fontSize: 'var(--text-xs)', color: 'var(--color-neutral-500)' }}>
                      {describeScope(activeProject.scope)}
                    </div>
                  )}
                  <div style={{ fontSize: 'var(--text-xs)', color: 'var(--color-neutral-400)' }}>
                    {activeProject.processed_documents} / {activeProject.total_documents} documents
                    {activeProject.total_cost_tokens > 0 && ` · ${(activeProject.total_cost_tokens / 1000).toFixed(1)}K tokens`}
                    {agreementRate != null && ` · ${Math.round(agreementRate * 100)}% agreement`}
                    {activeProject.sample_agreement_rate != null && agreementRate == null && ` · ${Math.round(activeProject.sample_agreement_rate * 100)}% agreement`}
                    {activeProject.model && ` · Model: ${activeProject.model}`}
                  </div>
                </div>
                {(activeProject.status === 'reviewing_sample'
                  || (activeProject.scope && activeProject.status === 'sampling')) && (
                  <button className="btn btn-primary btn-sm" onClick={handleRunFull} disabled={startingRun}>
                    {startingRun ? 'Starting…' : activeProject.scope ? 'Run Full Review' : 'Run Full Corpus'}
                  </button>
                )}
                {isProcessing && (
                  <button className="btn btn-secondary btn-sm" onClick={handlePause}>Pause</button>
                )}
                {activeProject.status === 'paused' && (
                  <button className="btn btn-primary btn-sm" onClick={handleResume} disabled={startingRun}>Resume</button>
                )}
                <button className="btn btn-secondary btn-sm" onClick={handleExportCsv} disabled={exporting}
                  title="Download every AI decision in this project as a spreadsheet">
                  {exporting ? 'Exporting…' : 'Export results (CSV)'}
                </button>
                <button className="btn btn-ghost btn-sm" style={{ color: 'var(--color-danger-500)' }}
                  onClick={() => handleDelete(activeProject.id)}>Delete</button>
              </div>

              {/* Results header: bulk accept + queue-from-slice */}
              <div style={{
                display: 'flex', alignItems: 'center', flexWrap: 'wrap', gap: 'var(--space-3)',
                padding: 'var(--space-2) var(--space-3)', marginBottom: 'var(--space-3)',
                background: 'var(--color-neutral-50)', border: '1px solid var(--color-neutral-200)', borderRadius: 'var(--radius-md)',
              }}>
                <div style={{ display: 'flex', alignItems: 'center', gap: 'var(--space-2)', fontSize: 'var(--text-sm)' }}>
                  <span>Bulk accept</span>
                  <select className="input input-sm" aria-label="Bulk accept category" value={bulkDecision}
                    onChange={e => setBulkDecision(e.target.value)} style={{ width: 'auto' }}>
                    <option value="">All categories</option>
                    {activeProject.categories.filter(c => c.name !== 'needs_review').map(c => (
                      <option key={c.name} value={c.name}>{c.name}</option>
                    ))}
                  </select>
                  <span>&ge;</span>
                  <input
                    type="number" className="input" min={0} max={100}
                    value={bulkThreshold}
                    onChange={e => setBulkThreshold(Math.max(1, Number(e.target.value) || 0))}
                    style={{ width: 64, padding: '2px 6px' }}
                  />
                  <span>%</span>
                  <button className="btn btn-secondary btn-sm" disabled={bulkAccepting} onClick={handleBulkAccept}>
                    {bulkAccepting ? 'Accepting…' : 'Bulk accept'}
                  </button>
                </div>

                <div style={{ display: 'flex', alignItems: 'center', gap: 'var(--space-2)' }}>
                  {!showQueueForm ? (
                    <button className="btn btn-ghost btn-sm" onClick={openQueueForm}>
                      &rarr; Queue from this slice
                    </button>
                  ) : (
                    <div style={{ display: 'flex', alignItems: 'center', gap: 'var(--space-2)', fontSize: 'var(--text-sm)' }}>
                      <select className="input" value={queueDecision} onChange={e => handleQueueDecisionChange(e.target.value)} style={{ padding: '2px 6px' }}>
                        {activeProject.categories.map(c => (
                          <option key={c.name} value={c.name}>{c.name}</option>
                        ))}
                        {!activeProject.categories.some(c => c.name === 'relevant') && (
                          <option value="relevant">relevant</option>
                        )}
                      </select>
                      <input
                        type="text" className="input" value={queueName}
                        onChange={e => setQueueName(e.target.value)}
                        style={{ width: 200, padding: '2px 6px' }}
                      />
                      <button className="btn btn-primary btn-sm" disabled={queueCreating} onClick={handleCreateQueueFromSlice}>
                        {queueCreating ? 'Creating…' : 'Create'}
                      </button>
                      <button className="btn btn-ghost btn-sm" onClick={() => setShowQueueForm(false)}>Cancel</button>
                    </div>
                  )}
                </div>
              </div>

              {/* Progress bar */}
              {isProcessing && (
                <div style={{ height: 4, background: 'var(--color-neutral-200)', borderRadius: 2, marginBottom: 'var(--space-3)' }}>
                  <div style={{ height: '100%', width: `${progressPct}%`, background: 'var(--color-brand-500)', borderRadius: 2, transition: 'width 0.3s' }} />
                </div>
              )}

              {/* AI batches out: results arrive in minutes, not seconds */}
              {isProcessing && pendingBatches > 0 && !pollStalled && (
                <div role="status" style={{ fontSize: 'var(--text-sm)', color: 'var(--color-neutral-600)', marginBottom: 'var(--space-3)' }}>
                  Waiting for the AI's results — usually a few minutes; you can leave this page and come back.
                </div>
              )}
              {isProcessing && pollStalled && (
                <div role="status" style={{ display: 'flex', alignItems: 'center', gap: 'var(--space-2)', fontSize: 'var(--text-sm)', color: 'var(--color-neutral-600)', marginBottom: 'var(--space-3)' }}>
                  No progress in the last few minutes.
                  <button type="button" className="btn btn-ghost btn-xs" onClick={() => setStalledProjectId(null)}>
                    Check again
                  </button>
                </div>
              )}

              {/* Sort, filter and paging */}
              <div style={{ display: 'flex', alignItems: 'center', flexWrap: 'wrap', gap: 'var(--space-2)', marginBottom: 'var(--space-2)', fontSize: 'var(--text-xs)' }}>
                {[
                  { value: 'confidence_asc', label: 'Least confident' },
                  { value: 'confidence_desc', label: 'Most confident' },
                  { value: 'decision', label: 'By decision' },
                ].map(s => (
                  <button key={s.value} onClick={() => setSort(s.value)}
                    className={`btn btn-sm ${sort === s.value ? 'btn-secondary' : 'btn-ghost'}`}>
                    {s.label}
                  </button>
                ))}
                <select className="input input-sm" aria-label="Show AI decision" value={decisionFilter}
                  onChange={e => setDecisionFilter(e.target.value)} style={{ width: 'auto' }}>
                  <option value="">All decisions</option>
                  {activeProject.categories.map(c => (
                    <option key={c.name} value={c.name}>{c.name}</option>
                  ))}
                </select>
                <div style={{ marginLeft: 'auto' }}>{pager}</div>
              </div>

              {/* Results list */}
              {loading ? (
                <div className="loading-center"><span className="spinner spinner-md" /> Loading results…</div>
              ) : results?.results.length === 0 ? (
                <div style={{ textAlign: 'center', padding: 'var(--space-8)', color: 'var(--color-neutral-400)' }}>
                  {isProcessing ? 'Processing documents...' : decisionFilter ? `No ${decisionFilter} results` : 'No results yet'}
                </div>
              ) : results?.results.map(r => (
                <div key={r.id} onClick={() => setSelectedResult(r)} style={{
                  padding: 'var(--space-2) var(--space-3)', borderRadius: 'var(--radius-md)', cursor: 'pointer',
                  border: '1px solid var(--color-neutral-200)', marginBottom: 'var(--space-1-5)',
                  background: selectedResult?.id === r.id ? 'var(--color-neutral-50)' : 'white',
                  display: 'flex', alignItems: 'center', gap: 'var(--space-3)',
                }}>
                  <span style={{
                    fontSize: 'var(--text-xs)', fontWeight: 700, padding: '2px 8px', borderRadius: 'var(--radius-sm)',
                    color: '#fff', background: getCategoryStyle(activeProject.categories, r.ai_decision).color,
                    whiteSpace: 'nowrap',
                  }}>
                    {getCategoryStyle(activeProject.categories, r.ai_decision).label}
                  </span>
                  <span style={{ fontSize: 'var(--text-xs)', color: 'var(--color-neutral-500)', width: 30, textAlign: 'center' }}>
                    {r.confidence_score}%
                  </span>
                  <div style={{ flex: 1, minWidth: 0 }}>
                    <div style={{ fontSize: 'var(--text-sm)', fontWeight: 500 }}>{r.title || r.bates_begin}</div>
                    <div style={{ fontSize: 'var(--text-xs)', color: 'var(--color-neutral-400)', whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' }}>
                      {r.reasoning}
                    </div>
                  </div>
                  {r.attorney_decision && (
                    <span style={{ fontSize: 'var(--text-xs)', color: r.attorney_decision === 'agree' ? 'var(--color-success-600)' : 'var(--color-warning-600)' }}>
                      {r.attorney_decision === 'agree' ? '✓' : '✎'}
                    </span>
                  )}
                </div>
              ))}
              {!loading && totalPages > 1 && (
                <div style={{ display: 'flex', justifyContent: 'flex-end', marginTop: 'var(--space-2)' }}>{pager}</div>
              )}
            </>
          )}
        </div>

        {/* Right: Review panel */}
        {selectedResult && activeProject && (
          <div style={{ width: 400, borderLeft: '1px solid var(--color-neutral-200)', overflow: 'auto', padding: 'var(--space-3)', display: 'flex', flexDirection: 'column', gap: 'var(--space-3)' }}>
            {/* AI Decision */}
            <div>
              <span style={{
                fontSize: 'var(--text-sm)', fontWeight: 700, padding: '4px 12px', borderRadius: 'var(--radius-md)',
                color: '#fff', background: getCategoryStyle(activeProject.categories, selectedResult.ai_decision).color,
              }}>
                {getCategoryStyle(activeProject.categories, selectedResult.ai_decision).label} — {selectedResult.confidence_score}%
              </span>
            </div>

            {/* Document info */}
            <div>
              <div style={{ fontSize: 'var(--text-sm)', fontWeight: 600 }}>{selectedResult.title || selectedResult.bates_begin}</div>
              <button className="btn btn-ghost btn-sm" style={{ padding: 0, fontSize: 'var(--text-xs)' }}
                onClick={() => onViewDocument(selectedResult.document_id, selectedResult.key_excerpts.map(e => e.text))}>
                View document →
              </button>
            </div>

            {/* Reasoning */}
            <div>
              <div style={{ fontSize: 'var(--text-xs)', fontWeight: 600, color: 'var(--color-neutral-500)', textTransform: 'uppercase', marginBottom: 'var(--space-1)' }}>Reasoning</div>
              <div style={{ fontSize: 'var(--text-sm)', lineHeight: 1.5 }}>{selectedResult.reasoning}</div>
            </div>

            {/* Key excerpts */}
            {selectedResult.key_excerpts.length > 0 && (
              <div>
                <div style={{ fontSize: 'var(--text-xs)', fontWeight: 600, color: 'var(--color-neutral-500)', textTransform: 'uppercase', marginBottom: 'var(--space-1)' }}>Key Excerpts</div>
                {selectedResult.key_excerpts.map((ex, i) => (
                  <div key={i} onClick={() => onViewDocument(selectedResult.document_id, [ex.text])} style={{
                    fontSize: 'var(--text-sm)', padding: 'var(--space-2)', background: 'var(--color-warning-50)',
                    borderLeft: '3px solid var(--color-warning-400)', borderRadius: 'var(--radius-sm)',
                    marginBottom: 'var(--space-1)', cursor: 'pointer',
                  }}>
                    "{ex.text}"
                    <div style={{ fontSize: 'var(--text-xs)', color: 'var(--color-warning-600)', marginTop: 2 }}>Click to view in document</div>
                  </div>
                ))}
              </div>
            )}

            {/* Considerations */}
            {selectedResult.considerations && (
              <div>
                <div style={{ fontSize: 'var(--text-xs)', fontWeight: 600, color: 'var(--color-neutral-500)', textTransform: 'uppercase', marginBottom: 'var(--space-1)' }}>Considerations</div>
                <div style={{ fontSize: 'var(--text-sm)', color: 'var(--color-neutral-600)', fontStyle: 'italic' }}>{selectedResult.considerations}</div>
              </div>
            )}

            {/* Attorney decision */}
            <div style={{ borderTop: '1px solid var(--color-neutral-200)', paddingTop: 'var(--space-3)' }}>
              {selectedResult.attorney_decision ? (
                <div style={{ fontSize: 'var(--text-sm)', color: 'var(--color-neutral-500)' }}>
                  Decision: <strong>{selectedResult.attorney_decision.replace(/_/g, ' ')}</strong>
                  {selectedResult.attorney_note && <div style={{ marginTop: 'var(--space-1)' }}>Note: {selectedResult.attorney_note}</div>}
                </div>
              ) : (
                <>
                  <textarea className="input" placeholder="Optional note..." rows={2}
                    value={decisionNote} onChange={e => setDecisionNote(e.target.value)}
                    style={{ marginBottom: 'var(--space-2)', resize: 'none' }} />
                  <div style={{ display: 'flex', gap: 'var(--space-2)', flexWrap: 'wrap' }}>
                    <button className="btn btn-sm" style={{ flex: 1, background: 'var(--color-success-600)', color: '#fff', border: 'none', minWidth: 80 }}
                      onClick={() => handleDecision('agree')}>
                      Agree
                    </button>
                    {activeProject.categories
                      .filter(c => c.name !== selectedResult.ai_decision && c.name !== 'needs_review')
                      .map(c => (
                        <button key={c.name} className="btn btn-sm" style={{
                          flex: 1, background: CAT_COLORS[c.color] || 'var(--color-neutral-500)', color: '#fff', border: 'none', minWidth: 80,
                        }} onClick={() => handleDecision(`override_${c.name}`)}>
                          {c.name.replace(/_/g, ' ').replace(/\b\w/g, ch => ch.toUpperCase())}
                        </button>
                      ))
                    }
                  </div>
                </>
              )}
            </div>
          </div>
        )}
      </div>

      {showSetup && <ReviewProjectSetup productionId={productionId} docCount={docCount} onCreated={handleProjectCreated} onCancel={() => setShowSetup(false)} />}
    </div>
  );
}
