export interface AttachedDoc {
  id: string;
  label: string;
}

export interface Tag {
  id: number;
  name: string;
  category: string;
  color: string;
  keyboard_shortcut: string | null;
  is_privilege?: boolean;
  /** Confidentiality legend stamped on produced documents carrying this tag. */
  designation?: string | null;
  /** null: a global default tag; otherwise the matter this custom tag belongs to. */
  production_id?: number | null;
}

export interface DocumentTagEntry {
  id: number;
  tag: Tag;
  applied_by: string;
  applied_at: string;
}

export interface NoteEntry {
  id: number;
  document_id: string;
  content: string;
  timestamp: number | null;
  created_by: string;
  created_by_email: string;
  created_by_display_name: string | null;
  created_at: string;
  updated_at: string;
}

export interface SavedSearch {
  id: number;
  name: string;
  query: string;
  filters: Record<string, unknown>;
  created_by: string;
  created_at: string;
}

export interface DocumentSummary {
  id: string;
  production_id: number;
  bates_begin: string;
  bates_end: string;
  page_count: number;
  has_native: boolean;
  file_type: string;
  title: string | null;
  /** The file name as uploaded / as named in the load file. */
  original_filename?: string | null;
  /** Sent date for emails, else the created date; null when undated. */
  doc_date?: string | null;
  processing_status: string;
  tags: Tag[];
  note_count: number;
  cluster_id?: number | null;
  cluster_label?: string | null;
  ai_decision?: string | null;
  ai_confidence?: number | null;
  ai_decided?: boolean;
  /** Set when this document is an attachment (or a file from an archive). */
  parent_id?: string | null;
  parent_bates?: string | null;
  parent_title?: string | null;
  parent_is_email?: boolean | null;
}

export interface DocumentDetail {
  id: string;
  production_id: number;
  bates_begin: string;
  bates_end: string;
  page_count: number;
  title: string | null;
  summary: string | null;
  processing_status: string;
  metadata: Record<string, string>;
  text_content: string | null;
  native_path: string | null;
  image_paths: string[];
  file_type?: string | null;
  tags: DocumentTagEntry[];
  note_count: number;
  /** Set when this document is an attachment (or a file from an archive). */
  parent_id?: string | null;
  parent_bates?: string | null;
  parent_title?: string | null;
  parent_is_email?: boolean | null;
  redaction_count?: number;
  /** Imaging for redaction: queued | running | done | failed (null = never). */
  imaging_status?: ImagingStatus | null;
  imaging_error?: string | null;
  /** Can be imaged now (email, PDF, image or Office file without pages). */
  imageable?: boolean;
  image_count?: number;
}

export type ImagingStatus = 'queued' | 'running' | 'done' | 'failed';

export type RedactionReason =
  | 'attorney_client' | 'work_product' | 'pii' | 'phi'
  | 'confidential' | 'trade_secret' | 'non_responsive' | 'other';

export const REDACTION_REASON_LABELS: Record<RedactionReason, string> = {
  attorney_client: 'Attorney-Client',
  work_product: 'Work Product',
  pii: 'PII',
  phi: 'PHI',
  confidential: 'Confidential',
  trade_secret: 'Trade Secret',
  non_responsive: 'Non-Responsive',
  other: 'Other',
};

/** A redaction box; coordinates are 0-100 percentages of the page image. */
export interface Redaction {
  id: number;
  document_id: string;
  page_num: number;
  x_pct: number;
  y_pct: number;
  w_pct: number;
  h_pct: number;
  reason_code: RedactionReason;
  note: string | null;
  created_by: string;
  created_at: string;
  updated_at: string | null;
}

export type RedactionBox = Pick<Redaction, 'page_num' | 'x_pct' | 'y_pct' | 'w_pct' | 'h_pct' | 'reason_code'>;

export type RedactionQcStatus = 'not_applicable' | 'pending' | 'approved' | 'rejected';

export interface RedactionQc {
  document_id: string;
  bates_begin: string;
  redaction_count: number;
  qc_status: RedactionQcStatus;
  latest_decision: {
    decision: 'approved' | 'rejected';
    note: string | null;
    decided_by: string;
    decided_at: string;
  } | null;
}

