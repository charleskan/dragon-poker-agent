"""Offline checks for exclusive VMOS maintenance in the shared dispatcher."""
from datetime import timedelta
import os
from uuid import uuid4
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.db import transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

import portal
from . import dispatch
from .http import Problem
from .models import Dispatch, Job, MasterImage, PoolCredential
from .tests import fixtures, send


class InlineThread:
    def __init__(self, *, target, args, name):
        self.target, self.args = target, args

    def start(self):
        self.target(*self.args)

    def is_alive(self):
        return False

    def join(self):
        pass


@override_settings(CLOUD=True, LOCAL=False)
class MasterDispatch(TestCase):
    def setUp(self):
        fixtures(self)
        self.row = Dispatch.objects.create(pk=1)
        self.image = MasterImage.objects.create(actor=self.owner, state="queued", step="drain")
        self.invoke = self.enterContext(patch("portal.dispatch.invoke"))
        self.master = SimpleNamespace(run=Mock(), interrupted=Mock(side_effect=self.interrupted))
        self.enterContext(patch.object(portal, "master", self.master, create=True))
        self.enterContext(patch("portal.dispatch.close_old_connections"))
        self.enterContext(patch("django.db.connections.close_all"))
        self.enterContext(patch("requests.Session.request", side_effect=AssertionError("unexpected HTTP")))

    def interrupted(self, execution):
        if execution == "starting":
            MasterImage.objects.filter(state="queued", execution="").update(state="failed")
        MasterImage.objects.filter(state="running", execution=execution).update(state="review")

    def serve(self, *, thread=InlineThread, tick=None):
        shutdown = Event()
        calls = []

        def wait(_):
            calls.append(True)
            self.assertLess(len(calls), 12, "dispatcher failed to retire")
            if tick:
                tick(len(calls), shutdown)

        with patch.object(shutdown, "wait", side_effect=wait), patch("portal.dispatch.Thread", thread):
            dispatch.serve("worker", shutdown, pause=0)
        self.row.refresh_from_db()
        self.image.refresh_from_db()
        self.assertEqual(self.row.execution, "")

    def test_master_alone_wakes_once_and_runs_without_tenant(self):
        dispatch.check_heartbeat()
        dispatch.wake()
        self.invoke.assert_called_once_with()
        observed = []

        def publish(execution, stop):
            self.image.refresh_from_db()
            observed.append((self.image.state, self.image.step, self.image.execution, self.image.revision))
            MasterImage.objects.filter(execution=execution).update(state="ready")

        self.master.run.side_effect = publish
        self.serve()
        self.assertEqual(observed, [("running", "verify", "worker", 1)])
        self.assertFalse(self.master.run.call_args.args[1].is_set())
        self.master.interrupted.assert_not_called()
        self.assertEqual(self.image.state, "ready")
        self.assertFalse(Job.objects.exists())

    def test_drain_blocks_devices_but_allows_saves_and_waits_for_catalogue(self):
        dispatch.wake()
        self.t.device = self.t.label = "old-phone"
        self.t.save()
        old = Job.objects.create(tenant=self.other, actor=self.owner, action="sync",
                                 result="running", execution="worker")
        waiting = Job.objects.create(tenant=self.t, actor=self.owner, action="refresh",
                                     options={"revision": self.t.revision})
        with patch.dict(os.environ, DRAPO_TRANSFER_LOOKUP_KEY="ab" * 32):
            reply = send(self.client, "/api/my-games", dict(
                alias="third", nonce=str(uuid4()), code="test-code", password="test-password", confirmed=True))
        self.assertEqual(reply.status_code, 200, reply.content)
        self.assertTrue(reply.json()["saved"])
        self.assertTrue(PoolCredential.objects.filter(tenant=reply.json()["id"]).exists())
        self.assertFalse(Job.objects.filter(action="credentials").exists())
        Dispatch.objects.update(vmos_pending=True, vmos_inventory={"offer": {"template": "old"}},
                                vmos_at=timezone.now())
        with self.assertRaises(Problem):
            dispatch.vmos_catalogue()
        with transaction.atomic():
            row = dispatch.lock()
            self.assertEqual(dispatch._master_tick(row, None, draining=True), (True, False))
        # Late responses no longer own the pending flag.
        self.assertFalse(Dispatch.objects.filter(vmos_pending=True).update(vmos_inventory={"stale": True}))

        def tick(index, shutdown):
            if index == 1:
                self.master.run.assert_not_called()
                self.assertTrue(Job.objects.filter(pk=waiting.pk, execution="").exists())
                Job.objects.filter(pk=old.pk).update(active=False)
            if index == 2:
                self.assertTrue(Job.objects.filter(pk=waiting.pk, execution="").exists())

        def complete(job):
            Job.objects.filter(pk=job.pk).update(active=False)

        self.master.run.side_effect = lambda *_: MasterImage.objects.update(state="ready")
        with patch.object(dispatch, "_launch", side_effect=complete) as launch:
            self.serve(tick=tick)
        self.assertEqual([c.args[0].pk for c in launch.call_args_list], [waiting.pk])
        self.master.run.assert_called_once()
        self.assertIsNone(self.row.vmos_inventory)
        self.assertIsNone(self.row.vmos_at)

    def test_failed_start_and_dead_thread_never_replay_claim(self):
        for fault in ("start", "crash", "return"):
            with self.subTest(fault=fault):
                MasterImage.objects.update(state="queued", step="drain", execution="")
                dispatch.wake()
                self.master.run.reset_mock()
                self.master.interrupted.reset_mock()
                self.master.run.side_effect = RuntimeError() if fault == "crash" else None
                thread = InlineThread
                if fault == "start":
                    thread = Mock()
                    thread.return_value.start.side_effect = RuntimeError()
                self.serve(thread=thread)
                self.assertEqual(self.master.run.call_count, int(fault != "start"))
                self.master.interrupted.assert_called_once_with("worker")
                self.assertEqual(self.image.state, "review")
                dispatch.check_heartbeat()
                self.row.refresh_from_db()
                self.assertEqual(self.row.execution, "")

    def test_shutdown_stops_and_joins_before_releasing_dispatcher(self):
        dispatch.wake()
        stopped = []

        class RunningThread(InlineThread):
            def start(self):
                pass

            def is_alive(self):
                return True

            def join(self):
                stopped.append((self.args[1].is_set(), Dispatch.objects.get().execution))

        self.serve(thread=RunningThread, tick=lambda _, shutdown: shutdown.set())
        self.assertEqual(stopped, [(True, "worker")])
        self.master.interrupted.assert_called_once_with("worker")
        self.assertEqual(self.image.state, "review")

    def test_lost_or_already_retired_worker_cannot_reclaim_running_update(self):
        for execution in ("old", ""):
            with self.subTest(execution=execution):
                Dispatch.objects.update(execution=execution, updated=timezone.now()-timedelta(minutes=4))
                MasterImage.objects.update(state="running", execution="old", step="backup")
                self.master.interrupted.reset_mock()
                dispatch.check_heartbeat()
                self.master.interrupted.assert_called_once_with("old")
                self.assertEqual(MasterImage.objects.get().state, "review")
                self.invoke.assert_not_called()

    def test_failed_invocation_does_not_resubmit(self):
        self.invoke.side_effect = TimeoutError()
        with self.assertRaises(Problem):
            dispatch.wake()
        dispatch.check_heartbeat()
        self.invoke.assert_called_once_with()
        self.master.interrupted.assert_called_once_with("starting")

    def test_retiring_worker_leaves_unclaimed_update_for_next_execution(self):
        Dispatch.objects.update(execution="retiring")
        with transaction.atomic():
            dispatch._interrupted(dispatch.lock())
        self.image.refresh_from_db()
        self.assertEqual((self.image.state, self.image.execution), ("queued", ""))
        dispatch.check_heartbeat()
        self.invoke.assert_called_once_with()
        self.master.run.side_effect = lambda *_: MasterImage.objects.update(state="ready")
        self.serve()
        self.master.run.assert_called_once()
        self.assertEqual(self.image.state, "ready")

    def test_revoked_admin_never_starts_update(self):
        self.owner.is_active = False
        self.owner.save(update_fields=["is_active"])
        dispatch.wake()
        self.serve()
        self.master.run.assert_not_called()
        self.master.interrupted.assert_called_once_with("worker")


