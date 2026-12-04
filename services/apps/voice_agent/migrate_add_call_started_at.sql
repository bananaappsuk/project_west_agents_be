-- When the call actually began, to the second.
--
-- `call_date` holds a date with no time of day, because that is the shape the
-- voice UI renders verbatim. The source has always sent a full instant and it
-- was being discarded at fetch, so every call reached the CRM stamped
-- midnight, and a call submitted while its date was still blank was stamped
-- with the day it was submitted rather than the day it happened.
--
-- Added alongside `call_date` rather than replacing it: the two answer
-- different questions, and changing that column's shape would change what the
-- UI displays.
--
-- Nullable with no default, so Postgres records it in the catalogue without
-- rewriting the table. Existing rows read NULL, which the code treats as
-- "this recording predates the column" and falls back to midnight on
-- `call_date`, exactly as before.

ALTER TABLE recordings ADD COLUMN IF NOT EXISTS call_started_at TIMESTAMPTZ;
