"""Offline admin API tests for queuing one master update at a time."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

from django.contrib.auth.models import User
from django.db import connection, connections
from django.test import Client, TestCase, TransactionTestCase, override_settings, skipUnlessDBFeature

from . import dispatch
from .http import Problem
from .models import Audit, Dispatch, Job, MasterImage, PoolSlot
from .tests import fixtures, send

POOL = "/api/admin/pool"
MASTER = POOL + "/master"
UPDATE = dict(action="update", revision=0, confirmed=True)
KEYS = {"generation", "state", "step", "revision", "updated", "message"}


@override_settings(CLOUD=True, LOCAL=False)
class MasterApi(TestCase):
    def setUp(self):
        fixtures(self)
        self.invoke = self.enterContext(patch.object(dispatch, "invoke"))
        self.enterContext(patch("requests.Session.request", side_effect=AssertionError("unexpected HTTP")))

    def test_empty_status_is_read_only_and_update_queues_once(self):
        with patch.object(dispatch, "check_heartbeat", wraps=dispatch.check_heartbeat) as check:
            initial = self.admin.get(POOL).json()["master"]
            check.assert_called_once_with()
        self.assertEqual(set(initial), KEYS)
        self.assertEqual((initial["generation"], initial["state"], initial["revision"], initial["updated"]),
                         (0, "idle", 0, None))
        self.assertFalse(MasterImage.objects.exists())
        response = send(self.admin, MASTER, UPDATE)
        self.assertEqual(response.status_code, 200, response.content)
        row = MasterImage.objects.get(pk=1)
        self.assertEqual((row.actor, row.revision, row.state, row.step, row.execution),
                         (self.owner, 1, "queued", "drain", ""))
        self.assertEqual(set(response.json()), {"master"})
        self.assertEqual(response.json()["master"], self.admin.get(POOL).json()["master"])
        self.assertEqual(response.json()["master"]["updated"], row.updated.isoformat())
        self.assertEqual(send(self.admin, MASTER, UPDATE).status_code, 409)
        self.invoke.assert_called_once_with()
        self.assertEqual(Audit.objects.get().who, self.owner.username)
        self.assertFalse(Job.objects.exists() or PoolSlot.objects.exists())

    def test_only_authenticated_cloud_admin_can_read_or_schedule(self):
        for client, status in ((Client(), 401), (self.client, 403)):
            self.assertEqual(client.get(POOL).status_code, status)
            self.assertEqual(send(client, MASTER, UPDATE).status_code, status)
        with override_settings(CLOUD=False, LOCAL=True):
            self.assertEqual(self.admin.get(POOL).status_code, 403)
            self.assertEqual(send(self.admin, MASTER, UPDATE).status_code, 403)
        self.assertEqual(self.admin.get(MASTER).status_code, 405)
        self.assertFalse(MasterImage.objects.exists())
        self.invoke.assert_not_called()

    def test_admin_revoked_while_waiting_for_dispatch_is_rechecked(self):
        acquire = dispatch.lock

        def revoke():
            row = acquire()
            User.objects.filter(pk=self.owner.pk).update(is_superuser=False)
            return row

        with patch.object(dispatch, "lock", side_effect=revoke):
            self.assertEqual(send(self.admin, MASTER, UPDATE).status_code, 403)
        self.assertFalse(MasterImage.objects.exists() or Audit.objects.exists())
        self.invoke.assert_not_called()

    def test_rejects_malformed_unconfirmed_or_provider_specific_arguments(self):
        missing = [{k: v for k, v in UPDATE.items() if k != field} for field in UPDATE]
        for data in (*missing, dict(UPDATE, action="delete"), dict(UPDATE, action=[]),
                     dict(UPDATE, revision=False), dict(UPDATE, revision="0"),
                     dict(UPDATE, confirmed=1), dict(UPDATE, confirmed=False),
                     dict(UPDATE, padCode="private-input"), dict(UPDATE, backupId="private-input")):
            with self.subTest(data=data):
                response = send(self.admin, MASTER, data)
                self.assertEqual(response.status_code, 400)
                self.assertNotIn(b"private-input", response.content)
        self.assertFalse(MasterImage.objects.exists() or Audit.objects.exists())
        self.invoke.assert_not_called()

    def test_overview_whitelists_only_public_progress_and_messages(self):
        image = MasterImage.objects.create(state="running", step="backup", actor=self.owner, revision=9,
                                           execution="private-execution", current=dict(generation=4, id="private-id"),
                                           pending=dict(name="private-name"), previous=dict(order="private-order"))
        Dispatch.objects.create(pk=1, execution=image.execution)
        for state, step in (("running", "backup"), ("failed", "interrupted"), ("review", "submitting"),
                            ("cleanup_pending", "cleanup"), ("ready", "done")):
            MasterImage.objects.update(state=state, step=step)
            status = self.admin.get(POOL).json()["master"]
            self.assertEqual(set(status), KEYS)
            self.assertEqual((status["generation"], status["state"], status["step"], status["revision"]),
                             (4, state, step, 9))
            self.assertTrue(status["message"])
            self.assertNotIn("private", str(status))
            self.assertNotIn(self.owner.username, str(status))
        MasterImage.objects.update(state="private-error", step="private-note", current={"generation": "private-id"})
        response = self.admin.get(POOL)
        self.assertNotIn(b"private", response.content)
        self.assertEqual(response.json()["master"]["generation"], 0)

    def test_stale_revision_or_incompatible_action_preserves_pending_record(self):
        row = MasterImage.objects.create(revision=2, pending={"batch": "private-batch"})
        for state in ("idle", "queued", "running", "ready", "failed", "review", "cleanup_pending"):
            MasterImage.objects.update(state=state)
            for action in ("update", "resume"):
                if (action == "update" and state in ("idle", "ready", "failed") or
                        action == "resume" and state in ("review", "cleanup_pending")):
                    continue
                with self.subTest(action=action, state=state):
                    self.assertEqual(send(self.admin, MASTER, dict(UPDATE, action=action, revision=2)).status_code, 409)
        MasterImage.objects.update(state="ready")
        self.assertEqual(send(self.admin, MASTER, UPDATE).status_code, 409)
        row.refresh_from_db()
        self.assertEqual((row.revision, row.pending), (2, {"batch": "private-batch"}))
        self.assertFalse(Audit.objects.exists())
        self.invoke.assert_not_called()

    def test_resume_preserves_provider_work_and_update_clears_only_pending(self):
        row = MasterImage.objects.create(current=dict(generation=3, id="private-current"))
        for state, action, pending, previous in (
                ("review", "resume", {"batch": "private-batch"}, {}),
                ("cleanup_pending", "resume", {}, {"id": "private-old"}),
                ("failed", "update", {"message": "private-error"}, {}),
                ("ready", "update", {}, {})):
            with self.subTest(state=state):
                row.state, row.execution, row.pending, row.previous = state, "private-worker", pending, previous
                row.save()
                before = row.revision
                response = send(self.admin, MASTER, dict(UPDATE, action=action, revision=before))
                self.assertEqual(response.status_code, 200, response.content)
                self.assertNotIn(b"private", response.content)
                row.refresh_from_db()
                self.assertEqual((row.revision, row.state, row.step, row.execution), (before + 1, "queued", "drain", ""))
                self.assertEqual(row.current, dict(generation=3, id="private-current"))
                self.assertEqual(row.previous, previous)
                self.assertEqual(row.pending, pending if action == "resume" else {})
        self.assertEqual(Audit.objects.count(), 4)
        for audit in Audit.objects.all():
            self.assertNotIn("private", audit.event + audit.note)

    def test_lost_batch_requires_manual_abandon_without_remote_work_or_pin_change(self):
        current = {"generation": 5, "template": "original"}
        row = MasterImage.objects.create(current=current, state="review", step="missing_batch",
                                         pending={"name": "private-name"})
        command = dict(UPDATE, action="abandon")
        self.assertEqual(send(self.client, MASTER, command).status_code, 403)
        self.assertEqual(send(self.admin, MASTER, dict(UPDATE, action="resume")).status_code, 409)
        self.assertEqual(send(self.admin, MASTER, dict(command, confirmed=False)).status_code, 400)
        self.assertEqual(send(self.admin, MASTER, command).status_code, 200)
        self.assertEqual(send(self.admin, MASTER, command).status_code, 409)
        row.refresh_from_db()
        self.assertEqual((row.current, row.state, row.pending), (current, "ready", {}))
        self.invoke.assert_not_called()

    def test_resume_needs_prior_work(self):
        row = MasterImage.objects.create()
        for state in ("review", "cleanup_pending"):
            MasterImage.objects.filter(pk=row.pk).update(state=state)
            self.assertEqual(send(self.admin, MASTER, dict(UPDATE, action="resume")).status_code, 409)
        self.invoke.assert_not_called()


@override_settings(CLOUD=True, LOCAL=False)
class MasterAdmission(TransactionTestCase):
    def setUp(self):
        fixtures(self)
        self.wake = self.enterContext(patch.object(dispatch, "wake"))

    def test_wake_failure_occurs_after_commit_and_does_not_replay(self):
        def unavailable():
            self.assertFalse(connection.in_atomic_block)
            self.assertEqual(MasterImage.objects.get().state, "queued")
            self.assertEqual(Audit.objects.count(), 1)
            raise Problem("工作未能啟動。", 503)

        self.wake.side_effect = unavailable
        self.assertEqual(send(self.admin, MASTER, UPDATE).status_code, 503)
        self.assertEqual(send(self.admin, MASTER, UPDATE).status_code, 409)
        self.wake.assert_called_once_with()

    @skipUnlessDBFeature("has_select_for_update")
    def test_concurrent_first_updates_have_one_winner(self):
        other = Client()
        other.force_login(self.owner)
        start = Barrier(2, timeout=5)

        def schedule(client):
            try:
                start.wait()
                return send(client, MASTER, UPDATE).status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as executor:
            statuses = list(executor.map(schedule, (self.admin, other)))
        self.assertEqual(sorted(statuses), [200, 409])
        self.assertEqual(MasterImage.objects.get().revision, 1)
        self.assertEqual(Audit.objects.count(), 1)
        self.wake.assert_called_once_with()
