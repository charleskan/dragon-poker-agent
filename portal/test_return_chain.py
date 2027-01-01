from datetime import timedelta
from threading import Event
from time import monotonic
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4, uuid5

from django.db import transaction
from django.test import TransactionTestCase, override_settings

from . import dispatch, jobs, test_result_return
from .models import Job
from .tests import FAST
from .vmos_runtime import Rental


@override_settings(CLOUD=True, LOCAL=False, PASSWORD_HASHERS=FAST)
class ReturnChain(TransactionTestCase):
    setUp = test_result_return.ResultReturn.setUp
    launch = test_result_return.ResultReturn.launch
    failed_return = test_result_return.ResultReturn.failed_return

    def queue(self):
        prior = self.failed_return()
        job = jobs.start_test_operation(self.grant, "sync", uuid5(prior.pk, "return-results"),
                                        result_from=self.source.pk, return_after=prior.pk)
        self.grant.job_ids.append(str(job.pk))
        self.grant.save(update_fields=["job_ids"])
        return prior, job

    def test_worker_rechecks_closed_predecessor_before_allocating_original_slot(self):
        prior, job = self.queue()
        for obj, changes in (
            (job, dict(options={k: v for k, v in job.options.items() if k != "returnAfter"})),
            (job, dict(detail=dict(job.detail, returnAfter=str(uuid4())))),
            (job, dict(detail=dict(job.detail, returnClaim="unclaimed"))),
            (job, dict(options=dict(job.options, resultFrom=str(prior.pk)))),
            (self.grant, dict(job_ids=[str(self.source.pk), str(job.pk)])),
            (self.grant, dict(job_ids=[str(self.source.pk), str(uuid4()), str(prior.pk), str(job.pk)])),
            (self.slot, dict(updated=self.source.updated)),
            (self.slot, dict(updated=prior.updated + timedelta(seconds=1))),
            (prior, dict(actor=self.u)),
            (prior, dict(detail=dict(prior.detail, returnClaim="claimed"))),
        ):
            with (self.subTest(fields=changes.keys()), transaction.atomic(),
                  patch("portal.pool._idle_slot") as idle, patch("portal.pool._prepare_restore") as restore):
                type(obj).objects.filter(pk=obj.pk).update(**changes)
                self.assertEqual(dispatch._claim("worker", 1), [])
                self.assertFalse(Job.objects.get(pk=job.pk).active)
                idle.assert_not_called()
                restore.assert_not_called()
                transaction.set_rollback(True)
        with transaction.atomic(), patch("portal.worker_version.worker_version", return_value=prior.detail["worker_version"]):
            self.assertEqual(dispatch._claim("worker", 1), [])
        self.assertFalse(Job.objects.get(pk=job.pk).active)

    def test_active_return_preserves_source_version_and_one_claim_across_rentals(self):
        prior, job = self.queue()
        self.enterContext(self.settings(SECRET_KEY="independent-worker-key" * 3))
        with transaction.atomic():
            claimed, = dispatch._claim("worker", 1)
        self.assertEqual(claimed.pk, job.pk)
        self.assertEqual(claimed.options["slot"], str(self.slot.pk))
        self.assertFalse(any(claimed.options[k] for k in ("vmosTransfer", "vmosDownload", "rentVmos")))
        worker = SimpleNamespace(stop=Event(), action="sync", tenant=claimed.tenant)
        with patch("portal.dispatch.Thread"), patch("portal.jobs.Runner", return_value=worker), patch("portal.cloud_vision.prepare"):
            runner, _ = dispatch._launch(claimed, worker_until=monotonic()+300)
        self.assertEqual((runner.result_from, runner.return_after), (str(self.source.pk), str(prior.pk)))
        rental = Rental(claimed.tenant, runner, SimpleNamespace())
        self.assertIs(runner.result_claimed, False)
        self.assertTrue(rental.return_allowed(60))
        with patch("portal.worker_version.worker_version", return_value=prior.detail["worker_version"]):
            self.assertFalse(rental.return_allowed(20, claim=True))
        with patch.object(runner, "return_after", None):
            self.assertFalse(rental.return_allowed(20, claim=True))
        self.assertNotIn("resultClaimed", Job.objects.get(pk=job.pk).options)
        self.assertTrue(rental.return_allowed(20, claim=True))
        self.assertTrue(rental.return_allowed(20))
        self.assertFalse(rental.return_allowed(20, claim=True))
        self.assertFalse(Rental(claimed.tenant, runner, SimpleNamespace()).return_allowed(20))
        self.assertIs(runner.result_claimed, True)
        self.assertIs(Job.objects.get(pk=job.pk).options["resultClaimed"], True)
        runner.pool_closed, runner.return_state = True, "returned"
        jobs.persist_pool(claimed, runner, "end", dict(phase="off", result="success", done=0), {"state": "leased"}, {})
        job.refresh_from_db()
        self.slot.refresh_from_db()
        self.assertEqual((job.result, job.detail["returnClaim"], job.detail["returnAfter"]),
                         ("success", "claimed", str(prior.pk)))
        self.assertEqual((self.slot.state, self.slot.tenant_id, self.slot.job_id), ("idle", self.t.pk, None))
