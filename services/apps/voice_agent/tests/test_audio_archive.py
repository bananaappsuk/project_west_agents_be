"""Keeping a copy of call audio instead of discarding it after transcription.

What matters here is not that an upload happens — it is that *everything else
keeps working when it does not*. The archive is additive: it must not change
what a sync produces, must not make a failed upload cost a transcript, and must
not make a recording that was playable before become unplayable.

So most of these tests are about the off and broken paths, which is where the
risk actually is.

No network and no cloud SDK calls: `s3_client`'s upload/download are doubled.
Everything is synthetic.

    .venv/Scripts/python.exe -m pytest tests/test_audio_archive.py -q
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app import archive, bt_client, s3_client
from app.config import settings
from app.schemas import serialize_recording


@pytest.fixture
def archive_on(monkeypatch):
    """A fully configured archive, with no real bucket behind it."""
    monkeypatch.setattr(settings, "archive_audio_enabled", True)
    monkeypatch.setattr(settings, "archive_endpoint", "s3.eu-central-003.backblazeb2.com")
    monkeypatch.setattr(settings, "archive_region", "eu-central-003")
    monkeypatch.setattr(settings, "archive_bucket", "project-west-crm")
    monkeypatch.setattr(settings, "archive_prefix", "voice/recordings")
    monkeypatch.setattr(settings, "archive_access_key_id", "key-id")
    monkeypatch.setattr(settings, "archive_secret_access_key", "secret")


@pytest.fixture
def uploads(monkeypatch):
    """Captures what would have been uploaded."""
    calls: list[dict] = []

    def _upload(**kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(s3_client, "upload_object", _upload)
    return calls


# ── keys ────────────────────────────────────────────────────────────────────
def test_the_key_is_foldered_by_year_and_month():
    """A shared bucket stays browsable, and the prefix is what a restricted
    key and any future lifecycle rule would be scoped to."""
    when = datetime(2026, 3, 9, tzinfo=timezone.utc)
    key = archive.build_key("8812345", "audio/mpeg", prefix="voice/recordings", when=when)
    assert key == "voice/recordings/2026/03/8812345.mp3"


@pytest.mark.parametrize(
    "content_type,expected_ext",
    [
        ("audio/mpeg", "mp3"),
        ("audio/wav", "wav"),
        ("audio/x-wav", "wav"),
        ("audio/mp4", "m4a"),
        ("audio/mpeg; charset=binary", "mp3"),
        ("application/octet-stream", "mp3"),
        ("", "mp3"),
    ],
)
def test_the_extension_follows_the_content_type(content_type, expected_ext):
    key = archive.build_key("id1", content_type, prefix="p")
    assert key.endswith(f".{expected_ext}")


@pytest.mark.parametrize(
    "ext_id",
    ["../../etc/passwd", "a/b/c", "..", "", "   ", "with space"],
)
def test_a_recording_id_can_never_escape_the_prefix(ext_id):
    """The id comes from the phone system, not from us. In a bucket shared with
    the CRM's case documents, a key containing a slash would write outside the
    voice folder — past the one boundary that keeps the two apart."""
    key = archive.build_key(ext_id, "audio/mpeg", prefix="voice/recordings")
    assert key.startswith("voice/recordings/")
    # Exactly prefix(2) + year + month + name, so no extra path segments.
    assert len(key.split("/")) == 5
    assert ".." not in key.split("/")


# ── the off and broken paths ────────────────────────────────────────────────
def test_nothing_is_stored_when_archiving_is_off(monkeypatch, uploads):
    """Behaviour must be identical to before the archive existed.

    The switch is set explicitly rather than left to the field default: this
    deployment's own .env turns archiving on, and a test that asserted the
    off-path while quietly reading real configuration would pass or fail
    depending on which machine ran it.
    """
    monkeypatch.setattr(settings, "archive_audio_enabled", False)
    assert archive.load().enabled is False
    assert archive.store_recording("id1", b"audio", "audio/mpeg") is None
    assert uploads == []


def test_nothing_is_stored_when_enabled_but_misconfigured(monkeypatch, uploads):
    """A half-configured deployment is refused rather than guessed at."""
    monkeypatch.setattr(settings, "archive_audio_enabled", True)
    monkeypatch.setattr(settings, "archive_bucket", "")
    cfg = archive.load()
    assert cfg.enabled is True and cfg.configured is False
    assert "ARCHIVE_BUCKET" in cfg.reason
    assert archive.store_recording("id1", b"audio", "audio/mpeg") is None
    assert uploads == []


def test_an_upload_failure_is_swallowed(archive_on, monkeypatch):
    """A bucket that is down must not become an ingestion outage: the call is
    still transcribed, analysed and filed, just without a stored copy."""
    def _boom(**kwargs):
        raise RuntimeError("bucket on fire")

    monkeypatch.setattr(s3_client, "upload_object", _boom)
    assert archive.store_recording("id1", b"audio", "audio/mpeg") is None


def test_empty_audio_is_not_stored(archive_on, uploads):
    assert archive.store_recording("id1", b"", "audio/mpeg") is None
    assert uploads == []


# ── the working path ────────────────────────────────────────────────────────
def test_a_stored_recording_returns_its_key_and_uses_the_configured_bucket(
    archive_on, uploads
):
    key = archive.store_recording("8812345", b"audio-bytes", "audio/mpeg")
    assert key is not None and key.startswith("voice/recordings/")
    assert len(uploads) == 1
    sent = uploads[0]
    assert sent["bucket"] == "project-west-crm"
    assert sent["key"] == key
    assert sent["body"] == b"audio-bytes"
    assert sent["content_type"] == "audio/mpeg"
    # The credentials go through untouched, in s3_client's kwarg shape.
    assert sent["access_key_id"] == "key-id"
    assert sent["region"] == "eu-central-003"


def test_the_same_recording_overwrites_rather_than_duplicates(archive_on, uploads):
    """`ext_id` is unique on `recordings`, so re-running the backfill lands on
    the same object instead of accumulating copies."""
    when = datetime(2026, 3, 9, tzinfo=timezone.utc)
    first = archive.build_key("8812345", "audio/mpeg", prefix="voice/recordings", when=when)
    second = archive.build_key("8812345", "audio/mpeg", prefix="voice/recordings", when=when)
    assert first == second


# ── the hook into transcription ─────────────────────────────────────────────
class _Resp:
    status_code = 200
    headers = {"content-type": "audio/mpeg"}
    content = b"audio-bytes"

    def raise_for_status(self):
        return None


@pytest.fixture
def fake_download(monkeypatch):
    monkeypatch.setattr(bt_client, "_get_token", lambda *a, **k: "token")
    monkeypatch.setattr(
        bt_client, "_download_recording", lambda token, uri: (b"audio-bytes", "audio/mpeg")
    )
    monkeypatch.setattr(
        bt_client, "transcribe_detailed", lambda audio, ctype: ("the words", [])
    )


def _item():
    return {"ext_id": "8812345", "content_uri": "https://media.example/8812345"}


def test_the_audio_is_offered_to_the_hook_before_transcription(fake_download):
    """Before, not after: transcription is the step most likely to fail, and a
    call whose audio was kept can be re-transcribed later."""
    seen: list[tuple] = []

    def hook(ext_id, audio, ctype):
        seen.append((ext_id, audio, ctype))
        return "voice/recordings/2026/03/8812345.mp3"

    item = _item()
    text = bt_client.transcribe_one(
        item, endpoint="https://rc.test", client_id="c", client_secret="s",
        jwt="j", on_audio=hook,
    )
    assert text == "the words"
    assert seen == [("8812345", b"audio-bytes", "audio/mpeg")]
    assert item["audio_key"] == "voice/recordings/2026/03/8812345.mp3"


def test_a_hook_that_raises_does_not_cost_the_transcript(fake_download):
    def hook(ext_id, audio, ctype):
        raise RuntimeError("bucket on fire")

    item = _item()
    text = bt_client.transcribe_one(
        item, endpoint="https://rc.test", client_id="c", client_secret="s",
        jwt="j", on_audio=hook,
    )
    assert text == "the words"
    assert "audio_key" not in item


def test_a_hook_returning_none_leaves_no_key(fake_download):
    item = _item()
    bt_client.transcribe_one(
        item, endpoint="https://rc.test", client_id="c", client_secret="s",
        jwt="j", on_audio=lambda *a: None,
    )
    assert "audio_key" not in item


def test_transcription_still_works_with_no_hook_at_all(fake_download):
    """The parameter is optional: every existing caller is unchanged."""
    item = _item()
    text = bt_client.transcribe_one(
        item, endpoint="https://rc.test", client_id="c", client_secret="s", jwt="j",
    )
    assert text == "the words"
    assert "audio_key" not in item


# ── what the frontend is told ───────────────────────────────────────────────
class _Row:
    """Only the fields serialize_recording reads."""

    def __init__(self, **kw):
        defaults = dict(
            id="r1", ext_id="e1", source_type="bt_cloud", label=None, caller="A",
            phone="", agent="", call_date="2026-03-09", duration="1:00",
            transcript="", content_uri=None, audio_key=None, transcript_segments=None,
            summary="", category="unclassified", flags=[], route="", priority="Medium",
            risk="Low", sentiment="Neutral", needs_reply=False, ai_reply="",
            reply_status="none", analysis_status="done", intent="NONE",
            crm_status="none", crm_reference=None, activity_ref=None,
            status="new", created_at=None,
        )
        defaults.update(kw)
        for k, v in defaults.items():
            setattr(self, k, v)


def test_an_archived_recording_is_playable_even_without_a_source_uri():
    """The point of the archive: a stored copy is ours, so playability no
    longer depends on RingCentral still holding the original."""
    row = _Row(source_type="bt_cloud", content_uri=None,
               audio_key="voice/recordings/2026/03/8812345.mp3")
    assert serialize_recording(row)["audioAvailable"] is True


def test_the_pre_archive_rule_still_governs_rows_with_no_stored_copy():
    assert serialize_recording(_Row(source_type="bt_cloud", content_uri="u"))["audioAvailable"] is True
    assert serialize_recording(_Row(source_type="bt_cloud", content_uri=None))["audioAvailable"] is False
    assert serialize_recording(_Row(source_type="s3"))["audioAvailable"] is True
    assert serialize_recording(_Row(source_type="upload"))["audioAvailable"] is False


def test_the_storage_key_is_never_serialised_to_the_browser():
    """`audio_key` joins ext_id/source_type/content_uri as internal: the UI is
    told whether there is audio, never where it lives."""
    body = serialize_recording(_Row(audio_key="voice/recordings/2026/03/x.mp3"))
    assert "audio_key" not in body and "audioKey" not in body
    assert "voice/recordings" not in str(body)
