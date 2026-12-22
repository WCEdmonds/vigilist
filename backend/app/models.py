import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    Column,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, deferred, relationship
from sqlalchemy.types import UserDefinedType


class TSVector(UserDefinedType):
    cache_ok = True

    def get_col_spec(self):
        return "TSVECTOR"


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    id = Column(String(128), primary_key=True)  # Firebase UID
    email = Column(String(255), nullable=False, unique=True)
    display_name = Column(String(255), nullable=True)
    created_at = Column(DateTime, server_default=func.now(), nullable=False)


class Organization(Base):
    """A tenant (e.g. a law firm) served on a *.vigilist.co subdomain.

    Access model:
    - Any user whose email domain is in `member_domains` is a member of the
      org and gets `member_role` access to every production owned by the org.
    - A production is auto-assigned to the org at creation time when its
      creator's email domain is in `member_domains`, OR the creator's exact
      email is in `creator_emails` (for individuals outside the member
      domains — e.g. an external admin whose personal email should still
      file productions under this org).
    """

    __tablename__ = "organizations"

    id = Column(Integer, primary_key=True, autoincrement=True)
    # Subdomain label — e.g. "thirulaw" for thirulaw.vigilist.co.
    slug = Column(String(63), nullable=False, unique=True)
    name = Column(String(255), nullable=False)
    # Role granted to member-domain users on the org's productions.
    member_role = Column(String(20), nullable=False, server_default="reviewer")
    # Email domains whose users are members (lowercase, no "@"): ["thirulaw.com"]
    member_domains = Column(ARRAY(String), nullable=False, server_default="{}")
    # Extra individual emails (lowercase) whose new productions file under this
    # org even though their domain isn't a member domain.
    creator_emails = Column(ARRAY(String), nullable=False, server_default="{}")
    # P4-1 — enterprise SSO: Identity Platform provider bound to this org
    # (e.g. "saml.acme"); when enforced, member-domain users MUST sign in
    # through it (creator_emails exempt as the lockout escape hatch).
    sso_provider_id = Column(String(100), nullable=True)
    sso_enforced = Column(Boolean, nullable=False, server_default="false")
    created_at = Column(DateTime, server_default=func.now(), nullable=False)

    productions = relationship("Production", back_populates="organization")


class Production(Base):
    __tablename__ = "productions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(255), nullable=False, unique=True)
    description = Column(Text, nullable=True)
    owner_id = Column(String(128), ForeignKey("users.id"), nullable=True)
    organization_id = Column(Integer, ForeignKey("organizations.id", ondelete="SET NULL"), nullable=True)
    case_context = Column(Text, nullable=True)
    brief = Column(JSONB, nullable=True)
    ai_pipeline_status = Column(JSONB, nullable=True)
    # Set when a load contains a large container or adds many documents; sticks
    # until someone explicitly runs analysis.
    ai_hold = Column(Boolean, nullable=False, default=False, server_default="false")
    created_at = Column(DateTime, server_default=func.now(), nullable=False)

    documents = relationship("Document", back_populates="production")
    owner = relationship("User", foreign_keys=[owner_id])
    organization = relationship("Organization", back_populates="productions")
    access_list = relationship("ProductionAccess", back_populates="production", cascade="all, delete-orphan")


