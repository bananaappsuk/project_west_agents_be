"""Async SQLAlchemy helper for Neon Postgres.

SQLAlchemy/asyncpg are imported lazily so stateless services (e.g. the gateway)
can depend on platform_common without installing a database driver.
"""


def make_db(database_url: str):
    """Return (engine, async_sessionmaker) for the given asyncpg URL.

    SSL is enabled automatically for `postgresql+asyncpg` URLs (Neon requires it).
    """
    import ssl

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

    connect_args: dict = {}
    if database_url.startswith("postgresql+asyncpg"):
        # statement_cache_size=0 -> required for the pooled (-pooler / PgBouncer
        #   transaction-mode) endpoint; harmless on the direct endpoint.
        # verify_mode=CERT_NONE -> Supabase's pooler (Supavisor) serves a cert chain
        #   that fails full verification against the standard CA trust store (seen
        #   both locally and on Railway); connection is still encrypted, just not
        #   validated against a CA.
        ssl_context = ssl.create_default_context()
        ssl_context.check_hostname = False
        ssl_context.verify_mode = ssl.CERT_NONE
        connect_args = {"ssl": ssl_context, "statement_cache_size": 0}

    # pool_recycle instead of pool_pre_ping: pre_ping adds a round-trip on every
    # checkout (painful on a high-latency link); recycling before Neon's ~5-min
    # idle cutoff keeps connections healthy without that per-request cost.
    engine = create_async_engine(database_url, connect_args=connect_args, pool_recycle=280)
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    return engine, session_factory
