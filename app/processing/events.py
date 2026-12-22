"""Live "processing state changed" notifications for the activity stream.

The web UI follows processing runs over server-sent events, so a change has to
reach every API process that might hold such a stream. Runs change in two
places:

* in the API process itself -- uploads, re-indexes, deletes and the unit
  tests -- where :meth:`ProcessingEventHub.publish` wakes local streams at
  once;
* in the worker container -- extraction, embedding, lease recovery -- where
  :func:`notify_processing_change` queues ``pg_notify`` inside the transaction
  that made the change, and the ``LISTEN`` connection kept here turns the
  notification into a local publish once that transaction commits.

Notifications carry no payload. A wake only means "read the snapshot again",
which keeps the wire format single-sourced in the route and makes a missed
notification cost at most one fallback poll.
"""

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress

from sqlalchemy import event, text
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

NOTIFICATION_CHANNEL = "processing_runs_changed"

# How long the listener waits before reconnecting after its connection drops.
LISTEN_RETRY_SECONDS = 2.0


class ProcessingEventHub:
    """Fan-out of "a run changed" wakes to the streams of this process."""

    def __init__(self, *, retry_seconds: float = LISTEN_RETRY_SECONDS) -> None:
        self._subscribers: set[asyncio.Queue[None]] = set()
        self._listener: asyncio.Task[None] | None = None
        self._retry_seconds = retry_seconds

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    def publish(self) -> None:
        """Wake every local stream. Safe to call from any coroutine."""
        for queue in tuple(self._subscribers):
            if queue.full():
                # A pending wake is already enough: the stream re-reads the
                # snapshot rather than counting notifications.
                continue
            queue.put_nowait(None)

    @asynccontextmanager
    async def subscribe(self) -> AsyncIterator[asyncio.Queue[None]]:
        """Register a wake queue for the duration of the ``async with`` block."""
        queue: asyncio.Queue[None] = asyncio.Queue(maxsize=1)
        self._subscribers.add(queue)
        try:
            yield queue
        finally:
            self._subscribers.discard(queue)

    async def wait_for_change(self, queue: asyncio.Queue[None], seconds: float) -> bool:
        """Wait for a publish or ``seconds``; ``True`` when something changed."""
        try:
            await asyncio.wait_for(queue.get(), timeout=seconds)
        except TimeoutError:
            return False
        return True

    def ensure_listener(self, engine: AsyncEngine) -> None:
        """Start the PostgreSQL ``LISTEN`` task once, if it is not running.

        A no-op for every other dialect: SQLite has no notification channel,
        and in tests the in-process :meth:`publish` is the only source.
        """
        if engine.dialect.name != "postgresql":
            return
        if self._listener is not None and not self._listener.done():
            return
        self._listener = asyncio.create_task(
            self._listen(engine),
            name="processing-events-listener",
        )

    async def aclose(self) -> None:
        """Stop the ``LISTEN`` task; a later :meth:`ensure_listener` restarts it."""
        listener, self._listener = self._listener, None
        if listener is None:
            return
        listener.cancel()
        with suppress(asyncio.CancelledError):
            await listener

    async def _listen(self, engine: AsyncEngine) -> None:
        dsn = _asyncpg_dsn(engine.url)
        while True:
            try:
                await _listen_once(dsn, self.publish)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning(
                    "Processing notification listener disconnected; reconnecting",
                    exc_info=True,
                )
            await asyncio.sleep(self._retry_seconds)


async def _listen_once(dsn: str, on_change: Callable[[], None]) -> None:
    """Hold one ``LISTEN`` connection open until it drops, then return."""
    import asyncpg

    connection = await asyncpg.connect(dsn)
    terminated = asyncio.Event()

    def _on_notification(*_args: object) -> None:
        on_change()

    def _on_termination(*_args: object) -> None:
        terminated.set()

    try:
        connection.add_termination_listener(_on_termination)
        await connection.add_listener(NOTIFICATION_CHANNEL, _on_notification)
        await terminated.wait()
    finally:
        if not connection.is_closed():
            with suppress(Exception):
                await connection.close()


def _asyncpg_dsn(url: URL) -> str:
    """The engine URL as a DSN asyncpg accepts (it knows no ``+asyncpg``)."""
    return url.set(drivername="postgresql").render_as_string(hide_password=False)


_PENDING_NOTIFY_FLAG = "_processing_change_pending"


@event.listens_for(Session, "after_commit")
def _on_session_after_commit(committed_session: Session) -> None:
    if committed_session.info.pop(_PENDING_NOTIFY_FLAG, False):
        _hub.publish()


@event.listens_for(Session, "after_rollback")
def _on_session_after_rollback(rolled_back_session: Session) -> None:
    rolled_back_session.info.pop(_PENDING_NOTIFY_FLAG, None)


def _schedule_publish_on_commit(session: AsyncSession) -> None:
    """Publish to local streams right after ``session`` commits.

    Firing before commit lets an SSE reader open its own session and read the
    pre-commit snapshot; flagging the session lets the module-level
    ``after_commit`` listener wake local streams once the new row is visible
    (and never on rollback).
    """
    sync_session = session.sync_session
    if not sync_session.in_transaction():
        _hub.publish()
        return
    sync_session.info[_PENDING_NOTIFY_FLAG] = True


async def notify_processing_change(session: AsyncSession) -> None:
    """Announce that the caller's transaction changed processing runs.

    Call it inside the transaction that made the change: on PostgreSQL the
    ``NOTIFY`` rides that transaction so other API processes learn about it
    when it commits, and local streams are woken via an ``after_commit`` hook
    once the change is actually visible.
    """
    _schedule_publish_on_commit(session)
    if _dialect_name(session) == "postgresql":
        await session.execute(
            text("SELECT pg_notify(:channel, '')"),
            {"channel": NOTIFICATION_CHANNEL},
        )


def get_processing_event_hub() -> ProcessingEventHub:
    """The hub this process publishes to and streams subscribe to."""
    return _hub


def engine_of(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncEngine | None:
    """The engine a session factory is bound to, when it is bound to one."""
    bind = session_factory.kw.get("bind")
    return bind if isinstance(bind, AsyncEngine) else None


def _dialect_name(session: AsyncSession) -> str:
    dialect = getattr(session.get_bind(), "dialect", None)
    return getattr(dialect, "name", "")


_hub = ProcessingEventHub()