export interface PreparePagesResult {
  queued: number;
  already_imaged: number;
  in_progress: number;
  unsupported: number;
  has_redactions: number;
  failed_to_start: number;
}

export interface EmailAttachment {
  id: string;
  bates_begin: string;
  file_name: string | null;
  file_type: string | null;
}

export interface EmailView {
  id: string;
  email_from: string | null;
  email_to: string | null;
  email_cc: string | null;
  email_bcc: string | null;
  email_subject: string | null;
  date_sent: string | null;
  body_html: string | null;
  body_text: string | null;
  attachments: EmailAttachment[];
}

export interface SearchResult {
  id: string;
  production_id: number;
  bates_begin: string;
  bates_end: string;
  page_count: number;
  title: string | null;
  snippet: string;
  rank: number;
  doc_date?: string | null;
  tags: Tag[];
  /** Set when this document is an attachment (or a file from an archive). */
  parent_id?: string | null;
  parent_bates?: string | null;
  parent_title?: string | null;
  parent_is_email?: boolean | null;
}

export interface SearchResponse {
  results: SearchResult[];
  total: number;
  page: number;
  per_page: number;
  /** Echo of the applied "Mentions" filter (absent from servers that predate it). */
  entity_id?: string | null;
  /** Echo of the applied tag filter (absent from servers that predate it). */
  tag_id?: number | null;
}

export interface PaginatedDocuments {
  documents: DocumentSummary[];
  total: number;
  page: number;
  per_page: number;
  /** Echo of the applied "Mentions" filter (absent from servers that predate it). */
  entity_id?: string | null;
}

export interface ProductionInfo {
  id: number;
  name: string;
  description: string | null;
  owner_id: string | null;
  is_owner: boolean;
  created_at: string;
  document_count: number;
  case_context?: string | null;
  has_brief?: boolean;
}

export interface ProductionAccessEntry {
  id: number;
  user_id: string;
  user_email: string;
  user_display_name: string | null;
  role: string;
  granted_by: string;
  granted_at: string;
}

export interface PendingInviteEntry {
  id: number;
  email: string;
  invited_by: string;
  created_at: string;
}

export type IngestJobStatus =
  | 'pending' | 'surveying' | 'awaiting_selection' | 'processing' | 'finalizing' | 'complete' | 'failed';

export interface ContainerTypeCount {
  type: string;
  count: number;
  bytes: number;
}

/** Load estimate for one container selection (mirrors the backend's estimate_load). */
export interface LoadEstimate {
  items: number;
  bytes: number;
  minutes: number;
  usd: number;
  storage_gb: number;
  over_budget: boolean;
}

/** One surveyed large mailbox container awaiting (or past) the "what to bring in" choice. */
export interface IngestContainer {
  storage_path: string;
  name: string;
  size_bytes: number;
  /** Items outside recoverable/deleted folders, per type. */
  types: ContainerTypeCount[];
  recoverable: { count: number; bytes: number; types: ContainerTypeCount[] };
  selected: boolean;
  estimate: LoadEstimate;
}

/** Linear cost model constants from the API, for live client-side estimates. */
export interface EstimateModel {
  usd_per_item: number;
  usd_per_byte: number;
  items_per_second: number;
  budget_usd: number;
}

export interface IngestJob {
  id: string;
  production_id: number;
  production_name: string;
  status: IngestJobStatus;
  total_files: number;
  processed_files: number;
  skipped_files: number;
  /** Source files accounted for (ingested or skipped); containers expand to many documents. */
  files_done?: number;
  errors: string[];
  created_at: string;
  completed_at: string | null;
  /** Large-container loads: messages selected / loaded / failed. */
  items_total?: number;
  items_done?: number;
  items_failed?: number;
  containers?: IngestContainer[];
  estimate_model?: EstimateModel | Record<string, never>;
}

export interface AwaitingIngest {
  job_id: string;
  name: string;
  size_bytes: number;
}

export interface AiEstimate {
  held: boolean;
  documents_pending: number;
  usd_estimate: number;
  /** Caller may start analysis (manager or admin on this matter). */
  can_run: boolean;
}

