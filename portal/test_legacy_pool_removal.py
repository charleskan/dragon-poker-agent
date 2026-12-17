"""Cloud administrators removing assigned VMOS roles after pool migration."""
from datetime import timedelta
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.test import TestCase, override_settings
from django.utils import timezone

from . import jobs
from .imports import occupied
from .models import Audit, Job, Membership, PoolCredential, PoolSlot
from .pool_api import new_pool
from .tests import fixtures, send, synthetic_identity, url


@override_settings(CLOUD=True, LOCAL=False)
class LegacyPoolRemoval(TestCase):
    def setUp(self):
        fixtures(self)
        self.enterContext(patch("portal.dispatch.invoke", side_effect=AssertionError("unexpected worker")))
        self.enterContext(patch("requests.Session.request", side_effect=AssertionError("unexpected HTTP")))
        # The original tenant has no personal owner. A member opted into automation.
        self.t.provider, self.t.enrollee = "vmos", self.u
        self.t.signature = synthetic_identity().raw
        self.t.handover = {
            "pool": dict(new_pool(self.u), membership=self.grant.pk, saved=True),
            "previous": {"device": "dedicated", "provider": "vmos", "label": "Dedicated"},
        }
        self.t.save()
        PoolCredential.objects.create(tenant=self.t, account_tag="a" * 64, lookup_tag="b" * 64, sealed=b"fixture")
        Membership.objects.create(tenant=self.other, user=self.u, operate=False)

    def remove(self, client, **changes):
        body = dict(action="remove", revision=self.t.revision)
        return send(client, url(self.t, "pool"), {**body, **changes})

    def assert_removed(self):
        self.t.refresh_from_db()
        self.assertTrue(self.t.handover.get("removed"))
        self.assertFalse(self.t.enabled or self.t.pool or self.t.device or self.t.enrollee_id or self.t.signature)
        self.assertFalse(self.t.members.exists())
        self.assertTrue(self.other.members.filter(user=self.u, operate=False).exists())
        self.assertFalse(PoolCredential.objects.filter(tenant=self.t).exists())
        self.assertFalse(PoolSlot.objects.filter(tenant=self.t).exists())
        self.assertEqual(Audit.objects.filter(tenant=self.t).first().who, self.owner.username)
        self.assertEqual(self.admin.get(url(self.t)).status_code, 404)
        self.assertEqual(self.client.get(url(self.t)).status_code, 404)
        self.assertIn("dedicated", occupied())
        self.assertFalse(PoolSlot.objects.filter(device="dedicated", state="idle").exists())

    def shared_slot(self, verified=True):
        slot = PoolSlot.objects.create(pk=uuid4(), sponsor=self.u, tenant=self.t, state="idle",
                                       days=1, sku=1, price=100, template="fixture", device="shared",
                                       expires=timezone.now() + timedelta(hours=12))
        self.t.device, self.t.label = slot.device, "Shared V08"
        self.t.handover["retired"] = [self.t.handover.pop("previous")["device"]]
        self.t.handover["vmos"] = dict(verified=verified, order="dp" + slot.pk.hex, assigned=slot.device)
        self.t.pool["bound"] = True
        self.t.save()
        return slot

    def test_only_admin_can_remove_an_assigned_pool_with_current_revision(self):
        card = self.client.get(url(self.t)).json()
        self.assertTrue(card["poolOwner"])
        self.assertFalse(card.get("canRemoveTenant"))
        self.assertTrue(self.admin.get(url(self.t)).json()["canRemoveTenant"])
        self.assertEqual(self.remove(self.client).status_code, 403)
        self.assertEqual(self.remove(self.admin, revision=self.t.revision - 1).status_code, 409)
        self.assertTrue(PoolCredential.objects.filter(tenant=self.t).exists())
        self.assertTrue(self.t.members.filter(pk=self.grant.pk).exists())
        response = self.remove(self.admin)
        self.assertEqual(response.status_code, 200, response.content)
        self.assert_removed()

    def test_disabled_assigned_pool_can_be_removed_without_reenabling(self):
        self.t.enabled = False
        self.t.save(update_fields=["enabled"])
        self.assertTrue(self.admin.get(url(self.t)).json()["canRemoveTenant"])
        response = self.remove(self.admin)
        self.assertEqual(response.status_code, 200, response.content)
        self.assert_removed()

    def test_admin_cannot_remove_a_members_personal_pool(self):
        self.t.owner = self.u
        self.t.handover = {"pool": dict(new_pool(self.u), saved=True)}
        self.t.save()
        self.assertFalse(self.admin.get(url(self.t)).json().get("canRemoveTenant"))
        self.assertEqual(self.remove(self.admin).status_code, 403)
        self.t.refresh_from_db()
        self.assertTrue(self.t.enabled and self.t.pool["saved"])
        self.assertTrue(PoolCredential.objects.filter(tenant=self.t).exists())

    def test_unverified_shared_device_stays_quarantined(self):
        slot = self.shared_slot(verified=False)
        response = self.remove(self.admin)
        self.assertEqual(response.status_code, 200, response.content)
        self.assert_removed()
        slot.refresh_from_db()
        self.assertEqual(slot.state, "quarantined")

    def test_verified_shared_device_returns_to_idle(self):
        slot = self.shared_slot()
        response = self.remove(self.admin)
        self.assertEqual(response.status_code, 200, response.content)
        self.assert_removed()
        slot.refresh_from_db()
        self.assertEqual((slot.state, slot.device, slot.job_id), ("idle", "shared", None))

    def test_removal_during_assigned_credential_save_finishes_on_worker_exit(self):
        from .pool_secret import save_credentials
        from .vmos_delivery import Delivery

        job = Job.objects.create(tenant=self.t, actor=self.u, action="credentials",
                                 execution="worker", result="running",
                                 options=dict(pool=self.t.pool["grant"], revision=self.t.revision))
        response = self.remove(self.admin)
        self.assertTrue(response.json()["removing"])
        with (patch.object(Delivery, "receive", side_effect=RuntimeError("revoked")),
              patch("django.db.connections.close_all")):
            save_credentials(job, Event())
        self.assert_removed()
        job.refresh_from_db()
        self.assertEqual(job.result, "stopped")

    def test_running_assigned_task_stops_before_releasing_verified_device(self):
        slot = self.shared_slot()
        job = Job.objects.create(tenant=self.t, actor=self.u, action="sync", execution="worker", result="running",
                                 detail=dict(started=timezone.now().isoformat(), count=1),
                                 options=dict(pool=self.t.pool["grant"], revision=self.t.revision, slot=str(slot.pk)))
        slot.state, slot.job = "busy", job
        slot.save()
        response = self.remove(self.admin)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["removing"])
        job.refresh_from_db()
        slot.refresh_from_db()
        self.assertTrue(job.active)
        self.assertEqual(job.stop, "stop")
        self.assertEqual((slot.state, slot.job_id, slot.tenant_id), ("busy", job.pk, self.t.pk))
        for client in (self.admin, self.client):
            card = client.get(url(self.t)).json()
            self.assertTrue(card["removing"])
            self.assertFalse(card["canOperate"])
            self.assertNotIn("poolConsent", card)
        runner = SimpleNamespace(tenant=self.t, activities=None, quests={}, pool_closed=True)
        jobs.persist(job, runner, "end", {"result": "success"}, {"state": "leased"}, self.t.profile)
        self.assert_removed()
        job.refresh_from_db()
        slot.refresh_from_db()
        self.assertFalse(job.active or job.options)
        self.assertEqual(job.result, "stopped")
        self.assertEqual((slot.state, slot.job_id), ("idle", None))
