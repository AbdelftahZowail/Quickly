-- Online index creation for large existing databases.
--
-- Startup migrations use plain CREATE INDEX, which blocks writes for the
-- duration of the build. On a database with millions of email_log/queue_slot
-- rows that is a multi-minute write stall. Run this script once, during a
-- maintenance window, before deploying the release that expects these indexes.
--
-- Each statement must run OUTSIDE a transaction (psql autocommit is fine).
-- If a build is interrupted it leaves an INVALID index:
--   SELECT indexrelid::regclass FROM pg_index WHERE NOT indisvalid;
-- drop that index and rerun the statement. Do not use CREATE INDEX
-- CONCURRENTLY inside a transaction block.

CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_email_log_campaign_sent_at
    ON email_log (campaign_id, sent_at);
CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_email_open_log_opened
    ON email_open (email_log_id, opened_at);
CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_email_click_log_clicked
    ON email_click (email_log_id, clicked_at);
CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_lead_reply_campaign_replied
    ON lead_reply (campaign_id, replied_at);
CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_campaign_lead_campaign_enrolled
    ON campaign_lead (campaign_id, enrolled_at);

-- The bounded slot scan orders by (scheduled_date, position_in_day, id); the
-- old two-column index is a strict prefix and can be dropped afterwards.
CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_queue_slot_scheduled_date_pos_id
    ON queue_slot (scheduled_date, position_in_day, id);
DROP INDEX CONCURRENTLY IF EXISTS ix_queue_slot_scheduled_date_pos;

-- background_job is created empty by the new version's startup, which also
-- creates its indexes; a pre-upgrade run cannot reference it.

-- Retention sweeps and event-time queries filter on these columns alone.
CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_email_open_opened_at
    ON email_open (opened_at);
CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_email_click_clicked_at
    ON email_click (clicked_at);

-- Unread-lead lists and counts scan only threads with an unread reply.
CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_gmail_thread_unread_lead_reply
    ON gmail_thread (inbox_id) WHERE unread_lead_reply;
CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_office365_thread_unread_lead_reply
    ON office365_thread (inbox_id) WHERE unread_lead_reply;
CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_smtp_thread_unread_lead_reply
    ON smtp_thread (inbox_id) WHERE unread_lead_reply;
