"""Admin removal while dedicated cloud handsets have pending or running work."""
from datetime import timedelta
from queue import Queue
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.db import transaction
from django.test import TestCase, override_settings
from django.utils import timezone

from . import dispatch, jobs
from .imports import occupied
from .models import Job, PoolSlot
from .tests import fixtures, launch_data, send, synthetic_identity, url


@override_settings(CLOUD=True, LOCAL=False)
class LegacyStopTests(TestCase):
    def setUp(self):
        fixtures(self)
        self.enterContext(patch("portal.dispatch.invoke"))
        self.device = "dedicated-cloud-device"
        self.t.device, self.t.label = self.device, "Dedicated"
        self.t.signature = synthetic_identity().raw
        self.t.save()

    def launch(self, action, *, claim=True, **options):
        actor = self.admin if action == "link" else self.client
        body = launch_data(self.t, action, confirmed=True, **options)
        reply = send(actor, url(self.t, "launch"), body)
        self.assertEqual(reply.status_code, 200, reply.content)
        if not claim:
            return Job.objects.get(pk=reply.json()["job"])
        with transaction.atomic():
            row = dispatch.lock()
            row.execution = "cloud"
            row.save(update_fields=["execution"])
            job, = dispatch._claim("cloud", 1)
        self.assertEqual(str(job.pk), reply.json()["job"])
        self.runner = SimpleNamespace(tenant=job.tenant, stop=Event(), finish=Event(), ready=Event(),
                                      memory=Mock(), activities=None, new_identity=synthetic_identity())
        return job

    def remove(self, job, *, pending=True):
        self.t.refresh_from_db()
        body = dict(action="remove", revision=self.t.revision)
        reply = send(self.admin, url(self.t, "pool"), body)
        self.assertEqual(reply.status_code, 200, reply.content)
        self.assertTrue(reply.json()["ok"])
        self.assertEqual(reply.json().get("removing", False), pending)
        if pending:
            self.t.refresh_from_db()
            self.assertTrue(self.t.removing)
            self.assertEqual(self.t.device, self.device)
            current = Job.objects.get(pk=job.pk)
            self.assertTrue(current.active)
            self.assertEqual(current.stop, "stop")
            card = self.admin.get(url(self.t)).json()
            self.assertTrue(card["removing"])
            self.assertFalse(card["canOperate"] or card["canLink"])

    def assert_removed(self, job):
        self.t.refresh_from_db()
        self.assertTrue(self.t.handover.get("removed"))
        self.assertFalse(self.t.enabled)
        self.assertIsNone(self.t.signature)
        self.assertIsNone(self.t.enrollee_id)
        self.assertFalse(self.t.profile or self.t.preferences or self.t.activities or self.t.phone_state)
        self.assertIn(self.device, occupied())
        self.assertFalse(PoolSlot.objects.exists())
        current = Job.objects.get(pk=job.pk)
        self.assertFalse(current.active)
        self.assertFalse(current.options)
        self.assertEqual(current.result, "stopped")
        self.assertEqual(self.admin.get(url(self.t)).status_code, 404)
        self.assertEqual(self.client.get(url(self.t)).status_code, 404)

    def test_queued_run_is_removed_before_dispatch(self):
        job = self.launch("run", claim=False)
        self.assertTrue(self.admin.get(url(self.t)).json()["canRemoveTenant"])
        self.assertFalse(self.client.get(url(self.t)).json().get("canRemoveTenant"))
        body = dict(action="remove", revision=self.t.revision)
        self.assertEqual(send(self.client, url(self.t, "pool"), body).status_code, 403)
        self.assertEqual(send(self.admin, url(self.t, "pool"), dict(body, revision=0)).status_code, 409)
        self.assertTrue(Job.objects.get(pk=job.pk).active)
        self.remove(job, pending=False)
        self.assert_removed(job)
        with transaction.atomic():
            self.assertFalse(dispatch._claim("cloud", 1))

    def test_running_removal_supersedes_finish_and_ignores_stale_success(self):
        job = self.launch("run", count=3)
        self.assertTrue(dispatch.stop(job.pk, "finish"))
        self.remove(job)
        dispatch._commands({job.pk: (self.runner, None)}, job.execution)
        self.assertTrue(self.runner.stop.is_set())
        self.assertFalse(self.runner.finish.is_set())
        self.assertFalse(dispatch.stop(job.pk, "finish"))
        jobs.persist(job, self.runner, "end", dict(job.detail, result="success", done=1),
                     {"state": "stopped"}, {"stale": True})
        self.assert_removed(job)
        self.runner.memory.flush.assert_not_called()

    def test_paused_vmos_binding_revokes_prompts_and_does_not_commit_identity(self):
        self.t.provider, self.t.signature, self.t.enrollee = "vmos", None, self.owner
        self.t.handover = {"vmos": dict(assigned=self.device, order="synthetic", restored=True,
                                        expires=(timezone.now() + timedelta(hours=4)).isoformat())}
        self.t.save()
        job = self.launch("link", vmosTransfer=True)
        job.detail.update(phase="transfer", transferStep="input")
        job.options["transfer"] = {"token": "synthetic"}
        job.save(update_fields=["detail", "options"])
        self.remove(job)
        self.assertNotIn("transfer", Job.objects.get(pk=job.pk).options)
        # The worker may report success before it polls the stop command.
        jobs.persist(job, self.runner, "end", {"result": "success"}, {"state": "leased"}, {"stale": True})
        self.assert_removed(job)
        self.runner.memory.flush.assert_not_called()

    def test_login_interruption_finishes_removal_and_fences_late_progress_and_end(self):
        self.t.signature, self.t.enrollee = None, self.owner
        self.t.handover = {"cloud_key": "synthetic"}
        self.t.save()
        job = self.launch("link")
        job.detail["phase"] = "login"
        job.save(update_fields=["detail"])
        self.remove(job)
        with transaction.atomic():
            dispatch._interrupted(dispatch.lock())
        self.assert_removed(job)
        for kind in ("progress", "end"):
            jobs.persist(job, self.runner, kind, {"result": "success"}, {"state": "running"}, {"stale": True})
        self.assert_removed(job)
        self.runner.memory.flush.assert_not_called()

    def test_late_worker_fault_cannot_restore_removed_phone_state(self):
        job = self.launch("sync")
        self.remove(job)
        with transaction.atomic():
            dispatch._interrupted(dispatch.lock())
        self.assert_removed(job)
        self.runner.work = Mock(side_effect=RuntimeError("synthetic worker exit"))
        self.runner.updates = Queue()
        with (patch("portal.jobs.close_old_connections"), patch("django.db.connections.close_all"),
              patch("portal.jobs.logging.error")):
            jobs.execute(job, self.runner, job.detail)
        self.runner.work.assert_called_once()
        self.assert_removed(job)

    def test_worker_setup_failure_after_remove_still_finishes_removal(self):
        job = self.launch("sync")
        self.remove(job)
        with patch("portal.cloud_vision.prepare", side_effect=RuntimeError("synthetic setup failure")) as prepare:
            self.assertIsNone(dispatch._launch(job))
        prepare.assert_called_once()
        self.assert_removed(job)

    def test_stale_execution_cannot_finish_removal_on_behalf_of_live_worker(self):
        job = self.launch("sync")
        self.remove(job)
        stale = Job.objects.get(pk=job.pk)
        stale.execution = "prior-cloud"
        jobs.persist(stale, self.runner, "end", {"result": "success"}, {"state": "running"}, {"stale": True})
        self.t.refresh_from_db()
        self.assertTrue(self.t.removing)
        self.assertEqual(self.t.device, self.device)
        self.assertNotIn("stale", self.t.profile)
        self.assertTrue(Job.objects.filter(pk=job.pk, active=True, execution=job.execution).exists())
        jobs.persist(job, self.runner, "end", {"result": "stopped"}, {"state": "stopped"}, {})
        self.assert_removed(job)
