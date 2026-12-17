"""Cloud admin removal of dedicated roles, using only synthetic provider inventories."""
from unittest.mock import patch

from django.test import TestCase, override_settings

from .imports import occupied
from .models import Membership, PoolCredential, PoolSlot
from .pool_api import new_pool
from .tests import fixtures, send, synthetic_identity, url
from .views import snapshot


@override_settings(CLOUD=True, LOCAL=False)
class LegacyRemoval(TestCase):
    def setUp(self):
        fixtures(self)
        self.enterContext(patch("portal.dispatch.invoke", side_effect=AssertionError("unexpected worker")))
        self.enterContext(patch("requests.Session.request", side_effect=AssertionError("unexpected HTTP")))

    def remove(self, client, tenant, **changes):
        body = dict(action="remove", revision=tenant.revision)
        return send(client, url(tenant, "pool"), {**body, **changes})

    def assert_removed(self, t):
        t.refresh_from_db()
        self.assertTrue(t.handover.get("removed"))
        self.assertFalse(t.enabled or t.signature or t.enrollee_id or t.device)
        self.assertFalse(t.members.exists())
        for client, user in ((self.admin, self.owner), (self.client, self.u)):
            listing = client.get("/api/games").json()
            console = client.get("/api/console", {"game": str(t.pk)}).json()
            stream, ids = snapshot(user, str(t.pk))
            for projection in (listing, console, stream):
                self.assertNotIn(str(t.pk), [card["id"] for card in projection["games"]])
            self.assertNotEqual((console["detail"] or {}).get("id"), str(t.pk))
            self.assertNotIn(t.pk, ids)
            self.assertIsNone(stream["selected"])
            self.assertEqual(client.get(url(t)).status_code, 404)
            self.assertEqual(client.get(url(t, "progress")).status_code, 404)
        for user in self.admin.get("/api/admin").json()["users"]:
            self.assertNotIn(str(t.pk), [role["id"] for role in user["tenants"]])

    def test_removed_role_cannot_be_reenabled_or_regranted(self):
        Membership.objects.create(tenant=self.other, user=self.u, operate=False)
        self.assertTrue(self.admin.get(url(self.t)).json()["canRemoveTenant"])
        removed = self.remove(self.admin, self.t)
        self.assertEqual(removed.status_code, 200, removed.content)
        self.assertEqual(removed.json(), {"ok": True})
        self.assert_removed(self.t)
        self.assertEqual(self.remove(self.admin, self.t).status_code, 404)
        edit = dict(id=str(self.t.pk), name="Again", character="Rowan", revision=self.t.revision,
                    limit=3, enabled=True)
        self.assertEqual(send(self.admin, "/api/admin/games", edit).status_code, 404)
        grant = dict(id=self.u.pk, role="user", active=True, tenants=[dict(id=str(self.t.pk), operate=True)])
        self.assertEqual(send(self.admin, "/api/admin/users", grant).status_code, 400)
        self.assertFalse(self.t.members.exists())
        self.assertTrue(self.other.members.filter(user=self.u, operate=False).exists())

    def check_assignment(self, provider, enabled):
        names = ("current", "former", "retired", "spare")
        if provider == "vmos":
            rows = [dict(key=k, label=k, expires="2099-01-01T00:00:00Z") for k in names]
            self.enterContext(patch("portal.dispatch.vmos_catalogue", return_value={"devices": rows}))
        else:
            rows = [dict(name=k, label=k, kind="cloud", state="stopped") for k in names]
            self.enterContext(patch("portal.dispatch.devices", return_value=rows))
        inventory = "/api/admin/devices?provider=" + provider
        token = next(row["id"] for row in self.admin.get(inventory).json()["devices"] if row["label"] == "current")
        reservation = dict(provider=provider, device=token, owner=self.owner.pk)
        assigned = send(self.admin, url(self.t, "reserve"), dict(reservation, revision=self.t.revision))
        self.assertEqual(assigned.status_code, 200, assigned.content)
        self.t.refresh_from_db()
        self.t.enabled = enabled
        self.t.handover.update(previous=dict(provider=provider, device="former", label="former"), retired=["retired"])
        self.t.save()
        self.assertTrue(self.t.reserved)
        card = next(c for c in self.admin.get("/api/games").json()["games"] if c["id"] == str(self.t.pk))
        self.assertTrue(card["canRemoveTenant"])
        removed = self.remove(self.admin, self.t)
        self.assertEqual(removed.status_code, 200, removed.content)
        self.assertEqual(removed.json(), {"ok": True})
        self.assert_removed(self.t)
        self.assertTrue({"current", "former", "retired"} <= occupied())
        self.assertEqual([row["label"] for row in self.admin.get(inventory).json()["devices"]], ["spare"])
        stale = send(self.admin, url(self.other, "reserve"), dict(reservation, revision=self.other.revision))
        self.assertEqual(stale.status_code, 409, stale.content)
        self.other.refresh_from_db()
        self.assertIsNone(self.other.device)
        self.assertFalse(PoolSlot.objects.filter(state="idle").exists())

    def test_enabled_clousd_assignment_keeps_dedicated_devices_out_of_inventory(self):
        self.check_assignment("clousd", True)

    def test_disabled_vmos_assignment_keeps_dedicated_devices_out_of_inventory(self):
        self.check_assignment("vmos", False)

    def test_legacy_automation_clears_saved_transfer_and_keeps_previous_device_parked(self):
        grant = dict(new_pool(self.u), membership=self.grant.pk, saved=True, bound=True)
        self.t.provider, self.t.enrollee = "vmos", self.u
        self.t.signature = synthetic_identity().raw
        self.t.handover = dict(pool=grant, previous=dict(device="dedicated", label="Old", provider="vmos"))
        self.t.save()
        PoolCredential.objects.create(tenant=self.t, account_tag="a" * 64, lookup_tag="b" * 64, sealed=b"test")
        self.assertFalse(self.client.get(url(self.t)).json().get("canRemoveTenant"))
        self.assertEqual(self.remove(self.client, self.t).status_code, 403)
        removed = self.remove(self.admin, self.t)
        self.assertEqual(removed.status_code, 200, removed.content)
        self.assert_removed(self.t)
        self.assertFalse(PoolCredential.objects.filter(tenant=self.t).exists())
        self.assertIn("dedicated", occupied())

    def test_submitted_clousd_reservation_keeps_label_even_before_device_id_arrives(self):
        self.t.label = "Waiting"
        self.t.handover = dict(cloud_key="reservation", submitted=True, started=True)
        self.t.save()
        removed = self.remove(self.admin, self.t)
        self.assertEqual(removed.status_code, 200, removed.content)
        rows = [dict(name="late", label="Waiting", kind="cloud", state="stopped"),
                dict(name="free", label="Spare", kind="cloud", state="stopped")]
        with patch("portal.dispatch.devices", return_value=rows):
            inventory = self.admin.get("/api/admin/devices?provider=clousd").json()
        self.assertEqual([row["label"] for row in inventory["devices"]], ["Spare"])

    def test_submitted_vmos_order_keeps_reference_and_device_for_reconciliation(self):
        order = "dp" + self.t.pk.hex
        self.t.provider = "vmos"
        self.t.handover = dict(vmos=dict(order=order, submitted=True, assigned="late-device"))
        self.t.save()
        removed = self.remove(self.admin, self.t)
        self.assertEqual(removed.status_code, 200, removed.content)
        self.t.refresh_from_db()
        self.assertEqual(self.t.handover["retiredOrder"], order)
        self.assertIn("late-device", occupied())
        self.assertFalse(PoolSlot.objects.exists())

    def test_operator_or_outsider_cannot_remove_and_admin_needs_current_revision(self):
        self.assertFalse(self.client.get(url(self.t)).json().get("canRemoveTenant"))
        self.assertEqual(self.remove(self.client, self.t).status_code, 403)
        self.assertEqual(self.remove(self.client, self.other).status_code, 404)
        self.assertEqual(self.remove(self.admin, self.t, revision=self.t.revision - 1).status_code, 409)
        self.t.refresh_from_db()
        self.assertTrue(self.t.enabled)
        self.assertTrue(self.t.members.filter(pk=self.grant.pk, operate=True).exists())

    @override_settings(CLOUD=False, LOCAL=True)
    def test_local_admin_has_no_cloud_removal_action(self):
        self.assertFalse(self.admin.get(url(self.t)).json().get("canRemoveTenant"))
        self.assertEqual(self.remove(self.admin, self.t).status_code, 403)

    def test_admin_cannot_remove_personal_account_of_another_user_or_original(self):
        self.t.original = True
        self.t.save()
        self.other.provider, self.other.owner = "vmos", self.u
        self.other.handover = {"pool": new_pool(self.u)}
        self.other.save()
        for t in (self.t, self.other):
            self.assertFalse(self.admin.get(url(t)).json().get("canRemoveTenant"))
            self.assertEqual(self.remove(self.admin, t).status_code, 403)
            t.refresh_from_db()
            self.assertTrue(t.enabled)
            self.assertNotIn("removed", t.handover)
