from contextlib import contextmanager
from queue import Empty, Full, LifoQueue
from threading import BoundedSemaphore, Lock
from typing import Iterator

import psycopg
from psycopg import Connection

from app.config import DATABASE_URL

_POOL_SIZE = 10
_POOL_WAIT_SECONDS = 30
_SCHEMA_LOCK_ID = 824_731_905


class ConnectionPool:
    def __init__(self, database_url: str, max_size: int = _POOL_SIZE) -> None:
        self._database_url = database_url
        self._available: LifoQueue[Connection] = LifoQueue(maxsize=max_size)
        self._slots = BoundedSemaphore(max_size)
        self._lock = Lock()
        self._closed = False

    def _acquire(self) -> Connection:
        if not self._slots.acquire(timeout=_POOL_WAIT_SECONDS):
            raise TimeoutError("Timed out waiting for a PostgreSQL connection.")

        try:
            with self._lock:
                if self._closed:
                    raise RuntimeError("The PostgreSQL connection pool is closed.")
                try:
                    connection = self._available.get_nowait()
                except Empty:
                    connection = None

            if connection is None or connection.closed:
                if connection is not None:
                    connection.close()
                connection = psycopg.connect(
                    self._database_url,
                    connect_timeout=5,
                )
            return connection
        except BaseException:
            self._slots.release()
            raise

    def _release(self, connection: Connection) -> None:
        try:
            with self._lock:
                if self._closed or connection.closed:
                    connection.close()
                    return
                try:
                    self._available.put_nowait(connection)
                except Full:
                    connection.close()
        finally:
            self._slots.release()

    @contextmanager
    def connection(self) -> Iterator[Connection]:
        connection = self._acquire()
        try:
            with connection.transaction():
                yield connection
        finally:
            self._release(connection)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            while True:
                try:
                    connection = self._available.get_nowait()
                except Empty:
                    break
                connection.close()


_pool: ConnectionPool | None = None
_pool_lock = Lock()


def _get_pool() -> ConnectionPool:
    global _pool
    with _pool_lock:
        if _pool is None:
            _pool = ConnectionPool(DATABASE_URL)
        return _pool


@contextmanager
def get_connection() -> Iterator[Connection]:
    with _get_pool().connection() as connection:
        yield connection


def close_pool() -> None:
    global _pool
    with _pool_lock:
        pool = _pool
        _pool = None
    if pool is not None:
        pool.close()


def init_db() -> None:
    statements = (
        """
        CREATE TABLE IF NOT EXISTS event_log (
            event_id TEXT PRIMARY KEY,
            store_id TEXT NOT NULL,
            terminal_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            occurred_at TIMESTAMPTZ NOT NULL,
            ingested_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            business_day DATE NOT NULL,
            effective_business_day DATE NOT NULL,
            sale_id TEXT NULL,
            referenced_sale_id TEXT NULL,
            card_id TEXT NULL,
            account_id TEXT NULL,
            amount_minor BIGINT NOT NULL DEFAULT 0,
            points_delta BIGINT NOT NULL DEFAULT 0,
            is_offline BOOLEAN NOT NULL DEFAULT FALSE,
            status TEXT NOT NULL,
            payload JSONB NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS sales_index (
            sale_id TEXT PRIMARY KEY,
            store_id TEXT NOT NULL,
            business_day DATE NOT NULL,
            amount_minor BIGINT NOT NULL,
            status TEXT NOT NULL,
            returned_minor BIGINT NOT NULL DEFAULT 0
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS store_day_totals (
            store_id TEXT NOT NULL,
            business_day DATE NOT NULL,
            gross_sales_minor BIGINT NOT NULL DEFAULT 0,
            returns_minor BIGINT NOT NULL DEFAULT 0,
            voids_minor BIGINT NOT NULL DEFAULT 0,
            adjustments_minor BIGINT NOT NULL DEFAULT 0,
            net_total_minor BIGINT NOT NULL DEFAULT 0,
            PRIMARY KEY (store_id, business_day)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS business_days (
            store_id TEXT NOT NULL,
            business_day DATE NOT NULL,
            is_closed BOOLEAN NOT NULL DEFAULT FALSE,
            closed_at TIMESTAMPTZ NULL,
            PRIMARY KEY (store_id, business_day)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS orphan_events (
            event_id TEXT PRIMARY KEY,
            referenced_sale_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            occurred_at TIMESTAMPTZ NOT NULL,
            amount_minor BIGINT NOT NULL,
            status TEXT NOT NULL,
            resolved_at TIMESTAMPTZ NULL,
            payload JSONB NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS adjustments (
            adjustment_id TEXT PRIMARY KEY,
            source_event_id TEXT NOT NULL,
            store_id TEXT NOT NULL,
            original_business_day DATE NOT NULL,
            effective_business_day DATE NOT NULL,
            adjustment_type TEXT NOT NULL,
            amount_minor BIGINT NOT NULL,
            referenced_sale_id TEXT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS gift_cards (
            card_id TEXT PRIMARY KEY,
            balance_minor BIGINT NOT NULL,
            offline_limit_minor BIGINT NOT NULL DEFAULT 2500,
            overspend_flagged BOOLEAN NOT NULL DEFAULT FALSE,
            overspend_minor BIGINT NOT NULL DEFAULT 0
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS loyalty_accounts (
            account_id TEXT PRIMARY KEY,
            points_balance BIGINT NOT NULL DEFAULT 0,
            negative_balance_flagged BOOLEAN NOT NULL DEFAULT FALSE,
            online_burns_frozen BOOLEAN NOT NULL DEFAULT FALSE
        )
        """,
    )

    with get_connection() as connection:
        connection.execute("SELECT pg_advisory_xact_lock(%s)", (_SCHEMA_LOCK_ID,))
        for statement in statements:
            connection.execute(statement)
