-- LiteratureManager v1.0 authoritative product database (plan §5.2).
-- Boundary: this schema plus the single-API write path is what C3 relies on.
-- It does NOT defend against a local attacker with raw .db write access.
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS libraries (
    id            TEXT PRIMARY KEY,
    name          TEXT NOT NULL UNIQUE,
    root_path     TEXT NOT NULL,
    relocatable   INTEGER NOT NULL DEFAULT 1 CHECK (relocatable IN (0, 1)),
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS works (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    doi                 TEXT UNIQUE,
    isbn                TEXT,
    kind                TEXT NOT NULL CHECK (kind IN ('BOOK', 'CHAPTER', 'ARTICLE')),
    edition             TEXT,
    title               TEXT,
    first_author_family TEXT,
    bib_json            TEXT NOT NULL DEFAULT '{}',
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    -- v4 (Wave 15): identity for works that have no DOI at all. ``fingerprint``
    -- is "fp:<16 hex>" over the normalised title + first author + year; the
    -- external ids are CSTR / CNKI / Wanfang / VIP numbers printed on Chinese
    -- journal front pages. Both are optional, so an English-only library pays
    -- nothing for them.
    fingerprint         TEXT,
    external_ids_json   TEXT NOT NULL DEFAULT '{}',
    abstract            TEXT,
    language            TEXT,
    CHECK (doi IS NOT NULL OR isbn IS NOT NULL OR title IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS idx_works_isbn ON works(isbn);
-- Repeated imports of the same Chinese paper must land on one row; the index
-- makes that lookup a seek instead of a scan.
CREATE INDEX IF NOT EXISTS idx_works_fingerprint ON works(fingerprint);

CREATE TABLE IF NOT EXISTS files (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    library_id        TEXT NOT NULL REFERENCES libraries(id) ON DELETE RESTRICT,
    rel_path          TEXT NOT NULL,
    size_bytes        INTEGER NOT NULL CHECK (size_bytes >= 0),
    mtime_ns          INTEGER,
    sha256            TEXT,
    tech_state        TEXT NOT NULL DEFAULT 'UNKNOWN',
    validator_version TEXT,
    validated_at      TEXT,
    UNIQUE (library_id, rel_path)
);
CREATE INDEX IF NOT EXISTS idx_files_sha ON files(sha256);

CREATE TABLE IF NOT EXISTS work_files (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    work_id    INTEGER NOT NULL REFERENCES works(id) ON DELETE CASCADE,
    file_id    INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    library_id TEXT NOT NULL REFERENCES libraries(id) ON DELETE RESTRICT,
    is_primary INTEGER NOT NULL DEFAULT 0 CHECK (is_primary IN (0, 1)),
    status     TEXT NOT NULL DEFAULT 'LINKED',
    UNIQUE (work_id, file_id)
);

CREATE TABLE IF NOT EXISTS jobs (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    library_id     TEXT NOT NULL REFERENCES libraries(id) ON DELETE RESTRICT,
    kind           TEXT NOT NULL,
    stage          TEXT NOT NULL,
    state          TEXT NOT NULL CHECK (state IN ('PENDING', 'RUNNING', 'PAUSED', 'DONE', 'FAILED')),
    retry_count    INTEGER NOT NULL DEFAULT 0 CHECK (retry_count >= 0),
    last_error_code TEXT,
    recovery_point TEXT,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS job_items (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id     INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    doi_key    TEXT NOT NULL,
    source     TEXT,
    stage      TEXT NOT NULL DEFAULT 'QUEUED',
    state      TEXT NOT NULL CHECK (state IN ('PENDING', 'RUNNING', 'DOWNLOADED', 'VERIFIED',
                                              'SUCCESS', 'FAILED', 'SKIPPED')),
    attempts   INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    error_code TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE (job_id, doi_key)
);
CREATE INDEX IF NOT EXISTS idx_job_items_state ON job_items(state);

CREATE TABLE IF NOT EXISTS source_attempts (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    job_item_id     INTEGER NOT NULL REFERENCES job_items(id) ON DELETE CASCADE,
    source          TEXT NOT NULL,
    candidate_json  TEXT NOT NULL DEFAULT '{}',
    http_status     INTEGER,
    error_type      TEXT,
    elapsed_ms      INTEGER CHECK (elapsed_ms IS NULL OR elapsed_ms >= 0),
    attempted_at    TEXT NOT NULL,
    -- No credentials, no keyed URLs: candidate_json is caller-sanitised.
    CHECK (candidate_json NOT LIKE '%api_key%')
);

CREATE TABLE IF NOT EXISTS identity_evidence (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    work_id       INTEGER REFERENCES works(id) ON DELETE CASCADE,
    method        TEXT NOT NULL CHECK (method IN ('MATCHED_BY_DOI', 'MATCHED_BY_COMPOSITE_EVIDENCE',
                                                  'CONFLICT', 'INSUFFICIENT_EVIDENCE')),
    evidence_json TEXT NOT NULL DEFAULT '{}',
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS file_operations (
    op_id           TEXT PRIMARY KEY,
    action          TEXT NOT NULL,
    library_id      TEXT NOT NULL REFERENCES libraries(id) ON DELETE RESTRICT,
    target_path     TEXT NOT NULL,
    source_sha256   TEXT,
    expected_sha256 TEXT,
    status          TEXT NOT NULL CHECK (status IN ('PLANNED', 'PREPARED', 'COMMITTED',
                                                    'ABORTED', 'NEEDS_RECONCILIATION')),
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_file_operations_status ON file_operations(status);

CREATE TABLE IF NOT EXISTS approvals (
    approval_id    TEXT PRIMARY KEY,
    plan_sha256    TEXT NOT NULL,
    library_id     TEXT NOT NULL REFERENCES libraries(id) ON DELETE RESTRICT,
    action_summary TEXT NOT NULL,
    created_at     TEXT NOT NULL,
    expires_at     TEXT NOT NULL,
    consumed_at    TEXT,
    CHECK (expires_at > created_at)
);

CREATE TABLE IF NOT EXISTS legacy_imports (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    library_id      TEXT REFERENCES libraries(id) ON DELETE SET NULL,
    source_path     TEXT NOT NULL,
    snapshot_sha256 TEXT,
    status          TEXT NOT NULL DEFAULT 'LEGACY_UNVERIFIED',
    imported_at     TEXT NOT NULL
);

-- Backups record the database and configuration only; never the PDFs.
CREATE TABLE IF NOT EXISTS backups (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    path       TEXT NOT NULL,
    size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
    sha256     TEXT,
    created_at TEXT NOT NULL,
    note       TEXT
);

CREATE TABLE IF NOT EXISTS validation_cache (
    sha256            TEXT NOT NULL,
    validator_version TEXT NOT NULL,
    status            TEXT NOT NULL,
    page_count        INTEGER NOT NULL,
    has_text_layer    INTEGER NOT NULL,
    is_image_scan     INTEGER NOT NULL,
    anomalies_json    TEXT NOT NULL,
    metadata_json     TEXT NOT NULL,
    text_sample       TEXT NOT NULL,
    checked_at        TEXT NOT NULL,
    PRIMARY KEY (sha256, validator_version)
);

-- ---------------------------------------------------------------------------
-- v2 performance indexes (Wave 6). ``PRAGMA user_version`` is bumped to 2 by
-- ``Database._apply_schema`` after this script runs, so an existing database
-- gets them exactly once instead of re-executing the DDL on every request.
-- ---------------------------------------------------------------------------

-- v5: idx_files_lib_rel dropped — UNIQUE(library_id, rel_path) already indexes it.
-- COUNT(DISTINCT work_id) and the page slice are both scoped by library.
CREATE INDEX IF NOT EXISTS idx_work_files_lib_work ON work_files(library_id, work_id);
-- Deleting/relinking a file looks up its links by file id alone.
CREATE INDEX IF NOT EXISTS idx_work_files_file ON work_files(file_id);
-- The default list order is author -> year -> title; the index removes the
-- sort step (and the temp b-tree it used to write to the removable drive).
CREATE INDEX IF NOT EXISTS idx_works_author_title ON works(first_author_family, title);
-- v5 索引治理：补三个真实查询路径缺的索引（与 Database._apply_index_governance
-- 同一组语句，保证新建库与 v4→v5 迁移库的 sqlite_master 完全一致）。
CREATE INDEX IF NOT EXISTS idx_source_attempts_job_item ON source_attempts(job_item_id);
CREATE INDEX IF NOT EXISTS idx_identity_evidence_work ON identity_evidence(work_id);
CREATE INDEX IF NOT EXISTS idx_jobs_library_state ON jobs(library_id, state);
