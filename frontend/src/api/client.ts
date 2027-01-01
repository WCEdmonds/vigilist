import { auth } from '../firebase';
import type {
  AIReviewResult, Annotation, BatchDocument, BatesCandidates, CaseRole, ChipEntity, ClassifyEstimate, ClusterDocument, ClusterInfo, ConversationDetail, ConversationSummary, DashboardStats, DocEntity, DocumentDetail, DocumentTagEntry, EmailView, DuplicateEntry, EntityConnections, EntityListPage, EntityMentionsPage, EntityProfile, EntityRenameResult,
  DatePrecision, EventEditResult, FamilyThread, GraphData,
  AiEstimate, AwaitingIngest, IngestJob, MergeSuggestion, NoteEntry, PaginatedAuditLogs, PaginatedDocuments, PaginatedReviewResults, PendingInviteEntry,
  PipelineInfo, PipelineStatus, ProductionAccessEntry, ProductionInfo, QCContext, QCStats, ReviewBatch, ReviewCategory, ReviewProject, ReviewProjectEstimate, ReviewProjectStatus, ReviewQueue, ReviewScopeInput, SavedSearch,
  SearchResponse, SearchResult, Tag, TimelinePage, TimelineReviewStatus,
  SearchExtras, BulkTagByQueryBody, BulkTagDryRun, BulkTagApplied,
  BulkUntagByQueryBody, BulkUntagDryRun, BulkUntagApplied,
  PrivilegeDisposition, PrivilegeLogRow, FolderInfo, FolderAddResult, BulkTagQuery,
  Redaction, RedactionBox, RedactionQc, ImagingStatus, PreparePagesResult,
} from '../types';

/**
 * Base URL for the AI chat stream. In prod the app talks to the backend
 * through Firebase Hosting's rewrite proxy, which buffers responses and
 * enforces a hard 60s timeout — a tool-using chat turn can exceed that,
 * surfacing as an HTTP 502 even though Cloud Run finishes fine. The chat
 * stream therefore calls the Cloud Run service directly (its CORS config
 * allows the app's domains), which also restores real token streaming.
 * Local dev keeps the relative path through the Vite proxy.
 */
const CHAT_STREAM_BASE = import.meta.env.PROD
  ? 'https://vigilist-api-lhxvmrbzoa-uc.a.run.app'
  : '';

export async function request<T>(url: string, options?: RequestInit): Promise<T> {
  const headers: Record<string, string> = {};

  // Add Firebase Bearer token if user is logged in
  const currentUser = auth.currentUser;
  if (currentUser) {
    const token = await currentUser.getIdToken();
    headers['Authorization'] = `Bearer ${token}`;
  }

  // Merge with any provided headers
  if (options?.headers) {
    Object.assign(headers, options.headers);
  }

  const res = await fetch(url, { ...options, headers });
  if (res.status === 401) {
    throw new Error('Unauthorized');
  }
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new Error(body.detail || `HTTP ${res.status}`);
  }
  return res.json();
}

const json = (body: unknown) => ({
  method: 'POST' as const,
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify(body),
});

// ── Documents ──

export function getRandomDocument(productionId?: number): Promise<{ id: string }> {
  const params = new URLSearchParams();
  if (productionId) params.set('production_id', String(productionId));
  return request(`/api/documents/random?${params}`);
}


export function listDocuments(page = 1, perPage = 50, productionId?: number, tagId?: number, fileType?: string, sort = 'bates', clusterId?: number, aiDecision?: string, sourceParty?: string, sourceType?: string, folderId?: number, entityId?: string) {
  const params = new URLSearchParams({ page: String(page), per_page: String(perPage), sort });
  if (productionId) params.set('production_id', String(productionId));
  if (tagId) params.set('tag_id', String(tagId));
  if (fileType) params.set('file_type', fileType);
  if (clusterId) params.set('cluster_id', String(clusterId));
  if (aiDecision) params.set('ai_decision', aiDecision);
  if (sourceParty) params.set('source_party', sourceParty);
  if (sourceType) params.set('source_type', sourceType);
  if (folderId) params.set('folder_id', String(folderId));
  if (entityId) params.set('entity_id', entityId);
  return request<PaginatedDocuments>(`/api/documents?${params}`);
}

// ── Redactions ──

export const listRedactions = (docId: string) =>
  request<Redaction[]>(`/api/documents/${docId}/redactions`);

export const createRedaction = (docId: string, box: RedactionBox & { note?: string | null }) =>
  request<Redaction>(`/api/documents/${docId}/redactions`, json(box));

export const updateRedaction = (
  id: number,
  patch: Partial<Pick<Redaction, 'x_pct' | 'y_pct' | 'w_pct' | 'h_pct' | 'reason_code' | 'note'>>,
) => request<Redaction>(`/api/redactions/${id}`, { ...json(patch), method: 'PUT' });

export const deleteRedaction = (id: number) =>
  request<{ ok: boolean }>(`/api/redactions/${id}`, { method: 'DELETE' });

export const getRedactionQc = (docId: string) =>
  request<RedactionQc>(`/api/documents/${docId}/redaction-qc`);

export const decideRedactionQc = (docId: string, decision: 'approved' | 'rejected', note?: string) =>
  request(`/api/documents/${docId}/redaction-qc`, json({ decision, note: note || null }));

// ── Imaging (prepare pages for redaction) ──

export const preparePages = (docId: string) =>
  request<{ imaging_status: ImagingStatus }>(`/api/documents/${docId}/prepare-pages`, json({}));

export const preparePagesBulk = (
  productionId: number,
  target: { doc_ids: string[] } | { query: BulkTagQuery },
) => request<PreparePagesResult>(`/api/productions/${productionId}/prepare-pages`,
  json({ ...target, include_attachments: true }));

export const unlockProductionSet = (setId: number) =>
  request<ProductionSetInfo>(`/api/production-sets/${setId}/unlock`, json({}));

// ── Folders ──

export const listFolders = (productionId: number) =>
  request<FolderInfo[]>(`/api/productions/${productionId}/folders`);

export const createFolder = (productionId: number, name: string) =>
  request<FolderInfo>(`/api/productions/${productionId}/folders`, json({ name }));

export const deleteFolder = (folderId: number) =>
  request<{ ok: boolean }>(`/api/folders/${folderId}`, { method: 'DELETE' });

/** Explicit documents or everything matching a search, plus attachments. */
export const addToFolder = (
  folderId: number,
  target: { doc_ids: string[] } | { query: BulkTagQuery },
) => request<FolderAddResult>(`/api/folders/${folderId}/documents`, json({ ...target, include_attachments: true }));

export const removeFromFolder = (folderId: number, docIds: string[]) =>
  request<{ removed: number; document_count: number }>(
    `/api/folders/${folderId}/documents/remove`, json({ doc_ids: docIds }));

export const getSourceParties = (productionId: number) =>
  request<{ source_parties: string[]; undesignated: number }>(`/api/documents/source-parties?production_id=${productionId}`);

/** Distinct metadata field names (load-file columns) in a production. */
export const getMetadataKeys = (productionId: number) =>
  request<string[]>(`/api/documents/metadata-keys?production_id=${productionId}`);

export const designateSources = (productionId: number, sourceType: 'collection' | 'received', sourceParty?: string) =>
  request<{ updated: number }>(`/api/productions/${productionId}/source-designation`, json({
    source_type: sourceType,
    source_party: sourceParty || null,
    only_undesignated: true,
  }));

