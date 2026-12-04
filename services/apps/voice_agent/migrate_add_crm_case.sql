-- This project has no migration tool (no Alembic) — schema is normally created via
-- SQLAlchemy's create_all(), which only creates missing tables and never alters an
-- existing one. The `recordings` table already exists, so the new column holding
-- what the CRM says about this call's case (see `crm_case` on app/models.py's
-- Recording) must be applied by hand with this script. Safe to run more than once
-- (IF NOT EXISTS).
--
-- Existing recordings get crm_case = NULL, which reads correctly everywhere:
-- `serialize_recording` omits the field entirely when it is empty, so a call the
-- CRM has said nothing about simply shows no case panel. Rows fill in as new calls
-- are submitted, as the CRM's POST /admin/agent-activity/rematch re-scores the
-- backlog, and as coordinators approve items (which arrives on the callback and
-- writes status "confirmed").
--
-- JSONB for consistency with `extracted` and `transcript_segments` on the same
-- table. Nothing indexes or queries inside it: it is read whole, by the row.

ALTER TABLE recordings ADD COLUMN IF NOT EXISTS crm_case JSONB;
