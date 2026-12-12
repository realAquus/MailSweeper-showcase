-- MailSweeper schema version 3: dry-run plans, the move journal used for rollback,
-- and exported receipt PDFs.
-- Plan items and journal entries copy folder, UID and Message-ID, so they stay
-- meaningful after the message cache changes.

CREATE TABLE plans (
    id               INTEGER PRIMARY KEY,
    account_id       INTEGER NOT NULL REFERENCES accounts (id) ON DELETE CASCADE,
    status           TEXT NOT NULL DEFAULT 'draft'
                         CHECK (status IN ('draft', 'executed', 'cancelled')),
    plan_hash        TEXT NOT NULL,
    cleanup_folder   TEXT NOT NULL,
    receipts_folder  TEXT NOT NULL,
    ruleset_version  TEXT NOT NULL,
    item_count       INTEGER NOT NULL CHECK (item_count >= 0),
    created_at       TEXT NOT NULL,
    executed_at      TEXT
);

CREATE TABLE plan_items (
    id              INTEGER PRIMARY KEY,
    plan_id         INTEGER NOT NULL REFERENCES plans (id) ON DELETE CASCADE,
    message_pk      INTEGER REFERENCES messages (id) ON DELETE SET NULL,
    cluster_key     TEXT NOT NULL,
    action          TEXT NOT NULL CHECK (action IN ('cleanup', 'archive')),
    category        TEXT NOT NULL,
    folder          TEXT NOT NULL,
    uidvalidity     INTEGER NOT NULL,
    uid             INTEGER NOT NULL CHECK (uid > 0),
    message_id      TEXT,
    content_sha256  TEXT NOT NULL,
    sender          TEXT,
    subject         TEXT NOT NULL DEFAULT '',
    UNIQUE (plan_id, folder, uid),
    CHECK (action != 'cleanup'
           OR category IN ('OTP_EXPIRED', 'PROMO_NEWSLETTER', 'SOCIAL_PING')),
    CHECK (action != 'archive' OR category = 'INVOICE_RECEIPT')
);

CREATE INDEX idx_plan_items_plan ON plan_items (plan_id);

-- The stored classification must agree with the plan item at insert time.
CREATE TRIGGER plan_items_category_guard BEFORE INSERT ON plan_items
WHEN NEW.message_pk IS NULL
  OR COALESCE((SELECT category FROM classifications WHERE message_pk = NEW.message_pk), '')
     != NEW.category
BEGIN
    SELECT RAISE(ABORT, 'plan item category does not match the stored classification');
END;

CREATE TABLE batches (
    id           INTEGER PRIMARY KEY,
    plan_id      INTEGER NOT NULL REFERENCES plans (id),
    account_id   INTEGER NOT NULL REFERENCES accounts (id) ON DELETE CASCADE,
    status       TEXT NOT NULL CHECK (status IN (
                     'running', 'done', 'partial', 'failed', 'rolled_back', 'recovered')),
    receipt_gate TEXT NOT NULL CHECK (receipt_gate IN ('passed', 'skipped')),
    started_at   TEXT NOT NULL,
    finished_at  TEXT,
    moved        INTEGER NOT NULL DEFAULT 0,
    skipped      INTEGER NOT NULL DEFAULT 0,
    failed       INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE batch_actions (
    id                INTEGER PRIMARY KEY,
    batch_id          INTEGER NOT NULL REFERENCES batches (id) ON DELETE CASCADE,
    plan_item_id      INTEGER REFERENCES plan_items (id) ON DELETE SET NULL,
    src_folder        TEXT NOT NULL,
    src_uidvalidity   INTEGER NOT NULL,
    src_uid           INTEGER NOT NULL,
    dst_folder        TEXT NOT NULL,
    dst_uidvalidity   INTEGER,
    dst_uid           INTEGER,
    message_id        TEXT,
    status            TEXT NOT NULL CHECK (status IN (
                          'pending', 'done', 'failed', 'skipped',
                          'rolled_back', 'rollback_failed')),
    detail            TEXT NOT NULL DEFAULT '',
    updated_at        TEXT NOT NULL
);

CREATE INDEX idx_batch_actions_batch ON batch_actions (batch_id);

CREATE TABLE receipt_exports (
    id              INTEGER PRIMARY KEY,
    message_pk      INTEGER REFERENCES messages (id) ON DELETE SET NULL,
    content_sha256  TEXT NOT NULL,
    pdf_sha256      TEXT NOT NULL,
    path            TEXT NOT NULL,
    size_bytes      INTEGER NOT NULL CHECK (size_bytes > 0),
    exported_at     TEXT NOT NULL,
    UNIQUE (content_sha256, pdf_sha256)
);

CREATE INDEX idx_receipt_exports_content ON receipt_exports (content_sha256);

-- One row per receipt message that export-receipts has processed, including
-- messages whose attachment turned out not to be a usable PDF.
CREATE TABLE receipt_checks (
    content_sha256  TEXT PRIMARY KEY,
    outcome         TEXT NOT NULL CHECK (outcome IN ('exported', 'no_valid_pdf')),
    detail          TEXT NOT NULL DEFAULT '',
    checked_at      TEXT NOT NULL
);