export interface AuditLogEntry {
  id: number;
  user_id: string;
  user_email: string;
  action: string;
  resource_type: string;
  resource_id: string | null;
  production_id: number | null;
  details: Record<string, unknown>;
  created_at: string;
}

export interface PaginatedAuditLogs {
  logs: AuditLogEntry[];
  total: number;
  page: number;
  per_page: number;
}

// ── Review Queues & Batches ──

export interface ReviewQueue {
  id: number;
  production_id: number;
  name: string;
  description: string | null;
  query: string;
  filters: Record<string, unknown>;
  status: string;
  created_by: string;
  created_at: string;
  batch_count: number;
  total_documents: number;
  reviewed_documents: number;
}

export interface ReviewBatch {
  id: number;
  queue_id: number;
  queue_name: string;
  reviewer_id: string | null;
  reviewer_email: string | null;
  status: string;
  size: number;
  reviewed_count: number;
  assigned_at: string | null;
  completed_at: string | null;
  created_at: string;
}

export interface BatchDocument {
  id: number;
  batch_id: number;
  document_id: string;
  position: number;
  reviewed: string;
  reviewed_at: string | null;
  bates_begin: string;
  title: string | null;
  next_batch_id?: number | null;
}

export interface DashboardStats {
  total_documents: number;
  reviewed_documents: number;
  pending_documents: number;
  percent_complete: number;
  tag_breakdown: Record<string, Record<string, number>>;
  reviewer_stats: { user_id: string; email: string; reviewed_count: number }[];
  queue_stats: { queue_id: number; name: string; total: number; reviewed: number; batch_count: number }[];
}

export interface QCStats {
  total_decisions: number;
  agree_count: number;
  overturn_count: number;
  overturn_rate: number;
  by_reviewer: { reviewer_id: string; email: string; total: number; overturns: number; overturn_rate: number }[];
}

export interface QCContext {
  batch_document_id: number;
  document_id: string;
  bates_begin: string;
  title: string | null;
  original_reviewer_id: string;
  original_reviewer_email: string | null;
  current_tags: { id: number; name: string; category: string }[];
  existing_decision: { id: number; decision: string; reason: string | null; created_at: string } | null;
}

// ── Annotations ──

export interface Annotation {
  id: number;
  document_id: string;
  page_num: number;
  x_pct: number;
  y_pct: number;
  color: string;
  content: string;
  created_by: string;
  created_by_email: string;
  created_by_display_name: string | null;
  created_at: string;
  updated_at: string;
}

// ── AI Review ──

export interface ReviewCategory {
  /** Identifier: ^[a-z][a-z0-9_]{0,19}$. List order is precedence. */
  name: string;
  color: string;
  description: string;
  /** Tags applied to a document when its AI decision in this category is accepted. */
  tag_ids?: number[];
}

/** The documents a review project covers, when it is not the whole matter. */
export interface ReviewProjectScope {
  kind: 'saved_search' | 'query';
  saved_search_id?: number | null;
  /** The saved search's name (saved_search scopes). */
  name?: string | null;
  query: string;
  include_family: boolean;
  document_count: number;
}

/** Scope sent when creating a project: saved_search_id OR query, not both. */
export interface ReviewScopeInput {
  saved_search_id?: number;
  query?: string;
  include_family?: boolean;
}

export interface ReviewProjectEstimate {
  doc_count: number;
  no_text: number;
  est_usd: number;
  model: string;
}

export interface ReviewProjectStatus {
  status: string;
  total_documents: number;
  processed_documents: number;
  total_cost_tokens: number;
  /** AI batches submitted and not yet applied; while > 0 results are still coming in. */
  pending_batches?: number;
}

export interface ReviewProject {
  id: number;
  production_id: number;
  name: string;
  prompt_text: string;
  prompt_versions: { version: number; text: string; created_at: string }[];
  categories: ReviewCategory[];
  /** null (or absent): the whole matter. */
  scope?: ReviewProjectScope | null;
  /** AI batches submitted and not yet applied. */
  pending_batches?: number;
  model?: string | null;
  sample_size: number;
  agreement_threshold: number;
  status: string;
  total_documents: number;
  processed_documents: number;
  total_cost_tokens: number;
  created_by: string;
  created_at: string;
  updated_at: string;
  sample_agreement_rate: number | null;
  decision_breakdown: Record<string, number> | null;
  is_primary?: boolean;
}

