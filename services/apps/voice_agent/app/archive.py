"""Long-term storage for call audio.

Why this is not part of `s3_client`
-----------------------------------
`s3_client` is a recording *source*: a bucket somebody else fills, which the
agent lists and reads from. This module is the opposite — a bucket the agent
*writes* to, to keep audio that would otherwise be discarded after
transcription (see `pipeline` step 3.5 and `bt_client.transcribe_one`).

Keeping them apart is the whole point. `VOICE_SOURCE_TYPE` decides where calls
come from; the settings here decide where their audio is kept. Conflating the
two is what would make "start archiving" also mean "stop fetching from
RingCentral", which is not a trade anyone wants to make.

The transport is shared, though: Backblaze B2, AWS S3, MinIO and the rest all
speak the same API, so `s3_client`'s boto3 client — endpoint normalisation,
path-style addressing, the tuned timeouts — is reused rather than rebuilt.

Failure policy
--------------
`store_recording` never raises. A bucket that is down, misconfigured or full
must not stop a call being transcribed, analysed and filed to the CRM: that
would turn a storage problem into an ingestion outage. A failed upload leaves
`audio_key` NULL, and playback falls back to re-fetching from the source
exactly as it did before any of this existed.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from . import s3_client
from .config import settings

log = logging.getLogger("voice_agent.archive")

#: Extension chosen from the content type the source reported, so an object in
#: the bucket is recognisable without opening it. Unknown types fall back to
#: .mp3, which is what BT Cloud / RingCentral actually serves.
_EXT_BY_CONTENT_TYPE = {
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/wave": "wav",
    "audio/mp4": "m4a",
    "audio/x-m4a": "m4a",
    "audio/aac": "aac",
    "audio/ogg": "ogg",
    "audio/webm": "webm",
}

#: Anything outside this set is replaced in an object key. A recording id comes
#: from the phone system, not from us, so it is treated as untrusted input: a
#: key containing "../" or a stray slash would silently write outside the
#: configured prefix, which is the one thing a shared bucket must never allow.
_UNSAFE_KEY_CHARS = re.compile(r"[^A-Za-z0-9._-]+")


@dataclass(frozen=True)
class ArchiveConfig:
    """Where call audio is kept, and whether keeping it is switched on."""

    #: ARCHIVE_AUDIO_ENABLED. False means behave exactly as before: download,
    #: transcribe, discard.
    enabled: bool = False
    #: Credentials in exactly the shape `s3_client.upload_object` /
    #: `s3_client.download` take as kwargs. Never logged, never serialised.
    creds: dict[str, Any] = field(default_factory=dict)
    #: Folder within the bucket every object is written under.
    prefix: str = ""
    #: True only when enabled *and* every required credential is present.
    configured: bool = False
    #: Why it is unusable, for the log. Empty when fine.
    reason: str = ""

    def describe(self) -> str:
        """A short, safe description for logs. Names the bucket, never a key."""
        bucket = self.creds.get("bucket") or "(no bucket)"
        return f"{bucket}/{self.prefix}" if self.prefix else bucket


def load() -> ArchiveConfig:
    """Resolve the archive configuration. Never raises.

    Mirrors `source_config.load()` deliberately: one place reads these
    variables, so the pipeline, the audio route and the backfill job cannot
    disagree about whether archiving is on.
    """
    enabled = bool(settings.archive_audio_enabled)
    creds = {
        "endpoint": (settings.archive_endpoint or "").strip(),
        "region": (settings.archive_region or "").strip(),
        "bucket": (settings.archive_bucket or "").strip(),
        "access_key_id": (settings.archive_access_key_id or "").strip(),
        "secret_access_key": settings.archive_secret_access_key or "",
    }
    prefix = (settings.archive_prefix or "").strip().strip("/")

    if not enabled:
        return ArchiveConfig(
            enabled=False,
            creds=creds,
            prefix=prefix,
            configured=False,
            reason="archiving is off (ARCHIVE_AUDIO_ENABLED unset or false)",
        )

    missing = [
        name
        for name, key in (
            ("ARCHIVE_BUCKET", "bucket"),
            ("ARCHIVE_ACCESS_KEY_ID", "access_key_id"),
            ("ARCHIVE_SECRET_ACCESS_KEY", "secret_access_key"),
        )
        if not creds[key]
    ]
    return ArchiveConfig(
        enabled=True,
        creds=creds,
        prefix=prefix,
        configured=not missing,
        reason="" if not missing else "not configured: " + ", ".join(missing) + " unset",
    )


def _extension(content_type: str) -> str:
    base = (content_type or "").split(";", 1)[0].strip().lower()
    return _EXT_BY_CONTENT_TYPE.get(base, "mp3")


def build_key(
    ext_id: str, content_type: str, *, prefix: str, when: datetime | None = None
) -> str:
    """Where one recording's audio goes.

    `<prefix>/<YYYY>/<MM>/<ext_id>.<ext>` — the same year/month shape the CRM
    already uses for its own uploads, so a shared bucket stays browsable rather
    than becoming one flat folder of millions of objects.

    The recording id is the file name because it is already unique (there is a
    uniqueness constraint on `recordings.ext_id`), which makes re-running the
    backfill overwrite the same object rather than accumulate duplicates.
    """
    when = when or datetime.now(timezone.utc)
    safe = _UNSAFE_KEY_CHARS.sub("-", (ext_id or "").strip()).strip("-.") or "unknown"
    name = f"{safe}.{_extension(content_type)}"
    parts = [p for p in (prefix, f"{when:%Y}", f"{when:%m}", name) if p]
    return "/".join(parts)


def fetch(key: str) -> tuple[bytes, str]:
    """Read one archived recording back. Raises on a missing object or bad
    credentials; the caller turns that into an HTTP error or a fallback."""
    cfg = load()
    if not cfg.configured:
        raise RuntimeError(f"archive unavailable: {cfg.reason}")
    return s3_client.download(key=key, **cfg.creds)


def store_recording(ext_id: str, body: bytes, content_type: str) -> str | None:
    """Keep one recording's audio. Returns its key, or None if it was not kept.

    Never raises — see this module's docstring. The three "not kept" outcomes
    are deliberately indistinguishable to the caller, because the caller's
    response to all of them is the same: carry on without an `audio_key`.
    """
    cfg = load()
    if not cfg.enabled:
        return None
    if not cfg.configured:
        # Logged every time rather than once: an operator who switched
        # archiving on and got nothing needs this line in the log for the sync
        # they are actually looking at.
        log.warning("archive: enabled but %s — audio not kept", cfg.reason)
        return None
    if not body:
        log.warning("archive: nothing to store for %s (empty audio)", ext_id)
        return None

    key = build_key(ext_id, content_type, prefix=cfg.prefix)
    try:
        s3_client.upload_object(
            key=key, body=body, content_type=content_type or "audio/mpeg", **cfg.creds
        )
    except Exception as exc:
        # Deliberately swallowed. The call is still transcribed, analysed and
        # filed; only its playback copy is missing, and playback already knows
        # how to fall back to the source.
        log.warning("archive: could not store %s (%s): %s", ext_id, key, exc)
        return None

    log.info("archive: stored %s -> %s (%d bytes)", ext_id, key, len(body))
    return key
