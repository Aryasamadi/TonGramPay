-- v1.0.6: widget-free wallet verification by a unique micro-payment sent FROM the wallet.
-- Adds the 'micro_payment' wallet method and stores the expected address/amount on the challenge.

ALTER TABLE sign_challenges ADD COLUMN address_raw TEXT;
ALTER TABLE sign_challenges ADD COLUMN amount_nano NUMERIC(40,0);
CREATE INDEX sign_challenges_micropay_open_idx ON sign_challenges (address_raw)
WHERE purpose = 'micro_payment' AND used_at IS NULL;

-- Replace the wallet method checks (they were created unnamed in 0001, so look them up by definition).
DO $$
DECLARE r record;
BEGIN
FOR r IN SELECT conname FROM pg_constraint
        WHERE conrelid = 'wallets'::regclass AND contype = 'c' AND pg_get_constraintdef(oid) LIKE '%method%'
LOOP
   EXECUTE format('ALTER TABLE wallets DROP CONSTRAINT %I', r.conname);
END LOOP;
END $$;

ALTER TABLE wallets ADD CONSTRAINT wallets_method_valid
CHECK (method IN ('manual', 'sign_data', 'micro_payment'));
ALTER TABLE wallets ADD CONSTRAINT wallets_verified_has_proof CHECK (
status <> 'verified'
OR (method = 'sign_data' AND public_key_hex IS NOT NULL AND verified_at IS NOT NULL)
OR (method = 'micro_payment' AND verified_at IS NOT NULL));
