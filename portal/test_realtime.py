"""Run against both SQLite and the isolated PostgreSQL test database."""

import asyncio
from contextlib import aclosing
from datetime import timedelta
import json
from unittest.mock import AsyncMock, Mock, patch

from asgiref.sync import sync_to_async
from django.contrib.auth.models import User
from django.contrib.sessions.models import Session
from django.db import connection, transaction
from django.test import TransactionTestCase
from django.utils import timezone

from . import realtime
from .http import Problem
from .models import Job, MasterImage, Membership, Tenant


async def next_frame(stream):
    return await asyncio.wait_for(anext(stream), 4)


def data(frame):
    assert b"event: snapshot\n" in frame and frame.endswith(b"\n\n")
    return json.loads(frame.split(b"data: ", 1)[1])


class RealtimeTests(TransactionTestCase):
    def setUp(self):
        self.user = User.objects.create(username="stream-reader")
        self.tenant = Tenant.objects.create(name="Alpha", character="Test")
        self.job = Job.objects.create(tenant=self.tenant, actor=self.user, action="sync",
                                      detail={"step": 0}, options={"secret": "not-public"})
        self.enterContext(patch.object(realtime, "COALESCE", .03))

    def subscribe(self, snapshot, **kwargs):
        return aclosing(realtime.events(snapshot, user_id=self.user.id, **kwargs))

    async def progress(self):
        job = await Job.objects.only("detail").aget(pk=self.job.pk)
        return {"step": job.detail["step"]}, [self.tenant.pk]

    async def test_release_gate_notifies_every_reader_after_commit(self):
        async def status():
            return {"blocked": await MasterImage.objects.filter(update_required=True).aexists()}, []
        async with self.subscribe(status) as stream:
            self.assertEqual(data(await next_frame(stream)), {"blocked": False})
            await MasterImage.objects.acreate(update_required=True, blocked_version=320)
            self.assertEqual(data(await next_frame(stream)), {"blocked": True})
            await MasterImage.objects.aupdate(update_required=False, blocked_version=None)
            self.assertEqual(data(await next_frame(stream)), {"blocked": False})

    async def test_commit_coalesces_queryset_writes_and_rollback_is_silent(self):
        @sync_to_async
        def commit():
            with transaction.atomic():
                for step in range(1, 21):
                    Job.objects.filter(pk=self.job.pk).update(detail={"step": step})
                Tenant.objects.filter(pk=self.tenant.pk).update(revision=2)

        @sync_to_async
        def rollback():
            with transaction.atomic():
                Job.objects.filter(pk=self.job.pk).update(detail={"step": 42})
                transaction.set_rollback(True)

        self.enterContext(patch.object(realtime, "HEARTBEAT", .3))
        snapshot = AsyncMock(side_effect=self.progress)
        loop = asyncio.get_running_loop()
        async with self.subscribe(snapshot) as stream:
            first = await next_frame(stream)
            self.assertEqual(data(first), {"step": 0})
            self.assertNotIn(b"not-public", first)
            hub = realtime._hubs[loop]
            hub.notify = Mock(wraps=hub.notify)
            await commit()
            self.assertEqual(data(await next_frame(stream)), {"step": 20})
            await rollback()
            self.assertEqual(await next_frame(stream), b": ping\n\n")
            if connection.vendor == "postgresql":
                hub.notify.assert_called_once_with("t:" + str(self.tenant.pk))
            self.assertEqual(snapshot.await_count, 2)
        self.assertNotIn(loop, realtime._hubs)
        self.assertTrue(hub.closed)
        if hub.listener:
            self.assertTrue(hub.listener.done())

    async def test_commit_during_first_select_is_not_lost(self):
        calls = 0

        async def snapshot():
            nonlocal calls
            calls += 1
            row = await self.progress()
            if calls == 1:
                await Job.objects.filter(pk=self.job.pk).aupdate(detail={"step": 1})
            return row

        async with self.subscribe(snapshot) as stream:
            first = data(await next_frame(stream))
            latest = data(await next_frame(stream)) if first["step"] == 0 else first
            self.assertEqual(latest["step"], 1)
        self.assertEqual(calls, 2)

    async def test_member_grant_disable_enable_and_remove(self):
        async def snapshot():
            ids = [pk async for pk in Tenant.objects.filter(
                members__user=self.user, enabled=True).values_list("pk", flat=True)]
            return {"visible": len(ids)}, ids

        async with self.subscribe(snapshot) as stream:
            self.assertEqual(data(await next_frame(stream)), {"visible": 0})
            membership = await Membership.objects.acreate(user=self.user, tenant=self.tenant)
            self.assertEqual(data(await next_frame(stream)), {"visible": 1})
            await Tenant.objects.filter(pk=self.tenant.pk).aupdate(enabled=False)
            self.assertEqual(data(await next_frame(stream)), {"visible": 0})
            await Tenant.objects.filter(pk=self.tenant.pk).aupdate(enabled=True)
            self.assertEqual(data(await next_frame(stream)), {"visible": 1})
            await membership.adelete()
            self.assertEqual(data(await next_frame(stream)), {"visible": 0})

    async def test_logout_invalidates_only_a_hashed_topic(self):
        key = "test-session-opaque"
        await Session.objects.acreate(session_key=key, session_data="private-payload",
                                      expire_date=timezone.now()+timedelta(hours=1))

        async def snapshot():
            if await Session.objects.filter(pk=key).aexists():
                return await self.progress()

        async with self.subscribe(snapshot, session_key=key) as stream:
            self.assertEqual(data(await next_frame(stream)), {"step": 0})
            hub = realtime._hubs[asyncio.get_running_loop()]
            hub.notify = Mock(wraps=hub.notify)
            await Session.objects.filter(pk=key).adelete()
            self.assertEqual(await next_frame(stream), realtime.REVOKED)
            self.assertNotIn(key, str(hub.notify.call_args_list))
            self.assertNotIn("private-payload", str(hub.notify.call_args_list))
            if connection.vendor == "postgresql":
                self.assertRegex(hub.notify.call_args.args[0], r"^s:[0-9a-f]{64}$")
            with self.assertRaises(StopAsyncIteration):
                await next_frame(stream)

    async def test_admin_receives_creation_and_account_deactivation(self):
        async def snapshot():
            if await User.objects.filter(pk=self.user.id, is_active=True).aexists():
                return {"tenants": await Tenant.objects.acount()}, []

        async with self.subscribe(snapshot, is_admin=True) as stream:
            self.assertEqual(data(await next_frame(stream)), {"tenants": 1})
            await Tenant.objects.acreate(name="Bravo", character="Second")
            self.assertEqual(data(await next_frame(stream)), {"tenants": 2})
            await User.objects.filter(pk=self.user.pk).aupdate(is_active=False)
            self.assertEqual(await next_frame(stream), realtime.REVOKED)

    async def test_admin_deactivation_invalidates_pending_enrollee(self):
        sponsor = await User.objects.acreate(username="sponsor", is_superuser=True)
        await Tenant.objects.filter(pk=self.tenant.pk).aupdate(enrollee=self.user)

        async def snapshot():
            active = await User.objects.filter(pk=sponsor.pk, is_active=True).aexists()
            return {"available": active}, [self.tenant.pk]

        async with self.subscribe(snapshot) as stream:
            self.assertEqual(data(await next_frame(stream)), {"available": True})
            await User.objects.filter(pk=sponsor.pk).aupdate(is_active=False)
            self.assertEqual(data(await next_frame(stream)), {"available": False})

    async def test_postgres_reconnect_refreshes_even_when_the_notification_was_missed(self):
        if connection.vendor != "postgresql":
            self.skipTest("Requires the PostgreSQL test database")
        import psycopg

        drop = asyncio.Event()
        disconnected = asyncio.Event()
        notifications = psycopg.AsyncConnection.notifies

        async def interrupt_once(conn, **kwargs):
            if not disconnected.is_set():
                await drop.wait()
                disconnected.set()
                raise psycopg.OperationalError("sensitive DSN")
            async for notice in notifications(conn, **kwargs):
                yield notice

        with patch.object(psycopg.AsyncConnection, "notifies", interrupt_once), \
                self.assertLogs(realtime.log, "WARNING") as logs:
            async with self.subscribe(self.progress) as stream:
                self.assertEqual(data(await next_frame(stream)), {"step": 0})
                drop.set()
                await asyncio.wait_for(disconnected.wait(), 2)
                await Job.objects.filter(pk=self.job.pk).aupdate(detail={"step": 36})
                self.assertEqual(data(await next_frame(stream)), {"step": 36})
        self.assertNotIn("sensitive DSN", str(logs.output))

    async def test_one_listener_scoped_fanout_and_bounded_pending_work(self):
        loop = asyncio.get_running_loop()
        left = AsyncMock(side_effect=[({"value": i}, ["one"]) for i in (0, 1)])
        right = AsyncMock(side_effect=[({"value": i}, ["two"]) for i in (0, 1)])
        async with self.subscribe(left) as member:
            await next_frame(member)
            hub = realtime._hubs[loop]
            async with self.subscribe(right, is_admin=True) as admin:
                await next_frame(admin)
                self.assertIs(hub, realtime._hubs[loop])
                self.assertEqual(len(hub.readers), 2)
                for ignored in ("t:other", "u:999999999", "s:other", "invalid"):
                    hub.notify(ignored)
                self.assertFalse(any(reader.wake.is_set() for reader in hub.readers))
                hub.notify("admin")
                self.assertTrue(all(r.wake.is_set() == r.admin for r in hub.readers))
                self.assertEqual(data(await next_frame(admin)), {"value": 1})
                for _ in range(1000):
                    hub.notify("t:one")
                self.assertFalse(any(r.wake.is_set() for r in hub.readers if r.admin))
                self.assertEqual(data(await next_frame(member)), {"value": 1})
                self.assertEqual(left.await_count, 2)
            self.assertEqual(len(hub.readers), 1)
            self.assertFalse(hub.closed)
        self.assertTrue(hub.closed)
        self.assertNotIn(loop, realtime._hubs)

    async def test_revocation_during_select_discards_stale_projection(self):
        async def revoked_mid_read():
            hub = realtime._hubs[asyncio.get_running_loop()]
            hub.notify("u:" + str(self.user.id))
            return {"value": "revoked user's private data"}, [self.tenant.pk]

        async def snapshot():
            nonlocal initial
            if initial:
                initial = False
                return await revoked_mid_read()
            raise Problem("private failure", 403)

        initial = True
        async with self.subscribe(snapshot) as stream:
            self.assertEqual(await next_frame(stream), realtime.REVOKED)

    async def test_idle_heartbeat_recheck_and_transport_cleanup(self):
        self.enterContext(patch.object(realtime, "HEARTBEAT", .05))
        self.enterContext(patch.object(realtime, "RECHECK", .3))
        loop = asyncio.get_running_loop()
        snapshot = AsyncMock(side_effect=[({"phase": "ready"}, []), None])
        async with self.subscribe(snapshot) as stream:
            self.assertEqual(data(await next_frame(stream)), {"phase": "ready"})
            self.assertEqual(await next_frame(stream), b": ping\n\n")
            self.assertEqual(snapshot.await_count, 1)
            async with asyncio.timeout(3):
                while (frame := await anext(stream)) != realtime.REVOKED:
                    self.assertEqual(frame, b": ping\n\n")
        self.assertNotIn(loop, realtime._hubs)
        async with self.subscribe(self.progress) as stream:
            await next_frame(stream)
            read = asyncio.create_task(anext(stream))
            await asyncio.sleep(0)
            read.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await read
        self.assertNotIn(loop, realtime._hubs)

    async def test_shutdown_reconnect_and_no_raw_errors(self):
        async with self.subscribe(self.progress) as stream:
            first = await next_frame(stream)
            await realtime.shutdown()
            with self.assertRaises(StopAsyncIteration):
                await next_frame(stream)
        async with self.subscribe(self.progress) as stream:
            self.assertEqual(await next_frame(stream), first)
        with self.assertLogs(realtime.log, "WARNING") as logs:
            async with self.subscribe(AsyncMock(side_effect=ValueError("secret-token"))) as stream:
                self.assertEqual(await next_frame(stream), realtime.RETRY + b"\n")
        self.assertNotIn("secret-token", str(logs.output))