export const getDocument = (id: string) =>
  request<DocumentDetail>(`/api/documents/${id}`);

export const getDocumentEmail = (id: string) =>
  request<EmailView>(`/api/documents/${id}/email`);

export const getDocumentNav = (id: string, productionId?: number) =>
  request<{ prev_id: string | null; next_id: string | null }>(
    `/api/documents/${id}/nav${productionId ? `?production_id=${productionId}` : ''}`
  );

/** Jump targets for a typed document number. Unlike getByBates (which
 *  resolves a complete Bates for an AI citation and must stay exact), this
 *  matches the trailing number too, and returns every candidate rather than
 *  silently picking one. */
export function getBatesCandidates(q: string, productionId?: number) {
  const params = new URLSearchParams({ q });
  if (productionId) params.set('production_id', String(productionId));
  return request<BatesCandidates>(`/api/documents/bates-candidates?${params}`);
}

export function getByBates(bates: string, productionId?: number) {
  const params = new URLSearchParams({ bates });
  if (productionId) params.set('production_id', String(productionId));
  return request<DocumentDetail>(`/api/documents/by-bates?${params}`);
}


const _imageBlobCache = new Map<string, string>();

/** redacted: the page as it will be produced (boxes burned in by the server). */
/** version: bump when the document's redactions change, so a cached burn-in isn't reused. */
export async function fetchImageBlob(docId: string, pageNum: number, width?: number, redacted = false, version = 0): Promise<string> {
  const key = `${docId}:${pageNum}:${width || 'full'}:${redacted ? `r${version}` : 'o'}`;
  const cached = _imageBlobCache.get(key);
  if (cached) return cached;

  const headers: Record<string, string> = {};
  const currentUser = auth.currentUser;
  if (currentUser) {
    const token = await currentUser.getIdToken();
    headers['Authorization'] = `Bearer ${token}`;
  }
  const qs = new URLSearchParams();
  if (width) qs.set('w', String(width));
  if (redacted) qs.set('redacted', '1');
  const params = qs.toString() ? `?${qs}` : '';
  const res = await fetch(`/api/documents/${docId}/image/${pageNum}${params}`, { headers });
  if (!res.ok) throw new Error(`Image fetch failed: ${res.status}`);
  const blob = await res.blob();
  const url = URL.createObjectURL(blob);
  _imageBlobCache.set(key, url);
  if (_imageBlobCache.size > 200) {
    const oldest = _imageBlobCache.keys().next().value!;
    URL.revokeObjectURL(_imageBlobCache.get(oldest)!);
    _imageBlobCache.delete(oldest);
  }
  return url;
}


export function updateDocTitle(docId: string, title: string): Promise<{ ok: boolean; title: string | null }> {
  return request(`/api/documents/${docId}/title`, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ title }) });
}

export function getNativeUrl(docId: string, download = false): Promise<{ url: string; extension: string; filename: string }> {
  const qs = download ? '?download=true' : '';
  return request(`/api/documents/${docId}/native-url${qs}`);
}

export async function fetchDocumentPdf(docId: string): Promise<Blob> {
  const headers: Record<string, string> = {};
  const currentUser = auth.currentUser;
  if (currentUser) {
    const token = await currentUser.getIdToken();
    headers['Authorization'] = `Bearer ${token}`;
  }
  const res = await fetch(`/api/documents/${docId}/pdf`, { headers });
  if (!res.ok) {
    let detail = `${res.status} ${res.statusText}`;
    try {
      const body = await res.json();
      if (body?.detail) detail = body.detail;
    } catch {
      /* Response body not JSON — use default error detail */
    }
    throw new Error(detail);
  }
  return res.blob();
}


export async function fetchBulkZip(docIds: string[]): Promise<Blob> {
  const headers: Record<string, string> = { 'Content-Type': 'application/json' };
  const currentUser = auth.currentUser;
  if (currentUser) {
    const token = await currentUser.getIdToken();
    headers['Authorization'] = `Bearer ${token}`;
  }
  const res = await fetch('/api/documents/bulk-zip', {
    method: 'POST',
    headers,
    body: JSON.stringify({ document_ids: docIds }),
  });
  if (!res.ok) {
    let detail = `${res.status} ${res.statusText}`;
    try {
      const body = await res.json();
      if (body?.detail) detail = body.detail;
    } catch {
      /* Response body not JSON — use default error detail */
    }
    throw new Error(detail);
  }
  return res.blob();
}


// ── Search ──

/** Date filters are whole days in the reviewer's own timezone, not UTC. */
export const browserTimeZone = () => Intl.DateTimeFormat().resolvedOptions().timeZone;

export async function searchDocuments(
  q: string,
  page = 1,
  perPage = 50,
  sort = 'relevance',
  productionId?: number,
  metadata?: Record<string, string>,
  mode?: 'fulltext' | 'semantic',
  fileType?: string,
  sourceParty?: string,
  sourceType?: string,
  extras?: SearchExtras,
  folderId?: number,
  entityId?: string,
  tagId?: number,
): Promise<SearchResponse> {
  const params = new URLSearchParams({ q, page: String(page), per_page: String(perPage), sort });
  if (productionId) params.set('production_id', String(productionId));
  if (metadata && Object.keys(metadata).length > 0) {
    params.set('metadata', JSON.stringify(metadata));
  }
  if (mode) params.set('mode', mode);
  if (fileType) params.set('file_type', fileType);
  if (sourceParty) params.set('source_party', sourceParty);
  if (sourceType) params.set('source_type', sourceType);
  if (extras?.email && extras.email.address.trim()) {
    params.set('email_address', extras.email.address.trim());
    params.set('email_scope', extras.email.scope);
  }
  if (extras?.dateFrom) params.set('date_from', extras.dateFrom);
  if (extras?.dateTo) params.set('date_to', extras.dateTo);
  if (extras?.dateFrom || extras?.dateTo) params.set('tz', browserTimeZone());
  if (folderId) params.set('folder_id', String(folderId));
  if (entityId) params.set('entity_id', entityId);
  if (tagId) params.set('tag_id', String(tagId));
  return request<SearchResponse>(`/api/search?${params}`);
}

// ── Tags ──

// Global tags plus the custom tags of this matter only.
export const getTags = (productionId: number, category?: string) => {
  const params = new URLSearchParams({ production_id: String(productionId) });
  if (category) params.set('category', category);
  return request<Tag[]>(`/api/tags?${params}`);
};

// New tags belong to the matter they are made in.
export const createTag = (productionId: number, data: { name: string; category: string; color?: string; keyboard_shortcut?: string; designation?: string }) =>
  request<Tag>('/api/tags', json({ ...data, production_id: productionId }));


// family: code the parent email and its attachments together.
export const applyTags = (docId: string, tagIds: number[], family = false) =>
  request<DocumentTagEntry[]>(`/api/documents/${docId}/tags`, json({ tag_ids: tagIds, family }));

/** Current tags of the rows on screen, keyed by document id (documents the
 *  caller cannot open are left out). */
export const getTagsForDocuments = (docIds: string[]) =>
  request<{ tags: Record<string, Tag[]> }>('/api/documents/tags-lookup', json({ document_ids: docIds }));