export interface ClassifyEstimate {
  doc_count: number;
  est_input_tokens: number;
  est_output_tokens: number;
  est_usd: number;
}

export interface AIReviewResult {
  id: number;
  project_id: number;
  document_id: string;
  bates_begin: string | null;
  title: string | null;
  is_sample: number;
  ai_decision: string;
  confidence_score: number;
  reasoning: string;
  key_excerpts: { text: string; start_offset: number; end_offset: number }[];
  considerations: string | null;
  attorney_decision: string | null;
  attorney_note: string | null;
  prompt_version: number;
  api_model: string;
  api_cost_tokens: number;
  created_at: string;
}

export interface PaginatedReviewResults {
  results: AIReviewResult[];
  total: number;
  page: number;
  per_page: number;
  agreement_rate: number | null;
}

// ── Intelligence ──

export interface ClusterInfo {
  id: number;
  cluster_index: number;
  label: string | null;
  doc_count: number;
  page_count: number;
}

export interface DuplicateEntry {
  document_id: string;
  bates_begin: string;
  title: string | null;
  similarity: number;
  type: string;
  custodian: string | null;
}

export interface FamilyMember {
  document_id: string;
  bates_begin: string;
  title: string | null;
  is_inclusive: boolean;
}

export interface FamilyThread {
  family: FamilyMember[];
  thread: FamilyMember[];
}

export interface ProductionBriefData {
  overview: string;
  key_players: string[];
  date_range: string | null;
  notable_documents: { bates: string; reason: string }[];
  generated_at: string;
  model: string;
}

export type PipelineStageState = 'pending' | 'running' | 'done' | 'failed' | 'waiting' | 'applying';

export interface PipelineStatus {
  clustering?: PipelineStageState;
  summaries?: PipelineStageState;
  brief?: PipelineStageState;
  entities?: PipelineStageState;
  timeline_review?: PipelineStageState;
  errors?: Record<string, string>;
  updated_at?: string;
}

export interface PipelineInfo {
  status: PipelineStatus | null;
  brief: ProductionBriefData | null;
  case_context: string | null;
  /** Documents summarized so far / total — progress for the summaries stage. */
  summarized_count?: number;
  doc_count?: number;
  key_players_resolved?: { name: string; entity_id: string | null }[] | null;
}

export interface ClusterDocument {
  document_id: string;
  bates_begin: string;
  title: string | null;
}

// ── Ontology ──

export interface EntityMentionSpan {
  surface_text: string;
  start_offset: number | null;
  end_offset: number | null;
}

export interface DocEntity {
  id: string;
  entity_type: 'person' | 'org';
  canonical_name: string;
  mention_count: number;
  mentions: EntityMentionSpan[];
}

export interface EntityProfile {
  id: string;
  production_id: number;
  entity_type: 'person' | 'org';
  canonical_name: string;
  aliases: string[];
  attributes: { role?: string; emails?: string[] };
  overview: string | null;
  mention_count: number;
  document_count: number;
}

export interface EntityDocMentions {
  document_id: string;
  bates_begin: string;
  title: string | null;
  mentions: { surface_text: string; context_snippet: string | null; start_offset: number | null }[];
}

export interface EntityMentionsPage {
  documents: EntityDocMentions[];
  total: number;
}

export interface EntityConnection {
  entity_id: string;
  canonical_name: string;
  entity_type: 'person' | 'org';
  relationship_type?: string | null;
  description?: string | null;
  document_id?: string | null;
  shared_doc_count?: number | null;
}

export interface SharedEvent {
  event_id: number;
  description: string;
  event_type: string;
  event_date: string | null;
  document_id: string;
}

export interface EntityConnections {
  stated: EntityConnection[];
  cooccurrence: EntityConnection[];
  shared_events: SharedEvent[];
}

