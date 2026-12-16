-- Restores the 0001 shape. Alerts for fares that weren't deals can't be represented there.
CREATE TEMP TABLE old_alerts ON COMMIT DROP AS
    SELECT deal_id, user_id, channel, sent_at FROM alerts_sent WHERE deal_id IS NOT NULL;
DROP TABLE alerts_sent;
CREATE TABLE alerts_sent (
    deal_id  bigint NOT NULL REFERENCES deals (id) ON DELETE CASCADE,
    user_id  uuid   NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    channel  alert_channel NOT NULL,
    sent_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (deal_id, user_id, channel)
);
INSERT INTO alerts_sent SELECT * FROM old_alerts;
CREATE INDEX alerts_sent_user_idx ON alerts_sent (user_id, sent_at DESC);
GRANT SELECT, INSERT ON alerts_sent TO ft_worker;
GRANT SELECT ON alerts_sent TO ft_api;
ALTER TABLE alerts_sent ENABLE ROW LEVEL SECURITY;
CREATE POLICY alerts_sent_owner ON alerts_sent
    FOR SELECT TO ft_api
    USING (user_id = app_current_user_id());
CREATE POLICY alerts_sent_worker ON alerts_sent FOR ALL TO ft_worker USING (true) WITH CHECK (true);

ALTER TABLE deals RENAME COLUMN baseline_cents TO baseline_median_cents;