export const removeTag = (docId: string, tagId: number, family = false) =>
  request(`/api/documents/${docId}/tags/${tagId}${family ? '?family=true' : ''}`, { method: 'DELETE' });

export const bulkTag = (docIds: string[], tagIds: number[]) =>
  request<{ tagged: number }>('/api/documents/bulk-tag', json({ doc_ids: docIds, tag_ids: tagIds }));

export const bulkTagDryRun = (body: Omit<BulkTagByQueryBody, 'dry_run'>) =>
  request<BulkTagDryRun>('/api/documents/bulk-tag-by-query', json({ ...body, dry_run: true }));

export const bulkTagApply = (body: Omit<BulkTagByQueryBody, 'dry_run'>) =>
  request<BulkTagApplied>('/api/documents/bulk-tag-by-query', json({ ...body, dry_run: false }));

export const bulkUntagDryRun = (body: Omit<BulkUntagByQueryBody, 'dry_run'>) =>
  request<BulkUntagDryRun>('/api/documents/bulk-untag-by-query', json({ ...body, dry_run: true }));

export const bulkUntagApply = (body: Omit<BulkUntagByQueryBody, 'dry_run'>) =>
  request<BulkUntagApplied>('/api/documents/bulk-untag-by-query', json({ ...body, dry_run: false }));

// ── Notes ──

export const getNotes = (docId: string) =>
  request<NoteEntry[]>(`/api/documents/${docId}/notes`);

export const createNote = (docId: string, content: string, timestamp?: number) =>
  request<NoteEntry>(`/api/documents/${docId}/notes`, json({ content, timestamp: timestamp ?? null }));

export const updateNote = (noteId: number, content: string) =>
  request<NoteEntry>(`/api/notes/${noteId}`, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ content }) });

export const deleteNote = (noteId: number) =>
  request(`/api/notes/${noteId}`, { method: 'DELETE' });

// ── Saved Searches ──

export const getSavedSearches = () =>
  request<SavedSearch[]>('/api/saved-searches');

export const createSavedSearch = (name: string, query: string, filters: Record<string, unknown> = {}) =>
  request<SavedSearch>('/api/saved-searches', json({ name, query, filters }));

export const deleteSavedSearch = (id: number) =>
  request(`/api/saved-searches/${id}`, { method: 'DELETE' });

// ── AI Features ──

export const summarizeDocument = (docId: string) =>
  request<{ summary: string; cached: boolean }>(`/api/ai/summarize/${docId}`, { method: 'POST' });

export interface ChatMessage {
  role: 'user' | 'assistant';
  content: string;
}

// ── Saved chat history (shared per matter) ──

export const listConversations = (productionId: number) =>
  request<ConversationSummary[]>(`/api/conversations?production_id=${productionId}`);

export const getConversation = (id: string) =>
  request<ConversationDetail>(`/api/conversations/${id}`);

export const deleteConversation = (id: string) =>
  request<{ ok: boolean }>(`/api/conversations/${id}`, { method: 'DELETE' });

const CHAT_CLOSED = 'The connection closed before the answer finished. Please ask again.';

/**
 * Stream a chat response from the AI agent. Calls `onDelta` for each streamed
 * text chunk and `onError` with a message on failure. Resolves when the stream
 * completes (or errors). Pass an AbortSignal to cancel an in-flight response.
 */
export async function streamChat(
  messages: ChatMessage[],
  docIds: string[],
  handlers: {
    onDelta: (text: string) => void;
    onError: (message: string) => void;
    onToolUse?: (evt: { name: string; summary: string }) => void;
    onToolResult?: (evt: { name: string; ok: boolean; summary: string }) => void;
    /** Fires once with the thread this turn was saved to. A new conversation
     *  is created server-side when `conversationId` is omitted, so this is how
     *  the client learns the id to continue with. */
    onConversation?: (id: string) => void;
  },
  signal?: AbortSignal,
  productionId?: number,
  conversationId?: string,
): Promise<void> {
  const headers: Record<string, string> = { 'Content-Type': 'application/json' };
  const currentUser = auth.currentUser;
  if (currentUser) {
    const token = await currentUser.getIdToken();
    headers['Authorization'] = `Bearer ${token}`;
  }

  let res: Response;
  try {
    res = await fetch(`${CHAT_STREAM_BASE}/api/ai/chat`, {
      method: 'POST',
      headers,
      body: JSON.stringify({
        messages, doc_ids: docIds, production_id: productionId,
        conversation_id: conversationId,
      }),
      signal,
    });
  } catch (e: unknown) {
    if (e instanceof Error && e.name === 'AbortError') return;
    handlers.onError(e instanceof Error ? e.message : 'Network error');
    return;
  }

  if (!res.ok || !res.body) {
    let detail = `HTTP ${res.status}`;
    try {
      const body = await res.json();
      if (body?.detail) detail = body.detail;
    } catch {
      /* Response body not JSON — use default error detail */
    }
    handlers.onError(detail);
    return;
  }

  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  let settled = false; // the server said "done" or "error"

  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });

      let sep: number;
      // SSE frames are separated by a blank line.
      while ((sep = buffer.indexOf('\n\n')) !== -1) {
        const frame = buffer.slice(0, sep);
        buffer = buffer.slice(sep + 2);
        const dataLine = frame.split('\n').find(l => l.startsWith('data:'));
        if (!dataLine) continue;
        const payload = dataLine.slice(5).trim();
        if (!payload) continue;
        try {
          const evt = JSON.parse(payload);
          if (evt.type === 'delta' && typeof evt.text === 'string') handlers.onDelta(evt.text);
          else if (evt.type === 'conversation' && typeof evt.id === 'string') handlers.onConversation?.(evt.id);
          else if (evt.type === 'tool_use') handlers.onToolUse?.({ name: evt.name, summary: evt.summary });
          else if (evt.type === 'tool_result') handlers.onToolResult?.({ name: evt.name, ok: !!evt.ok, summary: evt.summary });
          else if (evt.type === 'done') settled = true;
          else if (evt.type === 'error') {
            settled = true;
            handlers.onError(evt.message || 'The AI service failed to respond.');
          }
        } catch {
          /* Ignore malformed frames */
        }
      }
    }
    if (!settled) handlers.onError(CHAT_CLOSED);
  } catch (e: unknown) {
    // A drop after "done" or "error" changes nothing the reader was told.
    if (!settled && !(e instanceof Error && e.name === 'AbortError')) handlers.onError(CHAT_CLOSED);
  }
}

// ── Export ──

async function downloadCsv(url: string, filename: string) {
  const headers: Record<string, string> = {};
  const currentUser = auth.currentUser;
  if (currentUser) {
    const token = await currentUser.getIdToken();
    headers['Authorization'] = `Bearer ${token}`;
  }
  const res = await fetch(url, { headers });
  if (!res.ok) throw new Error(`Export failed: ${res.status}`);
  const blob = await res.blob();
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = filename;
  a.click();
  URL.revokeObjectURL(a.href);
}

export async function exportDocsCsv(productionId?: number, tagId?: number, entityId?: string) {
  const params = new URLSearchParams();
  if (productionId) params.set('production_id', String(productionId));
  if (tagId) params.set('tag_id', String(tagId));
  if (entityId) params.set('entity_id', entityId);
  const qs = params.toString();
  await downloadCsv(`/api/export/documents/csv${qs ? `?${qs}` : ''}`, 'documents.csv');
}

