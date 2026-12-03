-- This project has no migration tool (no Alembic) — schema is normally created via
-- SQLAlchemy's create_all(), which only creates missing tables and never alters an
-- existing one. The `recordings` table already exists on Neon, so the new column
-- that records where a call's audio was archived (see app/archive.py and the
-- `audio_key` column on app/models.py's Recording) must be applied by hand with
-- this script. Safe to run multiple times (IF NOT EXISTS).
--
-- Existing recordings get audio_key = NULL, which is correct rather than merely
-- tolerable: there is no stored copy of their audio yet. They keep playing by
-- re-fetching from RingCentral, exactly as before, and POST /recordings/backfill-audio
-- fills them in afterwards for as long as RingCentral still holds the originals.

ALTER TABLE recordings ADD COLUMN IF NOT EXISTS audio_key TEXT;
