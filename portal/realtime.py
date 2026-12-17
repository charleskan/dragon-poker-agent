"""Latest-state SSE. The database only says which readers need a fresh view.

Each ASGI event loop uses one direct PostgreSQL connection while subscribed.
A slow client has one dirty bit, not a queue of job updates. Only an authorized
snapshot produced by the request's reader ever becomes a browser event.
"""

import asyncio
from contextlib import asynccontextmanager
from contextvars import Context
from functools import partial
from hashlib import sha256
import json
import logging
import re
from threading import Lock

from django.core.serializers.json import DjangoJSONEncoder
from django.db import connections
from django.db.backends.signals import connection_created

from .http import Problem


HEARTBEAT = 15
RECHECK = 60
ROTATE = 245  # Reconnect with a full state before Cloud Run's request deadline.
COALESCE = 0.25
RETRY = b"retry: 1500\n"
REVOKED = b"event: revoked\ndata: {}\n\n"
log = logging.getLogger(__name__)


class _Reader:
    def __init__(self, user_id, session_key, is_admin):
        self.identity = {"u:" + str(user_id)}
        if session_key:
            self.identity.add("s:" + sha256(session_key.encode()).hexdigest())
        self.admin = is_admin
        self.tenants = None
        self.wake = asyncio.Event()
        self.revalidate = True
        self.wake.set()

    def notify(self, topic):
        if topic is None or topic in self.identity:
            # Changes to the session or grants invalidate an in-flight result.
            self.tenants = None
            self.revalidate = True
        elif topic == "admin" and self.admin:
            self.tenants = None
        elif topic.startswith("t:"):
            if self.tenants is not None and topic not in self.tenants:
                return
        elif topic not in ("local", "ota"):
            return
        self.wake.set()


async def _listen(hub):
    import psycopg

    config = connections["default"].settings_dict
    # Use the same validated direct endpoint, TLS and channel binding as the ORM.
    # LISTEN must stay on one backend outside any request's transaction.
    params = {k.lower(): config[k] for k in ("USER", "PASSWORD", "HOST", "PORT") if config[k]}
    params.update({k: v for k, v in config["OPTIONS"].items() if k in
                   ("sslmode", "sslrootcert", "channel_binding", "connect_timeout")})
    params.update(dbname=config["NAME"], application_name="drapo-events")
    delay = 0.5
    while not hub.closed:
        try:
            async with await psycopg.AsyncConnection.connect(autocommit=True, **params) as connection:
                await connection.execute("LISTEN drapo_v1")
                hub.ready.set()
                # Repair any gap between losing a socket and subscribing again.
                hub.notify(None)
                delay = 0.5
                while not hub.closed:
                    async for notice in connection.notifies(timeout=45):
                        hub.notify(notice.payload)
                    # Bound the time to detect a silent TCP failure.
                    await asyncio.wait_for(connection.execute("SELECT 1"), timeout=5)
        except (psycopg.Error, OSError, TimeoutError) as exc:
            hub.ready.clear()
            hub.notify(None)
            log.warning("Event listener reconnecting (%s)", type(exc).__name__)
            await asyncio.sleep(delay)
            delay = min(10, delay * 2)


class _Hub:
    def __init__(self, loop):
        self.readers = set()
        self.closed = False
        self.ready = asyncio.Event()
        self.listener = None
        if connections["default"].vendor == "postgresql":
            self.listener = loop.create_task(_listen(self), name="drapo-events", context=Context())
        else:
            self.ready.set()

    def notify(self, topic):
        for reader in self.readers:
            reader.notify(topic)

    async def close(self):
        self.closed = True
        self.ready.set()
        self.notify(None)
        if self.listener:
            self.listener.cancel()
            await asyncio.shield(asyncio.gather(self.listener, return_exceptions=True))


_hubs = {}
_lock = Lock()  # Also read by local SQLite worker threads.


@asynccontextmanager
async def _subscribe(reader):
    loop = asyncio.get_running_loop()
    with _lock:
        hub = _hubs.get(loop)
        if not hub:
            hub = _hubs[loop] = _Hub(loop)
        hub.readers.add(reader)
    try:
        yield hub
    finally:
        hub.readers.remove(reader)
        if not hub.readers and not hub.closed:
            with _lock:
                _hubs.pop(loop, None)
            await hub.close()