export async function exportSearchCsv(
  q: string,
  productionId?: number,
  filters?: {
    sort?: string;
    metadata?: Record<string, string>;
    fileType?: string;
    sourceParty?: string;
    sourceType?: string;
    extras?: SearchExtras;
    folderId?: number;
    entityId?: string;
    tagId?: number;
  },
) {
  // Same filters as the on-screen search, so the file matches what the
  // reviewer is looking at.
  const params = new URLSearchParams({ q });
  if (productionId) params.set('production_id', String(productionId));
  if (filters?.sort) params.set('sort', filters.sort);
  if (filters?.metadata && Object.keys(filters.metadata).length > 0) {
    params.set('metadata', JSON.stringify(filters.metadata));
  }
  if (filters?.fileType) params.set('file_type', filters.fileType);
  if (filters?.sourceParty) params.set('source_party', filters.sourceParty);
  if (filters?.sourceType) params.set('source_type', filters.sourceType);
  const extras = filters?.extras;
  if (extras?.email && extras.email.address.trim()) {
    params.set('email_address', extras.email.address.trim());
    params.set('email_scope', extras.email.scope);
  }
  if (extras?.dateFrom) params.set('date_from', extras.dateFrom);
  if (extras?.dateTo) params.set('date_to', extras.dateTo);
  if (filters?.folderId) params.set('folder_id', String(filters.folderId));
  if (filters?.entityId) params.set('entity_id', filters.entityId);
  if (filters?.tagId) params.set('tag_id', String(filters.tagId));
  // Always send the timezone: the report's Date Sent column uses it too.
  params.set('tz', browserTimeZone());
  await downloadCsv(`/api/export/search/csv?${params}`, 'metadata_report.csv');
}

// ── Privilege log ──

export const getPrivilegeLog = (productionId: number) =>
  request<PrivilegeLogRow[]>(`/api/productions/${productionId}/privilege-log`);

/** Only the fields passed are changed; null clears back to the derived value. */
export const updatePrivilege = (
  docId: string,
  body: { disposition?: PrivilegeDisposition | null; description?: string | null },
) =>
  request<{ disposition: PrivilegeDisposition | null; description: string | null }>(
    `/api/documents/${docId}/privilege`,
    { ...json(body), method: 'PUT' },
  );

export const exportPrivilegeLogCsv = (productionId: number) =>
  downloadCsv(`/api/export/privilege-log/csv?production_id=${productionId}`, 'privilege_log.csv');

/** The log to serve with one production set, keyed by its produced Bates numbers. */
export const getSetPrivilegeLog = (setId: number) =>
  request<PrivilegeLogRow[]>(`/api/production-sets/${setId}/privilege-log`);

export const exportSetPrivilegeLogCsv = (setId: number, prefix: string) =>
  downloadCsv(`/api/production-sets/${setId}/privilege-log/csv`, `privilege_log_${prefix || 'production'}.csv`);

export const findSimilar = (docId: string) =>
  request<{ source_id: string; search_terms: string; results: SearchResult[]; total: number }>(
    `/api/ai/find-similar/${docId}`, { method: 'POST' }
  );

// ── Productions ──

export const listProductions = () =>
  request<ProductionInfo[]>('/api/productions');

export const deleteProduction = (productionId: number) =>
  request<{ ok: boolean }>(`/api/productions/${productionId}`, { method: 'DELETE' });

export const getProductionAccess = (productionId: number) =>
  request<ProductionAccessEntry[]>(`/api/productions/${productionId}/access`);

export const getProductionInvites = (productionId: number) =>
  request<PendingInviteEntry[]>(`/api/productions/${productionId}/invites`);

export async function inviteUser(productionId: number, email: string, role = 'reviewer') {
  return request<{ status: string; email: string }>(`/api/productions/${productionId}/access`, json({ email, role }));
}

export const revokeAccess = (productionId: number, userId: string) =>
  request(`/api/productions/${productionId}/access/${userId}`, { method: 'DELETE' });

// ── Audit Log ──

export async function getAuditLogs(
  page = 1,
  perPage = 50,
  productionId?: number,
  userId?: string,
  action?: string,
  dateFrom?: string,
  dateTo?: string,
): Promise<PaginatedAuditLogs> {
  const params = new URLSearchParams({ page: String(page), per_page: String(perPage) });
  if (productionId) params.set('production_id', String(productionId));
  if (userId) params.set('user_id', userId);
  if (action) params.set('action', action);
  if (dateFrom) params.set('date_from', dateFrom);
  if (dateTo) params.set('date_to', dateTo);
  return request<PaginatedAuditLogs>(`/api/audit?${params}`);
}

// ── Ingest ──

export const createProductionForIngest = (productionName: string, description: string, caseContext: string) =>
  request<{ production_id: number; production_name: string }>('/api/ingest/create', json({ production_name: productionName, description, case_context: caseContext }));

export interface ProposedColumn {
  source_name: string;
  samples: string[];
  target: string | null;
  confidence: number;
  source: 'alias' | 'ai' | 'unmapped';
}

export const analyzeLoadFile = (productionId: number, loadId?: string) =>
  request<{
    format: { encoding: string; delimiter: string };
    columns: ProposedColumn[];
    sample_rows: Record<string, string>[];
    total_rows: number;
  }>(
    '/api/ingest/analyze', json({ production_id: productionId, load_id: loadId }),
  );

export const startProcessing = (
  productionId: number,
  totalFiles: number,
  sourceFormat: 'relativity' | 'generic_pdf' | 'native' = 'relativity',
  fieldMapping: Record<string, string> = {},
  custodian: string = '',
  sourceParty: string = '',
  sourceType: 'collection' | 'received' = 'collection',
  loadId?: string,
) =>
  request<IngestJob>('/api/ingest/process', json({
    production_id: productionId,
    total_files: totalFiles,
    source_format: sourceFormat,
    field_mapping: fieldMapping,
    custodian,
    source_party: sourceParty,
    source_type: sourceType,
    load_id: loadId,
  }));

/**
 * Batched AI stages store {"status": "waiting", "batch_id": ...} while a
 * Message Batch is in flight; flatten those to their status string so the
 * rest of the UI deals only in PipelineStageState.
 */
function flattenStageStates(status: unknown): PipelineStatus | null {
  if (!status || typeof status !== 'object') return null;
  const out: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(status as Record<string, unknown>)) {
    out[k] = v && typeof v === 'object' && 'status' in v ? (v as { status: unknown }).status : v;
  }
  return out as PipelineStatus;
}

export const getPipeline = async (productionId: number): Promise<PipelineInfo> => {
  const info = await request<PipelineInfo>(`/api/productions/${productionId}/pipeline`);
  return { ...info, status: flattenStageStates(info.status) };
};

/** force: price the pending work even when the matter isn't on hold (the
 * confirmation before a manual run). mode 'rebuild': price re-extracting every
 * document with text (extract-entities?rebuild=true). */
export const getAiEstimate = (productionId: number, opts: { force?: boolean; mode?: 'pending' | 'rebuild' } = {}) => {
  const params = new URLSearchParams();
  if (opts.force) params.set('force', 'true');
  if (opts.mode && opts.mode !== 'pending') params.set('mode', opts.mode);
  const qs = params.toString();
  return request<AiEstimate>(`/api/productions/${productionId}/ai-estimate${qs ? `?${qs}` : ''}`);
};

