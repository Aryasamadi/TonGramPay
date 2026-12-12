-- v1.0.8: UX redesign support.
-- * users.terms_accepted_at: the user must accept the rules before using the bot.
-- * payment_links.status 'deleted': a link can be disabled/re-enabled, or deleted (kept for history).
-- * payer_identity 'wallet_verified': the payment came from a wallet this payer verified in the bot.

ALTER TABLE users ADD COLUMN terms_accepted_at TIMESTAMPTZ;

DO $$
DECLARE r record;
BEGIN
    FOR r IN SELECT conname FROM pg_constraint
             WHERE conrelid = 'payment_links'::regclass AND contype = 'c' AND pg_get_constraintdef(oid) LIKE '%status%'
    LOOP
        EXECUTE format('ALTER TABLE payment_links DROP CONSTRAINT %I', r.conname);
    END LOOP;
    FOR r IN SELECT conname FROM pg_constraint
             WHERE conrelid = 'payment_intents'::regclass AND contype = 'c'
               AND pg_get_constraintdef(oid) LIKE '%payer_identity%' AND pg_get_constraintdef(oid) LIKE '%anonymous%'
               AND pg_get_constraintdef(oid) NOT LIKE '%sender_address_raw%'
    LOOP
        EXECUTE format('ALTER TABLE payment_intents DROP CONSTRAINT %I', r.conname);
    END LOOP;
END $$;

ALTER TABLE payment_links ADD CONSTRAINT payment_links_status_valid
    CHECK (status IN ('active', 'disabled', 'deleted'));
ALTER TABLE payment_intents ADD CONSTRAINT payment_intents_identity_valid
    CHECK (payer_identity IN ('pending', 'telegram_attested', 'wallet_verified', 'unproven', 'anonymous'));

CREATE INDEX IF NOT EXISTS wallets_verified_address_idx ON wallets (address_raw) WHERE status = 'verified';
