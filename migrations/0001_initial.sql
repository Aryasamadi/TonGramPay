-- TonPay Bot schema v1. Money amounts are NUMERIC(40,0) nanoton; never floating point.
-- Statuses are constrained with CHECKs that mirror src/tonpay/payments/states.py.

CREATE TABLE users (
    telegram_id      BIGINT PRIMARY KEY,
    username         TEXT,
    first_name       TEXT,
    last_name        TEXT,
    display_name     TEXT CHECK (display_name IS NULL OR char_length(display_name) BETWEEN 1 AND 32),
    registered       BOOLEAN NOT NULL DEFAULT FALSE,
    registered_at    TIMESTAMPTZ,
    status           TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','blocked','suspicious')),
    bot_blocked      BOOLEAN NOT NULL DEFAULT FALSE,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX users_username_idx ON users (lower(username));
CREATE INDEX users_status_idx ON users (status) WHERE status <> 'active';

CREATE TABLE user_states (
    telegram_id BIGINT PRIMARY KEY REFERENCES users(telegram_id) ON DELETE CASCADE,
    state       TEXT NOT NULL,
    data        JSONB NOT NULL DEFAULT '{}'::jsonb,
    expires_at  TIMESTAMPTZ NOT NULL
);

CREATE TABLE admin_users (
    telegram_id BIGINT PRIMARY KEY,
    role        TEXT NOT NULL DEFAULT 'admin' CHECK (role IN ('admin')),
    source      TEXT NOT NULL DEFAULT 'env',
    synced_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE wallets (
    id               BIGSERIAL PRIMARY KEY,
    user_id          BIGINT NOT NULL REFERENCES users(telegram_id),
    address_raw      TEXT NOT NULL CHECK (address_raw ~ '^-?[0-9]+:[0-9a-f]{64}$'),
    address_friendly TEXT NOT NULL,
    label            TEXT,
    status           TEXT NOT NULL CHECK (status IN ('unverified','verified','removed')),
    method           TEXT NOT NULL CHECK (method IN ('manual','sign_data')),
    public_key_hex   TEXT CHECK (public_key_hex IS NULL OR public_key_hex ~ '^[0-9a-f]{64}$'),
    is_default       BOOLEAN NOT NULL DEFAULT FALSE,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    verified_at      TIMESTAMPTZ,
    UNIQUE (user_id, address_raw),
    CHECK (status <> 'verified' OR (method = 'sign_data' AND public_key_hex IS NOT NULL AND verified_at IS NOT NULL))
);
CREATE UNIQUE INDEX wallets_one_default ON wallets (user_id) WHERE is_default AND status <> 'removed';
CREATE INDEX wallets_address_idx ON wallets (address_raw);

CREATE TABLE wallet_observations (
    id          BIGSERIAL PRIMARY KEY,
    user_id     BIGINT NOT NULL REFERENCES users(telegram_id),
    address_raw TEXT NOT NULL,
    source      TEXT NOT NULL,
    intent_id   UUID NOT NULL,
    tx_hash     TEXT,
    observed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (user_id, address_raw, intent_id)
);

CREATE TABLE sign_challenges (
    id           TEXT PRIMARY KEY,
    user_id      BIGINT NOT NULL REFERENCES users(telegram_id),
    purpose      TEXT NOT NULL,
    payload_text TEXT NOT NULL,
    network      TEXT NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL,
    expires_at   TIMESTAMPTZ NOT NULL,
    used_at      TIMESTAMPTZ,
    chat_id      BIGINT,
    message_id   BIGINT,
    result       TEXT
);
CREATE INDEX sign_challenges_user_idx ON sign_challenges (user_id, created_at DESC);

CREATE TABLE payment_links (
    id                    BIGSERIAL PRIMARY KEY,
    code                  TEXT NOT NULL UNIQUE,
    owner_user_id         BIGINT NOT NULL REFERENCES users(telegram_id),
    wallet_id             BIGINT NOT NULL REFERENCES wallets(id),
    recipient_address_raw TEXT NOT NULL,          -- immutable snapshot of the fixed address
    title                 TEXT,
    fixed_amount_nano     NUMERIC(40,0) CHECK (fixed_amount_nano IS NULL OR fixed_amount_nano > 0),
    status                TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','disabled')),
    created_at            TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX payment_links_owner_idx ON payment_links (owner_user_id);
CREATE INDEX payment_links_addr_idx ON payment_links (recipient_address_raw) WHERE status = 'active';

CREATE TABLE payment_intents (
    id                       UUID PRIMARY KEY,
    tracking_code            TEXT NOT NULL UNIQUE,
    comment                  TEXT NOT NULL UNIQUE,
    parent_id                UUID REFERENCES payment_intents(id),
    link_id                  BIGINT REFERENCES payment_links(id),
    payer_user_id            BIGINT REFERENCES users(telegram_id),
    recipient_user_id        BIGINT REFERENCES users(telegram_id),
    recipient_address_raw    TEXT NOT NULL,
    amount_nano              NUMERIC(40,0) NOT NULL CHECK (amount_nano > 0 OR status = 'anonymous'),
    asset                    TEXT NOT NULL DEFAULT 'TON' CHECK (asset IN ('TON')),
    network                  TEXT NOT NULL DEFAULT '-239' CHECK (network = '-239'),
    status                   TEXT NOT NULL CHECK (status IN ('created','awaiting_payment','submitted',
                               'pending_verification','confirmed','underpaid','overpaid','duplicate','failed',
                               'bounced','expired','anonymous','manual_review')),
    status_reason            TEXT,
    payer_identity           TEXT NOT NULL DEFAULT 'pending'
                               CHECK (payer_identity IN ('pending','telegram_attested','unproven','anonymous')),
    payer_name_snapshot      TEXT,
    payer_username_snapshot  TEXT,
    recipient_name_snapshot  TEXT,
    sender_address_raw       TEXT,
    matched_tx_hash          TEXT UNIQUE,
    received_nano            NUMERIC(40,0),
    tx_valid_until           BIGINT,
    attempt_no               INTEGER NOT NULL DEFAULT 0,
    widget_chat_id           BIGINT,
    widget_message_id        BIGINT,
    expires_at               TIMESTAMPTZ NOT NULL,
    created_at               TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at               TIMESTAMPTZ NOT NULL DEFAULT now(),
    submitted_at             TIMESTAMPTZ,
    confirmed_at             TIMESTAMPTZ,
    chain_time               BIGINT,
    provider                 TEXT,
    version                  INTEGER NOT NULL DEFAULT 0,
    -- No success-like status without a matched on-chain transaction (defence in depth).
    CONSTRAINT intent_status_requires_tx CHECK (
        status NOT IN ('confirmed','underpaid','overpaid','duplicate','anonymous','bounced')
        OR matched_tx_hash IS NOT NULL),
    CONSTRAINT intent_identity_attested_requires_sender CHECK (
        payer_identity <> 'telegram_attested' OR sender_address_raw IS NOT NULL OR status NOT IN ('confirmed','overpaid','underpaid'))
);
CREATE INDEX payment_intents_open_idx ON payment_intents (expires_at)
    WHERE status IN ('created','awaiting_payment','submitted','pending_verification');
CREATE INDEX payment_intents_payer_idx ON payment_intents (payer_user_id, created_at DESC);
CREATE INDEX payment_intents_recipient_idx ON payment_intents (recipient_user_id, created_at DESC);
CREATE INDEX payment_intents_status_idx ON payment_intents (status, created_at DESC);
CREATE INDEX payment_intents_account_idx ON payment_intents (recipient_address_raw, status);
CREATE UNIQUE INDEX payment_intents_one_open_per_link
    ON payment_intents (payer_user_id, link_id)
    WHERE status IN ('created','awaiting_payment','submitted','pending_verification') AND parent_id IS NULL;

CREATE TABLE payment_events (
    id          BIGSERIAL PRIMARY KEY,
    intent_id   UUID NOT NULL REFERENCES payment_intents(id),
    from_status TEXT,
    to_status   TEXT NOT NULL,
    reason      TEXT,
    actor       TEXT NOT NULL,
    at          TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX payment_events_intent_idx ON payment_events (intent_id, id);

CREATE TABLE sent_reports (
    id                 BIGSERIAL PRIMARY KEY,
    intent_id          UUID NOT NULL REFERENCES payment_intents(id),
    user_id            BIGINT NOT NULL,
    msg_hash           TEXT NOT NULL UNIQUE CHECK (msg_hash ~ '^[0-9a-f]{64}$'),  -- external message hash, NOT tx hash
    wallet_address_raw TEXT NOT NULL,
    query_id           TEXT,
    received_at        TIMESTAMPTZ NOT NULL,
    status             TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','matched','failed','mismatch')),
    detail             TEXT
);
CREATE INDEX sent_reports_intent_idx ON sent_reports (intent_id);
CREATE INDEX sent_reports_pending_idx ON sent_reports (status) WHERE status = 'pending';

CREATE TABLE transactions (
    tx_hash        TEXT PRIMARY KEY CHECK (tx_hash ~ '^[0-9a-f]{64}$'),   -- recipient-side transaction hash
    account_raw    TEXT NOT NULL,
    lt             NUMERIC(30,0) NOT NULL,
    utime          BIGINT NOT NULL,
    source_raw     TEXT,
    value_nano     NUMERIC(40,0),
    comment        TEXT,
    provider       TEXT NOT NULL,
    intent_id      UUID REFERENCES payment_intents(id),
    match_status   TEXT NOT NULL,
    reason         TEXT,
    mc_block_seqno BIGINT,
    ext_msg_hash   TEXT,
    summary        JSONB NOT NULL DEFAULT '{}'::jsonb,
    recorded_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (account_raw, lt)
);
CREATE INDEX transactions_intent_idx ON transactions (intent_id);
CREATE INDEX transactions_ext_idx ON transactions (ext_msg_hash) WHERE ext_msg_hash IS NOT NULL;

CREATE TABLE account_cursors (
    account_raw   TEXT PRIMARY KEY,
    last_lt       NUMERIC(30,0) NOT NULL DEFAULT 0,
    last_tx_hash  TEXT,
    min_utime     BIGINT NOT NULL DEFAULT 0,
    scanned_until DOUBLE PRECISION NOT NULL DEFAULT 0,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE jobs (
    id           BIGSERIAL PRIMARY KEY,
    kind         TEXT NOT NULL,
    ref          TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','running','done','dead')),
    attempts     INTEGER NOT NULL DEFAULT 0,
    next_run_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    locked_until TIMESTAMPTZ,
    last_error   TEXT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX jobs_active_unique ON jobs (kind, ref) WHERE status IN ('queued','running');
CREATE INDEX jobs_due_idx ON jobs (next_run_at) WHERE status IN ('queued','running');

CREATE TABLE notifications (
    id         BIGSERIAL PRIMARY KEY,
    intent_id  UUID NOT NULL REFERENCES payment_intents(id),
    user_id    BIGINT NOT NULL,
    kind       TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','sent','failed_blocked','failed')),
    attempts   INTEGER NOT NULL DEFAULT 0,
    next_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_error TEXT,
    sent_at    TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (intent_id, kind, user_id)
);
CREATE INDEX notifications_due_idx ON notifications (next_at) WHERE status = 'pending';

CREATE TABLE providers (
    id                   SERIAL PRIMARY KEY,
    name                 TEXT NOT NULL UNIQUE,
    kind                 TEXT NOT NULL CHECK (kind IN ('toncenter_v3','tonapi_v2')),
    base_url             TEXT NOT NULL CHECK (base_url LIKE 'https://%'),
    api_key_enc          BYTEA,            -- AES-256-GCM ciphertext; plaintext never stored
    api_key_hint         TEXT,             -- masked, e.g. ••••ab12
    role                 TEXT NOT NULL DEFAULT 'fallback' CHECK (role IN ('primary','fallback')),
    priority             INTEGER NOT NULL DEFAULT 100,
    enabled              BOOLEAN NOT NULL DEFAULT TRUE,
    rps                  DOUBLE PRECISION NOT NULL DEFAULT 1 CHECK (rps > 0 AND rps <= 100),
    last_success_at      TIMESTAMPTZ,
    last_error_at        TIMESTAMPTZ,
    last_error           TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    total_requests       BIGINT NOT NULL DEFAULT 0,
    total_errors         BIGINT NOT NULL DEFAULT 0,
    rate_limited         BIGINT NOT NULL DEFAULT 0,
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE webhook_events (
    update_id    BIGINT PRIMARY KEY,
    kind         TEXT NOT NULL,
    user_id      BIGINT,
    status       TEXT NOT NULL CHECK (status IN ('processing','done','failed')),
    attempts     INTEGER NOT NULL DEFAULT 1,
    error        TEXT,
    received_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    processed_at TIMESTAMPTZ
);
CREATE INDEX webhook_events_received_idx ON webhook_events (received_at);

CREATE TABLE audit_logs (
    id          BIGSERIAL PRIMARY KEY,
    actor       BIGINT,
    action      TEXT NOT NULL,
    target_type TEXT NOT NULL,
    target_id   TEXT,
    details     JSONB NOT NULL DEFAULT '{}'::jsonb,
    at          TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX audit_logs_at_idx ON audit_logs (at DESC);

-- Audit log is append-only.
CREATE FUNCTION audit_logs_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'audit_logs is append-only';
END $$;
CREATE TRIGGER audit_logs_no_update BEFORE UPDATE OR DELETE ON audit_logs
    FOR EACH ROW EXECUTE FUNCTION audit_logs_immutable();

CREATE TABLE system_settings (
    key        TEXT PRIMARY KEY,
    value      JSONB,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_by BIGINT
);

CREATE TABLE system_events (
    id      BIGSERIAL PRIMARY KEY,
    level   TEXT NOT NULL,
    source  TEXT NOT NULL,
    message TEXT NOT NULL,
    at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX system_events_at_idx ON system_events (at DESC);

CREATE TABLE reconciliation_logs (
    id        BIGSERIAL PRIMARY KEY,
    intent_id UUID,
    provider  TEXT,
    action    TEXT NOT NULL,
    result    TEXT NOT NULL,
    details   JSONB NOT NULL DEFAULT '{}'::jsonb,
    at        TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX reconciliation_logs_intent_idx ON reconciliation_logs (intent_id, id);