export const getIngestAwaiting = (productionId: number) =>
  request<AwaitingIngest[]>(`/api/productions/${productionId}/ingest-awaiting`);

export const applyContainerSelection = (jobId: string, storagePath: string, types: string[], includeRecoverable: boolean) =>
  request<{ job_id: string; estimate: unknown }>(`/api/ingest/${jobId}/selection`, json({
    storage_path: storagePath, types, include_recoverable: includeRecoverable,
  }));

export interface IntakeSummary {
  documents: number;
  custodians: number;
  email_families: number;
  family_documents: number;
  threads: number;
  inclusive_emails: number;
  duplicate_groups: number;
}

export const getIntakeSummary = (productionId: number): Promise<IntakeSummary> =>
  request(`/api/productions/${productionId}/intake-summary`);

export const runPipeline = (productionId: number, force = false) =>
  request<{ started: boolean }>(`/api/productions/${productionId}/pipeline/run`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ force }),
  });

export const updateProduction = (productionId: number, data: { description?: string; case_context?: string }): Promise<ProductionInfo> =>
  request(`/api/productions/${productionId}`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(data),
  });

export const getClusterDocuments = (productionId: number, clusterId: number, limit = 5): Promise<ClusterDocument[]> =>
  request(`/api/productions/${productionId}/clusters/${clusterId}/documents?limit=${limit}`);

export const getIngestStatus = (jobId: string) =>
  request<IngestJob>(`/api/ingest/${jobId}/status`);

// ── Review Queues ──

export async function listQueues(productionId: number): Promise<ReviewQueue[]> {
  return request<ReviewQueue[]>(`/api/productions/${productionId}/queues`);
}

export async function createQueue(productionId: number, name: string, description = '', query = '', filters: Record<string, unknown> = {}): Promise<ReviewQueue> {
  return request<ReviewQueue>(`/api/productions/${productionId}/queues`, json({ name, description, query, filters }));
}

export async function deleteQueue(productionId: number, queueId: number): Promise<void> {
  await request(`/api/productions/${productionId}/queues/${queueId}`, { method: 'DELETE' });
}

export async function createBatches(productionId: number, queueId: number, batchSize = 50, reviewerId?: string): Promise<ReviewBatch[]> {
  return request<ReviewBatch[]>(`/api/productions/${productionId}/queues/${queueId}/batches`, json({ batch_size: batchSize, reviewer_id: reviewerId }));
}

export async function listQueueBatches(productionId: number, queueId: number): Promise<ReviewBatch[]> {
  return request<ReviewBatch[]>(`/api/productions/${productionId}/queues/${queueId}/batches`);
}

// ── Batches ──

export async function getMyBatches(productionId?: number): Promise<ReviewBatch[]> {
  const params = new URLSearchParams();
  if (productionId) params.set('production_id', String(productionId));
  return request<ReviewBatch[]>(`/api/batches/my?${params}`);
}

export async function getBatch(batchId: number): Promise<ReviewBatch> {
  return request<ReviewBatch>(`/api/batches/${batchId}`);
}

export async function assignBatch(batchId: number, reviewerId: string): Promise<ReviewBatch> {
  return request<ReviewBatch>(`/api/batches/${batchId}/assign`, json({ reviewer_id: reviewerId }));
}

export async function listBatchDocuments(batchId: number): Promise<BatchDocument[]> {
  return request<BatchDocument[]>(`/api/batches/${batchId}/documents`);
}

export async function updateBatchDocument(batchId: number, docId: string, reviewed: string): Promise<BatchDocument & { next_batch_id: number | null }> {
  return request(`/api/batches/${batchId}/documents/${docId}`, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ reviewed }) });
}

// ── Dashboard ──

export async function getDashboard(productionId: number): Promise<DashboardStats> {
  return request<DashboardStats>(`/api/productions/${productionId}/dashboard`);
}

export async function getQCStats(productionId: number): Promise<QCStats> {
  return request<QCStats>(`/api/productions/${productionId}/dashboard/qc`);
}

// ── QC ──

export async function createQCSample(queueId: number, samplePercent = 10, reviewerId?: string): Promise<number[]> {
  return request<number[]>('/api/qc/sample', json({ queue_id: queueId, sample_percent: samplePercent, reviewer_id: reviewerId }));
}

export async function getQCContext(bdId: number): Promise<QCContext> {
  return request<QCContext>(`/api/qc/batch-document/${bdId}`);
}

export async function recordQCDecision(bdId: number, decision: string, reason?: string, newTagIds?: number[]): Promise<unknown> {
  return request(`/api/qc/batch-document/${bdId}/decide`, json({ decision, reason, new_tag_ids: newTagIds }));
}

// ── Annotations ──

export function listAnnotations(docId: string): Promise<Annotation[]> {
  return request<Annotation[]>(`/api/documents/${docId}/annotations`);
}

export function createAnnotation(docId: string, pageNum: number, xPct: number, yPct: number, color: string, content = ''): Promise<Annotation> {
  return request<Annotation>(`/api/documents/${docId}/annotations`, json({ page_num: pageNum, x_pct: xPct, y_pct: yPct, color, content }));
}

export function updateAnnotation(annId: number, data: { content?: string; color?: string }): Promise<Annotation> {
  return request<Annotation>(`/api/annotations/${annId}`, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data) });
}

export function deleteAnnotation(annId: number): Promise<void> {
  return request(`/api/annotations/${annId}`, { method: 'DELETE' });
}

// ── AI Review ──

export const listReviewProjects = (productionId: number) =>
  request<ReviewProject[]>(`/api/review/projects/${productionId}`);

// scope: omit for the whole matter; otherwise saved_search_id OR query.
export const createReviewProject = (productionId: number, data: { name: string; prompt_text: string; sample_size?: number; categories?: ReviewCategory[]; scope?: ReviewScopeInput }) =>
  request<ReviewProject>(`/api/review/projects/${productionId}`, json(data));


export const updateReviewProject = (productionId: number, projectId: number, data: { name?: string; prompt_text?: string; sample_size?: number; agreement_threshold?: number; is_primary?: boolean }) =>
  request<ReviewProject>(`/api/review/projects/${productionId}/${projectId}`, {
    method: 'PUT', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(data),
  });

export const deleteReviewProject = (productionId: number, projectId: number) =>
  request(`/api/review/projects/${productionId}/${projectId}`, { method: 'DELETE' });

export const runSample = (productionId: number, projectId: number) =>
  request<{ status: string; sample_size: number }>(`/api/review/projects/${productionId}/${projectId}/sample`, { method: 'POST' });

export const runFull = (productionId: number, projectId: number) =>
  request<{ status: string; remaining: number }>(`/api/review/projects/${productionId}/${projectId}/run`, { method: 'POST' });

export const pauseRun = (productionId: number, projectId: number) =>
  request(`/api/review/projects/${productionId}/${projectId}/pause`, { method: 'POST' });

// Each poll also applies any finished AI batch on the server.
export const getProjectStatus = (productionId: number, projectId: number) =>
  request<ReviewProjectStatus>(`/api/review/projects/${productionId}/${projectId}/status`);

export const getReviewProjectEstimate = (productionId: number, projectId: number) =>
  request<ReviewProjectEstimate>(`/api/review/projects/${productionId}/${projectId}/estimate`);

