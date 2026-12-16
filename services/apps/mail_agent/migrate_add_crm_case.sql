-- This project has no migration tool (no Alembic) — schema is normally created via
-- SQLAlchemy's create_all(), which only creates missing tables and never alters an
-- existing one. The `emails` table already exists, so the new column holding what
-- the CRM says about this email's case (see `crm_case` on app/models.py's Email)
-- must be applied by hand with this script. Safe to run more than once
-- (IF NOT EXISTS).
--
-- Existing emails get crm_case = NULL, which reads correctly everywhere:
-- `serialize_email` omits the field entirely when it is empty, so an email the CRM
-- has said nothing about simply shows no case panel. Rows fill in as new email is
-- submitted, as the CRM's POST /admin/agent-activity/rematch re-scores the backlog,
-- and as coordinators approve items (which arrives on the callback and writes
-- status "confirmed").
--
-- The mirror of voice_agent/migrate_add_crm_case.sql, against `emails` rather than
-- `recordings`. JSONB for consistency with `recipient_evidence` on the same table.
-- Nothing indexes or queries inside it: it is read whole, by the row.

ALTER TABLE emails ADD COLUMN IF NOT EXISTS crm_case JSONB;
