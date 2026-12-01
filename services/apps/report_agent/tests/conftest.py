"""Bootstrap the service's settings before any test imports them.

`app/db.py` refuses to import without a `DATABASE_URL`, deliberately -- a
service that silently started with no database would be a service that looked
healthy and stored nothing. So the suite has to supply one before the first
module that pulls `app.config` in.

It has to happen *here* rather than in a test module. `app.config` builds its
`Settings` once, at import, and pytest imports test modules in alphabetical
order: `test_drafting.py` reaches `app.config` first, and anything set after
that is read by nothing. A root conftest is the only place early enough.

Everything points at **port 1 on the loopback interface**, which is the same
trick the CRM's own offline test mode uses: "no database" is then enforced by
the network rather than promised by a flag. There is no configuration in which
this suite can reach a real database, a real CRM or a real model.
"""

from __future__ import annotations

import os

#: Unreachable by construction: port 1, loopback, nothing listening.
_UNREACHABLE_DB = "postgresql+asyncpg://offline:offline@127.0.0.1:1/offline"
_UNREACHABLE_HTTP = "http://127.0.0.1:1"

os.environ.setdefault("DATABASE_URL", _UNREACHABLE_DB)
os.environ.setdefault("AUTH_JWKS_URL", f"{_UNREACHABLE_HTTP}/.well-known/jwks.json")
os.environ.setdefault("AUTH_ISSUER", _UNREACHABLE_HTTP)

# The CRM and the drafting model stay off. A test that reached either would be
# a test whose result depended on somebody else's environment -- and in the
# CRM's case, on a real centre's data.
os.environ.setdefault("CRM_ENABLED", "false")
os.environ.setdefault("CRM_BASE_URL", f"{_UNREACHABLE_HTTP}/api/v1")
os.environ.pop("DRAFTING_MODEL_API_KEY", None)