async def shutdown():
    """Release the listener, including on an ASGI lifespan shutdown."""
    with _lock:
        hub = _hubs.pop(asyncio.get_running_loop(), None)
    if hub:
        await hub.close()


async def events(snapshot, *, user_id, session_key=None, is_admin=False):
    """Yield SSE bytes. snapshot() rechecks the session, then returns (payload, visible_ids).

    Return None on revocation. The client must close EventSource on 'revoked'.
    Each reconnect starts with a new complete snapshot, so no event log or
    incremental replay is needed.
    """
    reader = _Reader(user_id, session_key, is_admin)
    clock = asyncio.get_running_loop().time
    end = clock() + ROTATE
    recheck = heartbeat = next_read = 0
    previous = None
    try:
        async with _subscribe(reader) as hub:
            while not hub.closed and clock() < end:
                if reader.wake.is_set() or clock() >= recheck:
                    if not reader.revalidate and clock() < next_read:
                        await asyncio.sleep(next_read - clock())
                    # LISTEN before SELECT, including on reconnection. Any commit
                    # during the read sets wake again and forces a fresh projection.
                    if not hub.ready.is_set():
                        await asyncio.wait_for(hub.ready.wait(), timeout=12)
                    if hub.closed or clock() >= end:
                        break
                    reader.wake.clear()
                    reader.revalidate = False
                    result = await snapshot()
                    if result is None:
                        yield REVOKED
                        return
                    if reader.revalidate:
                        continue
                    state, visible = result
                    reader.tenants = {"t:" + str(tenant_id) for tenant_id in visible}
                    recheck = clock() + RECHECK
                    next_read = clock() + COALESCE
                    data = json.dumps(state, cls=DjangoJSONEncoder, ensure_ascii=False,
                                      allow_nan=False, separators=(",", ":")).encode()
                    if data != previous:
                        previous = data
                        heartbeat = clock() + HEARTBEAT
                        yield RETRY + b"event: snapshot\ndata: " + data + b"\n\n"
                if clock() >= heartbeat:
                    heartbeat = clock() + HEARTBEAT
                    yield b": ping\n\n"
                delay = min(recheck, heartbeat, end) - clock()
                if delay > 0 and not reader.wake.is_set():
                    try:
                        await asyncio.wait_for(reader.wake.wait(), delay)
                    except TimeoutError:
                        pass
    except Problem as exc:
        if exc.status in (401, 403, 404):
            yield REVOKED
        else:
            yield RETRY + b"\n"
    except Exception as exc:
        # Response headers have already gone out. Never include exception text,
        # database details or private state in a stream or log.
        log.warning("Event stream interrupted (%s)", type(exc).__name__)
        yield RETRY + b"\n"


# SQLite is used only by the single-process local server. Observe committed
# writes, including QuerySet.update(), without a database polling thread.
_WRITES = re.compile(r'^\s*(?:UPDATE|INSERT\s+(?:OR\s+\w+\s+)?INTO|DELETE\s+FROM)\s+"?'
                     r'(portal_job|portal_masterimage|portal_tenant|portal_membership|auth_user|django_session)\b', re.I)


def _changed(topic):
    with _lock:
        for loop, hub in _hubs.items():
            try:
                loop.call_soon_threadsafe(hub.notify, topic)
            except RuntimeError:
                # ASGI may already be gone when a local worker finishes.
                pass


def _observe(execute, sql, params, many, context):
    result = execute(sql, params, many, context)
    write = _WRITES.match(sql)
    if write:
        table = write.group(1).lower()
        auth_change = table not in ("portal_job", "portal_masterimage") and (table != "portal_tenant" or "enabled" in sql.lower())
        context["connection"].on_commit(partial(_changed, None if auth_change else "local"))
    return result


def _created(sender, connection, **kwargs):
    if connection.vendor == "sqlite" and _observe not in connection.execute_wrappers:
        connection.execute_wrappers.append(_observe)


connection_created.connect(_created, dispatch_uid="portal.realtime.sqlite")