export const exportReviewResultsCsv = (productionId: number, projectId: number, filename = 'review_results.csv') =>
  downloadCsv(`/api/review/projects/${productionId}/${projectId}/results.csv`, filename);

export const listReviewResults = (
  productionId: number, projectId: number,
  page = 1, perPage = 50, sort = 'confidence_asc',
  options?: { decision_filter?: string; sample_only?: boolean; needs_review_only?: boolean },
) => {
  const params = new URLSearchParams({ page: String(page), per_page: String(perPage), sort });
  if (options?.decision_filter) params.set('decision_filter', options.decision_filter);
  if (options?.sample_only) params.set('sample_only', 'true');
  if (options?.needs_review_only) params.set('needs_review_only', 'true');
  return request<PaginatedReviewResults>(`/api/review/projects/${productionId}/${projectId}/results?${params}`);
};

export const recordDecision = (resultId: number, decision: string, note?: string) =>
  request<AIReviewResult>(`/api/review/results/${resultId}/decide`, {
    method: 'PUT', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ decision, note }),
  });

export const getClassifyEstimate = (productionId: number): Promise<ClassifyEstimate> =>
  request(`/api/review/estimate/${productionId}`);

export const startAutoClassification = (productionId: number) =>
  request(`/api/review/auto-classify/${productionId}`, { method: 'POST' });

// decision: only results whose AI decision is this category (omit for all).
export const bulkAcceptResults = (productionId: number, projectId: number, minConfidence: number, decision?: string): Promise<{ accepted: number }> =>
  request(`/api/review/projects/${productionId}/${projectId}/bulk-accept`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(decision ? { min_confidence: minConfidence, decision } : { min_confidence: minConfidence }),
  });

// ── Intelligence ──

export function getClusters(productionId: number): Promise<ClusterInfo[]> {
  return request<ClusterInfo[]>(`/api/productions/${productionId}/clusters`);
}

export function getDocumentDuplicates(docId: string): Promise<DuplicateEntry[]> {
  return request<DuplicateEntry[]>(`/api/documents/${docId}/duplicates`);
}

export function getDocumentFamily(docId: string): Promise<FamilyThread> {
  return request<FamilyThread>(`/api/documents/${docId}/family`);
}


// ── Production sets (P2) ──

export interface ProductionSetInfo {
  id: number;
  production_id: number;
  name: string;
  status: 'draft' | 'locked';
  prefix: string;
  padding: number;
  start_number: number;
  sort_key: string;
  designation: string | null;
  created_by: string;
  created_at: string;
  locked_by: string | null;
  locked_at: string | null;
  doc_count: number;
  page_count: number | null;
  bates_begin: string | null;
  bates_end: string | null;
  render_status: string;
  render_error: string | null;
  rendered_at: string | null;
  rendered_count: number;
  package_status: string;
  package_error: string | null;
  package_path: string | null;
  packaged_at: string | null;
  conflicts_overridden_by: string | null;
  conflicts_overridden_at: string | null;
  image_format: string;
  native_file_types: string[];
  volume_max_mb: number | null;
  /** Lock leaves out attachments whose images are drawn inside their produced
   *  email (small inline images such as signature logos); unlock puts them back. */
  omit_inline_attachments: boolean;
  /** How many attachments lock left out under that option (0 for a draft). */
  omitted_count: number;
  /** sha256 of images chosen to be left out too, whatever their size. */
  omit_inline_images?: string[];
}

/** An image drawn inside produced emails that lock keeps as pages of its
 *  own (bigger than a logo, shown smaller, or with OCR text): one entry per
 *  image, with how many attachments carry it. Chosen ones are left out. */
export interface InlineKeptImage {
  sha256: string;
  file_name: string | null;
  copies: number;
  /** An attachment with this image, to show and open. */
  document_id: string;
  control_number: string | null;
  /** An email that draws it, to see how it shows there. */
  email_id: string;
  email_control_number: string | null;
  chosen: boolean;
}

export interface ProductionSetMember {
  document_id: string;
  control_number: string;
  sort_order: number | null;
  bates_begin: string | null;
  bates_end: string | null;
  pages: number | null;
  disposition: string | null;
  designation: string | null;
}

export interface ValidationConflict {
  document_id: string;
  control_number: string;
  detail: string;
  /** needs_pages only: where "prepare pages" stands for this document. */
  imaging?: 'in_progress' | 'failed' | 'not_started';
  /** needs_pages only, when imaging is "failed": why. */
  error?: string;
  /** inline_withheld / inline_designation only: the attachment whose image
   *  the email's pages draw (an email can be listed once per such attachment). */
  attachment_document_id?: string;
  attachment_control_number?: string | null;
  /** inline_omitted only: the email the attachment's image is drawn inside. */
  parent_control_number?: string | null;
  /** inline_outdated only: reviewer notes pinned to the email's pages. */
  annotations?: number;
}

export interface ValidationReport {
  qc_pending: ValidationConflict[];
  privilege_produce: ValidationConflict[];
  no_images: ValidationConflict[];
  received_document: ValidationConflict[];
  needs_pages?: ValidationConflict[];
  redactions_overridden?: ValidationConflict[];
  attachment_names_redacted?: ValidationConflict[];
  /** An image drawn inside a produced email whose own attachment document is
   *  privileged, redacted or withheld: the email's pages would show it. */
  inline_withheld?: ValidationConflict[];
  /** An image drawn inside a produced email whose attachment carries a legend
   *  (e.g. Attorneys' Eyes Only) the email's pages don't. */
  inline_designation?: ValidationConflict[];
  /** Not conflicts: documents that can't be imaged and will be produced natively. */
  auto_native?: ValidationConflict[];
  /** Not conflicts: attachments whose images are drawn inside their email,
   *  left out at lock (the set's omit_inline_attachments option). */
  inline_omitted?: ValidationConflict[];
  /** Emails laid out before inline images were drawn, in a set that leaves
   *  small ones out: until re-prepared, their small images go out as pages
   *  of their own. */
  inline_outdated?: ValidationConflict[];
  /** Not conflicts: bigger images drawn inside their email, kept as pages of
   *  their own unless chosen (omit_inline_images). */
  inline_kept?: InlineKeptImage[];
  total: number;
}

export interface ManifestReport {
  production_set: Record<string, unknown>;
  counts: Record<string, number | Record<string, number>>;
  bates_range: { begin: string | null; end: string | null };
  continuity: { ok: boolean; errors: string[] };
  artifacts: { bates_begin: string; path: string | null; sha256?: string; bytes?: number }[];
  generated_at: string;
}

/** An email whose stored pages differ from what the current renderer lays out
 *  (or that failed to lay out: `error` set, `pages_expected` null): a
 *  different number of pages, or different inline images drawn in them, so
 *  `pages_now` may equal `pages_expected`. */
export interface EmailPageCheckRow {
  document_id: string;
  control_number: string;
  produced_begin: string | null;
  produced_end: string | null;
  disposition: string | null;
  pages_now: number;
  pages_expected: number | null;
  /** Inline images the stored pages draw; null when never recorded. */
  inline_now: number | null;
  /** Inline images the current layout draws; null when layout failed. */
  inline_expected: number | null;
  error: string | null;
  can_reprepare: boolean;
  /** Why it can't be re-prepared, when `can_reprepare` is false. */
  reason: string | null;
  /** Reviewer notes pinned to its pages: a new layout leaves them on the old page numbers. */
  annotations: number;
}

