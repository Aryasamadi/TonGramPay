-- Retention helper: purges operational noise; never touches financial records
-- (payment_intents, transactions, sent_reports, payment_events, audit_logs are kept).
CREATE OR REPLACE FUNCTION tonpay_purge_operational(keep_days INTEGER DEFAULT 90) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    DELETE FROM webhook_events WHERE received_at < now() - make_interval(days => keep_days) AND status = 'done';
    DELETE FROM system_events  WHERE at < now() - make_interval(days => keep_days);
    DELETE FROM user_states    WHERE expires_at < now();
    DELETE FROM jobs           WHERE status = 'done' AND updated_at < now() - make_interval(days => keep_days);
    DELETE FROM sign_challenges WHERE expires_at < now() - make_interval(days => keep_days);
END $$;
