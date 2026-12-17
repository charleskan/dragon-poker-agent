"""Real API, dispatch, persistence and rental transitions with an offline VMOS."""
from datetime import timedelta
import json
import os
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import cv2 as cv
from django.db import transaction
from django.test import TestCase, override_settings
from django.utils import timezone

from drapo.registration import Unrecognized
from . import dispatch, jobs, lookup, pool_secret
from .models import Dispatch, Job, MasterImage, PoolCredential, PoolSlot, Tenant
from .test_vmos_cloud import Offline, pad
from .tests import fixtures, launch_data, send, synthetic_identity, url
from .vmos import DayOffer, InventoryError
from .vmos_runtime import Rental, VMOS, fingerprint
from .vmos_delivery import Delivery


@override_settings(CLOUD=True, LOCAL=False, COMPONENT="worker")
class PoolTest(TestCase):
    def setUp(self):
        fixtures(self)
        self.cloud = Offline()
        self.enterContext(patch.dict(os.environ, DRAPO_COMPONENT="worker", OPENROUTER_API_KEY="synthetic",
                                    DRAPO_TRANSFER_LOOKUP_KEY="ab" * 32,
                                    VMOS_CREDENTIALS=json.dumps({"secret": "synthetic" * 5, "backup": self.cloud.backup})))
        self.enterContext(patch("portal.dispatch.invoke"))
        self.t = self.account("Rowan", "主號")
        self.other = self.account("Reed", "小號")

    @staticmethod
    def account_data(code, alias):
        return dict(alias=alias, nonce=str(uuid4()), lookup=lookup.digest(code), confirmed=True)

    def account(self, code, alias):
        response = send(self.client, "/api/my-games", self.account_data(code, alias))
        self.assertEqual(response.status_code, 200, response.content)
        t = Tenant.objects.get(pk=response.json()["id"])
        self.save(t, code, "synthetic-pass")
        return t

    def save(self, t, key, password, expected="success"):
        self.launch(t, "credentials")
        with transaction.atomic():
            job, = dispatch._claim("worker", 0)
        with patch.object(Delivery, "receive", return_value=[key, password]), patch("django.db.connections.close_all"):
            pool_secret.save_credentials(job, self.cloud.stop)
        job.refresh_from_db()
        self.assertEqual(job.result, expected, job.detail)
        self.assertFalse(job.options)
        t.refresh_from_db()

    def launch(self, t, action="sync", count=1):
        t.refresh_from_db()
        extra = {"poolConsent": t.pool["grant"]} if action == "credentials" else {}
        body = launch_data(t, action, count=count, confirmed=True, **extra)
        response = send(self.client, url(t, "launch"), body)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["job"], send(self.client, url(t, "launch"), body).json()["job"])
        return Job.objects.get(pk=response.json()["job"])

    def claim(self):
        with transaction.atomic():
            dispatch.lock()
            job, = dispatch._claim("worker", 4, offer=self.cloud.offer())
        t = job.tenant
        tag = synthetic_identity()
        if t.pk != self.t.pk:
            tag = type(tag)(cv.imencode(".png", cv.flip(tag.label, 1))[1].tobytes())
        who = SimpleNamespace(stop=self.cloud.stop, action=job.action, execution="worker", job_id=job.pk,
                              tenant=t, update=Mock(), new_identity=tag, activities=None, quests={},
                              pool_closed=True)
        return job, Rental(t, who, self.cloud)

    def complete(self, job, rental, count=1, **changes):
        t = rental.t
        if job.options["vmosTransfer"]:
            rental.update(transfer_sent=True)
            rental.update(transfer_confirmed=True)
            rental.update(download_sent=True)
            rental.update(verified=True)
        detail = dict(job.detail, result="success", done=count if job.action == "run" else 0,
                      phase="off", **changes)
        jobs.persist(job, rental.runner, "end", detail, {"state": "leased"}, t.profile)
        job.refresh_from_db()
        t.refresh_from_db()

    def link(self, t):
        self.launch(t)
        job, rental = self.claim()
        rental.prepare()
        self.complete(job, rental)
        self.assertEqual(job.result, "success", job.detail)
        t.refresh_from_db()
        return t.device

    def test_personal_account_idempotent_retry_and_pending_duplicate(self):
        data = self.account_data("Aspen", "Solo")
        before = Tenant.objects.count()
        jobs_before = Job.objects.count()
        first = send(self.client, "/api/my-games", data)
        self.assertEqual(first.status_code, 200, first.content)
        retry = send(self.client, "/api/my-games", data)
        self.assertEqual(retry.status_code, 200, retry.content)
        self.assertEqual(retry.json(), first.json())
        for conflict in (dict(data, alias="New"), dict(data, lookup=lookup.digest("Pine")),
                         self.account_data("Pine", "solo")):
            self.assertEqual(send(self.client, "/api/my-games", conflict).status_code, 409)
        for alias in ("Solo", "分身"):
            duplicate = send(self.client, "/api/my-games", dict(data, alias=alias, nonce=str(uuid4())))
            self.assertEqual(duplicate.status_code, 200, duplicate.content)
            self.assertEqual(duplicate.json(), {"duplicateAccount": first.json()["id"]})
        self.assertEqual(Tenant.objects.count(), before + 1)
        self.assertEqual(Job.objects.count(), jobs_before)
        t = Tenant.objects.get(pk=first.json()["id"])
        self.assertEqual((t.owner, t.alias, t.character), (self.u, "Solo", ""))
        self.assertFalse(t.pool["saved"] or t.pool["bound"] or t.jobs.exists())
        self.assertNotIn(data["lookup"], str(t.handover))
        self.assertFalse(PoolSlot.objects.exists())
        self.assertFalse(self.cloud.submissions)
        cards = self.client.get("/api/games").json()["games"]
        card, = [item for item in cards if item["id"] == str(t.pk)]
        self.assertEqual((card["name"], card["character"]), ("Solo", "Solo"))
        self.assertNotIn(data["lookup"], str(card))
        self.assertNotIn(lookup.for_digest(data["lookup"]), str(card))
        self.save(t, "Aspen", "synthetic-pass")
        retry = send(self.client, "/api/my-games", data)
        self.assertEqual(retry.status_code, 200, retry.content)
        self.assertEqual(retry.json(), first.json())
        self.assertEqual(Tenant.objects.count(), before + 1)
        self.assertEqual(Job.objects.count(), jobs_before + 1)

    def test_pending_account_reservation_is_private_and_expires(self):
        from django.contrib.auth.models import User
        first = send(self.client, "/api/my-games", self.account_data("Aspen", "Solo"))
        self.assertEqual(first.status_code, 200, first.content)
        t = Tenant.objects.get(pk=first.json()["id"])
        before = Tenant.objects.count(), Job.objects.count()
        self.client.force_login(User.objects.create_user("friend"))
        data = self.account_data("Aspen", "New")
        denied = send(self.client, "/api/my-games", data)
        self.assertEqual(denied.status_code, 409, denied.content)
        self.assertEqual(set(denied.json()), {"error"})
        self.assertNotIn(str(t.pk), denied.json()["error"])
        self.assertNotIn(t.alias, denied.json()["error"])
        self.assertEqual((Tenant.objects.count(), Job.objects.count()), before)
        t.pool["lookupUntil"] = 1
        t.save(update_fields=["handover"])
        retry = send(self.client, "/api/my-games", data)
        self.assertEqual(retry.status_code, 200, retry.content)
        self.assertNotEqual(retry.json()["id"], str(t.pk))
        self.assertEqual((Tenant.objects.count(), Job.objects.count()), (before[0] + 1, before[1]))

    def test_pending_precheck_blocks_credential_edit_on_another_account(self):
        first = send(self.client, "/api/my-games", self.account_data("Aspen", "Solo"))
        self.assertEqual(first.status_code, 200, first.content)
        pending = Tenant.objects.get(pk=first.json()["id"])
        original = PoolCredential.objects.get(tenant=self.t)
        self.save(self.t, "Aspen", "edit-password", "incomplete")
        self.assertEqual(PoolCredential.objects.get(tenant=self.t).sealed, original.sealed)
        self.assertEqual(pool_secret.read(self.t), ["Rowan", "synthetic-pass"])
        self.assertFalse(PoolCredential.objects.filter(tenant=pending).exists())
        self.save(pending, "Aspen", "pending-password")
        self.assertEqual(pool_secret.read(pending), ["Aspen", "pending-password"])
        self.assertFalse(PoolSlot.objects.exists())
        self.assertFalse(self.cloud.submissions)

    def test_active_legacy_link_blocks_precheck_without_exposing_account(self):
        data = self.account_data("Aspen", "Solo")
        job = Job.objects.create(tenant=self.t, actor=self.u, action="link", result="running", execution="worker")
        pool_secret.seal(self.t, ["Aspen", "link-password"], job.pk)
        job.refresh_from_db()
        self.assertEqual(job.options["pendingLookup"], lookup.for_digest(data["lookup"]))
        before = Tenant.objects.count(), Job.objects.count()
        denied = send(self.client, "/api/my-games", data)
        self.assertEqual(denied.status_code, 409, denied.content)
        self.assertEqual(set(denied.json()), {"error"})
        for private in (str(job.pk), str(self.t.pk), self.t.alias, self.u.username, "Aspen",
                        data["lookup"], job.options["pendingLookup"]):
            self.assertNotIn(private, denied.json()["error"])
        self.assertEqual((Tenant.objects.count(), Job.objects.count()), before)
        job.active, job.result = False, "stopped"
        job.save(update_fields=["active", "result"])
        retry = send(self.client, "/api/my-games", data)
        self.assertEqual(retry.status_code, 200, retry.content)
        self.assertNotEqual(retry.json()["id"], str(self.t.pk))

    def test_duplicate_precheck_before_creation_only_identifies_own_account(self):
        before = Tenant.objects.count(), Job.objects.count()
        data = self.account_data("Rowan", "分身")
        duplicate = send(self.client, "/api/my-games", data)
        self.assertEqual(duplicate.status_code, 200, duplicate.content)
        self.assertEqual(duplicate.json(), {"duplicateAccount": str(self.t.pk)})
        self.assertEqual((Tenant.objects.count(), Job.objects.count()), before)

        from django.contrib.auth.models import User
        self.client.force_login(User.objects.create_user("friend"))
        denied = send(self.client, "/api/my-games", data)
        self.assertEqual(denied.status_code, 409, denied.content)
        self.assertEqual(set(denied.json()), {"error"})
        for private in (str(self.t.pk), self.t.alias, self.u.username, "Rowan",
                        data["lookup"], lookup.for_digest(data["lookup"])):
            self.assertNotIn(private, denied.json()["error"])
        self.assertEqual((Tenant.objects.count(), Job.objects.count()), before)
        self.assertFalse(PoolSlot.objects.exists())
        self.assertFalse(self.cloud.submissions)

    def test_personal_account_rejects_invalid_fields_and_explicit_character(self):
        data = self.account_data("Aspen", "Solo")
        before = Tenant.objects.count()
        missing = [{k: v for k, v in data.items() if k != field} for field in data]
        for invalid in (*missing, dict(data, nonce="bad"),
                        dict(data, alias="  "), dict(data, alias="x" * 49), dict(data, alias=1),
                        dict(data, confirmed=False), dict(data, confirmed=1), dict(data, code="Aspen"),
                        dict(data, lookup="a" * 63), dict(data, lookup="a" * 65), dict(data, lookup="g" * 64),
                        dict(data, lookup="A" * 64), dict(data, lookup=None), dict(data, lookup=[]),
                        dict(data, character=""), dict(data, character="Claimed")):
            with self.subTest(invalid=invalid):
                self.assertEqual(send(self.client, "/api/my-games", invalid).status_code, 400)
        self.assertEqual(Tenant.objects.count(), before)

    def test_precheck_unavailable_without_lookup_key_or_complete_index(self):
        before = Tenant.objects.count(), Job.objects.count()
        data = self.account_data("Aspen", "Solo")
        with patch.dict(os.environ, DRAPO_TRANSFER_LOOKUP_KEY=""):
            unavailable = send(self.client, "/api/my-games", data)
        self.assertEqual(unavailable.status_code, 503, unavailable.content)
        self.assertEqual((Tenant.objects.count(), Job.objects.count()), before)
        PoolCredential.objects.filter(tenant=self.other).update(lookup_tag=None)
        unindexed = send(self.client, "/api/my-games", data)
        self.assertEqual(unindexed.status_code, 503, unindexed.content)
        self.assertEqual((Tenant.objects.count(), Job.objects.count()), before)
        self.assertFalse(PoolSlot.objects.exists())
        self.assertFalse(self.cloud.submissions)

    def test_rename_changes_display_only_and_rejects_duplicate_alias(self):
        self.link(self.t)
        signature = self.t.signature
        rename = dict(action="rename", revision=self.t.revision, alias=self.other.alias)
        self.assertEqual(send(self.client, url(self.t, "pool"), rename).status_code, 409)
        renamed = send(self.client, url(self.t, "pool"), dict(rename, alias="日常號"))
        self.assertEqual(renamed.status_code, 200, renamed.content)
        self.t.refresh_from_db()
        self.assertEqual((self.t.alias, self.t.character), ("日常號", ""))
        self.assertEqual(self.t.signature, signature)
        self.assertEqual(pool_secret.read(self.t), ["Rowan", "synthetic-pass"])
        card = self.client.get(url(self.t)).json()
        self.assertEqual((card["name"], card["character"]), ("日常號", "日常號"))
        self.assertTrue(card["linked"])

    def test_new_alias_rejects_mismatched_transfer_code_even_if_unused(self):
        for code, alias, mismatch in (("Aspen", "分身", "Rowan"), ("Pine", "副號", "Birch")):
            with self.subTest(mismatch=mismatch):
                response = send(self.client, "/api/my-games", self.account_data(code, alias))
                self.assertEqual(response.status_code, 200, response.content)
                t = Tenant.objects.get(pk=response.json()["id"])
                self.save(t, mismatch, "different-password", "incomplete")
                self.assertFalse(t.pool["saved"])
                self.assertFalse(PoolCredential.objects.filter(tenant=t).exists())
        self.assertEqual(pool_secret.read(self.t), ["Rowan", "synthetic-pass"])
        self.assertFalse(PoolSlot.objects.exists())
        self.assertFalse(self.cloud.submissions)

    def duplicate_save_details(self):
        prior = PoolCredential.objects.get(tenant=self.t)
        t = self.account("Aspen", "新別名")
        self.save(t, "Rowan", "another-password", "incomplete")
        job = t.jobs.get(result="incomplete")
        history = self.client.get(url(t)).json()["history"][0]
        self.assertEqual(history["result"], "incomplete")
        self.assertEqual(history["message"], job.detail["message"])
        self.assertTrue(history["message"])
        self.assertNotIn("duplicateTenant", history)
        self.assertNotIn("duplicateAccount", job.detail)
        admin_detail = self.admin.get(url(t)).json()
        admin_history = admin_detail["history"][0]
        self.assertNotIn("duplicateTenant", admin_history)
        self.assertNotIn("duplicateAccount", admin_history)
        self.assertNotIn(str(self.t.pk), str(admin_detail))
        for private in ("Rowan", "synthetic-pass", "another-password", prior.account_tag,
                        self.u.username, self.t.name, self.t.alias, self.other.alias, t.alias):
            self.assertNotIn(private, str(job.detail))
            self.assertNotIn(private, str(history))
            self.assertNotIn(private, str(admin_history))
        self.assertTrue(t.pool["saved"])
        self.assertEqual(pool_secret.read(t), ["Aspen", "synthetic-pass"])
        self.t.refresh_from_db()
        self.assertEqual(PoolCredential.objects.get(tenant=self.t).sealed, prior.sealed)
        self.assertEqual(pool_secret.read(self.t), ["Rowan", "synthetic-pass"])
        self.assertFalse(PoolSlot.objects.exists())
        self.assertFalse(self.cloud.submissions)
        return job.detail, history

    def test_duplicate_code_points_owner_to_edit_the_existing_alias(self):
        detail, history = self.duplicate_save_details()
        self.assertEqual(detail["duplicateTenant"], str(self.t.pk))
        self.assertEqual(history["duplicateAccount"], str(self.t.pk))
        self.assertNotIn(str(self.t.pk), history["message"])
        for hint in ("另一個遊戲帳號", "編輯"):
            self.assertIn(hint, history["message"])

    def test_duplicate_code_does_not_identify_another_owner_or_alias(self):
        from django.contrib.auth.models import User
        self.client.force_login(User.objects.create_user("friend"))
        detail, history = self.duplicate_save_details()
        self.assertNotIn("duplicateTenant", detail)
        self.assertNotIn("duplicateAccount", history)
        self.assertNotIn(str(self.t.pk), str(detail))
        self.assertNotIn(str(self.t.pk), str(history))
        for hint in ("另一個遊戲帳號", "編輯", "其他用戶", "其他玩家", "持有人"):
            self.assertNotIn(hint, history["message"])

    def test_same_account_can_update_password_without_changing_transfer_code(self):
        prior = PoolCredential.objects.get(tenant=self.t)
        self.save(self.t, "Rowan", "updated-password")
        current = PoolCredential.objects.get(tenant=self.t)
        self.assertEqual(current.account_tag, prior.account_tag)
        self.assertNotEqual(current.sealed, prior.sealed)
        self.assertEqual(pool_secret.read(self.t), ["Rowan", "updated-password"])
        self.assertFalse(PoolSlot.objects.exists())
        self.assertFalse(self.cloud.submissions)

    def test_distinct_transfer_codes_cannot_bind_the_same_identity(self):
        self.link(self.t)
        self.launch(self.other)
        job, rental = self.claim()
        rental.prepare()
        rental.runner.new_identity = synthetic_identity()
        self.complete(job, rental)
        self.assertEqual(job.result, "incomplete", job.detail)
        self.assertFalse(rental.t.pool["bound"])
        self.assertTrue(rental.t.pool["paused"])
        self.assertIsNone(rental.t.signature)

    def test_alias_only_first_link_requires_confirmed_transfer_before_verification(self):
        self.launch(self.t)
        job, rental = self.claim()
        rental.prepare()
        self.assertEqual((job.action, rental.t.character, rental.t.signature), ("link", "", None))
        rental.update(transfer_sent=True)
        with self.assertRaises(InventoryError):
            rental.update(verified=True)
        self.t.refresh_from_db()
        self.assertFalse(self.t.handover["vmos"].get("verified"))
        rental.update(transfer_confirmed=True)
        rental.update(verified=True)
        self.assertTrue(rental.lease["verified"])

    def test_child_never_updates_from_play_even_after_confirmed_transfer(self):
        self.launch(self.t)
        job, rental = self.claim()
        rental.prepare()
        rental.update(transfer_sent=True)
        with self.assertRaises(InventoryError):
            rental.update(play_update_sent=True)
        rental.update(transfer_confirmed=True)
        with self.assertRaises(InventoryError):
            rental.update(play_update_sent=True)
        self.assertFalse(rental.lease.get("download_sent"))
        rental.update(download_sent=True)

    def publish_image(self, code=321):
        from .master import _seal
        self.cloud.backup = "worker-only-backup"
        image = _seal("image", dict(version_code=code, game_version="6.7.8", generation=1,
                                    template=fingerprint(self.cloud.backup), name="private-label"))
        return MasterImage.objects.create(state="ready", current=image)

    def test_mandatory_update_freezes_real_queue_and_public_snapshots(self):
        from django.test import Client
        from .views import snapshot
        from .vmos_update import check_prompt, UpdateRequired, suspend

        self.launch(self.t)
        job, rental = self.claim()
        rental.prepare()
        waiting = self.launch(self.other)
        Dispatch.objects.update(vmos_pending=True, vmos_inventory={"offer": self.cloud.offer()})
        self.assertFalse(self.client.get("/api/console").json()["updateRequired"])
        phone = Mock()
        phone.cmd.return_value = b"  versionCode=320 minSdk=20\n  versionName=6.7.7\n"
        phone.image.return_value = im = cv.cvtColor(synthetic_identity().label, cv.COLOR_GRAY2BGR)
        with patch("portal.vmos_update.mandatory_update", return_value=True) as prompt, \
                self.assertRaisesRegex(UpdateRequired, "已暫停新工作"):
            check_prompt(phone, rental, im)
        self.assertEqual(prompt.call_count, 2)
        phone.act.assert_not_called()
        self.assertEqual(phone.cmd.call_count, 1)
        image = MasterImage.objects.get()
        self.assertEqual((image.update_required, image.blocked_version, image.revision), (True, 320, 1))
        self.assertTrue(suspend(rental, ("6.7.7", 320)))
        image.refresh_from_db()
        self.assertEqual(image.revision, 1)
        self.assertIsNone(Dispatch.objects.get().vmos_inventory)
        self.assertFalse(Dispatch.objects.get().vmos_pending)
        self.assertTrue(self.client.get("/api/console").json()["updateRequired"])
        self.assertNotIn("updateRequired", Client().get("/api/console").json())
        data, _ = snapshot(self.u, self.t.pk)
        self.assertTrue(data["updateRequired"])
        self.assertNotIn("blockedVersion", data)
        with transaction.atomic():
            self.assertEqual(dispatch._claim("worker", 4, offer=self.cloud.offer()), [])
        waiting.refresh_from_db()
        self.assertEqual((waiting.active, waiting.result, waiting.execution), (True, "pending", ""))
        self.assertEqual(len(self.cloud.submissions), 2)
        self.assertTrue(job.active)

    def test_blocked_leases_never_purchase_clone_transfer_or_rewake_dispatcher(self):
        from .provision import SetupError
        task = self.launch(self.t)
        job, rental = self.claim()
        MasterImage.objects.create(update_required=True, blocked_version=320)
        with self.assertRaisesRegex(SetupError, "已暫停新工作"):
            rental.prepare()
        self.assertTrue(rental.runner.pool_unavailable)
        self.assertFalse(self.cloud.submissions)
        self.assertFalse(rental.lease.get("submitted"))
        for marker in ("clone_sent", "transfer_sent"):
            with self.assertRaisesRegex(SetupError, "已暫停新工作"):
                rental.update(**{marker: True})
        self.complete_without_purchase(job, rental)
        task.refresh_from_db()
        self.assertTrue(task.active)
        self.assertFalse(PoolSlot.objects.exists())
        Dispatch.objects.update(execution="")
        with patch.object(dispatch, "invoke") as wake:
            dispatch.wake()
            wake.assert_not_called()
        MasterImage.objects.update(update_required=False, blocked_version=None)
        resumed, _ = self.claim()
        self.assertEqual(resumed.pk, task.pk)

    def complete_without_purchase(self, job, rental):
        jobs.persist(job, rental.runner, "end", dict(job.detail, result="incomplete", done=0),
                     {"state": "unknown"}, rental.t.profile)

    def test_block_rejects_new_jobs_but_leaves_credential_storage_available(self):
        MasterImage.objects.create(update_required=True)
        for action in ("sync", "run", "link", "events"):
            body = launch_data(self.t, action, confirmed=True)
            response = send(self.client, url(self.t, "launch"), body)
            self.assertEqual(response.status_code, 409, response.content)
            self.assertIn("已暫停新工作", response.json()["error"])
        self.launch(self.t, "credentials")
        job, = dispatch._claim("worker", 1)
        self.assertEqual(job.action, "credentials")
        self.assertFalse(PoolSlot.objects.exists())

    def test_fresh_clone_older_than_published_stops_before_transfer_and_further_spend(self):
        from .vmos_update import verify_installation, UpdateRequired
        image = self.publish_image()
        self.launch(self.t)
        job, rental = self.claim()
        rental.prepare()
        phone = Mock()
        phone.cmd.return_value = b"  versionCode=320 minSdk=20\n  versionName=6.7.7\n"
        with self.assertRaises(UpdateRequired):
            verify_installation(phone, rental, ("6.7.8", 321))
        self.assertNotIn("transfer_sent", rental.lease)
        phone.act.assert_not_called()
        image.refresh_from_db()
        self.assertEqual((image.update_required, image.blocked_version), (True, 320))
        self.assertEqual([name for name, _ in self.cloud.submissions], ["createMoneyOrder", "clonePadBackup"])

    def test_current_signed_build_blocks_only_matching_authorized_handset(self):
        from .vmos_update import suspend
        from .provision import SetupError
        self.link(self.t)
        image = self.publish_image()
        self.launch(self.t)
        job, rental = self.claim()
        rental.prepare()
        self.assertFalse(suspend(rental, ("6.7.7", 320)))
        self.assertFalse(suspend(rental, ("6.7.9", 321)))
        Job.objects.filter(pk=job.pk).update(stop="stop")
        with self.assertRaises(SetupError):
            suspend(rental, ("6.7.8", 321))
        self.assertFalse(MasterImage.blocked())
        Job.objects.filter(pk=job.pk).update(stop="")
        self.assertTrue(suspend(rental, ("6.7.8", 321)))
        image.refresh_from_db()
        self.assertEqual((image.update_required, image.blocked_version), (True, 321))

    def test_block_finishes_active_round_without_aborting(self):
        self.link(self.t)
        self.launch(self.t, "run")
        job, rental = self.claim()
        runner = Mock()
        MasterImage.objects.create(update_required=True)
        dispatch._commands({job.pk: (runner, None)}, "worker")
        runner.finish.set.assert_called_once_with()
        runner.stop.set.assert_not_called()

    def test_runtime_refresh_cross_checks_android_and_reuses_paid_order(self):
        from .pool import RecoveryRequired
        self.link(self.t)
        self.publish_image()
        self.launch(self.t)
        job, rental = self.claim()
        rental.prepare()
        vm = VMOS(rental.t, rental.runner)
        order = rental.lease["order"]
        with patch("portal.master_provider.game_version", return_value=("6.7.8", 321)), \
                patch("portal.vmos_runtime.handset") as adb:
            self.assertEqual(vm.prepare_image(rental), ("6.7.8", 321))
            adb.assert_not_called()
        with patch("portal.master_provider.game_version", return_value=("6.7.7", 320)), \
                patch("portal.vmos_runtime.handset"), \
                patch("portal.vmos_update.installed_version", side_effect=[("6.7.8", 321), ("6.7.7", 320)]):
            with self.assertRaises(RecoveryRequired):
                vm.prepare_image(rental)
            self.assertTrue(rental.lease["verified"])
            self.assertEqual(vm.prepare_image(rental), ("6.7.8", 321))
        self.assertEqual([name for name, body in self.cloud.submissions],
                         ["createMoneyOrder", "clonePadBackup", "clonePadBackup"])
        self.assertEqual(rental.lease["order"], order)
        self.assertTrue(rental.runner.vmos_transfer and rental.just_restored)
        self.assertNotIn("verified", rental.lease)

    def test_consent_spending_and_opaque_slot(self):
        self.assertEqual(send(self.admin, "/api/admin/pool/capacity", {}).status_code, 404)
        self.assertEqual(send(self.client, url(self.t, "launch"), launch_data(self.t, "credentials")).status_code, 400)
        self.assertEqual(self.client.get("/api/admin/pool").status_code, 403)
        self.assertFalse(PoolSlot.objects.exists())
        self.assertFalse(self.cloud.submissions)
        self.link(self.t)
        self.assertEqual(pool_secret.read(self.t), ["Rowan", "synthetic-pass"])
        raw = PoolCredential.objects.get(tenant=self.t).sealed
        self.assertNotIn(b"synthetic-pass", bytes(raw))
        self.assertNotIn("synthetic-pass", str(self.client.get("/api/console").json()))
        self.assertNotIn(self.t.device, str(self.admin.get("/api/admin/pool").json()))
        self.t.pool["grant"] = "another"
        with self.assertRaises(Unrecognized):
            pool_secret.read(self.t)

    def test_reuse_and_switch_a_b_a(self):
        device = self.link(self.t)
        self.launch(self.t, "run")
        a, first = self.claim()
        first.prepare()
        self.assertFalse(a.options["vmosTransfer"])
        self.assertFalse(first.just_restored)
        self.launch(self.other)
        with transaction.atomic():
            self.assertFalse(dispatch._claim("worker", 3))
        self.complete(a, first)
        b, second = self.claim()
        second.prepare()
        self.assertTrue(second.just_restored)
        self.complete(b, second)
        self.t.refresh_from_db()
        self.assertIsNone(self.t.device)
        self.assertTrue(self.client.get(url(self.t)).json()["linked"])
        self.launch(self.t, "run")
        c, third = self.claim()
        third.prepare()
        self.assertEqual(third.t.device, device)
        self.assertEqual(third.receive(time.monotonic()+1, None, None), ["Rowan", "synthetic-pass"])
        self.complete(c, third)
        self.assertEqual(c.result, "success")
        self.assertEqual([s for s, _ in self.cloud.submissions],
                         ["createMoneyOrder", "clonePadBackup", "clonePadBackup", "clonePadBackup"])

    def test_resume_only_after_confirmed_return(self):
        self.link(self.t)
        task = self.launch(self.t, "run", 3)
        job, first = self.claim()
        first.prepare()
        first.runner.pool_drain = True
        self.complete(job, first, 1)
        self.assertTrue(job.active)
        self.assertEqual(job.detail["done"], 1)
        self.assertEqual(job.detail["phase"], "migrating")
        self.assertEqual(PoolSlot.objects.get().state, "retired")
        with transaction.atomic():
            self.assertFalse(dispatch._claim("worker", 1))
        self.cloud.created = pad("replacement")
        nxt, second = self.claim()
        self.assertEqual(nxt.pk, task.pk)
        second.prepare()
        self.complete(nxt, second, 2)
        self.assertFalse(nxt.active)
        self.assertEqual((nxt.detail["count"], nxt.detail["done"]), (3, 3))
        self.assertEqual(nxt.result, "success")

    def test_wait_cancel_no_balance(self):
        task = self.launch(self.t)
        with transaction.atomic():
            self.assertFalse(dispatch._claim("worker", 1))
        task.refresh_from_db()
        self.assertEqual(task.detail["phase"], "waiting")
        self.assertTrue(dispatch.stop(task.pk, "stop"))
        self.assertFalse(Job.objects.get(pk=task.pk).active)
        self.assertFalse(self.cloud.submissions)

    def failed_binding(self, *, legacy=False):
        self.launch(self.t)
        job, rental = self.claim()
        rental.prepare()
        detail = dict(job.detail, phase="restore", result="incomplete", done=0, message="原機連線失敗。",
                      events=[dict(t=93, text="正在為已核對的 V08 建立專用 ADB 連線。")])
        jobs.persist(job, rental.runner, "end", detail, {"state": "unknown"}, self.t.profile)
        job.refresh_from_db()
        self.assertIn("原機連線失敗", job.detail["message"])
        self.t.refresh_from_db()
        slot = PoolSlot.objects.get()
        if legacy:
            slot.receipt.pop("retryFor")
            slot.save(update_fields=["receipt"])
        return slot

    def test_retry_original_restored_phone_from_previous_release_without_purchase(self):
        slot = self.failed_binding(legacy=True)
        self.assertTrue(self.client.get(url(self.t)).json()["recoverable"])
        body = launch_data(self.t, "run", count=1, confirmed=True, recover=True)
        reply = send(self.client, url(self.t, "launch"), body)
        self.assertEqual(reply.status_code, 200, reply.content)
        self.assertEqual(send(self.client, url(self.t, "launch"), body).json()["job"], reply.json()["job"])
        for action in ("link", "run"):
            job, rental = self.claim()
            self.assertEqual(job.action, action)
            self.assertEqual(job.options["sameSlot"], str(slot.pk))
            rental.runner.same_slot = job.options["sameSlot"]
            rental.prepare()
            self.assertFalse(rental.just_restored or job.options["rentVmos"])
            self.assertEqual(rental.t.device, slot.device)
            self.complete(job, rental)
        self.assertEqual((job.result, job.detail["done"]), ("success", 1))
        self.assertEqual([name for name, _ in self.cloud.submissions], ["createMoneyOrder", "clonePadBackup"])

    def test_retry_rejects_unconfirmed_transfer_or_different_user_or_expired_slot(self):
        slot = self.failed_binding()
        body = launch_data(self.t, "sync", confirmed=True, recover=True)
        self.assertTrue(self.client.get(url(self.t)).json()["recoverable"])
        self.assertEqual(send(self.admin, url(self.t,"launch"), body).status_code, 409)
        slot.receipt["transfer_sent"] = True
        slot.save(update_fields=["receipt"])
        self.assertFalse(self.client.get(url(self.t)).json()["recoverable"])
        self.assertEqual(send(self.client, url(self.t, "launch"), body).status_code, 409)
        slot.receipt.pop("transfer_sent")
        slot.expires = timezone.now()
        slot.save(update_fields=["receipt", "expires"])
        self.assertEqual(send(self.client, url(self.t, "launch"), body).status_code, 409)
        self.assertEqual(len(self.cloud.submissions), 2)

    def test_recovery_never_falls_back_to_renting_when_original_disappears(self):
        self.failed_binding()
        body = launch_data(self.t, "sync", confirmed=True, recover=True)
        reply = send(self.client, url(self.t, "launch"), body)
        self.assertEqual(reply.status_code, 200)
        PoolSlot.objects.update(state="retired")
        with transaction.atomic():
            self.assertFalse(dispatch._claim("worker", 4, offer=self.cloud.offer()))
        self.assertEqual(len(self.cloud.submissions), 2)
        self.assertFalse(Job.objects.filter(active=True).exists())

    def test_only_pre_session_transport_may_retry(self):
        from contextlib import contextmanager
        from .vmos_runtime import handset

        self.launch(self.t)
        job, rental = self.claim()
        rental.prepare()
        attempts = []

        @contextmanager
        def connect(client, *args, **kwargs):
            attempts.append(client.pad)
            if len(attempts) == 1:
                client.connection_stage, client.adb_closed = "ADB 連線", True
                raise ConnectionError()
            yield "phone"

        with patch("scripts.vmos_android.connect", connect):
            with self.assertRaises(ConnectionError), handset(rental) as phone:
                self.assertEqual(phone, "phone")
                raise ConnectionError("game already entered")
        self.assertEqual(attempts, [self.cloud.pad, self.cloud.pad])
        self.assertEqual(len(self.cloud.submissions), 2)

    def test_ambiguous_restore_fenced_and_interrupted_job_preserved(self):
        self.launch(self.t)
        job, rental = self.claim()
        self.cloud.lost_restore = True
        with self.assertRaises(InventoryError):
            rental.prepare()
        dispatch.fail_pool(job.pk, "worker")
        self.assertEqual(PoolSlot.objects.get().state, "quarantined")
        self.t.refresh_from_db()
        self.assertTrue(self.t.pool["paused"])
        self.assertTrue(PoolCredential.objects.filter(tenant=self.t).exists())
        self.assertEqual(len(self.cloud.submissions), 2)

    def test_paused_run_keeps_the_reason_for_the_player(self):
        self.link(self.t)
        self.launch(self.t, "run")
        job, rental = self.claim()
        rental.prepare()
        rental.runner.pool_conflict = True
        reason = "未能辨認普通地下城選單，沒有出發。"
        detail = dict(job.detail, result="incomplete", done=0, phase="off", message=reason)
        jobs.persist(job, rental.runner, "end", detail, {"state": "leased"}, rental.t.profile)
        job.refresh_from_db()
        self.assertEqual(job.detail["phase"], "paused")
        self.assertIn(reason, job.detail["message"])

    def test_intervention_blocks_until_resume_and_revocation_forgets(self):
        self.link(self.t)
        self.launch(self.t, "run")
        job, rental = self.claim()
        rental.prepare()
        rental.runner.pool_conflict = True
        self.complete(job, rental, 0)
        self.assertEqual(job.detail["phase"], "paused")
        self.t.refresh_from_db()
        self.assertEqual(send(self.client, url(self.t, "launch"), launch_data(self.t, "run")).status_code, 403)
        for action in ("resume", "revoke"):
            reply = send(self.client, url(self.t, "pool"), dict(action=action, revision=self.t.revision))
            self.assertEqual(reply.status_code, 200, reply.content)
            self.t.refresh_from_db()
        self.assertFalse(PoolCredential.objects.filter(tenant=self.t).exists())
        self.assertFalse(self.t.pool["saved"])
        self.assertIsNone(PoolSlot.objects.get().tenant_id)

    def test_unclaimed_legacy_job_cannot_rent_without_new_consent(self):
        pending = self.launch(self.t)
        self.t.pool.pop("automatic")
        self.t.save(update_fields=["handover"])
        with transaction.atomic():
            self.assertFalse(dispatch._claim("worker", 4, offer=self.cloud.offer()))
        pending.refresh_from_db()
        self.assertEqual(pending.result, "stopped")
        self.assertFalse(PoolSlot.objects.exists())
        self.save(self.t, "Rowan", "synthetic-replacement")
        self.assertTrue(self.t.pool["automatic"])

    def test_automatic_daily_only_and_no_auto_renew(self):
        self.link(self.t)
        name, data = self.cloud.submissions[0]
        self.assertEqual((name, data["goodId"], data["autoRenew"]), ("createMoneyOrder", 13, False))

    def test_pause_active_role_stops_while_retaining_closed_slot(self):
        self.link(self.t)
        self.launch(self.t, "run", 3)
        job, rental = self.claim()
        rental.prepare()
        self.t.refresh_from_db()
        reply = send(self.client, url(self.t, "pool"), dict(action="pause", revision=self.t.revision))
        self.assertEqual(reply.status_code, 200)
        rental.runner.pool_drain = True
        self.complete(job, rental, 1)
        self.assertFalse(job.active)
        self.assertEqual(job.result, "stopped")
        self.assertEqual(PoolSlot.objects.get().state, "idle")
        self.assertTrue(rental.t.pool["paused"])

    def test_duplicate_account_rejected_before_input_and_interruption_keeps_progress(self):
        self.link(self.t)
        self.save(self.other, "Rowan", "other-password", "incomplete")
        self.assertEqual(pool_secret.read(self.other), ["Reed", "synthetic-pass"])
        self.launch(self.t, "run", 3)
        job, rental = self.claim()
        jobs.persist(job, rental.runner, "progress", dict(job.detail, done=1), {}, self.t.profile)
        dispatch.fail_pool(job.pk, "worker")
        job.refresh_from_db()
        self.assertEqual(job.detail["done"], 1)
        self.assertEqual(job.detail["phase"], "paused")
        self.assertFalse(job.active)
        self.assertFalse(job.options)

    def test_expiring_slot_retired_before_another_battle(self):
        self.link(self.t)
        PoolSlot.objects.update(expires=timezone.now()+timedelta(minutes=3))
        task = self.launch(self.t, "run", 2)
        with transaction.atomic():
            self.assertEqual(dispatch._claim("worker", 4), [])
        self.assertEqual(PoolSlot.objects.get().state, "retired")
        task.refresh_from_db()
        self.assertTrue(task.active)
        self.assertEqual(task.detail["phase"], "waiting")
        self.assertEqual(len(self.cloud.submissions), 2)

    def test_missing_jev_key_neither_rents_nor_quarantines_a_verified_slot(self):
        for linked in (False, True):
            if linked:
                self.link(self.t)
            task = self.launch(self.t, "run")
            self.assertEqual(task.action, "run" if linked else "link")
            before = list(PoolSlot.objects.values())
            with patch.dict(os.environ, OPENROUTER_API_KEY=""), transaction.atomic():
                self.assertFalse(dispatch._claim("worker", 4, offer=self.cloud.offer()))
            task.refresh_from_db()
            self.assertFalse(task.active)
            self.assertEqual(task.result, "incomplete")
            self.assertIn("OpenRouter", task.detail["message"])
            self.assertEqual(list(PoolSlot.objects.values()), before)
            self.t.refresh_from_db()
            self.assertFalse(self.t.pool["paused"])

    def test_jev_preserves_requested_count_on_last_leg(self):
        self.link(self.t)
        task = self.launch(self.t, "run", 2)
        task.detail["done"] = 1
        task.save(update_fields=["detail"])
        with patch.dict(os.environ, OPENROUTER_API_KEY=""):
            job, _ = self.claim()
            with patch("portal.cloud_vision.prepare"), patch("portal.dispatch.Thread"), patch("portal.jobs.Runner"):
                runner, _ = dispatch._launch(job)
            self.assertEqual(runner.requested_count, 2)

    def test_initial_run_verifies_first_and_preserves_nonce(self):
        original = self.launch(self.t, "run", 3)
        job, rental = self.claim()
        self.assertEqual(job.action, "link")
        rental.prepare()
        self.assertEqual(rental.receive(time.monotonic()+1, None, None), ["Rowan", "synthetic-pass"])
        self.complete(job, rental)
        self.assertTrue(job.active)
        self.assertEqual((job.pk, job.action, job.result), (original.pk, "run", "pending"))
        self.assertEqual((job.detail["count"], job.detail["done"]), (3, 0))
        nxt, run = self.claim()
        self.assertEqual((nxt.pk, nxt.action), (original.pk, "run"))
        run.prepare()
        self.assertFalse(run.just_restored)
        self.complete(nxt, run, 3)
        self.assertEqual(nxt.detail["done"], 3)
        self.assertEqual(len(self.cloud.submissions), 2)
        replay = launch_data(self.t, "run", count=3, confirmed=True, nonce=str(original.request_key))
        self.assertEqual(send(self.client, url(self.t, "launch"), replay).json()["job"], str(original.pk))

    def test_same_alias_two_players_no_data_leak_and_cross_owner_restore(self):
        from django.contrib.auth.models import User
        first = self.client
        device = self.link(self.t)
        self.client = type(first)()
        self.client.force_login(User.objects.create_user("friend"))
        other = self.account("Luna", "主號")
        for client, target in ((first, other), (self.client, self.t)):
            self.assertEqual(client.get(url(target)).status_code, 404)
            self.assertEqual(send(client, url(target, "pool"),
                                  dict(action="remove", revision=target.revision)).status_code, 404)
            self.assertEqual(send(client, url(target, "launch"),
                                  launch_data(target, "sync", confirmed=True)).status_code, 404)
        self.assertEqual(send(self.admin, url(other, "pool"),
                              dict(action="remove", revision=other.revision)).status_code, 403)
        self.assertEqual(self.link(other), device)
        self.assertEqual(pool_secret.read(other)[0], "Luna")
        self.client = first
        self.launch(self.t, "run")
        job, rental = self.claim()
        rental.prepare()
        self.assertTrue(rental.just_restored)
        self.assertEqual(rental.receive(time.monotonic()+1, None, None)[0], "Rowan")
        self.complete(job, rental)
        self.assertEqual([s for s, _ in self.cloud.submissions],
                         ["createMoneyOrder", "clonePadBackup", "clonePadBackup", "clonePadBackup"])

    def test_update_retains_identity_and_forces_clean_relink(self):
        device = self.link(self.t)
        prior = bytes(self.t.signature)
        self.save(self.t, "Rowan", "new-pass")
        self.assertEqual(bytes(self.t.signature), prior)
        self.assertEqual(pool_secret.read(self.t), ["Rowan", "new-pass"])
        self.assertIsNone(self.t.device)
        self.assertFalse(self.t.pool["bound"])
        self.assertEqual(self.link(self.t), device)
        self.assertEqual([s for s, _ in self.cloud.submissions],
                         ["createMoneyOrder", "clonePadBackup", "clonePadBackup"])
        self.save(self.t, "new-code", "newer-pass")
        self.launch(self.t, "run")
        job, rental = self.claim()
        rental.prepare()
        tag = rental.runner.new_identity
        rental.runner.new_identity = type(tag)(cv.imencode(".png", cv.flip(tag.label, 1))[1].tobytes())
        self.complete(job, rental)
        self.assertFalse(job.active)
        self.assertEqual(job.result, "incomplete")
        self.assertEqual(bytes(rental.t.signature), prior)
        self.assertTrue(rental.t.pool["paused"])
        self.assertFalse(Job.objects.filter(action="run", tenant=self.t).exists())

    def test_requote_no_funds_and_later_success_without_second_task(self):
        from .provision import SetupError
        task = self.launch(self.t, "run", 2)
        with transaction.atomic():
            self.assertFalse(dispatch._claim("worker", 4, offer=dict(self.cloud.offer(), available=False)))
        self.assertFalse(PoolSlot.objects.exists())
        job, rental = self.claim()
        with patch.object(self.cloud, "day_offer", return_value=DayOffer(13, 100, 0, True)):
            with self.assertRaises(SetupError):
                rental.prepare()
        jobs.persist(job, rental.runner, "end", dict(job.detail, result="incomplete"), {}, self.t.profile)
        self.assertFalse(self.cloud.submissions)
        self.assertFalse(PoolSlot.objects.exists())
        task.refresh_from_db()
        self.assertTrue(task.active)
        self.assertTrue(task.options["afterLink"])
        self.assertEqual(task.detail["phase"], "waiting")
        nxt, rental = self.claim()
        self.assertEqual(nxt.pk, task.pk)
        rental.prepare()
        self.complete(nxt, rental)
        self.assertEqual(nxt.action, "run")
        self.assertEqual(len(self.cloud.submissions), 2)

    def test_ambiguous_purchase_never_replayed(self):
        from .provision import SetupError
        self.launch(self.t)
        job, rental = self.claim()
        self.cloud.lost_order = True
        with self.assertRaises(SetupError):
            rental.prepare()
        dispatch.fail_pool(job.pk, "worker")
        with transaction.atomic():
            self.assertFalse(dispatch._claim("worker", 4, offer=self.cloud.offer()))
        self.assertEqual(len(self.cloud.submissions), 1)
        self.assertTrue(PoolSlot.objects.get().receipt.get("submitted"))
        self.assertEqual(PoolSlot.objects.get().state, "quarantined")

    def test_simultaneous_tasks_single_outstanding_order_per_dispatch(self):
        self.launch(self.t)
        self.launch(self.other)
        first, one = self.claim()
        self.assertEqual(PoolSlot.objects.count(), 1)
        one.prepare()
        self.cloud.created = pad("second-paid-child")
        second, two = self.claim()
        two.prepare()
        self.assertNotEqual(one.t.device, two.t.device)
        self.complete(first, one)
        self.complete(second, two)
        self.assertEqual(PoolSlot.objects.filter(state="idle").count(), 2)
        self.assertEqual([n for n, _ in self.cloud.submissions].count("createMoneyOrder"), 2)

    def test_delete_wipes_credential_and_role_releases_reusable_device(self):
        device = self.link(self.t)
        response = send(self.client, url(self.t, "pool"), dict(action="remove", revision=self.t.revision))
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.client.get(url(self.t)).status_code, 404)
        self.assertEqual(self.admin.get(url(self.t)).status_code, 404)
        self.assertFalse(PoolCredential.objects.filter(tenant=self.t).exists())
        self.assertEqual(self.link(self.other), device)
        self.assertEqual(len(self.cloud.submissions), 3)

    def remove_account(self, *, pending=False):
        self.t.refresh_from_db()
        body = dict(action="remove", revision=self.t.revision)
        response = send(self.client, url(self.t, "pool"), body)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["ok"])
        self.assertEqual(response.json().get("removing", False), pending)
        if pending:
            self.t.refresh_from_db()
            self.assertTrue(self.t.pool["paused"])
            self.assertTrue(self.t.pool["removing"])
            self.assertTrue(PoolCredential.objects.filter(tenant=self.t).exists())

    def assert_removed(self, job):
        self.t.refresh_from_db()
        job.refresh_from_db()
        self.assertFalse(job.active)
        self.assertFalse(job.options)
        self.assertFalse(self.t.jobs.filter(active=True).exists())
        self.assertFalse(self.t.enabled)
        self.assertEqual(self.t.handover, {"removed": True})
        self.assertIsNone(self.t.device)
        self.assertIsNone(self.t.alias)
        self.assertIsNone(self.t.signature)
        self.assertIsNone(self.t.enrollee_id)
        self.assertFalse(self.t.profile or self.t.preferences or self.t.activities or self.t.phone_state)
        self.assertFalse(self.t.transitions.exists())
        self.assertFalse(PoolCredential.objects.filter(tenant=self.t).exists())
        self.assertFalse(PoolSlot.objects.filter(tenant=self.t).exists())
        self.assertEqual(self.client.get(url(self.t)).status_code, 404)
        self.assertEqual(self.admin.get(url(self.t)).status_code, 404)

    def unfinished_account(self):
        response = send(self.client, "/api/my-games", self.account_data("Unfinished", "待保存"))
        self.assertEqual(response.status_code, 200, response.content)
        t = Tenant.objects.get(pk=response.json()["id"])
        self.assertIn("pendingLookup", t.pool)
        return t

    def assert_reservation_cleared(self, t):
        t.refresh_from_db()
        self.assertNotIn("pendingLookup", t.pool)
        self.assertNotIn("lookupUntil", t.pool)
        self.assertFalse(t.jobs.filter(active=True).exists())
        # The abandoned code is immediately reusable, even before correcting this account.
        other = send(self.client, "/api/my-games", self.account_data("Unfinished", "重新新增"))
        self.assertIn("id", other.json())
        self.assertNotEqual(other.json()["id"], str(t.pk))
        self.save(t, "Corrected", "synthetic-pass")
        self.assertEqual(pool_secret.read(t)[0], "Corrected")
        self.assertFalse(PoolSlot.objects.exists())
        self.assertFalse(self.cloud.submissions)

    def test_queued_save_stop_releases_precheck_reservation(self):
        t = self.unfinished_account()
        task = self.launch(t, "credentials")
        self.assertTrue(dispatch.stop(task.pk, "stop"))
        self.assert_reservation_cleared(t)

    def test_revoke_releases_precheck_without_ever_launching_a_save(self):
        t = self.unfinished_account()
        response = send(self.client, url(t, "pool"), dict(action="revoke", revision=t.revision))
        self.assertEqual(response.status_code, 200, response.content)
        self.assert_reservation_cleared(t)

    def test_pause_cannot_restore_cancelled_save_reservation(self):
        t = self.unfinished_account()
        self.launch(t, "credentials")
        response = send(self.client, url(t, "pool"), dict(action="pause", revision=t.revision))
        self.assertEqual(response.status_code, 200, response.content)
        self.assert_reservation_cleared(t)

    def test_orphaned_save_releases_precheck_reservation(self):
        t = self.unfinished_account()
        task = self.launch(t, "credentials")
        with transaction.atomic():
            dispatch.lock()
            dispatch._claim("worker", 0)
        dispatch.fail_pool(task.pk, "worker")
        self.assert_reservation_cleared(t)

    def test_rejected_save_claim_releases_precheck_reservation(self):
        t = self.unfinished_account()
        self.launch(t, "credentials")
        t.revision += 1
        t.save(update_fields=["revision"])
        with transaction.atomic():
            dispatch.lock()
            self.assertFalse(dispatch._claim("worker", 0))
        self.assert_reservation_cleared(t)

    def test_remove_waiting_account_cancels_before_dispatch_or_purchase(self):
        job = self.launch(self.t, "run", 3)
        with transaction.atomic():
            self.assertFalse(dispatch._claim("worker", 1))
        job.refresh_from_db()
        self.assertEqual(job.detail["phase"], "waiting")
        self.remove_account()
        self.assert_removed(job)
        self.assertEqual((job.stop, job.result, job.detail["phase"]), ("stop", "stopped", "stopped"))
        with transaction.atomic():
            self.assertFalse(dispatch._claim("worker", 1, offer=self.cloud.offer()))
        self.assertFalse(PoolSlot.objects.exists())
        self.assertFalse(self.cloud.submissions)

    def test_remove_during_preview_cancels_without_waiting_for_a_worker(self):
        job = Job.objects.create(tenant=self.t, actor=self.u, action="preview",
                                 result="running", execution="worker", options={"revision": self.t.revision})
        self.remove_account()
        self.assert_removed(job)
        self.assertEqual((job.stop, job.result, job.detail["phase"]), ("stop", "stopped", "stopped"))
        self.assertFalse(PoolSlot.objects.exists())
        self.assertFalse(self.cloud.submissions)

    def test_remove_during_credential_save_revokes_challenge_and_disallows_late_write(self):
        self.launch(self.t, "credentials")
        with transaction.atomic():
            job, = dispatch._claim("worker", 0)
        job.options["transfer"] = {"token": "synthetic-offer"}
        job.save(update_fields=["options"])
        self.remove_account(pending=True)
        stopping = Job.objects.get(pk=job.pk)
        self.assertEqual(stopping.stop, "stop")
        self.assertNotIn("transfer", stopping.options)
        with patch.object(Delivery, "receive", return_value=["Late", "ignored-password"]), \
                patch("django.db.connections.close_all"):
            pool_secret.save_credentials(job, self.cloud.stop)
        self.assert_removed(job)
        self.assertEqual(job.result, "stopped")
        self.assertFalse(PoolSlot.objects.exists())
        self.assertFalse(self.cloud.submissions)

    def test_remove_finishes_if_credential_worker_exits_before_cleanup(self):
        self.launch(self.t, "credentials")
        with transaction.atomic():
            job, = dispatch._claim("worker", 0)
        self.remove_account(pending=True)
        Job.objects.filter(pk=job.pk).update(active=False, result="incomplete", options={})
        with transaction.atomic():
            dispatch._interrupted(dispatch.lock())
        self.assert_removed(job)
        self.assertEqual(job.result, "stopped")

    def test_heartbeat_recovers_removal_only_after_job_and_dispatcher_exit(self):
        self.launch(self.t, "credentials")
        with transaction.atomic():
            row = dispatch.lock()
            job, = dispatch._claim("worker", 0)
            row.execution = ""
            row.save(update_fields=["execution"])
        self.remove_account(pending=True)
        dispatch.check_heartbeat()
        self.assertTrue(PoolCredential.objects.filter(tenant=self.t).exists())

        row.execution = "worker"
        row.save(update_fields=["execution"])
        Job.objects.filter(pk=job.pk).update(active=False, result="incomplete", options={})
        dispatch.check_heartbeat()
        self.assertTrue(PoolCredential.objects.filter(tenant=self.t).exists())

        row.execution = ""
        row.save(update_fields=["execution"])
        dispatch.check_heartbeat()
        self.assert_removed(job)
        self.assertEqual(job.result, "stopped")
        self.assertTrue(PoolCredential.objects.filter(tenant=self.other).exists())
        self.assertFalse(self.cloud.submissions)

    def test_remove_running_account_waits_for_close_then_restores_for_next_account(self):
        device = self.link(self.t)
        self.t.transitions.create(scope="test", cue="home", action="tap", successor="menu", vector=b"sample")
        self.launch(self.t, "run", 3)
        job, rental = self.claim()
        rental.prepare()
        self.remove_account(pending=True)
        self.remove_account(pending=True)
        self.assertTrue(self.t.signature)
        stopping = Job.objects.get(pk=job.pk)
        self.assertTrue(stopping.active)
        self.assertEqual(stopping.stop, "stop")
        self.assertEqual(PoolSlot.objects.get(job=job, tenant=self.t).state, "busy")
        self.launch(self.other)
        with transaction.atomic():
            self.assertFalse(dispatch._claim("worker", 1))
        # A late successful checkpoint at the lease boundary must not schedule another run.
        rental.runner.pool_drain = True
        self.complete(job, rental, 1)
        self.assert_removed(job)
        self.assertEqual(job.result, "stopped")
        slot = PoolSlot.objects.get()
        self.assertEqual((slot.state, slot.job_id, slot.tenant_id), ("idle", None, None))
        nxt, second = self.claim()
        self.assertEqual(nxt.tenant_id, self.other.pk)
        self.assertFalse(nxt.options["rentVmos"])
        second.prepare()
        self.assertTrue(second.just_restored)
        self.assertEqual(second.t.device, device)
        self.assertEqual(second.receive(time.monotonic()+1, None, None), ["Reed", "synthetic-pass"])
        self.complete(nxt, second)
        self.assertEqual(nxt.result, "success")
        self.assertEqual([name for name, _ in self.cloud.submissions],
                         ["createMoneyOrder", "clonePadBackup", "clonePadBackup"])

    def test_remove_during_unverified_link_quarantines_without_starting_run(self):
        self.launch(self.t, "run", 3)
        job, rental = self.claim()
        self.assertTrue(job.options["afterLink"])
        rental.prepare()
        rental.update(transfer_sent=True)
        self.remove_account(pending=True)
        detail = dict(job.detail, result="stopped", done=0, phase="off")
        jobs.persist(job, rental.runner, "end", detail, {"state": "leased"}, rental.t.profile)
        self.assert_removed(job)
        self.assertFalse(self.t.jobs.filter(action="run").exists())
        slot = PoolSlot.objects.get()
        self.assertEqual((slot.state, slot.job_id, slot.tenant_id), ("quarantined", None, None))
        self.launch(self.other)
        with transaction.atomic():
            self.assertFalse(dispatch._claim("worker", 1))
        self.assertEqual(len(self.cloud.submissions), 2)

    def test_remove_forgets_prior_recovery_grant_without_releasing_quarantine(self):
        slot = self.failed_binding()
        self.assertIn("retryFor", slot.receipt)
        self.remove_account()
        slot.refresh_from_db()
        self.assertNotIn("retryFor", slot.receipt)
        self.assertEqual(slot.state, "quarantined")
        self.assertFalse(PoolCredential.objects.filter(tenant=self.t).exists())

    def test_remove_verified_account_with_uncertain_close_keeps_device_quarantined(self):
        self.link(self.t)
        self.launch(self.t, "run")
        job, rental = self.claim()
        rental.prepare()
        self.remove_account(pending=True)
        rental.runner.pool_closed = False
        self.complete(job, rental)
        self.assert_removed(job)
        self.assertEqual(PoolSlot.objects.get().state, "quarantined")
        self.launch(self.other)
        with transaction.atomic():
            self.assertFalse(dispatch._claim("worker", 1))

    def test_remove_interrupted_run_ignores_late_worker_success(self):
        self.link(self.t)
        self.launch(self.t, "run", 3)
        job, rental = self.claim()
        rental.prepare()
        self.remove_account(pending=True)
        dispatch.fail_pool(job.pk, "worker")
        self.assert_removed(Job.objects.get(pk=job.pk))
        self.complete(job, rental, 1)
        self.assert_removed(job)
        self.assertEqual(PoolSlot.objects.get().state, "quarantined")
        self.assertEqual(len(self.cloud.submissions), 2)

    def test_remove_after_order_submission_records_late_device_without_restoring(self):
        from .provision import SetupError
        self.launch(self.t)
        job, rental = self.claim()
        order = rental.buy()
        self.remove_account(pending=True)
        rental.locate(order)
        with self.assertRaises(SetupError):
            rental.update(clone_sent=True)
        dispatch.fail_pool(job.pk, "worker")
        self.assert_removed(job)
        slot = PoolSlot.objects.get()
        self.assertTrue(slot.device)
        self.assertEqual(slot.state, "quarantined")
        self.assertEqual([name for name, _ in self.cloud.submissions], ["createMoneyOrder"])

    def test_only_owner_with_current_revision_can_remove_active_account(self):
        from django.contrib.auth.models import User
        self.launch(self.t)
        job, rental = self.claim()
        rental.prepare()
        self.t.refresh_from_db()
        stranger = type(self.client)()
        stranger.force_login(User.objects.create_user("stranger"))
        data = dict(action="remove", revision=self.t.revision)
        endpoint = url(self.t, "pool")
        self.assertEqual(send(stranger, endpoint, data).status_code, 404)
        self.assertEqual(send(self.admin, endpoint, data).status_code, 403)
        self.assertEqual(send(self.client, endpoint, dict(data, revision=self.t.revision-1)).status_code, 409)
        job.refresh_from_db()
        self.assertTrue(job.active)
        self.assertFalse(job.stop)
        self.complete(job, rental)
        self.assertEqual(job.result, "success")
        self.assertEqual(pool_secret.read(rental.t), ["Rowan", "synthetic-pass"])

    def test_legacy_last_binder_only_can_opt_in_without_recycling_original(self):
        from .imports import occupied
        old = self.grant.tenant
        old.device, old.label, old.provider = "prior-device", "original", "vmos"
        old.signature = synthetic_identity().raw
        old.handover = {"vmos": {"imported": True, "expires": timezone.now().isoformat()}}
        old.save()
        Job.objects.create(tenant=old, actor=self.u, action="link", result="success", active=False)
        self.assertTrue(self.client.get(url(old)).json()["canAutomate"])
        params = dict(action="automate", revision=old.revision, confirmed=True)
        self.assertEqual(send(self.admin, url(old, "pool"), params).status_code, 403)
        self.assertEqual(send(self.client, url(old, "pool"), params).status_code, 200)
        old.refresh_from_db()
        self.assertIn("prior-device", occupied())
        self.assertFalse(PoolSlot.objects.exists())
        self.assertEqual(send(self.client, url(old, "pool"),
                              dict(action="revoke", revision=old.revision)).status_code, 200)
        old.refresh_from_db()
        self.assertFalse(old.pool)
        self.assertEqual(old.device, "prior-device")

    def test_reset_revokes_without_reassigning_owned_game(self):
        pending = send(self.client, "/api/my-games", self.account_data("Birch", "待保存")).json()["id"]
        self.launch(self.t)
        answer = send(self.admin, "/api/admin/users", dict(id=self.u.pk, role="user",
                      active=True, reset=True, tenants=[]))
        self.assertEqual(answer.status_code, 200)
        self.assertFalse(PoolCredential.objects.filter(tenant__owner=self.u).exists())
        self.assertNotIn("pendingLookup", Tenant.objects.get(pk=pending).pool)
        self.t.refresh_from_db()
        self.assertTrue(self.t.pool["paused"])
        self.assertFalse(self.t.pool["saved"])
        self.assertEqual(self.t.owner_id, self.u.pk)
        self.assertFalse(Job.objects.filter(active=True).exists())

    def test_dispatch_waits_for_quote_then_uses_worker_inventory(self):
        from threading import Event
        from .models import Dispatch

        task = self.launch(self.t)
        class Inline:
            def __init__(self, *, target, args, name):
                self.work = lambda: target(*args)
            def is_alive(self):
                return False
            def start(self):
                self.work()
            def join(self):
                pass

        ticks = []
        def tick(_):
            ticks.append(1)
            self.assertLess(len(ticks), 8)

        def fake_worker(job):
            self.assertEqual(job.pk, task.pk)
            self.assertTrue(job.options["rentVmos"])
            self.assertEqual(job.execution, "cloud")
            rental = Rental(job.tenant, SimpleNamespace(stop=self.cloud.stop, action=job.action,
                            execution=job.execution, job_id=job.pk, tenant=job.tenant, update=Mock(),
                            new_identity=synthetic_identity(), activities=None, quests={}, pool_closed=True),
                            self.cloud)
            rental.prepare()
            self.complete(job, rental)
            return None

        stop = Event()
        with patch.object(stop, "wait", side_effect=tick), patch("portal.dispatch.Thread", Inline), patch("portal.dispatch.close_old_connections"), \
                patch("portal.vmos_runtime.Client.worker", return_value=self.cloud), \
                patch("portal.dispatch._launch", side_effect=fake_worker), patch("django.db.connections.close_all"):
            dispatch.serve("cloud", stop, pause=0)
        self.assertEqual(Dispatch.objects.get().execution, "")
        self.assertEqual(Job.objects.get(pk=task.pk).result, "success")
        self.assertEqual(len(self.cloud.submissions), 2)