/** "Prepare pages" progress over the set's emails. */
export interface EmailPageImaging {
  queued: number;
  running: number;
  failed: { document_id: string; control_number: string; error: string | null }[];
}

/** One chunk of the check; the caller loops until `next_offset` is null. */
export interface EmailPageCheckResult {
  total: number;
  offset: number;
  checked: number;
  next_offset: number | null;
  mismatched: EmailPageCheckRow[];
  imaging: EmailPageImaging;
}

export interface ReprepareResult {
  queued: number;
  refused: { document_id: string; control_number: string | null; reason: string }[];
  failed_to_start: number;
}

export const listProductionSets = (productionId: number) =>
  request<ProductionSetInfo[]>(`/api/productions/${productionId}/production-sets`);

export const createProductionSet = (productionId: number, body: {
  name: string; prefix: string; padding?: number; start_number?: number;
  sort_key?: string; designation?: string | null;
  image_format?: string; native_file_types?: string[]; volume_max_mb?: number | null;
  omit_inline_attachments?: boolean;
}) => request<ProductionSetInfo>(`/api/productions/${productionId}/production-sets`, json(body));

export const getProductionSet = (setId: number) =>
  request<ProductionSetInfo>(`/api/production-sets/${setId}`);

export const getProductionSetMembers = (setId: number) =>
  request<ProductionSetMember[]>(`/api/production-sets/${setId}/documents`);

export const addProductionSetDocuments = (setId: number, body: {
  document_ids?: string[]; tag_id?: number; include_families?: boolean;
  exclude_duplicates?: boolean; exclude_received?: boolean;
}) => request<{ added: number; skipped_existing: number; skipped_duplicates: number; families_added: number; skipped_received: number }>(
  `/api/production-sets/${setId}/documents`, json(body));

/** Choose (or unchoose) images, by sha256, that a draft set leaves out
 *  whatever their size. A change, not the whole list. */
export const chooseInlineImages = (setId: number, sha256s: string[], chosen: boolean) =>
  request<{ omit_inline_images: string[] }>(`/api/production-sets/${setId}/omit-inline-images`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ sha256s, chosen }),
  });

export const removeProductionSetDocuments = (setId: number, documentIds: string[]) =>
  request<{ removed: number }>(`/api/production-sets/${setId}/documents`, {
    method: 'DELETE',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ document_ids: documentIds }),
  });

export const deleteProductionSet = (setId: number) =>
  request<{ ok: boolean }>(`/api/production-sets/${setId}`, { method: 'DELETE' });

export const getProductionSetValidation = (setId: number) =>
  request<ValidationReport>(`/api/production-sets/${setId}/validation`);

export const lockProductionSet = (setId: number, overrideConflicts = false) =>
  request<{ doc_count: number; page_count: number; bates_begin: string; bates_end: string; omitted_count: number }>(
    `/api/production-sets/${setId}/lock`, json({ override_conflicts: overrideConflicts }));

export const renderProductionSet = (setId: number) =>
  request<{ documents: number; batches: number }>(`/api/production-sets/${setId}/render`, { method: 'POST' });

export const getProductionSetManifest = (setId: number) =>
  request<ManifestReport>(`/api/production-sets/${setId}/manifest`);

export const packageProductionSet = (setId: number) =>
  request<{ documents: number }>(`/api/production-sets/${setId}/package`, { method: 'POST' });

/** Lays `limit` of the set's prepared emails out again (time-boxed server
 *  side, so `checked` can be fewer). `limit` 0 returns just the imaging state. */
export const checkEmailPages = (setId: number, offset: number, limit: number, signal?: AbortSignal) =>
  request<EmailPageCheckResult>(
    `/api/production-sets/${setId}/check-email-pages?offset=${offset}&limit=${limit}`,
    { method: 'POST', signal });

/** Ids per re-prepare request: the endpoint creates an imaging task per
 *  email before it answers, so keep each request well inside the hosting
 *  proxy's 60 s. */
export const REPREPARE_BATCH = 100;

export const reprepareEmailPages = (setId: number, documentIds: string[]) =>
  request<ReprepareResult>(`/api/production-sets/${setId}/reprepare-pages`, json({ document_ids: documentIds }));

async function authedBlob(url: string): Promise<Blob> {
  const headers: Record<string, string> = {};
  const currentUser = auth.currentUser;
  if (currentUser) {
    const token = await currentUser.getIdToken();
    headers['Authorization'] = `Bearer ${token}`;
  }
  const res = await fetch(url, { headers });
  if (!res.ok) {
    let detail = `${res.status} ${res.statusText}`;
    try {
      const body = await res.json();
      if (body?.detail) detail = body.detail;
    } catch {
      /* Response body not JSON — use default error detail */
    }
    throw new Error(detail);
  }
  return res.blob();
}

// Signed Storage links. The browser must navigate to them (startDownload):
// fetch() can't follow the redirect cross-origin to Storage, and a
// multi-GB package can't be held in page memory as a Blob.
export const getProducedPdfLink = (setId: number, documentId: string) =>
  request<{ url: string }>(`/api/production-sets/${setId}/documents/${documentId}/pdf?link=1`);

export const getProductionPackageLink = (setId: number) =>
  request<{ url: string }>(`/api/production-sets/${setId}/package?link=1`);

/** Hand a signed URL to the browser's own downloader (streams to disk). */
export function startDownload(url: string): void {
  const a = document.createElement('a');
  a.href = url;
  a.rel = 'noopener';
  document.body.appendChild(a);
  a.click();
  a.remove();
}

// ── Ontology / entities ──

export const getDocumentEntities = (docId: string) =>
  request<{ entities: DocEntity[] }>(`/api/documents/${docId}/entities`);

export const getEntity = (entityId: string) =>
  request<EntityProfile>(`/api/entities/${entityId}`);

export const getEntityMentions = (entityId: string, page = 1, perPage = 20) =>
  request<EntityMentionsPage>(`/api/entities/${entityId}/mentions?page=${page}&per_page=${perPage}`);

export const getEntityConnections = (entityId: string) =>
  request<EntityConnections>(`/api/entities/${entityId}/connections`);

export function listEntities(productionId: number, search?: string, entityType?: string, page = 1, perPage = 50) {
  const params = new URLSearchParams({ page: String(page), per_page: String(perPage) });
  if (search) params.set('search', search);
  if (entityType) params.set('entity_type', entityType);
  return request<EntityListPage>(`/api/productions/${productionId}/entities?${params}`);
}

export const listMergeSuggestions = (productionId: number, status = 'pending') =>
  request<MergeSuggestion[]>(`/api/productions/${productionId}/merge-suggestions?status=${status}`);

export const acceptMergeSuggestion = (suggestionId: number) =>
  request<{ merge_id: number; winner_id: string }>(`/api/merge-suggestions/${suggestionId}/accept`, { method: 'POST' });

export const rejectMergeSuggestion = (suggestionId: number) =>
  request<{ ok: boolean }>(`/api/merge-suggestions/${suggestionId}/reject`, { method: 'POST' });

export const mergeEntities = (winnerId: string, loserId: string) =>
  request<{ merge_id: number; winner_id: string }>(`/api/entities/merge`,
    { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ winner_id: winnerId, loser_id: loserId }) });

/**
 * Correct an entity's display name (e.g. an OCR/hand-keyed misspelling that
 * runs through the whole source, which no merge can fix). Any writer role
 * (403 if read-only). The previous canonical_name is preserved server-side
 * as an alias.
 */