@override_settings(CLOUD=True, LOCAL=False)
class MasterHeartbeat(TransactionTestCase):
    def test_real_update_thread_does_not_block_dispatcher_heartbeat(self):
        fixtures(self)
        Dispatch.objects.create(pk=1, execution="starting")
        MasterImage.objects.create(actor=self.owner, state="queued", step="drain")
        entered, release, done, shutdown = Event(), Event(), Event(), Event()
        old = timezone.now() - timedelta(seconds=20)
        ticks = 0

        def run(execution, stop):
            entered.set()
            if release.wait(5) and not stop.is_set():
                MasterImage.objects.filter(execution=execution, state="running").update(state="ready")
                done.set()

        def tick(_):
            nonlocal ticks
            ticks += 1
            self.assertLess(ticks, 100)
            if ticks == 1:
                self.assertTrue(entered.wait(3))
                Dispatch.objects.update(updated=old)
            elif ticks == 2:
                self.assertGreater(Dispatch.objects.get().updated, old)
                release.set()
                self.assertTrue(done.wait(3))
            else:
                Event().wait(.01)

        master = SimpleNamespace(run=Mock(side_effect=run), interrupted=Mock())
        with patch.object(portal, "master", master, create=True), patch.object(shutdown, "wait", side_effect=tick):
            dispatch.serve("heartbeat", shutdown, pause=.02)
        master.run.assert_called_once()
        self.assertFalse(master.run.call_args.args[1].is_set())
        master.interrupted.assert_not_called()
        self.assertEqual(MasterImage.objects.get().state, "ready")
        self.assertEqual(Dispatch.objects.get().execution, "")
