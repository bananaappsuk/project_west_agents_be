-- This project has no migration tool (no Alembic) — schema is normally created via
-- SQLAlchemy's create_all(), which only creates missing tables and never alters an
-- existing one. `voice_internal_notes` already exists, so the three columns that
-- track whether a staff note has reached the CRM must be applied by hand with this
-- script. Safe to run more than once (IF NOT EXISTS).
--
-- What they are for (see InternalNote on app/models.py):
--
--   crm_dirty      the row has changed since the CRM last accepted it
--   crm_synced_at  when the CRM last accepted it
--   crm_locked     a coordinator has decided the contact, so the CRM no longer
--                  takes changes and this service stops pushing
--
-- `crm_dirty` is an explicit flag rather than a comparison against `updated_at`,
-- because recording a successful sync is itself an UPDATE and would bump
-- `updated_at` — leaving every synced row looking newer than its own last sync and
-- pushing for ever.
--
-- Existing rows default to NOT dirty, never synced and not locked. That is the
-- honest reading for notes written before the CRM ever heard about them: nothing
-- is pending, because nothing was ever owed. They start syncing the next time
-- somebody edits them, which is the point at which there is something new to say.
--
-- Defaults are set server-side as well as in the model so a row inserted by
-- anything that bypasses SQLAlchemy still gets a usable value rather than NULL in
-- a boolean the sweep reads.

ALTER TABLE voice_internal_notes
    ADD COLUMN IF NOT EXISTS crm_dirty BOOLEAN NOT NULL DEFAULT false;

ALTER TABLE voice_internal_notes
    ADD COLUMN IF NOT EXISTS crm_synced_at TIMESTAMPTZ;

ALTER TABLE voice_internal_notes
    ADD COLUMN IF NOT EXISTS crm_locked BOOLEAN NOT NULL DEFAULT false;