/** Declare (or clear, with null) an entity's standing in this matter. */
export const setEntityCaseRole = (entityId: string, caseRole: CaseRole | null) =>
  request<{ id: string; case_role: CaseRole | null }>(`/api/entities/${entityId}/case-role`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ case_role: caseRole }),
  });

export const renameEntity = (entityId: string, canonicalName: string) =>
  request<EntityRenameResult>(`/api/entities/${entityId}`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ canonical_name: canonicalName }),
  });

/**
 * Delete a junk/spurious entity (e.g. "Local User") that merging can't
 * remove. Any writer role (403 if read-only). Removes the entity's mentions
 * and connections; the underlying documents and events are unaffected.
 */
export const deleteEntity = (entityId: string) =>
  request<{ ok: boolean }>(`/api/entities/${entityId}`, { method: 'DELETE' });

/** AI review of the pending merge docket. Long-running: dispatched to a
 *  worker, so this returns as soon as it is queued. */
export const runMergeReview = (productionId: number, force = false) =>
  request<{ status: string }>(
    `/api/productions/${productionId}/merge-review${force ? '?force=true' : ''}`,
    { method: 'POST' },
  );

export const autoResolveTypos = (productionId: number) =>
  request<{ merged: number }>(`/api/productions/${productionId}/merge-suggestions/auto-resolve-typos`, { method: 'POST' });

export const triggerEntityExtraction = (productionId: number, rebuild = false) =>
  request<{ status: string }>(`/api/productions/${productionId}/extract-entities${rebuild ? '?rebuild=true' : ''}`, { method: 'POST' });

export const triggerTimelineReview = (productionId: number) =>
  request<{ status: string }>(`/api/productions/${productionId}/timeline-review`, { method: 'POST' });

export const getTimelineReviewStatus = (productionId: number) =>
  request<TimelineReviewStatus>(`/api/productions/${productionId}/timeline-review/status`);

export function getTimeline(
  productionId: number, entityId?: string, eventType?: string,
  page = 1, perPage = 50, minSignificance?: number,
) {
  const params = new URLSearchParams({ page: String(page), per_page: String(perPage) });
  if (entityId) params.set('entity_id', entityId);
  if (eventType) params.set('event_type', eventType);
  // Omitted lets the server default (key events, >= 3) stand.
  if (minSignificance !== undefined) params.set('min_significance', String(minSignificance));
  return request<TimelinePage>(`/api/productions/${productionId}/timeline?${params}`);
}

/**
 * Correct or clear an event's date. Any writer role (403 if read-only).
 * `eventDate` accepts YYYY, YYYY-MM or YYYY-MM-DD; pass null to clear the date
 * and its precision. Omitting `eventDate` leaves the date untouched.
 */
export const updateEvent = (
  eventId: number,
  body: { event_date?: string | null; date_precision?: DatePrecision },
) => request<EventEditResult>(`/api/events/${eventId}`, {
  method: 'PATCH',
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify(body),
});

/** Delete a spurious event (participants cascade). Any writer role (403 if read-only). */
export const deleteEvent = (eventId: number) =>
  request<{ ok: boolean }>(`/api/events/${eventId}`, { method: 'DELETE' });

export const getGraph = (productionId: number, maxNodes = 75, minSharedDocs = 2) =>
  request<GraphData>(`/api/productions/${productionId}/graph?max_nodes=${maxNodes}&min_shared_docs=${minSharedDocs}`);

export const getEntitiesSummary = (ids: string[]) =>
  request<{ summaries: Record<string, ChipEntity[]> }>(`/api/entities-summary?ids=${ids.join(',')}`);
// ── Defensibility (Phase 3) ──

export interface SearchTermReportInfo {
  id: number;
  production_id: number;
  name: string;
  terms: string[];
  results: {
    total_docs: number; any_hits: number; any_with_families: number;
    source_type: string | null;
    terms: { term: string; hits: number; with_families: number; unique_hits: number }[];
  } | null;
  computed_at: string | null;
  created_by: string;
  created_at: string;
}

export interface SampleInfo {
  id: number;
  production_id: number;
  name: string;
  purpose: string;
  params: Record<string, unknown>;
  document_ids: string[];
  created_by: string;
  created_at: string;
}

export interface SampleEstimate {
  n: number; positives: number; confidence: number;
  rate: number; ci_low: number; ci_high: number;
  population: number; estimated_low: number; estimated_high: number;
}

export interface TarValidationInfo {
  id: number;
  production_id: number;
  project_id: number;
  params: Record<string, unknown>;
  results: {
    confidence: number;
    control: {
      n: number; coded: number; uncoded: number; conflicted: number;
      machine_undecided: number;
      confusion: { tp: number; fp: number; fn: number; tn: number };
      richness: { rate: number; low: number; high: number } | null;
      recall: { rate: number; low: number; high: number } | null;
      precision: { rate: number; low: number; high: number } | null;
      notes: string[];
    };
    elusion: {
      n: number; positives: number; rate: number; low: number; high: number;
      null_set_size: number; estimated_missed_low: number; estimated_missed_high: number;
    } | null;
  };
  created_by: string;
  created_at: string;
}

export const listSearchTermReports = (productionId: number) =>
  request<SearchTermReportInfo[]>(`/api/productions/${productionId}/search-term-reports`);

export const createSearchTermReport = (productionId: number, name: string, terms: string[]) =>
  request<SearchTermReportInfo>(`/api/productions/${productionId}/search-term-reports`, json({ name, terms }));

export const runSearchTermReport = (reportId: number, sourceType?: string) =>
  request<SearchTermReportInfo['results']>(`/api/search-term-reports/${reportId}/run`, json({ source_type: sourceType || null }));

export const fetchSearchTermReportCsv = (reportId: number) =>
  authedBlob(`/api/search-term-reports/${reportId}/csv`);

export const listSamples = (productionId: number) =>
  request<SampleInfo[]>(`/api/productions/${productionId}/samples`);

export const drawSample = (productionId: number, body: {
  name: string; purpose: string; size?: number | null;
  source_type?: string | null; scope?: string | null; project_id?: number | null;
}) => request<SampleInfo>(`/api/productions/${productionId}/samples`, json(body));

export const getSampleEstimate = (sampleId: number, tagId: number) =>
  request<SampleEstimate>(`/api/samples/${sampleId}/estimate?tag_id=${tagId}`);

export const listTarValidations = (productionId: number) =>
  request<TarValidationInfo[]>(`/api/productions/${productionId}/tar-validation`);

export const runTarValidation = (productionId: number, body: {
  project_id: number; control_sample_id: number; responsive_tag_id: number;
  nonresponsive_tag_id?: number | null; elusion_sample_id?: number | null;
  confidence?: number;
}) => request<TarValidationInfo>(`/api/productions/${productionId}/tar-validation`, json(body));

export const getChainOfCustody = (productionId: number) =>
  request<Record<string, unknown>>(`/api/productions/${productionId}/chain-of-custody`);

export const getExceptionsReport = (productionId: number) =>
  request<{ total: number; counts: Record<string, number> }>(`/api/productions/${productionId}/exceptions`);

export const fetchExceptionsCsv = (productionId: number) =>
  authedBlob(`/api/productions/${productionId}/exceptions/csv`);
