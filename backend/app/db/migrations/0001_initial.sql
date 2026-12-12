-- MailSweeper schema version 1: accounts, folders, message metadata, contacts,
-- classifications and a full-text index over subject and snippet.
-- Only metadata, hashes and short snippets are stored. No full bodies.

CREATE TABLE accounts (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE,
    source      TEXT NOT NULL CHECK (source IN ('mock', 'imap')),
    created_at  TEXT NOT NULL
);

CREATE TABLE folders (
    id              INTEGER PRIMARY KEY,
    account_id      INTEGER NOT NULL REFERENCES accounts (id) ON DELETE CASCADE,
    name            TEXT NOT NULL,
    special_use     TEXT,
    uidvalidity     INTEGER NOT NULL,
    last_uid        INTEGER NOT NULL DEFAULT 0 CHECK (last_uid >= 0),
    last_synced_at  TEXT,
    UNIQUE (account_id, name)
);

CREATE TABLE messages (
    id                    INTEGER PRIMARY KEY,
    folder_id             INTEGER NOT NULL REFERENCES folders (id) ON DELETE CASCADE,
    uid                   INTEGER NOT NULL CHECK (uid > 0),
    message_id            TEXT,
    from_addr             TEXT,
    from_name             TEXT,
    from_domain           TEXT,
    to_addrs              TEXT NOT NULL DEFAULT '[]',
    cc_addrs              TEXT NOT NULL DEFAULT '[]',
    subject               TEXT NOT NULL DEFAULT '',
    date_utc              TEXT,
    in_reply_to           TEXT,
    references_ids        TEXT NOT NULL DEFAULT '[]',
    list_unsubscribe      TEXT,
    list_unsubscribe_post TEXT,
    list_id               TEXT,
    precedence            TEXT,
    auto_submitted        TEXT,
    attachment_types      TEXT NOT NULL DEFAULT '[]',
    has_pdf               INTEGER NOT NULL DEFAULT 0 CHECK (has_pdf IN (0, 1)),
    size_bytes            INTEGER NOT NULL CHECK (size_bytes >= 0),
    flags                 TEXT NOT NULL DEFAULT '[]',
    content_sha256        TEXT NOT NULL,
    snippet               TEXT NOT NULL DEFAULT '',
    parse_defects         INTEGER NOT NULL DEFAULT 0,
    synced_at             TEXT NOT NULL,
    UNIQUE (folder_id, uid)
);

CREATE INDEX idx_messages_from_addr ON messages (from_addr);
CREATE INDEX idx_messages_from_domain ON messages (from_domain);
CREATE INDEX idx_messages_message_id ON messages (message_id);
CREATE INDEX idx_messages_in_reply_to ON messages (in_reply_to);

CREATE TABLE contacts (
    id             INTEGER PRIMARY KEY,
    account_id     INTEGER NOT NULL REFERENCES accounts (id) ON DELETE CASCADE,
    address        TEXT NOT NULL,
    source         TEXT NOT NULL CHECK (source IN ('sent')),
    message_count  INTEGER NOT NULL DEFAULT 0,
    UNIQUE (account_id, address)
);

CREATE TABLE classifications (
    message_pk       INTEGER PRIMARY KEY REFERENCES messages (id) ON DELETE CASCADE,
    category         TEXT NOT NULL CHECK (category IN (
                         'PROTECTED_CRITICAL', 'PROTECTED_HUMAN', 'INVOICE_RECEIPT',
                         'OTP_EXPIRED', 'PROMO_NEWSLETTER', 'SOCIAL_PING',
                         'AMBIGUOUS_SHOP', 'KEEP_REVIEW')),
    stage            INTEGER NOT NULL CHECK (stage IN (1, 2)),
    rule_id          TEXT NOT NULL,
    reason           TEXT NOT NULL,
    confidence       REAL CHECK (confidence IS NULL OR (confidence >= 0 AND confidence <= 1)),
    ruleset_version  TEXT NOT NULL,
    classified_at    TEXT NOT NULL
);

CREATE INDEX idx_classifications_category ON classifications (category);

CREATE VIRTUAL TABLE messages_fts USING fts5 (
    subject,
    snippet,
    content = 'messages',
    content_rowid = 'id'
);

CREATE TRIGGER messages_fts_ai AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts (rowid, subject, snippet)
    VALUES (new.id, new.subject, new.snippet);
END;

CREATE TRIGGER messages_fts_ad AFTER DELETE ON messages BEGIN
    INSERT INTO messages_fts (messages_fts, rowid, subject, snippet)
    VALUES ('delete', old.id, old.subject, old.snippet);
END;

CREATE TRIGGER messages_fts_au AFTER UPDATE OF subject, snippet ON messages BEGIN
    INSERT INTO messages_fts (messages_fts, rowid, subject, snippet)
    VALUES ('delete', old.id, old.subject, old.snippet);
    INSERT INTO messages_fts (rowid, subject, snippet)
    VALUES (new.id, new.subject, new.snippet);
END;
