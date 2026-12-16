-- Phase 1: deal detection and instant alerts.

-- With Google's range as the baseline we compare to the *bottom* of the range, not a median.
ALTER TABLE deals RENAME COLUMN baseline_median_cents TO baseline_cents;

-- An alert is about a fare. It may be a deal, be under a watch's price limit, or both, so the old
-- key (deal_id) can't describe every alert. Nothing has ever been written to the old table; stop
-- rather than lose rows if that is somehow untrue.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM alerts_sent) THEN
        RAISE EXCEPTION 'alerts_sent is not empty; migrate its rows before replacing it';
    END IF;
END
$$;
DROP TABLE alerts_sent;

CREATE TABLE alerts_sent (
    observation_id  bigint NOT NULL REFERENCES fare_observations (id) ON DELETE CASCADE,
    user_id         uuid   NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    channel         alert_channel NOT NULL,
    deal_id         bigint REFERENCES deals (id) ON DELETE CASCADE,      -- set when it was a deal
    limit_watch_id  bigint REFERENCES watches (id) ON DELETE CASCADE,    -- set when under a limit
    sent_at         timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (observation_id, user_id, channel),
    CONSTRAINT alerts_sent_has_reason CHECK (deal_id IS NOT NULL OR limit_watch_id IS NOT NULL)
);
CREATE INDEX alerts_sent_user_idx ON alerts_sent (user_id, sent_at DESC);

GRANT SELECT, INSERT ON alerts_sent TO ft_worker;
GRANT SELECT ON alerts_sent TO ft_api;

ALTER TABLE alerts_sent ENABLE ROW LEVEL SECURITY;
CREATE POLICY alerts_sent_owner ON alerts_sent
    FOR SELECT TO ft_api
    USING (user_id = app_current_user_id());
CREATE POLICY alerts_sent_worker ON alerts_sent FOR ALL TO ft_worker USING (true) WITH CHECK (true);
