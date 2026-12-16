-- Whether the call came in or went out: 'inbound' | 'outbound'.
--
-- RingCentral has always sent this on every call-log record, and bt_client
-- already read it -- but only to decide which party is "the caller", after
-- which it was thrown away. Stored now so staff can see on the voice agent's
-- own screens which calls were incoming and which were outgoing.
--
-- Nullable with no default, so Postgres records it in the catalogue without
-- rewriting the table, and a deployment still running the previous code is
-- unaffected by it. NULL means "not known": a manual upload where nobody
-- chose a direction, an S3-sourced call (that source carries no direction),
-- or a call synced before this column existed and not yet filled in by
-- backfill_call_direction.py.

ALTER TABLE recordings ADD COLUMN IF NOT EXISTS direction VARCHAR;