class Document(Base):
    __tablename__ = "documents"
    __table_args__ = (
        UniqueConstraint("production_id", "bates_begin", name="uq_prod_bates"),
        Index("ix_documents_bates_begin", "bates_begin"),
        Index("ix_documents_bates_end", "bates_end"),
        Index("ix_documents_text_search", "text_search_vector", postgresql_using="gin"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    production_id = Column(Integer, ForeignKey("productions.id"), nullable=False)
    bates_begin = Column(String(50), nullable=False)
    bates_end = Column(String(50), nullable=False)
    page_count = Column(Integer, nullable=False, default=1)
    metadata_ = Column("metadata", JSONB, nullable=False, default=dict)
    title = Column(String(200), nullable=True)
    summary = Column(Text, nullable=True)
    text_content = Column(Text, nullable=True)
    # Deferred: nothing reads this as a Python value — every use is either a
    # raw SQL UPDATE that rebuilds it or a SQL expression on the column object
    # (`Document.text_search_vector.op("@@")`, `func.ts_rank(...)`), both of
    # which are unaffected by deferral. Loading it was pure waste: it is ~8.5MB
    # across the corpus, fetched from Neon on every `select(Document)` and
    # discarded at serialization. Deferring here fixes all 14 call sites at
    # once and any future one.
    #
    # text_content is NOT deferred alongside it: 45 places read that attribute,
    # and a lazy load in async context raises MissingGreenlet (the failure mode
    # behind #86). It has to be excluded per-query with load_only() instead.
    text_search_vector = deferred(Column(TSVector, nullable=True))
    native_path = Column(String(500), nullable=True)
    image_paths = Column(JSONB, nullable=False, default=list)
    raw_image_paths = Column(JSONB, nullable=False, default=list)
    # P1-6 — per-page word-box sidecar paths, index-aligned with image_paths
    ocr_paths = Column(JSONB, nullable=False, default=list)
    # On-demand imaging for redaction (emails, PDF/image attachments):
    # queued | running | done | failed; null = never imaged (or ingested with pages).
    imaging_status = Column(String(20), nullable=True)
    imaging_error = Column(String(500), nullable=True)
    imaging_requested_at = Column(DateTime(timezone=True), nullable=True)
    imaged_from = Column(String(20), nullable=True)  # email | pdf | image | office
    # Emails: page-1 box of each header line, {field: {page, x, y, w, h}} in
    # 0-100 page percentages; blanks load-file fields a redaction covers.
    header_regions = Column(JSONB, nullable=True)
    # Emails: ids (str) of the family's attachment documents whose images
    # these pages draw inside the email (inline images: signature logos,
    # pasted screenshots). NULL = laid out before this was recorded, or not
    # an email. Cleared whenever pages are reset.
    inline_drawn = Column(JSONB(none_as_null=True), nullable=True)
    # Of inline_drawn, the ones the drawing stands in for (small single-frame
    # logos and icons drawn at about their size): the Attachments: line
    # leaves them out and a production set may leave them out.
    inline_replaced = Column(JSONB(none_as_null=True), nullable=True)
    processing_status = Column(String(20), nullable=False, default="pending")
    family_id = Column(String(255), nullable=True)
    thread_id = Column(String(255), nullable=True)
    is_inclusive = Column(Boolean, nullable=False, default=False)
    # Phase 0 SP4b-2 — email threading headers (parent email Documents only)
    message_id = Column(String(500), nullable=True, index=True)
    in_reply_to = Column(String(500), nullable=True)
    email_references = Column(Text, nullable=True)

    # Phase 0 SP1 — typed metadata (promoted from load-file columns)
    custodian = Column(String(255), nullable=True, index=True)
    # P0-SP5 — source designation (who this load came from; set per ingest)
    source_party = Column(String(255), nullable=True, index=True)
    source_type = Column(String(20), nullable=True, index=True)  # 'collection' | 'received'
    date_sent = Column(DateTime(timezone=True), nullable=True, index=True)
    date_received = Column(DateTime(timezone=True), nullable=True)
    date_created = Column(DateTime(timezone=True), nullable=True)
    date_modified = Column(DateTime(timezone=True), nullable=True)
    file_hash_md5 = Column(String(32), nullable=True)
    file_hash_sha256 = Column(String(64), nullable=True, index=True)
    file_type = Column(String(50), nullable=True, index=True)
    file_name = Column(String(500), nullable=True)
    source_path = Column(String(1000), nullable=True)
    extraction_status = Column(String(20), nullable=False, server_default="ok")
    extraction_error = Column(Text, nullable=True)
    email_from = Column(String(500), nullable=True)
    email_to = Column(Text, nullable=True)
    email_cc = Column(Text, nullable=True)
    email_bcc = Column(Text, nullable=True)
    email_subject = Column(String(1000), nullable=True)
    # Original HTML body for the email preview. Deferred: only the email
    # endpoint reads it, so list/search queries don't pay its egress.
    email_body_html = deferred(Column(Text, nullable=True))

    # P1-4/5 — privilege overrides (NULL = derived / templated)
    privilege_disposition = Column(String(20), nullable=True)
    privilege_description = Column(Text, nullable=True)

    # Ontology — per-document extraction idempotency marker
    entities_extracted_at = Column(DateTime, nullable=True)

    production = relationship("Production", back_populates="documents")
    tags = relationship("DocumentTag", back_populates="document", cascade="all, delete-orphan")
    notes = relationship("Note", back_populates="document", cascade="all, delete-orphan", order_by="Note.created_at.desc()")
    annotations = relationship("Annotation", back_populates="document", cascade="all, delete-orphan", order_by="Annotation.page_num, Annotation.created_at")
    chunks = relationship("DocumentChunk", back_populates="document", cascade="all, delete-orphan")


class DocumentChunk(Base):
    __tablename__ = "document_chunks"
    __table_args__ = (
        UniqueConstraint("document_id", "chunk_index", name="uq_chunk_doc_idx"),
        Index("ix_chunks_document_id", "document_id"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    document_id = Column(UUID(as_uuid=True), ForeignKey("documents.id", ondelete="CASCADE"), nullable=False)
    chunk_index = Column(Integer, nullable=False)
    content = Column(Text, nullable=False)
    embedding = Column(Vector(1024), nullable=False)

    document = relationship("Document", back_populates="chunks")


class Tag(Base):
    __tablename__ = "tags"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(100), nullable=False)
    category = Column(String(50), nullable=False)
    color = Column(String(20), nullable=False, default="gray")
    keyboard_shortcut = Column(String(5), nullable=True)
    production_id = Column(Integer, ForeignKey("productions.id"), nullable=True)
    is_privilege = Column(Boolean, nullable=False, default=False)
    # Confidentiality legend this tag stamps on produced documents
    # ("CONFIDENTIAL", "ATTORNEYS' EYES ONLY"); see services/designations.py.
    designation = Column(String(100), nullable=True)

    document_tags = relationship("DocumentTag", back_populates="tag")


class DocumentTag(Base):
    __tablename__ = "document_tags"
    __table_args__ = (
        UniqueConstraint("document_id", "tag_id", name="uq_doc_tag"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    document_id = Column(UUID(as_uuid=True), ForeignKey("documents.id", ondelete="CASCADE"), nullable=False)
    tag_id = Column(Integer, ForeignKey("tags.id", ondelete="CASCADE"), nullable=False)
    applied_by = Column(String(100), nullable=False)
    applied_at = Column(DateTime, server_default=func.now(), nullable=False)

    document = relationship("Document", back_populates="tags")
    tag = relationship("Tag", back_populates="document_tags")


class Note(Base):
    __tablename__ = "notes"

    id = Column(Integer, primary_key=True, autoincrement=True)
    document_id = Column(UUID(as_uuid=True), ForeignKey("documents.id", ondelete="CASCADE"), nullable=False)
    content = Column(Text, nullable=False)
    timestamp = Column(Float, nullable=True)  # seconds into media file, null = no timestamp
    created_by = Column(String(100), nullable=False)
    created_at = Column(DateTime, server_default=func.now(), nullable=False)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now(), nullable=False)

    document = relationship("Document", back_populates="notes")


class Folder(Base):
    """A named set of a matter's documents that reviewers work from (e.g. one
    time period). A snapshot: membership changes only when someone adds or
    removes documents, never because a search would now match differently."""
    __tablename__ = "folders"
    __table_args__ = (
        UniqueConstraint("production_id", "name", name="uq_folder_name"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    production_id = Column(Integer, ForeignKey("productions.id", ondelete="CASCADE"), nullable=False, index=True)
    name = Column(String(200), nullable=False)
    created_by = Column(String(100), nullable=False)
    created_at = Column(DateTime, server_default=func.now(), nullable=False)


class FolderDocument(Base):
    __tablename__ = "folder_documents"
    __table_args__ = (
        UniqueConstraint("folder_id", "document_id", name="uq_folder_doc"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    folder_id = Column(Integer, ForeignKey("folders.id", ondelete="CASCADE"), nullable=False, index=True)
    document_id = Column(UUID(as_uuid=True), ForeignKey("documents.id", ondelete="CASCADE"), nullable=False, index=True)
    added_by = Column(String(100), nullable=False)
    added_at = Column(DateTime, server_default=func.now(), nullable=False)


class SavedSearch(Base):
    __tablename__ = "saved_searches"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(255), nullable=False)
    query = Column(String(1000), nullable=False, default="")
    filters = Column(JSONB, nullable=False, default=dict)
    created_by = Column(String(100), nullable=False)
    created_at = Column(DateTime, server_default=func.now(), nullable=False)


# Role values: "admin", "manager", "reviewer", "readonly"
# The production owner (Production.owner_id) implicitly has full admin access.
class ProductionAccess(Base):
    __tablename__ = "production_access"
    __table_args__ = (
        UniqueConstraint("production_id", "user_id", name="uq_prod_user"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    production_id = Column(Integer, ForeignKey("productions.id", ondelete="CASCADE"), nullable=False)
    user_id = Column(String(128), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    role = Column(String(20), nullable=False, server_default="reviewer")
    granted_by = Column(String(128), ForeignKey("users.id"), nullable=False)
    granted_at = Column(DateTime, server_default=func.now(), nullable=False)

    production = relationship("Production", back_populates="access_list")
    user = relationship("User", foreign_keys=[user_id])
    granter = relationship("User", foreign_keys=[granted_by])


class PendingInvite(Base):
    __tablename__ = "pending_invites"
    __table_args__ = (
        UniqueConstraint("production_id", "email", name="uq_prod_email_invite"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    production_id = Column(Integer, ForeignKey("productions.id", ondelete="CASCADE"), nullable=False)
    email = Column(String(255), nullable=False)
    invited_by = Column(String(128), ForeignKey("users.id"), nullable=False)
    role = Column(String(20), nullable=False, server_default="reviewer")
    created_at = Column(DateTime, server_default=func.now(), nullable=False)

    production = relationship("Production")
    inviter = relationship("User", foreign_keys=[invited_by])


class IngestJob(Base):
    __tablename__ = "ingest_jobs"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    production_id = Column(Integer, ForeignKey("productions.id", ondelete="CASCADE"), nullable=False)
    user_id = Column(String(128), ForeignKey("users.id"), nullable=False)
    status = Column(String(20), nullable=False, default="pending")
    source_format = Column(String(20), nullable=False, server_default="relativity")
    total_files = Column(Integer, nullable=False, default=0)
    processed_files = Column(Integer, nullable=False, default=0)
    skipped_files = Column(Integer, nullable=False, default=0)
    # Stable per-record keys already counted in skipped_files. Cloud Tasks
    # retries re-walk their slice; the guard on this set keeps each record
    # from inflating the counter on every retry.
    skipped_keys = Column(JSONB, nullable=False, default=list)
    # Stable keys of source files fully ingested. Native containers expand to
    # many documents, so completion counts distinct done/skipped source keys
    # instead of comparing processed_files (documents) to total_files (files).
    done_keys = Column(JSONB, nullable=False, default=list, server_default="[]")
    errors = Column(JSONB, nullable=False, default=list)
    field_mapping = Column(JSONB, nullable=False, default=dict)
    # Large-container ingest: keyed by storage_path.
    survey = Column(JSONB, nullable=False, default=dict, server_default="{}")
    selection = Column(JSONB, nullable=False, default=dict, server_default="{}")
    items_total = Column(Integer, nullable=False, default=0, server_default="0")
    items_done = Column(Integer, nullable=False, default=0, server_default="0")
    items_failed = Column(Integer, nullable=False, default=0, server_default="0")
    created_at = Column(DateTime, server_default=func.now(), nullable=False)
    completed_at = Column(DateTime, nullable=True)

    production = relationship("Production")
    user = relationship("User")


class IngestChunk(Base):
    """One independently retryable unit of a large-container load."""

    __tablename__ = "ingest_chunks"
    __table_args__ = (Index("ix_ingest_chunks_job_status", "job_id", "status"),)

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    job_id = Column(UUID(as_uuid=True), ForeignKey("ingest_jobs.id", ondelete="CASCADE"), nullable=False, index=True)
    kind = Column(String(10), nullable=False)  # items | embed | post
    container_path = Column(String(500), nullable=True)
    slices = Column(JSONB, nullable=False, default=list, server_default="[]")  # [[folder_index, start, end], ...]
    doc_ids = Column(JSONB, nullable=False, default=list, server_default="[]")  # embed chunks
    type_filter = Column(JSONB, nullable=False, default=list, server_default="[]")
    global_offset = Column(Integer, nullable=False, default=0, server_default="0")
    item_count = Column(Integer, nullable=False, default=0, server_default="0")
    status = Column(String(12), nullable=False, default="pending", server_default="pending")
    attempts = Column(Integer, nullable=False, default=0, server_default="0")
    error = Column(Text, nullable=True)
    parent_id = Column(UUID(as_uuid=True), nullable=True)
    # items chunks: local position of the item being built, written before
    # each build and cleared when an attempt releases after an error. Left
    # set only by a worker that died mid-item.
    cursor = Column(Integer, nullable=True)
    # Consecutive attempts that started building the item at ``cursor``. The
    # item is skipped as poison only after two attempts died on it.
    cursor_hits = Column(Integer, nullable=False, default=0, server_default="0")
    # Requests for this chunk that failed before its claim (e.g. database
    # unavailable). Past the cap the task is acknowledged and the failure
    # recorded on the job, instead of crash-looping under Cloud Tasks.
    preclaim_failures = Column(Integer, nullable=False, default=0, server_default="0")
    created_at = Column(DateTime, server_default=func.now(), nullable=False)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now(), nullable=False)


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(String(128), ForeignKey("users.id"), nullable=False)
    user_email = Column(String(255), nullable=False)
    action = Column(String(50), nullable=False)
    resource_type = Column(String(50), nullable=False)
    resource_id = Column(String(255), nullable=True)
    production_id = Column(Integer, ForeignKey("productions.id", ondelete="CASCADE"), nullable=True)
    details = Column(JSONB, nullable=False, default=dict)
    created_at = Column(DateTime, server_default=func.now(), nullable=False)

    user = relationship("User", foreign_keys=[user_id])


class ReviewQueue(Base):
    __tablename__ = "review_queues"

    id = Column(Integer, primary_key=True, autoincrement=True)
    production_id = Column(Integer, ForeignKey("productions.id", ondelete="CASCADE"), nullable=False)
    name = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    query = Column(String(1000), nullable=False, default="")
    filters = Column(JSONB, nullable=False, default=dict)
    status = Column(String(20), nullable=False, default="active")
    created_by = Column(String(128), ForeignKey("users.id"), nullable=False)
    created_at = Column(DateTime, server_default=func.now(), nullable=False)

    production = relationship("Production")
    creator = relationship("User", foreign_keys=[created_by])
    batches = relationship("ReviewBatch", back_populates="queue", cascade="all, delete-orphan")


class ReviewBatch(Base):
    __tablename__ = "review_batches"

    id = Column(Integer, primary_key=True, autoincrement=True)
    queue_id = Column(Integer, ForeignKey("review_queues.id", ondelete="CASCADE"), nullable=False)
    reviewer_id = Column(String(128), ForeignKey("users.id"), nullable=True)
    status = Column(String(20), nullable=False, default="pending")
    size = Column(Integer, nullable=False, default=0)
    reviewed_count = Column(Integer, nullable=False, default=0)
    assigned_at = Column(DateTime, nullable=True)
    completed_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, server_default=func.now(), nullable=False)

    queue = relationship("ReviewQueue", back_populates="batches")
    reviewer = relationship("User", foreign_keys=[reviewer_id])
    documents = relationship("BatchDocument", back_populates="batch", cascade="all, delete-orphan")


class BatchDocument(Base):
    __tablename__ = "batch_documents"
    __table_args__ = (
        UniqueConstraint("batch_id", "document_id", name="uq_batch_doc"),
        Index("ix_batch_documents_document_id", "document_id"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    batch_id = Column(Integer, ForeignKey("review_batches.id", ondelete="CASCADE"), nullable=False)
    document_id = Column(UUID(as_uuid=True), ForeignKey("documents.id", ondelete="CASCADE"), nullable=False)
    position = Column(Integer, nullable=False)
    reviewed = Column(String(20), nullable=False, default="pending")
    reviewed_at = Column(DateTime, nullable=True)

    batch = relationship("ReviewBatch", back_populates="documents")
    document = relationship("Document")


class QCDecision(Base):
    __tablename__ = "qc_decisions"
    __table_args__ = (
        UniqueConstraint("batch_document_id", "qc_reviewer_id", name="uq_qc_decision"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    batch_document_id = Column(Integer, ForeignKey("batch_documents.id", ondelete="CASCADE"), nullable=False)
    original_reviewer_id = Column(String(128), ForeignKey("users.id"), nullable=False)
    qc_reviewer_id = Column(String(128), ForeignKey("users.id"), nullable=False)
    decision = Column(String(20), nullable=False)
    reason = Column(Text, nullable=True)
    original_tags = Column(JSONB, nullable=False, default=list)
    new_tags = Column(JSONB, nullable=True)
    created_at = Column(DateTime, server_default=func.now(), nullable=False)

    batch_document = relationship("BatchDocument")
    original_reviewer = relationship("User", foreign_keys=[original_reviewer_id])
    qc_reviewer = relationship("User", foreign_keys=[qc_reviewer_id])


class Annotation(Base):
    __tablename__ = "annotations"
    __table_args__ = (
        Index("ix_annotations_document_id", "document_id"),
        Index("ix_annotations_created_by", "created_by"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    document_id = Column(UUID(as_uuid=True), ForeignKey("documents.id", ondelete="CASCADE"), nullable=False)
    page_num = Column(Integer, nullable=False)
    x_pct = Column(Float, nullable=False)
    y_pct = Column(Float, nullable=False)
    color = Column(String(20), nullable=False, default="blue")
    content = Column(Text, nullable=False, default="")
    created_by = Column(String(128), nullable=False)
    created_at = Column(DateTime, server_default=func.now(), nullable=False)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now(), nullable=False)

    document = relationship("Document", back_populates="annotations")


class Redaction(Base):
    __tablename__ = "redactions"
    __table_args__ = (
        Index("ix_redactions_document_id", "document_id"),
        Index("ix_redactions_doc_page", "document_id", "page_num"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    document_id = Column(UUID(as_uuid=True), ForeignKey("documents.id", ondelete="CASCADE"), nullable=False)
    page_num = Column(Integer, nullable=False)
    x_pct = Column(Float, nullable=False)
    y_pct = Column(Float, nullable=False)
    w_pct = Column(Float, nullable=False)
    h_pct = Column(Float, nullable=False)
    reason_code = Column(String(40), nullable=False)
    note = Column(Text, nullable=True)
    created_by = Column(String(128), nullable=False)
    created_at = Column(DateTime, server_default=func.now(), nullable=False)
    updated_at = Column(DateTime, onupdate=func.now(), nullable=True)


class RedactionQCDecision(Base):
    __tablename__ = "redaction_qc_decisions"
    __table_args__ = (
        Index("ix_rqc_document_id", "document_id"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    document_id = Column(UUID(as_uuid=True), ForeignKey("documents.id", ondelete="CASCADE"), nullable=False)
    decision = Column(String(20), nullable=False)  # 'approved' | 'rejected'
    note = Column(Text, nullable=True)
    redaction_count = Column(Integer, nullable=False)  # snapshot at decision time
    decided_by = Column(String(128), nullable=False)
    decided_at = Column(DateTime, server_default=func.now(), nullable=False)


class ProductionSet(Base):
    """A deliverable volume built within a matter (P2-1). NOT the Production
    model above — that is the matter/case container."""

    __tablename__ = "production_sets"
    __table_args__ = (
        UniqueConstraint("production_id", "name", name="uq_prodset_name"),
        Index("ix_production_sets_production_id", "production_id"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    production_id = Column(Integer, ForeignKey("productions.id", ondelete="CASCADE"), nullable=False)
    name = Column(String(255), nullable=False)
    status = Column(String(20), nullable=False, default="draft")  # 'draft' | 'locked'
    prefix = Column(String(50), nullable=False)
    padding = Column(Integer, nullable=False, default=6)
    start_number = Column(Integer, nullable=False, default=1)
    sort_key = Column(String(30), nullable=False, default="control_number")
    designation = Column(String(100), nullable=True)
    created_by = Column(String(128), nullable=False)
    created_at = Column(DateTime, server_default=func.now(), nullable=False)
    locked_by = Column(String(128), nullable=True)
    locked_at = Column(DateTime, nullable=True)
    # P2-2 — render state
    render_status = Column(String(20), nullable=False, default="not_started")  # not_started|rendering|rendered|error
    render_error = Column(Text, nullable=True)
    rendered_at = Column(DateTime, nullable=True)
    # P2-3 — package state
    package_status = Column(String(20), nullable=False, default="not_started")  # not_started|packaging|packaged|error
    package_error = Column(Text, nullable=True)
    package_path = Column(String(500), nullable=True)
    packaged_at = Column(DateTime, nullable=True)
    # P2-3.5 — validation conflict override audit (Relativity "Restriction override by/on")
    conflicts_overridden_by = Column(String(128), nullable=True)
    conflicts_overridden_at = Column(DateTime, nullable=True)
    # P2-5 — output options
    image_format = Column(String(10), nullable=False, default="pdf")  # 'pdf' | 'tiff'
    native_file_types = Column(JSONB, nullable=False, default=list)   # file_type values produced natively
    volume_max_mb = Column(Integer, nullable=True)                    # NULL = single volume
    # Leave out, at lock, attachments whose images are drawn inside their
    # produced email (inline logos). Lock records what it left out in
    # omitted_items ({document_id, control_number, parent_control_number})
    # so unlock can put those documents back.
    omit_inline_attachments = Column(Boolean, nullable=False, default=False,
                                     server_default="false")
    omitted_items = Column(JSONB(none_as_null=True), nullable=True)
    # sha256 of images a reviewer chose to leave out too, whatever their size
    # (a group logo, a person's photo): see production_validation.inline_omissions.
    omit_inline_images = Column(JSONB, nullable=False, default=list,
                                server_default=text("'[]'::jsonb"))

    items = relationship("ProductionSetItem", back_populates="production_set", cascade="all, delete-orphan")


class ProductionSetItem(Base):
    __tablename__ = "production_set_items"
    __table_args__ = (
        UniqueConstraint("production_set_id", "document_id", name="uq_prodset_item_doc"),
        Index("ix_prodset_items_set_id", "production_set_id"),
        Index("ix_prodset_items_document_id", "document_id"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    production_set_id = Column(Integer, ForeignKey("production_sets.id", ondelete="CASCADE"), nullable=False)
    document_id = Column(UUID(as_uuid=True), ForeignKey("documents.id", ondelete="CASCADE"), nullable=False)
    # Filled at lock, NULL while draft, immutable after:
    sort_order = Column(Integer, nullable=True)
    bates_begin = Column(String(50), nullable=True)
    bates_end = Column(String(50), nullable=True)
    pages = Column(Integer, nullable=True)          # snapshot: 1 for withhold, else page_count
    disposition = Column(String(20), nullable=True) # snapshot: 'produce' | 'redact_in_part' | 'withhold'
    designation = Column(String(100), nullable=True)  # per-item override of the set default
    redaction_count = Column(Integer, nullable=True)  # snapshot at lock; render refuses on drift
    output_path = Column(String(500), nullable=True)  # GCS path of rendered PDF (or first TIFF page)
    produce_native = Column(Boolean, nullable=False, default=False)  # P2-5 snapshot at lock

    production_set = relationship("ProductionSet", back_populates="items")


class SearchTermReport(Base):
    """A saved search-term list + its last hit-report run (P3-1)."""

    __tablename__ = "search_term_reports"
    __table_args__ = (
        Index("ix_search_term_reports_production_id", "production_id"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    production_id = Column(Integer, ForeignKey("productions.id", ondelete="CASCADE"), nullable=False)
    name = Column(String(255), nullable=False)
    terms = Column(JSONB, nullable=False)
    results = Column(JSONB, nullable=True)      # last run snapshot
    computed_at = Column(DateTime, nullable=True)
    created_by = Column(String(128), nullable=False)
    created_at = Column(DateTime, server_default=func.now(), nullable=False)


class Sample(Base):
    """A frozen random draw for defensible sampling (P3-2).

    purpose: 'richness' | 'acceptance' | 'control'. The id list is frozen at
    draw time so the denominator cannot drift after coding starts.
    """

    __tablename__ = "samples"
    __table_args__ = (
        Index("ix_samples_production_id", "production_id"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    production_id = Column(Integer, ForeignKey("productions.id", ondelete="CASCADE"), nullable=False)
    name = Column(String(255), nullable=False)
    purpose = Column(String(20), nullable=False)
    params = Column(JSONB, nullable=False)
    document_ids = Column(JSONB, nullable=False)
    created_by = Column(String(128), nullable=False)
    created_at = Column(DateTime, server_default=func.now(), nullable=False)


class TarValidationReport(Base):
    """A persisted TAR validation run (P3-3): recall/precision vs a blind
    control set + elusion over the null set. The artifact for declarations."""

    __tablename__ = "tar_validation_reports"
    __table_args__ = (
        Index("ix_tar_validation_reports_production_id", "production_id"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    production_id = Column(Integer, ForeignKey("productions.id", ondelete="CASCADE"), nullable=False)
    project_id = Column(Integer, ForeignKey("review_projects.id", ondelete="CASCADE"), nullable=False)
    params = Column(JSONB, nullable=False)
    results = Column(JSONB, nullable=False)
    created_by = Column(String(128), nullable=False)
    created_at = Column(DateTime, server_default=func.now(), nullable=False)


class DuplicateGroup(Base):
    __tablename__ = "duplicate_groups"

    id = Column(Integer, primary_key=True, autoincrement=True)
    production_id = Column(Integer, ForeignKey("productions.id", ondelete="CASCADE"), nullable=False)
    type = Column(String(20), nullable=False)  # 'hash' | 'exact' | 'similar'
    created_at = Column(DateTime, server_default=func.now(), nullable=False)

    members = relationship("DocumentDuplicate", back_populates="group", cascade="all, delete-orphan")


class DocumentDuplicate(Base):
    __tablename__ = "document_duplicates"
    __table_args__ = (
        UniqueConstraint("document_id", "group_id", name="uq_doc_dup_group"),
        Index("ix_document_duplicates_document_id", "document_id"),
        Index("ix_document_duplicates_group_id", "group_id"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    document_id = Column(UUID(as_uuid=True), ForeignKey("documents.id", ondelete="CASCADE"), nullable=False)
    group_id = Column(Integer, ForeignKey("duplicate_groups.id", ondelete="CASCADE"), nullable=False)
    similarity = Column(Float, nullable=False)

    group = relationship("DuplicateGroup", back_populates="members")
    document = relationship("Document")


class DocumentCluster(Base):
    __tablename__ = "document_clusters"

    id = Column(Integer, primary_key=True, autoincrement=True)
    production_id = Column(Integer, ForeignKey("productions.id", ondelete="CASCADE"), nullable=False)
    cluster_index = Column(Integer, nullable=False)
    label = Column(String(100), nullable=True)
    doc_count = Column(Integer, nullable=False, default=0)
    created_at = Column(DateTime, server_default=func.now(), nullable=False)

    assignments = relationship("DocumentClusterAssignment", back_populates="cluster", cascade="all, delete-orphan")


class DocumentClusterAssignment(Base):
    __tablename__ = "document_cluster_assignments"
    __table_args__ = (
        UniqueConstraint("document_id", name="uq_doc_cluster"),
        Index("ix_doc_cluster_assignments_document_id", "document_id"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    document_id = Column(UUID(as_uuid=True), ForeignKey("documents.id", ondelete="CASCADE"), nullable=False)
    cluster_id = Column(Integer, ForeignKey("document_clusters.id", ondelete="CASCADE"), nullable=False)

    cluster = relationship("DocumentCluster", back_populates="assignments")
    document = relationship("Document")


# ── Ontology (entity intelligence) ──────────────────────────────────────────
# Graph-shaped: entities are nodes, entity_relationships are typed edges,
# entity_mentions are provenance. Co-occurrence edges are NOT stored — they
# are computed live from entity_mentions.


# A case role is an assertion about a person's standing in THIS matter, which
# is deliberately NOT derivable from the documents: a civil matter built from a
# criminal case file mentions the criminal parties constantly and the civil
# plaintiffs barely, so frequency can never surface the right people. Stored in
# Entity.attributes["case_role"].
#
# Counsel is side-specific on purpose — "the defendant and his attorneys"
# occupying the principal tier is the reported symptom, and a flat "counsel"
# could not later be told apart from plaintiff's counsel.
#
# These strings are persisted. Changing one means migrating stored data.
CASE_ROLES = (
    "plaintiff",
    "defendant",
    "plaintiff_counsel",
    "defense_counsel",
    "witness",
)


class Entity(Base):
    __tablename__ = "entities"
    __table_args__ = (
        Index("ix_entities_production_id", "production_id"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    production_id = Column(Integer, ForeignKey("productions.id", ondelete="CASCADE"), nullable=False)
    entity_type = Column(String(10), nullable=False)  # 'person' | 'org'
    canonical_name = Column(String(500), nullable=False)
    aliases = Column(JSONB, nullable=False, default=list)      # surface forms seen
    attributes = Column(JSONB, nullable=False, default=dict)   # {"role": ..., "emails": [...]}
    overview = Column(Text, nullable=True)                     # cached LLM profile
    overview_generated_at = Column(DateTime, nullable=True)
    overview_mention_count = Column(Integer, nullable=True)    # mention_count at generation time
    mention_count = Column(Integer, nullable=False, default=0)
    created_at = Column(DateTime, server_default=func.now(), nullable=False)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now(), nullable=False)


class EntityMention(Base):
    __tablename__ = "entity_mentions"
    __table_args__ = (
        UniqueConstraint("document_id", "entity_id", "start_offset", name="uq_mention_doc_entity_offset"),
        Index("ix_entity_mentions_entity_id", "entity_id"),
        Index("ix_entity_mentions_document_id", "document_id"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    production_id = Column(Integer, ForeignKey("productions.id", ondelete="CASCADE"), nullable=False)
    entity_id = Column(UUID(as_uuid=True), ForeignKey("entities.id", ondelete="CASCADE"), nullable=False)
    document_id = Column(UUID(as_uuid=True), ForeignKey("documents.id", ondelete="CASCADE"), nullable=False)
    surface_text = Column(String(500), nullable=False)
    # Char offsets into documents.text_content; NULL when the surface form
    # couldn't be located verbatim (OCR drift) — still counts, just not clickable.
    start_offset = Column(Integer, nullable=True)
    end_offset = Column(Integer, nullable=True)
    context_snippet = Column(Text, nullable=True)
    created_at = Column(DateTime, server_default=func.now(), nullable=False)

    entity = relationship("Entity")
    document = relationship("Document")


class OntologyEvent(Base):
    __tablename__ = "ontology_events"
    __table_args__ = (
        Index("ix_ontology_events_production_id", "production_id"),
        Index("ix_ontology_events_document_id", "document_id"),
        Index("ix_ontology_events_production_significance", "production_id", "significance"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    production_id = Column(Integer, ForeignKey("productions.id", ondelete="CASCADE"), nullable=False)
    event_type = Column(String(20), nullable=False)
    description = Column(Text, nullable=False)
    event_date = Column(Date, nullable=True)
    date_precision = Column(String(10), nullable=False, default="unknown")  # day|month|year|unknown
    # 1 (routine) .. 5 (pivotal); null = unrated. Populated by the extractor.
    significance = Column(SmallInteger, nullable=True)
    # Verbatim phrase the date came from (provenance); null when undated/unsourced.
    date_source_text = Column(Text, nullable=True)
    document_id = Column(UUID(as_uuid=True), ForeignKey("documents.id", ondelete="CASCADE"), nullable=False)
    created_at = Column(DateTime, server_default=func.now(), nullable=False)

    participants = relationship("EventParticipant", back_populates="event", cascade="all, delete-orphan")


class EventParticipant(Base):
    __tablename__ = "event_participants"
    __table_args__ = (
        UniqueConstraint("event_id", "entity_id", name="uq_event_entity"),
        Index("ix_event_participants_entity_id", "entity_id"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    event_id = Column(Integer, ForeignKey("ontology_events.id", ondelete="CASCADE"), nullable=False)
    entity_id = Column(UUID(as_uuid=True), ForeignKey("entities.id", ondelete="CASCADE"), nullable=False)
    role = Column(String(100), nullable=True)

    event = relationship("OntologyEvent", back_populates="participants")


class EntityRelationship(Base):
    __tablename__ = "entity_relationships"
    __table_args__ = (
        UniqueConstraint("source_entity_id", "target_entity_id", "relationship_type", "document_id",
                         name="uq_edge_pair_type_doc"),
        Index("ix_entity_relationships_source", "source_entity_id"),
        Index("ix_entity_relationships_target", "target_entity_id"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    production_id = Column(Integer, ForeignKey("productions.id", ondelete="CASCADE"), nullable=False)
    source_entity_id = Column(UUID(as_uuid=True), ForeignKey("entities.id", ondelete="CASCADE"), nullable=False)
    target_entity_id = Column(UUID(as_uuid=True), ForeignKey("entities.id", ondelete="CASCADE"), nullable=False)
    relationship_type = Column(String(30), nullable=False)
    description = Column(Text, nullable=True)  # short evidence phrase
    document_id = Column(UUID(as_uuid=True), ForeignKey("documents.id", ondelete="CASCADE"), nullable=False)
    created_at = Column(DateTime, server_default=func.now(), nullable=False)


class EntityMergeSuggestion(Base):
    __tablename__ = "entity_merge_suggestions"
    __table_args__ = (
        UniqueConstraint("entity_a_id", "entity_b_id", name="uq_merge_suggestion_pair"),
        Index("ix_entity_merge_suggestions_production_id", "production_id"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    production_id = Column(Integer, ForeignKey("productions.id", ondelete="CASCADE"), nullable=False)
    entity_a_id = Column(UUID(as_uuid=True), ForeignKey("entities.id", ondelete="CASCADE"), nullable=False)
    entity_b_id = Column(UUID(as_uuid=True), ForeignKey("entities.id", ondelete="CASCADE"), nullable=False)
    score = Column(Float, nullable=False)
    rationale = Column(Text, nullable=False)
    status = Column(String(10), nullable=False, default="pending")  # pending|accepted|rejected
    created_at = Column(DateTime, server_default=func.now(), nullable=False)
    resolved_by = Column(String(128), nullable=True)
    resolved_at = Column(DateTime, nullable=True)


class EntityMerge(Base):
    __tablename__ = "entity_merges"
    __table_args__ = (
        Index("ix_entity_merges_production_id", "production_id"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    production_id = Column(Integer, ForeignKey("productions.id", ondelete="CASCADE"), nullable=False)
    # SET NULL (not CASCADE): a chain merge (A->B then B->C) deletes B. If this
    # FK cascaded, deleting B would also delete the A->B EntityMerge row,
    # destroying that merge's audit trail and undo history. SET NULL keeps the
    # log row; undo_merge treats a null winner_entity_id as "cannot undo".
    winner_entity_id = Column(UUID(as_uuid=True), ForeignKey("entities.id", ondelete="SET NULL"), nullable=True)
    loser_snapshot = Column(JSONB, nullable=False)        # full loser Entity row for undo
    winner_prior = Column(JSONB, nullable=False)          # {"aliases": [...], "mention_count": N} pre-merge
    moved_mention_ids = Column(JSONB, nullable=False, default=list)
    moved_relationship_ids = Column(JSONB, nullable=False, default=list)
    moved_participant_ids = Column(JSONB, nullable=False, default=list)
    undone = Column(Boolean, nullable=False, default=False)
    merged_by = Column(String(128), nullable=False)
    created_at = Column(DateTime, server_default=func.now(), nullable=False)


class ChatConversation(Base):
    """A saved AI chat thread belonging to a production, shared by its team.

    Chat is already grounded per-production (`useChat(production.id)`), so
    history lives beside the matter it is about. Visibility follows production
    access — anyone who can open the matter can read its chat history, and
    losing production access closes the history with it. `created_by` records
    the author for attribution and to gate deletion; it does not restrict who
    can read.
    """

    __tablename__ = "chat_conversations"
    __table_args__ = (
        # The only listing query is "conversations in this matter, newest
        # first"; this index serves it directly.
        Index(
            "ix_chat_conversations_production_updated",
            "production_id", "updated_at",
        ),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    production_id = Column(
        Integer, ForeignKey("productions.id", ondelete="CASCADE"), nullable=False
    )
    created_by = Column(String(128), ForeignKey("users.id"), nullable=False)
    # Derived from the opening user message; nullable so a conversation that
    # dies before its first turn persists doesn't violate the schema.
    title = Column(String(200), nullable=True)
    created_at = Column(DateTime, server_default=func.now(), nullable=False)
    updated_at = Column(DateTime, server_default=func.now(), nullable=False)

    messages = relationship(
        "ChatMessage",
        back_populates="conversation",
        cascade="all, delete-orphan",
        order_by="ChatMessage.created_at",
    )


class ChatMessage(Base):
    """One turn of a saved conversation.

    Deletion is real, not a soft flag: the user asked for history they can
    clear, and a privileged-document chat log that only pretends to delete is
    worse than no delete at all. The CASCADE below is what makes that true.
    """

    __tablename__ = "chat_messages"
    __table_args__ = (
        Index("ix_chat_messages_conversation", "conversation_id", "created_at"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    conversation_id = Column(
        UUID(as_uuid=True),
        ForeignKey("chat_conversations.id", ondelete="CASCADE"),
        nullable=False,
    )
    role = Column(String(16), nullable=False)  # 'user' | 'assistant'
    # Who asked. Null on assistant turns. A shared thread is only readable as
    # a record if each question carries its author — "who asked this" is not
    # recoverable from the conversation's creator once a second person joins.
    user_id = Column(String(128), ForeignKey("users.id"), nullable=True)
    content = Column(Text, nullable=False)
    # Document ids attached to a user turn, so a reloaded conversation still
    # shows what it was grounded in. Empty list on assistant turns.
    attachments = Column(JSONB, nullable=False, default=list)
    created_at = Column(DateTime, server_default=func.now(), nullable=False)

    conversation = relationship("ChatConversation", back_populates="messages")


# ── Claude connector (OAuth 2.1 for the remote MCP server) ──
# Secrets (client secrets, auth codes, access/refresh tokens) are stored only
# as SHA-256 hex digests; the plaintext exists only in the HTTP response that
# hands it out. See app/routers/oauth.py and app/mcp_server.py.


class OAuthClient(Base):
    """A dynamically registered OAuth client (RFC 7591), e.g. claude.ai."""

    __tablename__ = "oauth_clients"

    client_id = Column(String(512), primary_key=True)
    client_name = Column(String(200), nullable=True)
    redirect_uris = Column(JSONB, nullable=False, default=list)
    token_endpoint_auth_method = Column(String(32), nullable=False, default="none")
    client_secret_hash = Column(String(64), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class OAuthAuthorization(Base):
    """One /oauth/authorize request: pending until the user decides on the
    consent page, then carries the single-use authorization code."""

    __tablename__ = "oauth_authorizations"

    id = Column(String(64), primary_key=True)  # opaque pending-request id
    client_id = Column(String(512), ForeignKey("oauth_clients.client_id", ondelete="CASCADE"), nullable=False)
    redirect_uri = Column(Text, nullable=False)
    state = Column(Text, nullable=True)
    code_challenge = Column(String(128), nullable=False)
    resource = Column(Text, nullable=True)
    scope = Column(Text, nullable=True)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    # Set when the user approves.
    user_id = Column(String(128), ForeignKey("users.id", ondelete="CASCADE"), nullable=True)
    sign_in_provider = Column(String(100), nullable=True)
    code_hash = Column(String(64), nullable=True, unique=True)
    code_expires_at = Column(DateTime(timezone=True), nullable=True)
    code_used_at = Column(DateTime(timezone=True), nullable=True)
    denied_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class OAuthToken(Base):
    """An access/refresh token pair. Refreshing revokes this row and issues a
    new one carrying the same authorization_id."""

    __tablename__ = "oauth_tokens"

    id = Column(Integer, primary_key=True, autoincrement=True)
    authorization_id = Column(String(64), nullable=True, index=True)
    client_id = Column(String(512), ForeignKey("oauth_clients.client_id", ondelete="CASCADE"), nullable=False)
    user_id = Column(String(128), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    sign_in_provider = Column(String(100), nullable=True)
    # RFC 8707 audience: the MCP resource URL this token is valid for.
    resource = Column(Text, nullable=True)
    access_token_hash = Column(String(64), nullable=False, unique=True)
    refresh_token_hash = Column(String(64), nullable=True, unique=True)
    access_expires_at = Column(DateTime(timezone=True), nullable=False)
    refresh_expires_at = Column(DateTime(timezone=True), nullable=True)
    revoked_at = Column(DateTime(timezone=True), nullable=True)
    last_used_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
