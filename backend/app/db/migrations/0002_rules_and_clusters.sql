-- MailSweeper schema version 2: bulk marker headers, clusters and the database-level
-- guard that keeps protected messages out of TRASH_BATCH clusters.

ALTER TABLE messages ADD COLUMN bulk_markers TEXT NOT NULL DEFAULT '[]';

CREATE TABLE clusters (
    id                INTEGER PRIMARY KEY,
    account_id        INTEGER NOT NULL REFERENCES accounts (id) ON DELETE CASCADE,
    cluster_key       TEXT NOT NULL,
    category          TEXT NOT NULL CHECK (category IN (
                          'PROTECTED_CRITICAL', 'PROTECTED_HUMAN', 'INVOICE_RECEIPT',
                          'OTP_EXPIRED', 'PROMO_NEWSLETTER', 'SOCIAL_PING',
                          'AMBIGUOUS_SHOP', 'KEEP_REVIEW')),
    sender            TEXT,
    proposed_action   TEXT NOT NULL CHECK (proposed_action IN (
                          'SAFE_ARCHIVE', 'TRASH_BATCH', 'KEEP_PROTECTED')),
    message_count     INTEGER NOT NULL CHECK (message_count >= 0),
    total_bytes       INTEGER NOT NULL DEFAULT 0,
    oldest_date       TEXT,
    newest_date       TEXT,
    list_unsubscribe  TEXT,
    created_at        TEXT NOT NULL,
    UNIQUE (account_id, cluster_key),
    CHECK (proposed_action != 'TRASH_BATCH'
           OR category IN ('OTP_EXPIRED', 'PROMO_NEWSLETTER', 'SOCIAL_PING'))
);

CREATE TABLE cluster_members (
    cluster_id  INTEGER NOT NULL REFERENCES clusters (id) ON DELETE CASCADE,
    message_pk  INTEGER NOT NULL REFERENCES messages (id) ON DELETE CASCADE,
    PRIMARY KEY (cluster_id, message_pk)
);

CREATE INDEX idx_cluster_members_message ON cluster_members (message_pk);

-- A message may only join a TRASH_BATCH cluster if it is classified as cleanup-eligible.
CREATE TRIGGER cluster_members_trash_guard BEFORE INSERT ON cluster_members
WHEN (SELECT proposed_action FROM clusters WHERE id = NEW.cluster_id) = 'TRASH_BATCH'
 AND COALESCE(
        (SELECT category FROM classifications WHERE message_pk = NEW.message_pk),
        'KEEP_REVIEW'
     ) NOT IN ('OTP_EXPIRED', 'PROMO_NEWSLETTER', 'SOCIAL_PING')
BEGIN
    SELECT RAISE(ABORT, 'protected message cannot join a TRASH_BATCH cluster');
END;

-- A cluster cannot be switched to TRASH_BATCH while it holds a non-eligible message.
CREATE TRIGGER clusters_trash_guard BEFORE UPDATE OF proposed_action, category ON clusters
WHEN NEW.proposed_action = 'TRASH_BATCH'
 AND EXISTS (
        SELECT 1 FROM cluster_members cm
        LEFT JOIN classifications c ON c.message_pk = cm.message_pk
        WHERE cm.cluster_id = NEW.id
          AND COALESCE(c.category, 'KEEP_REVIEW')
              NOT IN ('OTP_EXPIRED', 'PROMO_NEWSLETTER', 'SOCIAL_PING')
     )
BEGIN
    SELECT RAISE(ABORT, 'cluster holds protected messages and cannot become TRASH_BATCH');
END;

-- A message inside a TRASH_BATCH cluster cannot be reclassified as protected, and its
-- classification cannot be removed, without first leaving the cluster.
CREATE TRIGGER classifications_trash_guard_update BEFORE UPDATE OF category ON classifications
WHEN NEW.category NOT IN ('OTP_EXPIRED', 'PROMO_NEWSLETTER', 'SOCIAL_PING')
 AND EXISTS (
        SELECT 1 FROM cluster_members cm JOIN clusters cl ON cl.id = cm.cluster_id
        WHERE cm.message_pk = NEW.message_pk AND cl.proposed_action = 'TRASH_BATCH'
     )
BEGIN
    SELECT RAISE(ABORT, 'message is in a TRASH_BATCH cluster; rebuild clusters first');
END;

CREATE TRIGGER classifications_trash_guard_delete BEFORE DELETE ON classifications
WHEN EXISTS (
        SELECT 1 FROM cluster_members cm JOIN clusters cl ON cl.id = cm.cluster_id
        WHERE cm.message_pk = OLD.message_pk AND cl.proposed_action = 'TRASH_BATCH'
     )
BEGIN
    SELECT RAISE(ABORT, 'message is in a TRASH_BATCH cluster; rebuild clusters first');
END;
