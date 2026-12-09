"""Closing an evicted session's storage leaves the engine every session shares.

In the cloud a session's Agno storage is per session, but its engine is not:
the engine registry keeps one per database URL. Agno's ``close`` disposes the
engine, so closing one session's storage must not.
"""

from __future__ import annotations

import asyncio

from agno.db.base import SessionType
from igni_cloud.db.agno_tables import AgnoTables
from igni_cloud.storage.agno_table_cache import AgnoTableCache
from igni_cloud.storage.scoped_agno import ScopedAsyncPostgresDb

from igni_core.core.db.engine import engines
from igni_core.core.db.scope import StorageScope, Tenant
from igni_core.core.db.urls import DatabaseUrl
from igni_core.core.memory.manager import StorageManager


def test_closing_a_session_s_storage_keeps_the_shared_engine(postgres_url: str):
    url = DatabaseUrl.parse(postgres_url)
    AgnoTables(
        url, session_table=StorageManager.SESSION_TABLE, memory_table=StorageManager.MEMORY_TABLE
    ).prepare()

    def storage(producer: str) -> ScopedAsyncPostgresDb:
        return ScopedAsyncPostgresDb(
            scope=StorageScope.for_tenant(Tenant(org="acme", producer=producer), project="p"),
            tables=AgnoTableCache(),
            db_engine=engines.get_async_engine(url),
            create_schema=False,
            session_table=StorageManager.SESSION_TABLE,
            memory_table=StorageManager.MEMORY_TABLE,
        )

    async def evict_one_then_read_the_other() -> bool:
        engine = engines.get_async_engine(url)
        evicted, other = storage("person:ada"), storage("person:bob")
        try:
            await other.get_session("s1", SessionType.AGENT)
            pool = engine.sync_engine.pool
            await evicted.close()
            kept = engine.sync_engine.pool is pool
            await other.get_session("s1", SessionType.AGENT)
            return kept
        finally:
            await engines.reset_pools()

    assert asyncio.run(evict_one_then_read_the_other()), "one session's close disposed the engine"