export interface EntityListItem {
  id: string;
  entity_type: 'person' | 'org';
  canonical_name: string;
  mention_count: number;
  document_count: number;
  /** ISO date of the first/last dated event this entity participates in.
   * Optional: only the production entities list computes them; absent or
   * null means "no dated events" and the UI simply omits the span. */
  first_seen?: string | null;
  last_seen?: string | null;
  /** attributes.role surfaced for cast cards; absent/null when unset. */
  role?: string | null;
  /** Standing in THIS matter — declared, not inferred. Promotes the entity to
   *  the principal tier ahead of mention frequency. Absent/null when unset. */
  case_role?: CaseRole | null;
}

/** A jump target for a partially-typed document number. Light on purpose —
 *  this is navigation, not a document payload. */
export interface BatesCandidate {
  id: string;
  bates_begin: string;
  bates_end: string;
  title: string | null;
  page_count: number;
}

export interface BatesCandidates {
  candidates: BatesCandidate[];
  truncated: boolean;
}

/** Declared standing in the matter. Persisted in entities.attributes.case_role;
 *  these strings must stay in sync with models.CASE_ROLES on the backend. */
export type CaseRole =
  | 'plaintiff'
  | 'defendant'
  | 'plaintiff_counsel'
  | 'defense_counsel'
  | 'witness';

export interface EntityListPage {
  entities: EntityListItem[];
  total: number;
}

/** Response of PATCH /api/entities/{id} — server-side truth after a rename. */
export interface EntityRenameResult {
  id: string;
  canonical_name: string;
  aliases: string[];
}

export interface MergeSuggestion {
  id: number;
  score: number;
  rationale: string;
  status: string;
  entity_a: EntityListItem;
  entity_b: EntityListItem;
}

// ── Ontology surfaces ──

export interface TimelineParticipant {
  entity_id: string;
  canonical_name: string;
  entity_type: 'person' | 'org';
}

export type DatePrecision = 'day' | 'month' | 'year' | 'unknown';

export interface TimelineEvent {
  event_id: number;
  description: string;
  event_type: string;
  event_date: string | null;
  date_precision: DatePrecision;
  /** 1 (routine) … 5 (pivotal). Unrated legacy rows present as 3. */
  significance: number;
  /** Verbatim phrase the date was read from; null when undated or unsourced. */
  date_source_text: string | null;
  document_id: string;
  bates_begin: string;
  title: string | null;
  participants: TimelineParticipant[];
}

/** Response of PATCH /api/events/{id} — server-side truth after a date correction. */
export interface EventEditResult {
  event_id: number;
  event_type: string;
  description: string;
  event_date: string | null;
  date_precision: DatePrecision;
  significance: number;
  date_source_text: string | null;
  document_id: string;
}

export interface TimelinePage {
  events: TimelineEvent[];
  total: number;
  undated_count: number;
}

export interface TimelineReviewStatus {
  state: 'running' | 'done' | 'failed' | null;
  error?: string | null;
  summary: { merged?: number; deleted?: number; edited?: number; rerated?: number; skipped?: number } | null;
}

export interface GraphNode {
  id: string;
  canonical_name: string;
  entity_type: 'person' | 'org';
  mention_count: number;
}

export interface GraphEdge {
  source: string;
  target: string;
  kind: 'stated' | 'cooccurrence';
  relationship_type?: string | null;
  weight: number;
}

export interface GraphData {
  nodes: GraphNode[];
  edges: GraphEdge[];
  truncated: boolean;
}

export interface ChipEntity {
  entity_id: string;
  canonical_name: string;
  entity_type: 'person' | 'org';
}

/** Saved AI chat history. Conversations belong to a matter and are shared by
 *  its team, so every turn carries its author for attribution. */
export interface ConversationSummary {
  id: string;
  production_id: number;
  title: string | null;
  created_by: string;
  created_by_email: string | null;
  message_count: number;
  created_at: string;
  updated_at: string;
}

export interface ConversationMessage {
  id: number;
  role: 'user' | 'assistant';
  content: string;
  user_id: string | null;
  user_email: string | null;
  attachments: string[];
  created_at: string;
}

export interface ConversationDetail extends ConversationSummary {
  messages: ConversationMessage[];
}

export type EmailScope = 'from' | 'any';

export interface EmailFilter {
  address: string;
  scope: EmailScope;
}

/** Search filters beyond text + metadata. Dates are YYYY-MM-DD, inclusive. */
export interface SearchExtras {
  email?: EmailFilter;
  dateFrom?: string;
  dateTo?: string;
}

