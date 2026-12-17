"""Offline worker failures while editing an already saved transfer code."""
from threading import Event
from unittest.mock import patch

from django.test import TestCase

from . import pool_secret, vmos_delivery
from .models import Job, PoolCredential, Tenant


class SaveCredentialsErrors(TestCase):
    def failed_edit(self, error, *, cancelled=False):
        original = dict(saved=True, bound=True, grant="previous")
        tenant = Tenant(provider="vmos", handover={"pool": original.copy()})
        job = Job(tenant=tenant, action="credentials", execution="worker", result="running",
                  options={"transfer": {"cipher": "pending"}})
        stop = Event()

        def receive(until, pause, ready):
            ready()
            if cancelled:
                stop.set()
            raise error

        with (patch.object(Job.objects, "filter") as jobs,
              patch.object(PoolCredential, "objects") as credentials,
              patch.object(vmos_delivery.Delivery, "receive", side_effect=receive) as delivery,
              patch("django.db.connections.close_all")):
            pool_secret.save_credentials(job, stop)

        delivery.assert_called_once()
        jobs.assert_called_once_with(pk=job.pk, active=True, execution=job.execution)
        final = jobs.return_value.update.call_args.kwargs
        self.assertFalse(final["active"])
        self.assertEqual(final["result"], "stopped" if cancelled else "incomplete")
        self.assertEqual(final["options"], {})
        self.assertEqual(credentials.mock_calls, [])
        self.assertEqual(tenant.pool, original)
        self.assertNotIn("pending", str(final["detail"]))
        return final["detail"]["message"]

    def test_closed_delivery_reports_no_submission(self):
        message = self.failed_edit(vmos_delivery.Unrecognized(vmos_delivery.CLOSED))
        self.assertIn("未收到", message)

    def test_delivery_timeout_is_not_reported_as_an_expired_code(self):
        message = self.failed_edit(vmos_delivery.Unrecognized("引繼輸入已逾時，請重新開啟引繼。"))
        self.assertIn("未收到", message)
        self.assertNotIn("過期", message)

    def test_invalid_payload_reports_format_problem(self):
        message = self.failed_edit(vmos_delivery.Unrecognized(vmos_delivery.INVALID))
        self.assertIn("格式", message)

    def test_unexpected_failure_hides_exception_and_does_not_claim_expiry(self):
        message = self.failed_edit(RuntimeError("private diagnostic"))
        self.assertIn("未能保存", message)
        self.assertNotIn("private diagnostic", message)
        self.assertNotIn("RuntimeError", message)
        self.assertNotIn("過期", message)

    def test_stop_during_delivery_marks_job_stopped(self):
        self.failed_edit(vmos_delivery.Unrecognized(vmos_delivery.CLOSED), cancelled=True)
