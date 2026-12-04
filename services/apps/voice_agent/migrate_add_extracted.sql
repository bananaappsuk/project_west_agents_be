-- This project has no migration tool (no Alembic) — schema is normally created via
-- SQLAlchemy's create_all(), which only creates missing tables and never alters an
-- existing one. The `recordings` table already exists, so the new column holding
-- what the AI heard about who was calling (see the `extracted` column on
-- app/models.py's Recording) must be applied by hand with this script. Safe to run
-- multiple times (IF NOT EXISTS).
--
-- Existing recordings get extracted = NULL, which reads correctly everywhere:
-- `serialize_recording` omits the field entirely when it is empty, so the detail
-- page simply shows no "heard on the call" panel for a recording analysed before
-- this existed. POST /recordings/reprocess-analysis fills them in by re-reading
-- the transcripts already stored — no re-transcribing, and no new audio fetch.
--
-- JSONB rather than JSON for consistency with `transcript_segments` on the same
-- table. Nothing indexes or queries inside it: it is read whole, by the row.

ALTER TABLE recordings ADD COLUMN IF NOT EXISTS extracted JSONB;