export type SearchSort = 'relevance' | 'bates' | 'date_asc' | 'date_desc';

/** The /api/search filters, so a bulk action resolves the same set. */
export interface BulkTagQuery {
  q: string;
  production_id: number;
  metadata?: Record<string, string> | null;
  file_type?: string | null;
  source_party?: string | null;
  source_type?: string | null;
  email_address?: string | null;
  email_scope?: EmailScope;
  date_from?: string | null;
  date_to?: string | null;
  /** Reviewer's IANA timezone; date bounds are whole days in it. */
  tz?: string | null;
  folder_id?: number | null;
  /** The "Mentions: <entity>" filter: only documents mentioning this person/org. */
  entity_id?: string | null;
  /** The browse list's tag filter. */
  tag_id?: number | null;
  /** Browse list "select all": with no text or filters, every document in production_id. */
  whole_production?: boolean;
}

/** A named set of a matter's documents (GET /api/productions/{id}/folders). */
export interface FolderInfo {
  id: number;
  production_id: number;
  name: string;
  document_count: number;
  created_at: string;
}

export interface FolderAddResult {
  matched: number;
  attachments_added: number;
  added: number;
  already_in_folder: number;
  document_count: number;
}

export interface BulkTagByQueryBody {
  doc_ids?: string[];
  query?: BulkTagQuery;
  tag_id: number;
  include_attachments: boolean;
  conflict_action?: 'switch' | 'leave' | null;
  disposition?: 'withhold' | 'redact_in_part' | 'produce' | null;
  description?: string | null;
  overwrite_existing?: boolean;
  dry_run: boolean;
}

export interface BulkTagDryRun {
  matched: number;
  attachments_added: number;
  total: number;
  already_tagged: number;
  conflicts: number;
  conflict_tags: { tag_id: number; name: string; count: number }[];
  /** Docs that already have a privilege disposition/description. */
  existing_overrides: number;
}

export interface BulkTagApplied {
  total: number;
  tagged: number;
  already_tagged: number;
  switched: number;
  left: number;
  overridden: number;
  skipped_existing_overrides: number;
}

/** POST /api/documents/bulk-untag-by-query: one tag off many documents. */
export interface BulkUntagByQueryBody {
  doc_ids?: string[];
  query?: BulkTagQuery;
  tag_id: number;
  include_attachments: boolean;
  dry_run: boolean;
}

export interface BulkUntagDryRun {
  matched: number;
  attachments_added: number;
  total: number;
  /** Documents that carry the tag now: the ones it comes off. */
  tagged: number;
  /** Of those, family members that were not selected or matched. */
  tagged_family: number;
  /** Of those, how many keep a privilege log entry written on them. */
  privilege_entries_kept: number;
}

export interface BulkUntagApplied {
  total: number;
  removed: number;
}

export type PrivilegeDisposition = 'withhold' | 'redact_in_part' | 'produce';

/** One privilege log entry (GET /api/productions/{id}/privilege-log). */
export interface PrivilegeLogRow {
  document_id: string;
  bates_begin: string;
  bates_end: string;
  doc_date: string | null;
  custodian: string | null;
  author: string | null;
  recipients: string | null;
  file_type: string | null;
  /** Effective disposition: the override, else derived from tags/redactions. */
  disposition: PrivilegeDisposition;
  basis: string[];
  /** What the log says: the hand-written text, else the generated sentence. */
  description: string;
  /** The generated sentence, shown as the editor's placeholder. */
  generated_description: string;
  disposition_override: PrivilegeDisposition | null;
  description_override: string | null;
  qc_status: string;
  /** Production-set log only: the Bates numbers it was produced under
   *  (null before the set is locked). bates_begin is then the control number. */
  produced_bates_begin?: string | null;
  produced_bates_end?: string | null;
}

/** The ordered list a document was opened from (a production set, search
 *  results): Prev / Next in the viewer step through it, not the matter. */
export interface DocNavContext {
  ids: string[];
  /** What the list is, said in the viewer: "Proposed production “Vol 3”". */
  label: string;
  /** Per document, shown beside its position (a produced Bates range). */
  marks?: Record<string, string>;
}
