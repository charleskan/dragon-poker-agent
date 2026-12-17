"""VMOS preview wiring with synthetic roles, no provider, ADB or frame capture."""
from datetime import timedelta
from threading import Event
from time import monotonic
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from django.contrib.auth.models import User
from django.db import connection
from django.test import SimpleTestCase, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from drapo.device import PACKAGE
from drapo.quests import CATALOGUE
from drapo.registration import Unrecognized
from . import dispatch
from .live_preview import scope_for
from .models import Job, LivePreview, Tenant
from .tests import synthetic_identity
from .vmos_route import V08Identity
from .vmos_runtime import VMOS


@override_settings(CLOUD=True, LOCAL=False, COMPONENT="worker")
class LiveSession(SimpleTestCase):
    def setUp(self):
        lease = dict(assigned="phone-a", order="dp" + uuid4().hex, restored=True, verified=True,
                     transfer_sent=True, transfer_confirmed=True,
                     expires=(timezone.now() + timedelta(hours=1)).isoformat())
        pool = dict(bound=True, saved=True, automatic=True, owner=7, grant="test", shared=True, paused=False)
        self.t = Tenant(provider="vmos", owner_id=7, device=lease["assigned"], signature=synthetic_identity().raw,
                        handover={"pool": pool, "vmos": lease})
        self.runner = SimpleNamespace(tenant=self.t, action="run", actor_id=7, execution="worker", job_id=uuid4(),
                                      update=Mock(), set_device=Mock(), leg_count=1)
        self.phone = Mock(spec=["foreground", "observe", "act"])
        self.phone.foreground.return_value = PACKAGE
        self.rental = SimpleNamespace(t=self.t, lease=lease, update=Mock())
        self.args = SimpleNamespace(identity=V08Identity(self.t.signature), vmos_until=monotonic() + 3600,
                                    runs=1, quest_entry=CATALOGUE["grass"], calibrated=Mock(), jev_enabled=False,
                                    execute=True)
        self.feed = self.enterContext(patch("portal.live_feed.Feed"))
        self.enterContext(patch("portal.vmos_update.check_prompt"))

    def session(self, inspect=None):
        return VMOS(self.t, self.runner).session(self.phone, self.rental, self.args, inspect, Event())

    def on_route(self, phone, args, stop):
        scope = scope_for(self.t, self.runner.job_id, self.runner.execution, self.runner.actor_id)
        self.feed.assert_called_with(self.runner.job_id, scope)
        self.assertIs(self.runner.live_feed, self.feed.return_value)
        self.assertIs(args.live_frame, self.runner.live_feed)
        args.live_frame("synthetic", monotonic(), "battle")
        return 1

    def test_jev_and_stream_attach_same_hook_but_new_phone_changes_scope(self):
        with patch("portal.vmos_jev.run", side_effect=self.on_route) as jev, \
                patch("portal.vmos_runtime.run_live", side_effect=self.on_route) as stream:
            for engine, selected in ((jev, True), (stream, False)):
                self.args.jev_enabled = selected
                self.assertEqual(self.session(), 1)
                engine.assert_called_once()
                self.feed.return_value.assert_called_once()
                self.feed.return_value.close.assert_called_once()
                self.assertIsNone(self.runner.live_feed)
                self.assertIsNone(self.args.live_frame)
                self.feed.return_value.reset_mock()
                self.t.device = self.rental.lease["assigned"] = "phone-b"
        first, second = self.feed.call_args_list
        self.assertNotEqual(first.args[1], second.args[1])
        self.phone.observe.assert_not_called()

    def test_engine_failure_closes_and_detaches(self):
        with patch("portal.vmos_runtime.run_live", side_effect=Unrecognized("stop")), \
                self.assertRaises(Unrecognized):
            self.session()
        self.feed.return_value.close.assert_called_once()
        self.assertIsNone(self.runner.live_feed)
        self.assertIsNone(self.args.live_frame)

    def test_link_and_inspection_never_open_a_feed(self):
        for action in ("link", "sync", "events"):
            self.runner.action = action
            self.assertEqual(self.session(AsyncMock(return_value=1)), 1)
            self.assertIsNone(getattr(self.args, "live_frame", None))
        self.feed.assert_not_called()

    def test_run_failed_to_verify_restored_role_cannot_open_preview(self):
        self.runner.vmos_transfer = self.rental.just_restored = True
        self.rental.lease["verified"] = False
        with patch("portal.vmos_visit.VmosVisit.bind", side_effect=Unrecognized("wrong role")), \
                self.assertRaisesRegex(Unrecognized, "wrong role"):
            self.session()
        self.feed.assert_not_called()


@override_settings(CLOUD=True, LOCAL=False, COMPONENT="worker")
class PreviewDispatch(TestCase):
    def test_commands_forward_only_current_execution_viewer_request(self):
        user = User.objects.create_user("player")
        t = Tenant.objects.create(provider="vmos", owner=user, name="game")
        job = Job.objects.create(tenant=t, actor=user, action="run", execution="worker", result="running",
                                 detail=dict(id="grass", count=1, sp="off", phase="battle"),
                                 options=dict(resources=False, restart=False))
        with patch("portal.dispatch.Thread"), patch("portal.cloud_vision.prepare"), \
                patch("portal.jobs.validate_choice"), patch("portal.jobs.Runner", return_value=SimpleNamespace()):
            runner, thread = dispatch._launch(job)
        self.assertEqual(runner.actor_id, user.pk)
        viewer = LivePreview.objects.create(job=job, scope="a" * 64, until=timezone.now() + timedelta(seconds=8))
        runner.live_feed = feed = Mock()
        active = {job.pk: (runner, thread)}
        # An upgraded worker must still process commands before web migrations.
        with CaptureQueriesContext(connection) as queries:
            dispatch._commands(active, "worker", previews=False)
        self.assertFalse(any("portal_livepreview" in q["sql"] for q in queries))
        dispatch._commands(active, "old-worker")
        feed.watch.assert_not_called()
        dispatch._commands(active, "worker")
        feed.watch.assert_called_once_with(viewer.scope, viewer.until)
        viewer.until = timezone.now() - timedelta(seconds=1)
        viewer.save(update_fields=["until"])
        dispatch._commands(active, "worker")
        self.assertFalse(LivePreview.objects.filter(job=job).exists())
        dispatch._commands(active, "worker")
        feed.watch.assert_called_with(None, None)
