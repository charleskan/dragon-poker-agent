from datetime import timedelta
import json
import os
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import cv2 as cv
import numpy as np
from django.contrib.auth.models import User
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.utils import timezone

from drapo.device import PACKAGE, decode
from drapo.registration import Unrecognized
from . import dispatch, jobs, lookup, pool_secret
from .http import Problem
from .models import Audit, Dispatch, Job, MasterImage, PoolCredential, PoolSlot, Tenant
from .pool_api import new_pool
from .test_vmos_cloud import Offline, pad
from .tests import fixtures, launch_data, send, synthetic_identity, url
from .vmos import DayOffer, InventoryError
from .vmos_runtime import Rental, VMOS, fingerprint


@override_settings(CLOUD=True, LOCAL=False, COMPONENT="worker")
class PoolTest(TestCase):
    def setUp(self):
        fixtures(self)
        self.cloud = Offline()
        self.enterContext(patch.dict(os.environ, DRAPO_COMPONENT="worker", OPENROUTER_API_KEY="synthetic",
                                    DRAPO_TRANSFER_LOOKUP_KEY="ab" * 32,
                                    VMOS_CREDENTIALS=json.dumps({"secret": "synthetic" * 5, "backup": self.cloud.backup})))
        self.invoke = self.enterContext(patch("portal.dispatch.invoke"))
        self.enterContext(patch("portal.cloud_vision.reader_available", return_value=True))
        self.t = self.account("Rowan", "主號")
        self.other = self.account("Reed", "小號")

    @staticmethod
    def account_data(code, alias):
        return dict(alias=alias, nonce=str(uuid4()), code=code, password="synthetic-pass", confirmed=True)

    def account(self, code, alias):
        response = send(self.client, "/api/my-games", self.account_data(code, alias), secure=True)
        self.assertEqual(response.status_code, 200, response.content)
        t = Tenant.objects.get(pk=response.json()["id"])
        self.assertEqual(response.json(), {"id": str(t.pk), "saved": True})
        return t

    @staticmethod
    def edit_data(t, code, password):
        return dict(action="save", revision=t.revision, code=code, password=password, confirmed=True)

    def save(self, t, code, password):
        t.refresh_from_db()
        response = send(self.client, url(t, "pool"), self.edit_data(t, code, password), secure=True)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), {"id": str(t.pk), "saved": True})
        t.refresh_from_db()

    def launch(self, t, action="sync", count=1, **selection):
        t.refresh_from_db()
        body = launch_data(t, action, count=count, confirmed=True)
        body.update(selection)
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
                              pool_closed=True, upgrade=job.options.get("upgrade") is True)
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

    def test_reconcile_unassigned_order_without_another_purchase(self):
        from . import pool
        self.launch(self.t)
        job, rental = self.claim()
        rental.buy()
        order = rental.lease["order"]
        pool.quarantine(job)
        job.active = False
        job.save()
        slot = PoolSlot.objects.get(pk=job.options["slot"])
        self.assertTrue(pool.unassigned_order(slot))
        self.assertIsNone(pool._pending_order(PoolSlot.objects.all(), User.objects.create_user("outsider"), timezone.now()))
        slot.receipt["clone_sent"] = True
        self.assertFalse(pool.unassigned_order(slot))
        self.t.refresh_from_db()
        self.t.pool["paused"] = False
        pool.update(self.t)
        self.launch(self.t)
        retry, rental = self.claim()
        self.assertFalse(retry.options["rentVmos"])
        self.assertEqual(rental.lease["order"], order)
        rental.prepare()
        self.assertEqual(sum(name == "createMoneyOrder" for name, _ in self.cloud.submissions), 1)

    def test_one_web_request_saves_directly_without_worker_job_or_leaking_credentials(self):
        with self.settings(COMPONENT="web"), patch.dict(os.environ, DRAPO_COMPONENT="web", VMOS_CREDENTIALS=""), \
                patch("requests.Session.request", side_effect=AssertionError("unexpected HTTP")):
            t = self.account("AspenSecret42", "Solo")
            with self.assertRaises(Unrecognized):
                pool_secret.read(t)
        self.assertEqual((t.owner, t.alias, t.character), (self.u, "Solo", ""))
        self.assertTrue(t.pool["saved"] and t.pool["automatic"])
        self.assertFalse(t.pool["bound"] or t.device)
        self.assertNotIn("pendingLookup", t.pool)
        self.assertNotIn("lookupUntil", t.pool)
        record = PoolCredential.objects.get(tenant=t)
        self.assertEqual((record.transfer_code, record.transfer_password), ("AspenSecret42", "synthetic-pass"))
        self.assertEqual((record.grant, record.lookup_tag), (t.pool["grant"], lookup.for_code("AspenSecret42")))
        self.assertIsNone(record.account_tag)
        self.assertIsNone(record.sealed)
        self.assertEqual(pool_secret.read(t), ["AspenSecret42", "synthetic-pass"])
        cards = self.client.get("/api/games").json()["games"]
        card, = [item for item in cards if item["id"] == str(t.pk)]
        self.assertEqual((card["name"], card["character"]), ("Solo", "Solo"))
        for projection in (card, self.client.get(url(t)).json(), self.admin.get(url(t)).json(),
                           self.client.get("/api/console").json(), self.admin.get("/api/console").json()):
            for private in (record.transfer_code, record.transfer_password, record.lookup_tag,
                            record.grant, "poolConsent"):
                self.assertNotIn(private, str(projection))
        for private in (record.transfer_code, record.transfer_password, record.lookup_tag):
            self.assertNotIn(private, str(t.handover))
            self.assertNotIn(private, str(list(Audit.objects.values())))
        self.assertFalse(Job.objects.exists() or PoolSlot.objects.exists() or self.cloud.submissions)
        self.invoke.assert_not_called()

    def test_same_nonce_cannot_create_twice_or_overwrite_a_later_edit(self):
        data = self.account_data("Aspen", "Solo")
        before = Tenant.objects.count()
        first = send(self.client, "/api/my-games", data)
        self.assertEqual(first.status_code, 200, first.content)
        t = Tenant.objects.get(pk=first.json()["id"])
        self.assertEqual(send(self.client, "/api/my-games", data).json(), first.json())
        for conflict in (dict(data, alias="New"), dict(data, code="Pine"), self.account_data("Pine", "solo")):
            self.assertEqual(send(self.client, "/api/my-games", conflict).status_code, 409)
        self.save(t, "Aspen", "updated-password")
        revision = t.revision
        self.assertEqual(send(self.client, "/api/my-games", data).status_code, 409)
        t.refresh_from_db()
        self.assertEqual(t.revision, revision)
        self.assertEqual(pool_secret.read(t), ["Aspen", "updated-password"])
        self.assertEqual(Tenant.objects.count(), before + 1)
        self.assertFalse(Job.objects.exists() or PoolSlot.objects.exists())

    def test_duplicate_create_or_edit_identifies_only_own_account_and_never_overwrites(self):
        before = Tenant.objects.count()
        create = dict(self.account_data("Rowan", "分身"), password="other-password")
        edit = self.edit_data(self.other, "Rowan", "other-password")
        for endpoint, body in (("/api/my-games", create), (url(self.other, "pool"), edit)):
            reply = send(self.client, endpoint, body)
            self.assertEqual(reply.status_code, 200, reply.content)
            self.assertEqual(reply.json(), {"duplicateAccount": str(self.t.pk)})
        self.assertEqual(Tenant.objects.count(), before)
        self.assertEqual(pool_secret.read(self.t), ["Rowan", "synthetic-pass"])
        self.assertEqual(pool_secret.read(self.other), ["Reed", "synthetic-pass"])
        self.assertFalse(Job.objects.exists() or PoolSlot.objects.exists() or self.cloud.submissions)

    def test_other_player_cannot_discover_or_overwrite_a_saved_account(self):
        self.client.force_login(User.objects.create_user("friend"))
        own = self.account("FriendCode", "Another")
        before = Tenant.objects.count()
        create = dict(self.account_data("Rowan", "Solo"), password="other-password")
        edit = self.edit_data(own, "Rowan", "other-password")
        for endpoint, body in (("/api/my-games", create), (url(own, "pool"), edit)):
            denied = send(self.client, endpoint, body)
            self.assertEqual(denied.status_code, 409, denied.content)
            self.assertEqual(set(denied.json()), {"error"})
            for private in (str(self.t.pk), self.t.alias, self.u.username, "Rowan", "other-password",
                            lookup.for_code("Rowan")):
                self.assertNotIn(private, denied.json()["error"])
        direct = self.edit_data(self.t, "NewCode", "other-password")
        self.assertEqual(send(self.client, url(self.t, "pool"), direct).status_code, 404)
        self.assertEqual(send(self.admin, url(self.t, "pool"), direct).status_code, 403)
        self.assertEqual(Tenant.objects.count(), before)
        self.assertEqual(pool_secret.read(self.t), ["Rowan", "synthetic-pass"])
        self.assertEqual(pool_secret.read(own), ["FriendCode", "synthetic-pass"])
        self.assertFalse(Job.objects.exists() or PoolSlot.objects.exists() or self.cloud.submissions)

    def test_creation_and_edit_require_valid_values_and_explicit_consent(self):
        create = self.account_data("Aspen", "Solo")
        edit = self.edit_data(self.t, "Aspen", "new-password")
        before = Tenant.objects.count()
        for endpoint, data in (("/api/my-games", create), (url(self.t, "pool"), edit)):
            for field in ("code", "password", "confirmed"):
                self.assertEqual(send(self.client, endpoint, {k: v for k, v in data.items()
                                                              if k != field}).status_code, 400)
            for field in ("code", "password"):
                for value in ("", " ", "abc def", "pass\n", "王", "x" * 97, None, True, 123, []):
                    with self.subTest(field=field, value=value):
                        response = send(self.client, endpoint, dict(data, **{field: value}))
                        self.assertEqual(response.status_code, 400, response.content)
            for invalid in (dict(data, confirmed=False), dict(data, confirmed=1),
                            dict(data, character="Claimed"), dict(data, lookup="a" * 64)):
                self.assertEqual(send(self.client, endpoint, invalid).status_code, 400)
        for invalid in (dict(create, nonce="bad"), dict(create, alias="  "), dict(create, alias="x" * 49),
                        dict(create, alias=1), {k: v for k, v in create.items() if k != "nonce"},
                        {k: v for k, v in create.items() if k != "alias"}):
            self.assertEqual(send(self.client, "/api/my-games", invalid).status_code, 400)
        self.assertEqual(Tenant.objects.count(), before)
        self.assertEqual(pool_secret.read(self.t), ["Rowan", "synthetic-pass"])
        self.assertFalse(Job.objects.exists() or PoolSlot.objects.exists())
        self.save(self.t, "!" * 96, "~" * 96)
        self.assertEqual(pool_secret.read(self.t), ["!" * 96, "~" * 96])

    def legacy_credential(self, t, code, *, indexed=True):
        cipher, _, aad = pool_secret.keys(t)
        nonce = os.urandom(12)
        sealed = nonce + cipher.encrypt(nonce, json.dumps([code, "legacy-pass"]).encode(), aad)
        PoolCredential.objects.filter(tenant=t).delete()
        PoolCredential.objects.create(tenant=t, account_tag="b" * 64, sealed=sealed,
                                      lookup_tag=lookup.for_code(code) if indexed else None)

    def test_save_unavailable_without_lookup_key_or_complete_index(self):
        before = Tenant.objects.count(), Job.objects.count()
        data = self.account_data("Aspen", "Solo")
        with patch.dict(os.environ, DRAPO_TRANSFER_LOOKUP_KEY=""):
            unavailable = send(self.client, "/api/my-games", data)
        self.assertEqual(unavailable.status_code, 503, unavailable.content)
        self.assertEqual((Tenant.objects.count(), Job.objects.count()), before)
        self.legacy_credential(self.other, "Reed", indexed=False)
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

    def test_paused_owner_can_save_and_replay_cannot_overwrite_the_new_grant(self):
        pause = dict(action="pause", revision=self.t.revision)
        self.assertEqual(send(self.client, url(self.t, "pool"), pause).status_code, 200)
        self.t.refresh_from_db()
        old = PoolCredential.objects.get(tenant=self.t)
        stale = self.edit_data(self.t, "Replaced", "ignored-password")
        with self.settings(COMPONENT="web"), patch.dict(os.environ, DRAPO_COMPONENT="web", VMOS_CREDENTIALS=""):
            self.save(self.t, "Rowan", "updated-password")
        current = PoolCredential.objects.get(tenant=self.t)
        self.assertEqual(current.lookup_tag, old.lookup_tag)
        self.assertNotEqual(current.grant, old.grant)
        self.assertEqual(current.grant, self.t.pool["grant"])
        self.assertEqual(current.transfer_password, "updated-password")
        self.assertEqual(send(self.client, url(self.t, "pool"), stale).status_code, 409)
        self.assertEqual(pool_secret.read(self.t), ["Rowan", "updated-password"])
        self.assertFalse(Job.objects.exists() or PoolSlot.objects.exists() or self.cloud.submissions)
        self.invoke.assert_not_called()

    def test_save_is_blocked_for_queued_and_running_work_without_disturbing_it(self):
        queued = self.launch(self.t)
        prior = self.t.pool["grant"]
        form = self.edit_data(self.t, "OtherCode", "ignored-password")
        self.assertEqual(send(self.client, url(self.t, "pool"), form).status_code, 409)
        job, rental = self.claim()
        self.assertEqual(queued.pk, job.pk)
        form["revision"] = rental.t.revision
        self.assertEqual(send(self.client, url(self.t, "pool"), form).status_code, 409)
        self.t.refresh_from_db()
        self.assertEqual(self.t.pool["grant"], prior)
        self.assertEqual(pool_secret.read(self.t), ["Rowan", "synthetic-pass"])
        self.assertEqual(Job.objects.get(active=True).pk, queued.pk)
        self.assertEqual(PoolSlot.objects.get().job_id, queued.pk)
        self.assertFalse(self.cloud.submissions)

    def test_save_constraint_race_rolls_back_creation_and_edit(self):
        device = self.link(self.t)
        previous = list(PoolSlot.objects.values())
        before = Tenant.objects.count()
        original = self.t.handover, self.t.revision
        with patch.object(PoolCredential, "save", side_effect=IntegrityError("synthetic collision")):
            create = send(self.client, "/api/my-games", self.account_data("Race", "Solo"))
            edit = send(self.client, url(self.t, "pool"), self.edit_data(self.t, "Race", "new-password"))
        self.assertEqual((create.status_code, edit.status_code), (409, 409))
        self.t.refresh_from_db()
        self.assertEqual((self.t.handover, self.t.revision), original)
        self.assertEqual(self.t.device, device)
        self.assertEqual(list(PoolSlot.objects.values()), previous)
        self.assertEqual(Tenant.objects.count(), before)
        self.assertEqual(pool_secret.read(self.t), ["Rowan", "synthetic-pass"])
        self.assertEqual(Job.objects.count(), 1)
        self.assertEqual(len(self.cloud.submissions), 2)

    def test_storage_constraint_rejects_partial_direct_or_mixed_records(self):
        for change in (dict(transfer_password=None), dict(transfer_code=None), dict(grant=None),
                       dict(lookup_tag=None), dict(sealed=b"unexpected", account_tag="b" * 64)):
            with self.subTest(field=next(iter(change))), self.assertRaises(IntegrityError), transaction.atomic():
                PoolCredential.objects.filter(tenant=self.t).update(**change)
        self.assertEqual(pool_secret.read(self.t), ["Rowan", "synthetic-pass"])

    def test_legacy_ciphertext_remains_worker_readable_until_owner_resaves(self):
        self.legacy_credential(self.t, "Rowan")
        self.assertEqual(pool_secret.read(self.t), ["Rowan", "legacy-pass"])
        duplicate = send(self.client, "/api/my-games", self.account_data("Rowan", "Duplicate"))
        self.assertEqual(duplicate.json(), {"duplicateAccount": str(self.t.pk)})
        self.save(self.t, "Rowan", "new-password")
        direct = PoolCredential.objects.get(tenant=self.t)
        self.assertIsNone(direct.sealed)
        self.assertIsNone(direct.account_tag)
        self.assertEqual(pool_secret.read(self.t), ["Rowan", "new-password"])
        self.assertFalse(Job.objects.exists() or PoolSlot.objects.exists())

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

    def publish_image(self, code=321, game="6.7.8", generation=1):
        from .master import _seal
        self.cloud.backup = f"worker-only-backup-{generation}"
        image = _seal("image", dict(version_code=code, game_version=game, generation=generation,
                                    template=fingerprint(self.cloud.backup), name="private-label"))
        row, _ = MasterImage.objects.update_or_create(pk=1, defaults=dict(state="ready", current=image))
        return row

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
        self.save(self.t, "Rowan", "new-password")
        self.assertEqual(pool_secret.read(self.t), ["Rowan", "new-password"])
        self.assertFalse(Job.objects.exists() or PoolSlot.objects.exists())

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

    def claim_upgrade(self):
        self.publish_image(320, "6.7.7")
        self.link(self.t)
        self.publish_image(generation=2)
        self.launch(self.t)
        job, rental = self.claim()
        self.assertTrue(rental.runner.upgrade)
        rental.prepare()
        self.assertFalse(rental.just_restored)
        return job, rental

    def test_known_old_build_checks_android_once_before_restoring_the_same_order(self):
        _, rental = self.claim_upgrade()
        order = rental.lease["order"]
        with patch("portal.vmos_runtime.handset") as adb:
            adb.return_value.__exit__.side_effect = lambda *_: self.assertEqual(len(self.cloud.submissions), 2)
            phone = adb.return_value.__enter__.return_value
            phone.cmd.return_value = b"versionName=6.7.7\nversionCode=320\n"
            self.assertEqual(VMOS(rental.t, rental.runner).prepare_image(rental), ("6.7.8", 321))
        adb.return_value.__exit__.assert_called_once_with(None, None, None)
        phone.cmd.assert_called_once_with("shell", "dumpsys", "package", PACKAGE)
        self.assertEqual([name for name, body in self.cloud.submissions],
                         ["createMoneyOrder", "clonePadBackup", "clonePadBackup"])
        self.assertEqual(rental.lease["order"], order)
        self.assertTrue(rental.runner.vmos_transfer and rental.just_restored)
        self.assertNotIn("verified", rental.lease)

    def test_manual_upgrade_is_remembered_without_downgrade_or_another_probe(self):
        job, rental = self.claim_upgrade()
        with patch("portal.vmos_runtime.handset") as adb:
            phone = adb.return_value.__enter__.return_value
            phone.cmd.return_value = b"versionName=6.7.9\nversionCode=322\n"
            self.assertIsNone(VMOS(rental.t, rental.runner).prepare_image(rental))
            self.assertEqual(rental.lease["installed_code"], 322)
            self.complete(job, rental)
            self.launch(self.t, "events")
            _, again = self.claim()
            self.assertFalse(again.runner.upgrade)
            again.prepare()
            self.assertIsNone(VMOS(again.t, again.runner).prepare_image(again))
        phone.cmd.assert_called_once_with("shell", "dumpsys", "package", PACKAGE)
        self.assertTrue(again.lease["verified"])
        self.assertEqual(len(self.cloud.submissions), 2)

    def test_unreadable_android_build_does_not_authorize_overwriting_an_old_lease(self):
        from .pool import RecoveryRequired
        _, rental = self.claim_upgrade()
        before = rental.lease.copy()
        with patch("portal.vmos_runtime.handset") as adb:
            adb.return_value.__enter__.return_value.cmd.return_value = b""
            with self.assertRaises(RecoveryRequired):
                VMOS(rental.t, rental.runner).prepare_image(rental)
        self.assertEqual(rental.lease, before)
        self.assertEqual(len(self.cloud.submissions), 2)

    def test_consent_spending_and_opaque_slot(self):
        self.assertEqual(send(self.admin, "/api/admin/pool/capacity", {}).status_code, 404)
        legacy = launch_data(self.t, "credentials", poolConsent=self.t.pool["grant"], confirmed=True)
        self.assertEqual(send(self.client, url(self.t, "launch"), legacy).status_code, 400)
        self.assertEqual(self.client.get("/api/admin/pool").status_code, 403)
        self.assertFalse(PoolSlot.objects.exists())
        self.assertFalse(self.cloud.submissions)
        self.link(self.t)
        self.assertEqual(pool_secret.read(self.t), ["Rowan", "synthetic-pass"])
        self.assertIsNone(PoolCredential.objects.get(tenant=self.t).sealed)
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

    def test_mcp_test_run_uses_only_bound_slot_and_does_not_migrate(self):
        grant = SimpleNamespace(user_id=self.u.pk, tenant_id=self.t.pk, pool_grant=None, stage_ids=["grass"], rounds=3, job_ids=[])
        nonce = uuid4()

        def start():
            return jobs.start_test_run(self.u, self.t.pk, "grass", 3, nonce, grant)

        with self.assertRaises(Problem):
            start()
        self.assertFalse(Job.objects.exists())
        self.link(self.t)
        self.t.preferences = {"deckGroup": 4, "spGroup": 2}
        self.t.save(update_fields=["preferences"])
        orders = list(self.cloud.submissions)
        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            task = start()
            grant.job_ids.append(str(task.pk))
        self.assertEqual(callbacks.count(dispatch.wake), 1)
        self.assertEqual((task.detail["deckGroup"], task.detail["spGroup"]), (4, 2))
        self.assertEqual(task.options["sameSlot"], str(PoolSlot.objects.get().pk))
        self.assertEqual(start().pk, task.pk)
        job, rental = self.claim()
        self.assertFalse(job.options["rentVmos"] or job.options["vmosTransfer"])
        rental.runner.same_slot = job.options["sameSlot"]
        rental.prepare()
        rental.runner.pool_drain = True
        self.complete(job, rental, 1)
        self.assertRegex(job.detail["worker_version"], r"^[0-9a-f]{64}$")
        self.assertEqual((job.active, job.result, job.detail["done"]), (False, "incomplete", 1))
        self.assertEqual(self.cloud.submissions, orders)
        self.assertEqual(start().pk, job.pk)

    def test_worker_control_requires_one_verified_native_session_and_a_clean_dispatch(self):
        from scripts.vmos_android import V08

        self.link(self.t)
        grant = SimpleNamespace(user_id=self.u.pk, tenant_id=self.t.pk, pool_grant=self.t.pool["grant"],
                                stage_ids=["grass"], rounds=1, job_ids=[])
        task = jobs.start_test_run(self.u, self.t.pk, "grass", 1, uuid4(), grant)
        self.claim()
        for case in ("ok", "incomplete", "retry", "absent", "wrapped", "reentry", "stale", "slot", "mixed",
                     "prior", "redispatch", "operator", "ready", "store_requested", "play_resume", "command",
                     "stop", "agent", "inputs", "conflict", "unclosed"):
            with self.subTest(case=case), transaction.atomic():
                job = Job.objects.select_related("tenant").get(pk=task.pk)
                runner = jobs.Runner(job.tenant, "run")
                runner.job_id, runner.execution = job.pk, job.execution
                runner.trace_selection, runner.leg_count, runner.round_offset = True, 1, 0
                runner.update, runner.set_device = Mock(), Mock()
                rental = Rental(job.tenant, runner, self.cloud)
                args = SimpleNamespace(router=runner.router, runs=1, vmos_until=time.monotonic()+1200,
                                       quest_entry=SimpleNamespace(event=False))
                phone = SimpleNamespace() if case == "wrapped" else V08("synthetic", "synthetic")
                phone.foreground = Mock(return_value=PACKAGE)
                with patch("portal.vmos_update.check_prompt"), patch("portal.vmos_runtime.run_live", return_value=1):
                    if case != "absent":
                        VMOS(job.tenant, runner).session(phone, rental, args, None, runner.stop)
                    if case == "reentry":
                        VMOS(job.tenant, runner).session(phone, rental, args, None, runner.stop)
                runner.pool_closed = case != "unclosed"
                runner.pool_conflict = case == "conflict"
                if case == "retry":
                    job.detail["retryOf"] = str(uuid4())
                if case == "prior":
                    job.detail["sent"] = 1
                if case == "redispatch":
                    job.detail["routes"] = {}
                if case == "mixed":
                    job.detail["worker_version"] = "other"
                if case == "slot":
                    job.options["slot"] = str(uuid4())
                if case == "stale":
                    runner.execution = "changed"
                if case == "agent":
                    runner.router.agent = object()
                if case == "operator":
                    runner.operator_receipt = {}
                if case in ("ready", "store_requested", "play_resume", "stop"):
                    getattr(runner, case).set()
                if case == "command":
                    Job.objects.filter(pk=job.pk).update(command="home")
                data = dict(id="grass", phase="off", done=int(case != "incomplete"), workerControl="vmos_session_v1",
                            routes=dict(agentInputs=int(case == "inputs")),
                            result="incomplete" if case == "incomplete" else "success")
                for kind in ("progress", "end"):
                    jobs.persist(job, runner, kind, data, {"state": "leased"}, job.tenant.profile)
                    stored = Job.objects.get(pk=job.pk).detail
                    if kind == "end" and case in ("ok", "retry", "incomplete"):
                        self.assertEqual(stored.get("workerControl"), "vmos_session_v1")
                    else:
                        self.assertNotIn("workerControl", stored)
                    if case == "retry":
                        self.assertEqual(stored["retryOf"], job.detail["retryOf"])
                transaction.set_rollback(True)

    def test_execute_tier_preflight_accepts_a_reused_automatic_pool_slot(self):
        self.link(self.t)
        grant = SimpleNamespace(user_id=self.u.pk, tenant_id=self.t.pk, pool_grant=self.t.pool["grant"],
                                stage_ids=["grass"], rounds=1, job_ids=[])
        task = jobs.start_test_run(self.u, self.t.pk, "grass", 1, uuid4(), grant)
        grant.job_ids.append(str(task.pk))
        job, rental = self.claim()
        self.assertEqual(task.pk, job.pk)
        self.assertNotIn("sameSlot", job.options)
        slot, runner = job.options["slot"], rental.runner
        runner.updates = Mock()
        runner.updates.get.return_value = ("end", {}, {}, {})
        with (patch("portal.jobs.Thread"), patch("portal.jobs.persist"), patch("portal.jobs.close_old_connections"),
              patch("django.db.connections.close_all")):
            for opts, lease, pin, enabled in (
                    ({}, {}, None, True), ({"sameSlot": slot}, {}, slot, True),
                    ({"sameSlot": slot}, {}, None, False), ({}, {}, slot, False),
                    ({"slot": str(uuid4())}, {}, None, False), ({"rentVmos": True}, {}, None, False),
                    ({"vmosTransfer": True}, {}, None, False), ({"upgrade": True}, {}, None, False),
                    ({}, {"assigned": "other"}, None, False), ({}, {"verified": False}, None, False)):
                with self.subTest(opts=opts, lease=lease, pin=pin), patch.dict(job.options, opts), patch.dict(rental.lease, lease):
                    runner.same_slot = pin
                    jobs.execute(job, runner, job.detail)
                    self.assertIs(runner.tier_preflight, enabled)

    def test_tier_precheck_only_records_two_enums_for_a_complete_unresolved_return(self):
        from .screen_log import ScreenLog

        runner = jobs.Runner(self.t, "run")
        runner.job_id, runner.execution = uuid4(), "run"
        runner.neutral_returned = runner.pool_closed = True
        runner.neutral_conflict = runner.loss_returned = False
        original, returned, prefix = object(), object(), object()
        for case in ("ok", "gap", "other_device", "incomplete", "unverified", "truncated", "operator",
                     "late_transfer", "conflict", "judged", "wrong_role", "stale", "bad_counter", "bad_entry", "stop"):
            runner.tier_preflight = case != "other_device"
            runner.vmos_transfer = case == "late_transfer"
            runner.operator_receipt = {} if case == "operator" else None
            runner.current = dict(count=1, done=1, sent=1, verified=int(case != "incomplete"), outcome_unknown=True,
                                  plays_truncated=case == "truncated",
                                  plays=[dict(round=1, seq=1, outcome="unknown" if case == "unverified" else "seen_on_field")])
            runner.screen_log = log = ScreenLog(runner.job_id, runner.execution)
            log.trace_selection = True
            log.start_round(1)
            log.remember(returned if case != "stale" else object())
            log.tier_veto = case == "conflict"
            if case == "judged":
                log.pair_decision = "clear"
            if case == "stop":
                runner.stop.set()
            initial = {"neutral_return_reconnect": 1} if case == "gap" else {}
            log.usage["1"] = initial.copy()
            identity = SimpleNamespace(owns=Mock(return_value=case != "wrong_role"))
            with (self.subTest(case=case), self.assertNumQueries(0),
                  patch("portal.tier_rule.read_selected_counter",
                        return_value="unexpected" if case == "bad_counter" else "readable") as read,
                  patch("portal.tier_prefix.match_return",
                        return_value=True if case == "bad_entry" else "matched") as match):
                for _ in range(2):
                    runner._tier_precheck(log, (original, (170, 440), prefix, returned), identity)
                if case in ("ok", "gap"):
                    read.assert_called_once_with(original, (170, 440))
                    match.assert_called_once_with(prefix, returned)
                    initial.update(tier_counter_readable=1, tier_return_matched=1)
                elif case not in ("bad_counter", "bad_entry"):
                    read.assert_not_called()
                    match.assert_not_called()
                self.assertEqual(log.usage["1"], initial)
                self.assertIs(runner.current["outcome_unknown"], True)
                self.assertNotIn("outcome_source", runner.current)
                self.assertIsNone(log.pair_source)

    def test_late_caption_diagnostics_only_on_a_closed_controlled_verified_return(self):
        job = SimpleNamespace(active=False, pk=uuid4(), execution="one", action="run", result="success",
                              stop="", command="", options={"testRun": True})
        row = dict(neutral_caption_no_play=1, clear_gaps=1)
        job.detail = dict(workerControl="vmos_session_v1", phase="off", count=1, done=1, victories=0,
                          outcome_unknown=True, sent=1, verified=1, plays=[dict(round=1, seq=1, outcome="seen_on_field")],
                          routes={}, usage={"1": row}, late_caption_source=1, late_caption_state=0)
        runner = SimpleNamespace(job_id=job.pk, execution="one")
        self.assertIsNone(jobs.late_caption_report(job, runner))
        runner._late_caption = (2, 4)
        self.assertEqual(jobs.late_caption_report(job, runner), dict(late_caption_source=2, late_caption_state=4))
        self.assertEqual(jobs.late_caption_report(job), dict(late_caption_source=1, late_caption_state=0))
        for changes in (dict(late_caption_state=True), dict(late_caption_source=0), dict(late_caption_state=5),
                        dict(plays=[]), dict(verified=0), dict(plays_truncated=True), dict(operatorReceipt={}),
                        dict(outcome_source="paired_caption"), dict(routes=dict(agentInputs=1)),
                        dict(workerControl="other"), dict(usage={"1": dict(row, neutral_next_seq=9)}),
                        dict(usage={"1": dict(row, neutral_return_reconnect=1)}),
                        dict(usage={"1": dict(row, neutral_caption_defeat=1)}),
                        dict(late_caption_source=2, usage={"1": dict(row, clear_gaps=0)})):
            with self.subTest(changes=changes), patch.dict(job.detail, changes):
                self.assertIsNone(jobs.late_caption_report(job))
        job.active = True
        self.assertIsNone(jobs.late_caption_report(job, runner))
        self.assertIs(job.detail["outcome_unknown"], True)

    def test_paired_result_is_counted_once_only_on_verified_pool_close(self):
        self.link(self.t)
        grant = SimpleNamespace(user_id=self.u.pk, tenant_id=self.t.pk, pool_grant=None,
                                stage_ids=["grass"], rounds=2, job_ids=[])
        for source, closed in (("paired_caption", True), ("paired_caption", False),
                               ("paired_hud", True), ("paired_hud", False)):
            with self.subTest(source=source, closed=closed), transaction.atomic():
                task = jobs.start_test_run(self.u, self.t.pk, "grass", 1, uuid4(), grant)
                grant.job_ids = [str(task.pk)]
                job, rental = self.claim()
                rental.runner.same_slot = job.options["sameSlot"]
                rental.prepare()
                rental.runner.pool_closed = closed
                summary = dict(job.detail, result="success", phase="off", done=1, sent=2, verified=2,
                               victories=1, outcome_source=source)
                for _ in range(2):
                    jobs.persist(job, rental.runner, "end", summary, {"state": "leased"}, rental.t.profile)
                job.refresh_from_db()
                self.assertFalse(job.active)
                self.assertEqual(job.result, "success" if closed else "incomplete")
                self.assertEqual(job.detail["done"], 1)
                self.assertEqual(job.detail["victories"], int(closed))
                self.assertEqual(job.detail.get("outcome_source"), source if closed else None)
                self.assertIs(job.detail.get("outcome_unknown"), None if closed else True)
                transaction.set_rollback(True)

    def test_mcp_dispatch_consent_replaces_expired_phone_once(self):
        self.link(self.t)
        PoolSlot.objects.update(expires=timezone.now()-timedelta(minutes=1))
        grant = SimpleNamespace(user_id=self.u.pk, tenant_id=self.t.pk, stage_ids=["grass"],
                                rounds=3, job_ids=[], pool_grant=None)
        nonce = uuid4()

        def launch():
            return jobs.start_test_run(self.u, self.t.pk, "grass", 3, nonce, grant)

        with self.assertRaises(Problem):
            launch()
        grant.pool_grant = self.t.pool["grant"]
        task = launch()
        grant.job_ids.append(str(task.pk))
        self.assertNotIn("sameSlot", task.options)
        self.assertTrue(task.options["testRun"])
        self.cloud.created = pad("replacement")
        job, rental = self.claim()
        self.assertEqual(job.pk, task.pk)
        rental.prepare()
        self.assertEqual(rental.receive(time.monotonic()+1, None, None), ["Rowan", "synthetic-pass"])
        self.complete(job, rental, 3)
        self.assertEqual(job.result, "success")
        self.assertEqual(launch().pk, task.pk)
        self.assertEqual([s for s, _ in self.cloud.submissions], ["createMoneyOrder", "clonePadBackup"] * 2)

    def video_grant(self):
        from .mcp_access import authenticate_test

        self.link(self.t)
        self.u.is_superuser = True
        self.u.set_password("Example-test-4513")
        self.u.save()
        self.client.force_login(self.u)
        response = send(self.client, "/api/mcp/test-grant", dict(action="issue", game_id=str(self.t.pk),
                        stage_ids=["grass"], rounds=2, hours=1, automatic_pool=True))
        self.assertEqual(response.status_code, 200)
        grant = authenticate_test("Bearer " + response.json()["token"], lock=True)
        self.assertIsNotNone(grant)
        return grant

    def test_video_probe_pins_one_round_and_checks_the_live_grant_until_close(self):
        from django.contrib.auth.hashers import make_password

        grant, nonce = self.video_grant(), uuid4()
        orders = list(self.cloud.submissions)

        def start(probe):
            return jobs.start_test_run(self.u, self.t.pk, "grass", 1, nonce, grant, video_probe=probe)

        task = start(True)
        self.assertRegex(task.options["grantBinding"], r"^[0-9a-f]{64}$")
        self.assertNotIn("grantBinding", task.detail)
        grant.job_ids = [str(task.pk)]
        grant.save()
        self.assertEqual(start(True).pk, task.pk)
        with self.assertRaises(Problem):
            start(False)
        job, rental = self.claim()
        self.assertEqual(job.pk, task.pk)
        self.assertEqual(job.options["sameSlot"], job.options["slot"])
        with patch("portal.dispatch.Thread"), patch("portal.jobs.Runner", return_value=rental.runner):
            runner, _ = dispatch._launch(job, worker_until=time.monotonic() + 600)
        rental.prepare()
        runner.updates = Mock()
        runner.updates.get.return_value = ("end", {}, {}, {})
        with (patch("portal.jobs.Thread"), patch("portal.jobs.persist"), patch("portal.jobs.close_old_connections"),
              patch("django.db.connections.close_all")):
            jobs.execute(job, runner, job.detail)
        self.assertIs(runner.video_probe, True)
        allowed = runner.video_probe_allowed
        with self.settings(SECRET_KEY="independent-worker-key" * 3):
            self.assertNotEqual(self.u.get_session_auth_hash(), grant.auth_hash)
            self.assertIs(allowed(288), True)
        self.assertIs(allowed(610), False)
        slot = PoolSlot.objects.get(job=job)
        for row, fields in (
                (job, dict(stop="finish")), (job, dict(execution="other")),
                (job, dict(options=dict(job.options, sameSlot=str(uuid4())))),
                (job, dict(detail=dict(job.detail, videoProbe=False))),
                (slot, dict(receipt=dict(slot.receipt, verified=False))),
                (grant, dict(expires=timezone.now()+timedelta(seconds=200))),
                (grant, dict(job_ids=[])), (grant, dict(auth_hash="b" * 64)), (grant, dict(stage_ids=["other"])),
                (grant, dict(digest="e" * 64)), (grant, dict(digest="")),
                (self.u, dict(password=make_password("changed-credential")))):
            with self.subTest(fields=tuple(fields)), transaction.atomic():
                type(row).objects.filter(pk=row.pk).update(**fields)
                self.assertIs(allowed(288), False)
                transaction.set_rollback(True)
        stats = dict(code=9, fresh=0, late=0, span_ms=0, pts_span_ms=0, gap_ms=0, lag_ms=0, first_ms=0)
        data = dict(job.detail, videoProbe=False, videoStats=dict(stats, frame="invalid"))
        jobs.persist(job, runner, "progress", data, {}, self.t.profile)
        progress = Job.objects.get(pk=job.pk)
        self.assertIs(progress.detail["videoProbe"], True)
        self.assertNotIn("grantBinding", progress.detail)
        self.assertNotIn("videoStats", progress.detail)
        self.assertIs(allowed(288), True)
        with transaction.atomic():
            type(grant).objects.filter(pk=grant.pk).delete()
            self.assertIs(allowed(288), False)
            transaction.set_rollback(True)
        self.complete(job, rental, videoStats=stats)
        self.assertEqual(job.options, {})
        self.assertNotIn("grantBinding", job.detail)
        self.assertIs(allowed(288), False)
        self.assertEqual(start(True).detail["videoStats"], stats)
        with self.assertRaises(Problem):
            start(False)
        self.assertEqual(self.cloud.submissions, orders)

    def test_live_video_rechecks_the_pinned_grant_and_worker_deadline(self):
        grant, nonce = self.video_grant(), uuid4()
        self.enterContext(patch("portal.jobs.close_old_connections"))
        for opts in (dict(previous=uuid4()), dict(video_probe=True), dict(seek_shortage=True)):
            with self.subTest(opts=opts), self.assertRaises(Problem):
                jobs.start_test_run(self.u, self.t.pk, "grass", 1, nonce, grant, live_video=True, **opts)
        task = jobs.start_test_run(self.u, self.t.pk, "grass", 1, nonce, grant, live_video=True)
        grant.job_ids = [str(task.pk)]
        grant.save()
        job, rental = self.claim()
        self.assertEqual((job.pk, job.options["slot"]), (task.pk, task.options["sameSlot"]))
        self.assertFalse(job.options["rentVmos"] or job.options["vmosTransfer"])
        self.assertRegex(job.options["grantBinding"], r"^[0-9a-f]{64}$")
        with patch("portal.dispatch.Thread"), patch("portal.jobs.Runner", return_value=rental.runner):
            runner, _ = dispatch._launch(job, worker_until=time.monotonic()+600)
        rental.prepare()
        runner.updates = Mock()
        runner.updates.get.return_value = ("end", {}, {}, {})
        with patch("portal.jobs.Thread"), patch("portal.jobs.persist"), patch("django.db.connections.close_all"):
            jobs.execute(job, runner, job.detail)
        self.assertIs(runner.live_video, True)
        self.assertIs(runner.live_video_allowed(288), True)
        self.assertIs(runner.live_video_allowed(610), False)
        for obj, change in ((grant, dict(job_ids=[])), (grant, dict(digest="e"*64)),
                            (job, dict(options=dict(job.options, sameSlot=str(uuid4())))),
                            (job, dict(detail=dict(job.detail, seekShortage=True))),
                            (job, dict(detail=dict(job.detail, retryOf=str(uuid4())))),
                            (job, dict(detail=dict(job.detail, liveVideo=False)))):
            with self.subTest(change=tuple(change)), transaction.atomic():
                type(obj).objects.filter(pk=obj.pk).update(**change)
                self.assertIs(runner.live_video_allowed(288), False)
                transaction.set_rollback(True)
        stats = dict(code=0, fresh=2, late=0, span_ms=190, pts_span_ms=180, gap_ms=190, lag_ms=10, first_ms=50)
        self.complete(job, rental, liveVideoStats=stats)
        self.assertEqual(job.detail["liveVideoStats"], stats)
        self.assertIs(job.detail["liveVideo"], True)
        self.assertNotIn("grantBinding", job.detail)
        self.assertIs(runner.live_video_allowed(0), False)

    def test_video_probe_rejects_retries_and_unverified_or_expired_slots(self):
        grant = self.video_grant()

        def start(count=1, probe=True, previous=None):
            return jobs.start_test_run(self.u, self.t.pk, "grass", count, uuid4(), grant,
                                       video_probe=probe, previous=previous)

        for args in (dict(probe=1), dict(count=2), dict(previous=uuid4())):
            with self.assertRaises(Problem):
                start(**args)
        slot = PoolSlot.objects.get(tenant=self.t)
        for changes in (dict(expires=timezone.now()), dict(receipt=dict(slot.receipt, verified=False))):
            with transaction.atomic():
                PoolSlot.objects.filter(pk=slot.pk).update(**changes)
                with self.assertRaises(Problem):
                    start()
                transaction.set_rollback(True)
        self.assertFalse(Job.objects.filter(active=True).exists())
        task = start(probe=False)
        self.assertNotIn("videoProbe", task.detail)
        self.assertNotIn("videoProbe", task.options)
        self.assertNotIn("grantBinding", task.options)
        self.assertNotIn("sameSlot", task.options)
        job, rental = self.claim()
        rental.prepare()
        stats = dict(code=9, fresh=0, late=0, span_ms=0, pts_span_ms=0, gap_ms=0, lag_ms=0, first_ms=0)
        self.complete(job, rental, videoProbe=True, seekShortage=True, videoStats=stats, liveVideo=True, liveVideoStats=stats)
        self.assertNotIn("videoProbe", job.detail)
        self.assertNotIn("seekShortage", job.detail)
        self.assertNotIn("videoStats", job.detail)
        self.assertNotIn("liveVideo", job.detail)
        self.assertNotIn("liveVideoStats", job.detail)

    def test_seek_shortage_pins_one_test_round_and_preserves_mode_after_close(self):
        grant, nonce = self.video_grant(), uuid4()
        orders = list(self.cloud.submissions)

        def start(seek=True, **options):
            return jobs.start_test_run(self.u, self.t.pk, "grass", 1, nonce, grant, seek_shortage=seek, **options)

        task = start()
        grant.job_ids = [str(task.pk)]
        grant.save()
        self.assertEqual(start().pk, task.pk)
        self.assertIs(task.options["seekShortage"], True)
        self.assertIs(task.detail["seekShortage"], True)
        self.assertRegex(task.options["grantBinding"], r"^[0-9a-f]{64}$")
        self.assertNotIn("grantBinding", task.detail)
        self.assertNotIn("videoProbe", task.options)
        for probe in (False, True):
            with self.assertRaises(Problem):
                start(False, video_probe=probe)
        job, rental = self.claim()
        self.assertEqual(job.pk, task.pk)
        self.assertEqual(job.options["slot"], job.options["sameSlot"])
        self.assertIs(job.options["rentVmos"], False)
        self.assertIs(job.options["vmosTransfer"], False)
        with patch("portal.dispatch.Thread"):
            runner, _ = dispatch._launch(job)
        runner.updates = Mock()
        runner.updates.get.return_value = ("end", {}, {}, {})
        with (self.settings(SECRET_KEY="independent-worker-key" * 3),
              patch("portal.jobs.Thread") as thread, patch("portal.jobs.persist"),
              patch("portal.jobs.close_old_connections"), patch("django.db.connections.close_all")):
            jobs.execute(job, runner, job.detail)
        thread.return_value.start.assert_called_once()
        self.assertIs(runner.seek_shortage, True)
        self.assertIsNot(getattr(runner, "video_probe", False), True)
        with (self.settings(TESTING=False), patch("portal.jobs.keep_awake"),
              patch("portal.jobs.reader_available", return_value=True), patch("portal.cloud_vision.Memory"),
              patch.object(VMOS, "run", return_value=1) as run):
            runner.live("grass", 1, "off", uuid4().hex)
        self.assertIs(run.call_args.args[0].visual_route.screen_log, runner.screen_log)
        self.assertIs(runner.screen_log.seek_shortage, True)
        rental.runner.same_slot = runner.same_slot
        rental.prepare()
        data = dict(job.detail, seekShortage=False, videoProbe=True, result="incomplete", phase="off")
        for kind in ("progress", "end"):
            jobs.persist(job, rental.runner, kind, data, {"state": "leased"}, rental.t.profile)
            saved = Job.objects.get(pk=job.pk)
            self.assertIs(saved.detail["seekShortage"], True)
            self.assertNotIn("grantBinding", saved.detail)
            self.assertNotIn("videoProbe", saved.detail)
            self.assertRegex(saved.detail["worker_version"], r"^[0-9a-f]{64}$")
        self.assertEqual(saved.options, {})
        self.assertEqual(start().pk, task.pk)
        with self.assertRaises(Problem):
            start(False)
        self.assertEqual(self.cloud.submissions, orders)

    def test_seek_shortage_rejects_other_entrances_and_changed_grant_before_start(self):
        grant = self.video_grant()

        def start(count=1, seek=True, **options):
            return jobs.start_test_run(self.u, self.t.pk, "grass", count, uuid4(), grant, seek_shortage=seek, **options)

        for args in (dict(seek=1), dict(seek=None), dict(count=2), dict(previous=uuid4()), dict(video_probe=True)):
            with self.subTest(args=args), self.assertRaises(Problem):
                start(**args)
        with patch.object(self.u, "is_superuser", False), self.assertRaises(Problem):
            start()
        with self.settings(SECRET_KEY="wrong-web-key" * 5), self.assertRaises(Problem):
            start()
        self.client.force_login(self.u)
        for key in ("seekShortage", "seek_shortage"):
            data = launch_data(self.t, "run", confirmed=True, **{key: True})
            self.assertEqual(send(self.client, url(self.t, "launch"), data).status_code, 400)
        slot = PoolSlot.objects.get(tenant=self.t)
        with transaction.atomic():
            PoolSlot.objects.filter(pk=slot.pk).update(receipt=dict(slot.receipt, verified=False))
            with self.assertRaises(Problem):
                start()
            transaction.set_rollback(True)
        task = start()
        grant.job_ids = [str(task.pk)]
        grant.save()
        job, _ = self.claim()
        self.assertTrue(jobs._single_run_allowed(job, 0, detail=job.detail))
        missing = dict(job.options)
        missing.pop("grantBinding")
        swapped, detail = dict(job.options, videoProbe=True), dict(job.detail, videoProbe=True)
        swapped.pop("seekShortage")
        detail.pop("seekShortage")
        for change in (dict(options=missing), dict(options=dict(job.options, grantBinding="0" * 64)),
                       dict(options=swapped, detail=detail), dict(request_key=uuid4())):
            with self.subTest(fields=tuple(change)), transaction.atomic():
                Job.objects.filter(pk=job.pk).update(**change)
                changed = Job.objects.get(pk=job.pk)
                self.assertFalse(jobs._single_run_allowed(changed, 0, detail=changed.detail))
                transaction.set_rollback(True)
        for obj, changes in (
                (grant, dict(job_ids=[])), (grant, dict(auth_hash="changed")),
                (grant, dict(expires=timezone.now())), (job, dict(detail=dict(job.detail, seekShortage=False))),
                (job, dict(detail=dict(job.detail, videoProbe=True))),
                (job, dict(options=dict(job.options, sameSlot=str(uuid4()))))):
            with (self.subTest(changes=tuple(changes)), transaction.atomic(),
                  patch("portal.jobs.Thread") as thread, patch("portal.dispatch.fail_pool") as failed,
                  patch("portal.jobs.close_old_connections"), patch("django.db.connections.close_all")):
                type(obj).objects.filter(pk=obj.pk).update(**changes)
                jobs.execute(job, SimpleNamespace(stop=Mock()), job.detail)
                thread.return_value.start.assert_not_called()
                failed.assert_called_once_with(job.pk, job.execution)
                transaction.set_rollback(True)

    def test_scan_recheck_only_uses_confirmed_original_device(self):
        from .models import MCPTestGrant
        self.link(self.t)
        self.u.is_superuser = True
        self.u.set_password("Example-test-4513")
        self.u.save()
        PoolSlot.objects.update(expires=timezone.now()-timedelta(minutes=1))
        grant = MCPTestGrant.objects.create(user=self.u, tenant=self.t, auth_hash=self.u.get_session_auth_hash(),
            pool_grant=self.t.pool["grant"], scan_events=True, stage_ids=["grass"], rounds=1)
        task = jobs.start_test_operation(grant, "events", uuid4())
        grant.job_ids = [str(task.pk)]
        grant.save()
        self.cloud.created = pad("replacement")
        job, rental = self.claim()
        rental.prepare()
        rental.update(transfer_sent=True, event="向日版遊戲送出一次 VMOS 引繼")
        rental.update(transfer_confirmed=True, event="遊戲確認引繼完成")
        detail = dict(job.detail, phase="off", result="incomplete", done=0)
        jobs.persist(job, rental.runner, "end", detail, {"state": "leased"}, self.t.profile)
        self.t.refresh_from_db()
        self.t.pool["paused"] = False
        self.t.save()
        with self.assertRaises(Problem):
            jobs.start_test_operation(grant, "events", uuid4(), uuid4())
        failed = Job.objects.create(actor=self.u, tenant=self.t, action="events", active=False,
                                    execution="worker", detail={"phase": "paused", "done": 0}, result="incomplete")
        grant.job_ids.append(str(failed.pk))
        grant.save()
        with self.assertRaises(Problem):
            jobs.start_test_operation(grant, "events", uuid4(), task.pk)
        failed.execution = ""
        failed.save()
        retry = jobs.start_test_operation(grant, "events", uuid4(), task.pk)
        grant.job_ids.append(str(retry.pk))
        grant.save()
        with transaction.atomic():
            MCPTestGrant.objects.filter(pk=grant.pk).delete()
            self.assertFalse(dispatch._claim("worker", 4, offer=self.cloud.offer()))
            transaction.set_rollback(True)
        with self.settings(SECRET_KEY="independent-worker" * 4):
            again, original = self.claim()
        self.assertEqual(again.pk, retry.pk)
        self.assertFalse(again.options["rentVmos"] or again.options["vmosTransfer"])
        original.runner.same_slot = again.options["sameSlot"]
        original.prepare()
        self.assertEqual(original.t.device, rental.t.device)
        self.assertEqual(len(self.cloud.submissions), 4)

    def paused_transfer(self, *, events=False):
        from .models import MCPTestGrant

        self.link(self.t)
        self.u.is_superuser = True
        self.u.set_password("Example-test-4513")
        self.u.save()
        PoolSlot.objects.update(expires=timezone.now()-timedelta(minutes=1))
        grant = MCPTestGrant.objects.create(user=self.u, tenant=self.t, auth_hash=self.u.get_session_auth_hash(),
            pool_grant=self.t.pool["grant"], sync_role=True, scan_events=events,
            stage_ids=["other"] if events else ["grass"], rounds=1)
        task = (jobs.start_test_operation(grant, "events", uuid4()) if events else
                jobs.start_test_run(self.u, self.t.pk, "grass", 1, uuid4(), grant))
        grant.job_ids = [str(task.pk)]
        grant.save()
        self.cloud.created = pad("replacement")
        job, rental = self.claim()
        rental.prepare()
        rental.update(transfer_sent=True, event="向日版遊戲送出一次 VMOS 引繼")
        detail = dict(job.detail, phase="off", result="incomplete", done=0)
        jobs.persist(job, rental.runner, "end", detail, {"state": "leased"}, self.t.profile)
        self.t.refresh_from_db()
        self.assertTrue(self.t.pool["paused"])
        return grant, job.pk, PoolSlot.objects.get(device=rental.t.device)

    def test_scan_transfer_recheck_rejects_any_scan_navigation_or_battle_progress(self):
        from . import pool

        grant, original, slot = self.paused_transfer(events=True)
        scan = Job.objects.get(pk=original)
        scan.screen_incidents.create(phase="transfer")
        self.assertEqual(pool.transfer_retry_slot(self.t, self.u, original), slot)
        for change in (dict(requestedAction="run"), dict(id="other"), dict(count=2), dict(done=1),
                       dict(sent=1), dict(verified=1), dict(victories=1), dict(scanStage="events"),
                       dict(scanPartial=False), dict(activityCount=0), dict(tierCount=1), dict(runnableTierCount=1),
                       dict(routes={"agentInputs": 1}), dict(usage={"1": {}}), dict(usage={"0": {"navigation": 1}}),
                       dict(usage={"0": {"battle_ms": 1}})):
            with self.subTest(change=change), transaction.atomic():
                Job.objects.filter(pk=original).update(detail=scan.detail | change)
                with self.assertRaises(Problem):
                    jobs.start_test_operation(grant, "sync", uuid4(), original)
                transaction.set_rollback(True)
        for phase in ("events", "event_run", "selection", "battle", "results"):
            with self.subTest(phase=phase), transaction.atomic():
                scan.screen_incidents.create(phase=phase)
                with self.assertRaises(Problem):
                    jobs.start_test_operation(grant, "sync", uuid4(), original)
                transaction.set_rollback(True)
        self.assertFalse(self.t.jobs.filter(active=True).exists())

    def test_scan_transfer_ack_then_home_stays_on_the_original_slot_and_rechecks_consent(self):
        from . import pool
        from .provision import SetupError

        grant, original, slot = self.paused_transfer(events=True)
        orders = list(self.cloud.submissions)
        with patch("portal.pool_secret.read", side_effect=AssertionError("unexpected transfer credentials")):
            for home in (False, True):
                with self.assertRaises(Problem):
                    jobs.start_test_operation(grant, "sync", uuid4(), original, home_only=not home)
                task = jobs.start_test_operation(grant, "sync", uuid4(), original, home_only=home)
                grant.job_ids.append(str(task.pk))
                grant.save()
                with transaction.atomic():
                    type(grant).objects.filter(pk=grant.pk).update(scan_events=False)
                    with self.assertRaises(pool.RecoveryRequired):
                        pool.allocate(task, self.cloud.offer())
                    transaction.set_rollback(True)
                job, rental = self.claim()
                opts = job.options
                self.assertEqual((job.pk, job.action, opts["sameSlot"], opts["recheckTransfer"]),
                                 (task.pk, "sync", str(slot.pk), str(original)))
                self.assertNotIn("recheckScan", opts)
                self.assertFalse(opts["rentVmos"] or opts["vmosTransfer"])
                self.assertIs(opts["vmosDownload"], not home)
                self.assertIs(opts.get("recheckHome", False), home)
                rental.runner.same_slot, rental.runner.recheck_transfer = str(slot.pk), str(original)
                rental.runner.recheck_home = home
                rental.runner.vmos_transfer, rental.runner.vmos_download = False, not home
                rental.prepare()
                self.assertEqual(rental.t.device, slot.device)
                with transaction.atomic():
                    type(grant).objects.filter(pk=grant.pk).update(scan_events=False)
                    self.assertFalse(pool.granted(rental.t, job, closing=True))
                    with self.assertRaises(SetupError):
                        rental.update(**({"verified": True} if home else {"transfer_ack_sent": True}))
                    transaction.set_rollback(True)
                if not home:
                    rental.update(transfer_ack_sent=True, event="準備確認一次已核對的遊戲引繼完成提示")
                    rental.update(transfer_confirmed=True, event="遊戲確認引繼完成")
                    rental.update(download_sent=True, event="確認一次已核對的遊戲資源下載")
                else:
                    rental.update(verified=True)
                    with transaction.atomic():
                        type(grant).objects.filter(pk=grant.pk).update(scan_events=False)
                        jobs.persist(job, rental.runner, "end", dict(result="success", phase="off", done=0),
                                     {"state": "leased"}, rental.t.profile)
                        self.assertEqual(Job.objects.get(pk=job.pk).result, "incomplete")
                        self.assertEqual(PoolSlot.objects.get(pk=slot.pk).state, "quarantined")
                        transaction.set_rollback(True)
                self.complete(job, rental)
                self.t.refresh_from_db()
                slot.refresh_from_db()
                self.assertIs(self.t.pool["paused"], not home)
                self.assertEqual(self.cloud.submissions, orders)
                self.assertEqual((job.result, slot.state, self.t.device), ("success", "idle", slot.device) if home
                                 else ("incomplete", "quarantined", None))
        self.assertEqual(Job.objects.get(pk=original).result, "incomplete")

    def test_transfer_recheck_returns_only_the_original_verified_device(self):
        from .provision import SetupError

        grant, original, slot = self.paused_transfer()
        nonce = uuid4()
        orders = list(self.cloud.submissions)
        with patch("portal.pool_secret.read", side_effect=AssertionError("must not load transfer data")):
            with self.assertRaises(Problem):
                jobs.start_test_operation(grant, "sync", uuid4(), original, home_only=True)
            task = jobs.start_test_operation(grant, "sync", nonce, original)
            grant.job_ids.append(str(task.pk))
            grant.save()
            self.assertEqual(jobs.start_test_operation(grant, "sync", nonce, original).pk, task.pk)
            with self.assertRaises(Problem):
                jobs.start_test_operation(grant, "sync", nonce, original, home_only=True)
            with self.assertRaises(Problem):
                jobs.start_test_operation(grant, "sync", nonce)
            job, rental = self.claim()
            self.assertEqual((job.pk, job.action, job.options["sameSlot"]), (task.pk, "sync", str(slot.pk)))
            self.assertFalse(job.options["rentVmos"] or job.options["vmosTransfer"])
            self.assertTrue(job.options["vmosDownload"])
            self.assertNotIn("recheckHome", job.options)
            self.assertNotIn("recheckHome", job.detail)
            rental.runner.same_slot = job.options["sameSlot"]
            rental.runner.recheck_transfer = job.options["recheckTransfer"]
            rental.prepare()
            self.assertEqual(rental.t.device, slot.device)
            self.assertTrue(rental.t.pool["paused"])
            with transaction.atomic():
                type(grant).objects.filter(pk=grant.pk).update(sync_role=False)
                with self.assertRaises(SetupError):
                    rental.update(transfer_ack_sent=True)
                transaction.set_rollback(True)
            rental.update(transfer_ack_sent=True)
            rental.update(transfer_confirmed=True, event="遊戲確認引繼完成")
            rental.update(verified=True)
            self.complete(job, rental)
        slot.refresh_from_db()
        self.t.refresh_from_db()
        self.assertEqual(self.cloud.submissions, orders)
        self.assertEqual((slot.state, slot.tenant, self.t.pool["paused"]), ("idle", self.t, False))
        self.assertEqual((job.result, job.detail["recheckTransfer"]), ("success", str(original)))
        self.assertRegex(job.detail["worker_version"], r"^[0-9a-f]{64}$")
        self.assertEqual(Job.objects.get(pk=original).result, "incomplete")
        self.assertEqual(jobs.start_test_operation(grant, "sync", nonce, original).pk, job.pk)

    def checked_transfer(self, *, heading=False, events=False):
        grant, original, slot = self.paused_transfer(events=events)
        task = jobs.start_test_operation(grant, "sync", uuid4(), original)
        grant.job_ids.append(str(task.pk))
        grant.save()
        checked, rental = self.claim()
        rental.runner.same_slot = checked.options["sameSlot"]
        rental.runner.recheck_transfer = checked.options["recheckTransfer"]
        rental.prepare()
        checks = dict.fromkeys(("panel red rim wings glyphs glyph_pair frame_single frame_rim frame_button "
                                "frame_covers frame_print frame_layout frame_opposed frame_pair").split(), True)
        checks.update(dict.fromkeys(("control digit crossing external frame_control frame_danger "
                                     "frame_numeric_or_jp frame_other_text").split(), False))
        if heading:
            checks.update(frame_conflict=True, frame_other_letter=True)
        else:
            checks.update(dict.fromkeys(("band_single band_ok band_inside band_covers band_center crop_conflict "
                                         "button_single button_ok button_inside button_covers button_center").split(), True))
        detail = dict(result="incomplete", phase="off", done=0,
                      transfer_probe="panel_crossing" if heading else "button_text", transfer_checks=[checks])
        jobs.persist(checked, rental.runner, "end", detail, {"state": "leased"}, self.t.profile)
        self.age_transfer(slot, checked, 2)
        return grant, original, slot, checked

    def age_transfer(self, slot, checked, seconds):
        from django.db.models import F

        lag = timedelta(seconds=seconds)
        self.t.jobs.update(created=F("created")-lag, updated=F("updated")-lag)
        PoolSlot.objects.filter(pk=slot.pk).update(updated=F("updated")-lag)
        Audit.objects.filter(tenant=self.t).update(at=F("at")-lag)
        for job in self.t.jobs.filter(detail__has_key="operatorReceipt"):
            job.detail["operatorReceipt"]["at"] -= seconds
            Job.objects.filter(pk=job.pk).update(detail=job.detail)
        checked.refresh_from_db()
        slot.refresh_from_db()

    def launch_checked_transfer(self, grant, original, checked, *, proof=None):
        task = jobs.start_test_operation(grant, "sync", uuid4(), original, checked_job=checked.pk,
                                         observed_at=int(timezone.now().timestamp()), proof=proof)
        grant.job_ids.append(str(task.pk))
        grant.save()
        return task

    def test_checked_transfer_binds_receipt_and_nonce_through_close(self):
        grant, original, slot, checked = self.checked_transfer()
        task = self.launch_checked_transfer(grant, original, checked)
        receipt = task.detail["operatorReceipt"]
        self.assertEqual(receipt, {"job": str(checked.pk), "at": task.options["operatorReceipt"]["at"]})
        self.assertEqual(task.options["operatorReceipt"], receipt)
        self.assertEqual(task.options["sameSlot"], str(slot.pk))
        job, rental = self.claim()
        rental.runner.same_slot = job.options["sameSlot"]
        rental.runner.recheck_transfer = job.options["recheckTransfer"]
        rental.runner.operator_receipt = job.options["operatorReceipt"]
        rental.prepare()
        self.assertEqual(rental.operator_probe, "button_text")
        self.assertIsNone(rental.operator_panel)
        for kind in ("progress", "end"):
            detail = dict(result="incomplete", phase="off", done=0, operatorReceipt={"job": "wrong", "at": 0})
            jobs.persist(job, rental.runner, kind, detail, {"state": "leased"}, self.t.profile)
            self.assertEqual(Job.objects.get(pk=task.pk).detail["operatorReceipt"], receipt)
        job.refresh_from_db()
        self.assertFalse(job.active or job.options)
        nonce, at = job.request_key, receipt["at"]
        for key, source, stamp in ((nonce, None, None), (nonce, checked.pk, at-1), (nonce, original, at),
                                   (uuid4(), checked.pk, at)):
            with self.subTest(source=source, at=stamp), self.assertRaises(Problem):
                jobs.start_test_operation(grant, "sync", key, original, checked_job=source, observed_at=stamp)
        self.assertEqual(jobs.start_test_operation(grant, "sync", nonce, original,
                                                  checked_job=checked.pk, observed_at=at).pk, job.pk)

    def test_heading_receipt_needs_complete_geometry_and_no_prior_risk(self):
        grant, original, _, checked = self.checked_transfer(heading=True)
        frame, = checked.detail["transfer_checks"]
        for changed in (dict(frame, panel=1), dict(frame, frame_button=False), dict(frame, frame_covers=False),
                        dict(frame, glyph_pair=False), dict(frame, crossing=True), dict(frame, control=True),
                        dict(frame, frame_danger=True), dict(frame, frame_other_text=True), dict(frame, pair=False),
                        dict(frame, fresh=False), {k: v for k, v in frame.items() if k != "digit"}):
            with self.subTest(changed=changed), transaction.atomic():
                Job.objects.filter(pk=checked.pk).update(detail=dict(checked.detail, transfer_checks=[changed, frame]))
                with self.assertRaises(Problem):
                    self.launch_checked_transfer(grant, original, checked)
                transaction.set_rollback(True)
        Job.objects.filter(pk=checked.pk).update(detail=dict(checked.detail, transfer_probe="button_text"))
        with self.assertRaises(Problem):
            self.launch_checked_transfer(grant, original, checked)

    def test_heading_receipt_is_bound_before_capture_and_rechecked_at_intent(self):
        grant, original, slot, checked = self.checked_transfer(heading=True)
        task = self.launch_checked_transfer(grant, original, checked)
        self.assertEqual(task.options["operatorProbe"], "panel_crossing")
        self.assertNotIn("operatorProbe", task.detail)
        job, rental = self.claim()
        rental.runner.same_slot = job.options["sameSlot"]
        rental.runner.recheck_transfer = job.options["recheckTransfer"]
        rental.runner.operator_receipt = job.options["operatorReceipt"]
        with transaction.atomic():
            Job.objects.filter(pk=job.pk).update(options=dict(job.options, operatorProbe="button_text"))
            with self.assertRaises(InventoryError):
                rental.update()
            transaction.set_rollback(True)
        rental.prepare()
        self.assertEqual(rental.operator_probe, "panel_crossing")
        self.assertEqual(rental.t.device, slot.device)
        with transaction.atomic():
            frame, = checked.detail["transfer_checks"]
            other = dict(frame, **dict.fromkeys(("band_single band_ok band_inside band_covers band_center "
                                                  "button_single button_ok button_inside button_covers button_center").split(), True))
            Job.objects.filter(pk=checked.pk).update(
                detail=dict(checked.detail, transfer_probe="button_text", transfer_checks=[other]))
            with self.assertRaises(InventoryError):
                rental.update(transfer_ack_sent=True)
            transaction.set_rollback(True)
        self.assertFalse(rental.lease.get("transfer_ack_sent"))
        rental.update(transfer_ack_sent=True)
        with self.assertRaises(InventoryError):
            rental.update(transfer_ack_sent=True)
        rental.update(transfer_confirmed=True)
        self.assertTrue(rental.lease["transfer_confirmed"])

    def append_heading_retry(self, grant, original, slot, prior, *, affix, probe="button_text", proof=None):
        self.launch_checked_transfer(grant, original, prior, proof=proof)
        last, rental = self.claim()
        rental.runner.same_slot = last.options["sameSlot"]
        rental.runner.recheck_transfer = last.options["recheckTransfer"]
        rental.runner.operator_receipt = last.options["operatorReceipt"]
        rental.prepare()
        self.assertEqual(rental.operator_probe, "panel_crossing")
        frame = dict(prior.detail["transfer_checks"][0], frame_extra=True, frame_ordered_ok=True,
                     frame_other_letter=False, frame_other_symbol=True, frame_print=False)
        if affix:
            frame.update(frame_single_word=True, frame_affix_p=True, frame_affix_s=False, frame_affix_other=False)
        if probe != "button_text":
            frame.update(text=True, frame_conflict=False, frame_opposed=False)
        if probe == "panel_text":
            frame.update(heading_body_exact=True, heading_body_position=True, heading_body_confident=True,
                         heading_extra_inside=True)
        detail = dict(result="incomplete", phase="off", done=0, transfer_probe=probe, transfer_checks=[frame])
        jobs.persist(last, rental.runner, "end", detail, {"state": "leased"}, self.t.profile)
        self.age_transfer(slot, last, 98)
        prior.refresh_from_db()
        return last

    def checked_heading_retry(self):
        grant, original, slot, prior = self.checked_transfer(heading=True, events=True)
        last = self.append_heading_retry(grant, original, slot, prior, affix=False)
        return grant, original, slot, prior, last

    def check_heading_evidence(self, probe, keys):
        grant, original, slot, root, first = self.checked_heading_retry()
        prior = self.append_heading_retry(grant, original, slot, first, affix=True)
        if probe == "panel_text":
            prior = self.append_heading_retry(grant, original, slot, prior, affix=True, probe="no_completion")
        last = self.append_heading_retry(grant, original, slot, prior, affix=True, probe=probe)
        frame, = last.detail["transfer_checks"]
        for key in keys:
            for invalid in ({k: v for k, v in frame.items() if k != key}, dict(frame, **{key: not frame[key]}),
                            dict(frame, **{key: int(frame[key])})):
                with self.subTest(key=key, value=invalid.get(key)), transaction.atomic():
                    Job.objects.filter(pk=last.pk).update(detail=dict(last.detail, transfer_checks=[invalid]))
                    with self.assertRaises(Problem):
                        self.launch_checked_transfer(grant, original, last)
                    transaction.set_rollback(True)
        for source, change in ((root, dict(transfer_probe=probe, transfer_checks=[frame])),
                               (last, dict(transfer_checks=[frame, frame])),
                               (last, dict(operatorReceipt=None))):
            with self.subTest(change=change), transaction.atomic():
                Job.objects.filter(pk=source.pk).update(detail={**source.detail, **change})
                with self.assertRaises(Problem):
                    self.launch_checked_transfer(grant, original, last)
                transaction.set_rollback(True)
        task = self.launch_checked_transfer(grant, original, last)
        self.assertEqual(task.options["operatorProbe"], "panel_crossing")
        self.assertEqual(task.options["sameSlot"], str(slot.pk))

    def test_missing_completion_needs_literal_button_evidence_and_cannot_root_a_heading_chain(self):
        self.check_heading_evidence("no_completion", ("text", "frame_conflict", "frame_single_word", "frame_affix_p",
                                                      "frame_affix_s", "frame_affix_other", "frame_ordered_ok",
                                                      "frame_other_symbol"))

    def test_panel_text_needs_the_complete_positioned_sentence_and_prior_heading_chain(self):
        self.check_heading_evidence("panel_text", ("text", "frame_conflict", "frame_single_word", "frame_ordered_ok",
                                                   "heading_body_exact", "heading_body_position",
                                                   "heading_body_confident", "heading_extra_inside"))

    def panel_proof_source(self):
        grant, original, slot, _, first = self.checked_heading_retry()
        prior = self.append_heading_retry(grant, original, slot, first, affix=True, probe="panel_text")
        proof = "a9" * 32
        with self.assertRaises(Problem):
            self.launch_checked_transfer(grant, original, prior, proof=proof)
        last = self.append_heading_retry(grant, original, slot, prior, affix=True, probe="panel_text")
        frame = dict(last.detail["transfer_checks"][0], tail_single=True, tail_below=True,
                     tail_rim=False, tail_blank=False)
        last.detail["transfer_checks"] = [frame]
        Job.objects.filter(pk=last.pk).update(detail=last.detail)
        return grant, original, slot, last, proof

    def test_panel_proof_requires_a_checked_single_lower_edge_and_the_original_nonce(self):
        grant, original, slot, last, proof = self.panel_proof_source()
        frame, = last.detail["transfer_checks"]
        for invalid in ("", proof[:-1], proof.upper(), proof+"0", "g"*64, True):
            with self.subTest(invalid=invalid), self.assertRaises(Problem):
                self.launch_checked_transfer(grant, original, last, proof=invalid)
        with self.assertRaises(Problem):
            jobs.start_test_operation(grant, "sync", uuid4(), original, proof=proof)
        for change in (dict(transfer_probe="panel_crossing"), dict(transfer_probe="no_completion"),
                       dict(transfer_probe="button_text"), dict(transfer_checks=[dict(frame, tail_single=1)]),
                       dict(transfer_checks=[dict(frame, tail_below=False)]),
                       dict(transfer_checks=[dict(frame, heading_body_position=False)])):
            with self.subTest(change=change), transaction.atomic():
                Job.objects.filter(pk=last.pk).update(detail={**last.detail, **change})
                with self.assertRaises(Problem):
                    self.launch_checked_transfer(grant, original, last, proof=proof)
                transaction.set_rollback(True)
        task = self.launch_checked_transfer(grant, original, last, proof=proof)
        receipt = task.detail["operatorReceipt"]
        self.assertEqual(receipt, task.options["operatorReceipt"])
        self.assertEqual(receipt["proof"], proof)
        for replacement in (None, "0"*64):
            with self.assertRaises(Problem):
                jobs.start_test_operation(grant, "sync", task.request_key, original, checked_job=last.pk,
                                          observed_at=receipt["at"], proof=replacement)
        self.assertEqual(jobs.start_test_operation(grant, "sync", task.request_key, original, checked_job=last.pk,
                                                  observed_at=receipt["at"], proof=proof).pk, task.pk)
        job, rental = self.claim()
        rental.runner.same_slot = job.options["sameSlot"]
        rental.runner.recheck_transfer = job.options["recheckTransfer"]
        rental.runner.operator_receipt = job.options["operatorReceipt"]
        rental.prepare()
        self.assertEqual(rental.operator_probe, "panel_crossing")
        self.assertEqual(rental.operator_panel, (str(task.request_key), proof))
        self.assertIsNone(rental.operator_reference)
        for change in (dict(request_key=uuid4()), dict(detail=dict(job.detail, operatorReceipt=dict(receipt, proof="0"*64)))):
            with transaction.atomic():
                Job.objects.filter(pk=job.pk).update(**change)
                with self.assertRaises(InventoryError):
                    rental.update(transfer_ack_sent=True)
                transaction.set_rollback(True)
        with transaction.atomic():
            Job.objects.filter(pk=last.pk).update(detail=dict(last.detail, transfer_checks=[dict(frame, tail_single=False)]))
            with self.assertRaises(InventoryError):
                rental.update(transfer_ack_sent=True)
            transaction.set_rollback(True)
        self.assertFalse(rental.lease.get("transfer_ack_sent"))
        rental.update(transfer_ack_sent=True)
        self.assertTrue(rental.lease["transfer_ack_sent"])

    def append_matched_panel(self, grant, original, slot, source, proof):
        last = self.append_heading_retry(grant, original, slot, source, affix=False, probe="panel_text", proof=proof)
        frame = {k: v for k, v in last.detail["transfer_checks"][0].items()
                 if not k.startswith(("frame_affix_", "tail_"))}
        frame.update(panel_match=True, text=False, frame_conflict=True, frame_other_letter=True,
                     frame_extra=False, frame_ordered_ok=False, frame_other_symbol=False,
                     frame_single_word=False, frame_opposed=True, heading_extra_inside=False)
        last.detail["transfer_checks"] = [frame]
        Job.objects.filter(pk=last.pk).update(detail=last.detail)
        return last

    def test_matched_panel_recheck_needs_a_new_proof_and_an_unbroken_safe_chain(self):
        grant, original, slot, source, proof = self.panel_proof_source()
        last = self.append_matched_panel(grant, original, slot, source, proof)
        frame, = last.detail["transfer_checks"]
        new = "be" * 32
        for missing in (None, proof):
            with self.assertRaises(Problem):
                self.launch_checked_transfer(grant, original, last, proof=missing)
        receipt = last.detail["operatorReceipt"]
        for change in (dict(operatorReceipt={k: v for k, v in receipt.items() if k != "proof"}),
                       dict(operatorReceipt=dict(receipt, job=str(original))),
                       dict(transfer_probe="background_conflict"), dict(transfer_probe="unknown"),
                       dict(transfer_checks=[{k: v for k, v in frame.items() if k != "panel_match"}]),
                       dict(transfer_checks=[dict(frame, panel_match=1)]),
                       dict(transfer_checks=[dict(frame, reference_match=False)]),
                       dict(transfer_checks=[dict(frame, frame_center_conflict=True)]),
                       dict(transfer_checks=[frame, dict(frame, panel_match=False)]),
                       *(dict(transfer_checks=[dict(frame, **{k: True})]) for k in
                         ("tail_control", "tail_submit", "tail_symbol", "tail_digit", "frame_danger", "pair"))):
            with self.subTest(change=change), transaction.atomic():
                Job.objects.filter(pk=last.pk).update(detail={**last.detail, **change})
                with self.assertRaises(Problem):
                    self.launch_checked_transfer(grant, original, last, proof=new)
                transaction.set_rollback(True)
        for probe in ("band_conflict", "button_read", "ocr_timeout", "button_text"):
            with self.subTest(probe=probe), transaction.atomic():
                Job.objects.filter(pk=last.pk).update(detail=dict(last.detail, transfer_probe=probe))
                task = jobs.start_test_operation(grant, "sync", uuid4(), original, checked_job=last.pk,
                                                 observed_at=int(timezone.now().timestamp()), proof=new)
                self.assertEqual(task.options["operatorProbe"], "panel_crossing")
                transaction.set_rollback(True)
        task = self.launch_checked_transfer(grant, original, last, proof=new)
        job, rental = self.claim()
        rental.runner.same_slot = job.options["sameSlot"]
        rental.runner.recheck_transfer = job.options["recheckTransfer"]
        rental.runner.operator_receipt = job.options["operatorReceipt"]
        rental.prepare()
        self.assertEqual(rental.operator_panel, (str(task.request_key), new))
        self.assertEqual(rental.operator_reference, (str(last.request_key), proof))
        self.assertEqual(rental.t.device, slot.device)
        with transaction.atomic():
            Job.objects.filter(pk=source.pk).update(detail=dict(source.detail, transfer_probe="danger"))
            with self.assertRaises(InventoryError):
                rental.update(transfer_ack_sent=True)
            transaction.set_rollback(True)
        self.assertFalse(rental.lease.get("transfer_ack_sent"))

    def background_source(self):
        grant, original, slot, source, proof = self.panel_proof_source()
        ref = self.append_matched_panel(grant, original, slot, source, proof)
        last = self.append_matched_panel(grant, original, slot, ref, "b"*64)
        frame, = last.detail["transfer_checks"]
        frame["reference_match"] = True
        last.detail["transfer_probe"] = "background_conflict"
        Job.objects.filter(pk=last.pk).update(detail=last.detail)
        return grant, original, slot, ref, proof, last

    def test_background_conflict_can_be_observed_once_with_both_matches_and_an_earlier_clean_reference(self):
        grant, original, slot, ref, proof, last = self.background_source()
        frame, = last.detail["transfer_checks"]
        for change in (dict(panel_match=False), dict(reference_match=False), dict(frame_danger=True),
                       dict(background_risk=True), dict(background_join=True), dict(background_border=True)):
            with self.subTest(change=change), transaction.atomic():
                changed = dict(last.detail, transfer_checks=[{**frame, **change}])
                Job.objects.filter(pk=last.pk).update(detail=changed)
                with self.assertRaises(Problem):
                    self.launch_checked_transfer(grant, original, last, proof="c"*64)
                transaction.set_rollback(True)
        with transaction.atomic():
            PoolSlot.objects.filter(pk=slot.pk).update(receipt=dict(slot.receipt, transfer_ack_sent=True))
            with self.assertRaises(Problem):
                self.launch_checked_transfer(grant, original, last, proof="c"*64)
            transaction.set_rollback(True)
        self.launch_checked_transfer(grant, original, last, proof="c"*64)
        job, rental = self.claim()
        rental.runner.same_slot = job.options["sameSlot"]
        rental.runner.recheck_transfer = job.options["recheckTransfer"]
        rental.runner.operator_receipt = job.options["operatorReceipt"]
        rental.prepare()
        self.assertEqual(rental.operator_reference, (str(ref.request_key), proof))
        clean, = ref.detail["transfer_checks"]
        with transaction.atomic():
            changed = dict(ref.detail, transfer_checks=[dict(clean, heading_body_position=False)])
            Job.objects.filter(pk=ref.pk).update(detail=changed)
            with self.assertRaises(InventoryError):
                rental.update(transfer_ack_sent=True)
            transaction.set_rollback(True)
        self.assertFalse(rental.lease.get("transfer_ack_sent"))
        detail = dict(result="incomplete", phase="off", done=0,
                      transfer_probe="background_conflict", transfer_checks=[frame])
        jobs.persist(job, rental.runner, "end", detail, {"state": "leased"}, self.t.profile)
        self.age_transfer(slot, job, 98)
        with self.assertRaises(Problem):
            self.launch_checked_transfer(grant, original, job, proof="d"*64)
        Job.objects.filter(pk=job.pk).update(detail=dict(job.detail, transfer_probe="panel_text"))
        ref.refresh_from_db()
        with transaction.atomic():
            changed = dict(ref.detail, transfer_checks=[dict(clean, heading_body_exact=False)])
            Job.objects.filter(pk=ref.pk).update(detail=changed)
            with self.assertRaises(Problem):
                self.launch_checked_transfer(grant, original, job, proof="d"*64)
            transaction.set_rollback(True)
        task = self.launch_checked_transfer(grant, original, job, proof="d"*64)
        self.assertEqual(task.options["operatorProbe"], "panel_crossing")

    def test_one_classified_border_after_a_complete_frame_keeps_the_earlier_clean_reference(self):
        grant, original, slot, ref, proof, legacy = self.background_source()
        last = self.append_matched_panel(grant, original, slot, legacy, "c"*64)
        frame, = last.detail["transfer_checks"]
        first = dict(frame, tail_digit=True, tail_single=True, tail_below=True, tail_clear=True,
                     heading_extra_inside=True, tail_control=False, tail_submit=False, tail_symbol=False)
        first.update(dict.fromkeys(("band_single band_ok band_inside band_covers band_center "
                                    "button_single button_ok button_inside button_covers button_center").split(), True))
        second = dict(frame, background_border=True, background_risk=False)
        last.detail.update(transfer_probe="background_conflict", transfer_checks=[first, second])
        Job.objects.filter(pk=last.pk).update(detail=last.detail)
        for rows in ([second], [second, first], [frame, second], [dict(first, background_risk=False), second],
                     [dict(first, heading_body_confident=False), second], [dict(first, button_ok=False), second],
                     [dict(first, band_ok=False), second], [dict(first, reference_match=False), second],
                     [first, dict(second, background_join=True)], [first, dict(second, background_risk=True)],
                     [first, dict(second, background_border=False)], [first, dict(second, panel_match=False)],
                     [first, dict(second, heading_extra_inside=True)], [first, dict(second, button_ok=True)],
                     [first, dict(second, fresh=False)], [first, dict(frame, background_border=True)]):
            with self.subTest(rows=rows), transaction.atomic():
                Job.objects.filter(pk=last.pk).update(detail=dict(last.detail, transfer_checks=rows))
                with self.assertRaises(Problem):
                    self.launch_checked_transfer(grant, original, last, proof="d"*64)
                transaction.set_rollback(True)
        with transaction.atomic():
            Job.objects.filter(pk=legacy.pk).update(detail=dict(legacy.detail, transfer_checks=[first, second]))
            with self.assertRaises(Problem):
                self.launch_checked_transfer(grant, original, last, proof="d"*64)
            transaction.set_rollback(True)
        self.launch_checked_transfer(grant, original, last, proof="d"*64)
        job, rental = self.claim()
        rental.runner.same_slot = job.options["sameSlot"]
        rental.runner.recheck_transfer = job.options["recheckTransfer"]
        rental.runner.operator_receipt = job.options["operatorReceipt"]
        rental.prepare()
        self.assertEqual(rental.operator_reference, (str(ref.request_key), proof))
        with transaction.atomic():
            changed = dict(last.detail, transfer_checks=[first, dict(second, reference_match=False)])
            Job.objects.filter(pk=last.pk).update(detail=changed)
            with self.assertRaises(InventoryError):
                rental.update(transfer_ack_sent=True)
            transaction.set_rollback(True)
        self.assertFalse(rental.lease.get("transfer_ack_sent"))

    def test_lower_edge_digit_recheck_pins_the_latest_clean_reference_until_intent(self):
        grant, original, slot, source, proof = self.panel_proof_source()
        older = self.append_matched_panel(grant, original, slot, source, proof)
        ref = self.append_matched_panel(grant, original, slot, older, "b"*64)
        last = self.append_heading_retry(grant, original, slot, ref, affix=True, probe="panel_text", proof="c"*64)
        frame, = last.detail["transfer_checks"]
        frame.update(tail_digit=True, tail_digit_outside=False, tail_single=True, tail_below=True, tail_clear=True,
                     heading_extra_inside=True, tail_control=False, tail_submit=False, tail_symbol=False)
        frame.update(dict.fromkeys(("band_single band_ok band_inside band_covers band_center "
                                    "button_single button_ok button_inside button_covers button_center").split(), True))
        Job.objects.filter(pk=last.pk).update(detail=last.detail)
        for key in ("tail_single", "tail_below", "tail_clear", "heading_extra_inside", "heading_body_exact",
                    "heading_body_position", "heading_body_confident", "band_ok", "button_ok", "button_covers",
                    "tail_submit", "tail_control", "tail_symbol", "panel_match"):
            with self.subTest(key=key), transaction.atomic():
                changed = dict(last.detail, transfer_checks=[dict(frame, **{key: not frame[key]})])
                Job.objects.filter(pk=last.pk).update(detail=changed)
                with self.assertRaises(Problem):
                    self.launch_checked_transfer(grant, original, last, proof="d"*64)
                transaction.set_rollback(True)
        task = self.launch_checked_transfer(grant, original, last, proof="d"*64)
        job, rental = self.claim()
        rental.runner.same_slot = job.options["sameSlot"]
        rental.runner.recheck_transfer = job.options["recheckTransfer"]
        rental.runner.operator_receipt = job.options["operatorReceipt"]
        rental.prepare()
        self.assertEqual(rental.operator_panel, (str(task.request_key), "d"*64))
        self.assertEqual(rental.operator_reference, (str(ref.request_key), "b"*64))
        clean, = ref.detail["transfer_checks"]
        for change in (dict(request_key=uuid4()), dict(detail=dict(ref.detail, transfer_checks=[
                dict(clean, heading_body_confident=False)]))):
            with transaction.atomic():
                Job.objects.filter(pk=ref.pk).update(**change)
                with self.assertRaises(InventoryError):
                    rental.update(transfer_ack_sent=True)
                transaction.set_rollback(True)
        self.assertFalse(rental.lease.get("transfer_ack_sent"))
        rental.update(transfer_ack_sent=True)
        self.assertTrue(rental.lease["transfer_ack_sent"])

    def test_checked_heading_retry_stays_on_the_original_scan_and_rechecks_each_receipt(self):
        grant, original, slot, prior, middle = self.checked_heading_retry()
        last = self.append_heading_retry(grant, original, slot, middle, affix=True)
        task = self.launch_checked_transfer(grant, original, last)
        self.assertEqual(task.options["operatorProbe"], "panel_crossing")
        self.assertEqual(task.options["operatorReceipt"]["job"], str(last.pk))
        job, rental = self.claim()
        rental.runner.same_slot = job.options["sameSlot"]
        rental.runner.recheck_transfer = job.options["recheckTransfer"]
        rental.runner.operator_receipt = job.options["operatorReceipt"]
        rental.prepare()
        self.assertEqual((rental.operator_probe, rental.t.device), ("panel_crossing", slot.device))
        for source in (prior, middle, last):
            with self.subTest(source=source.pk), transaction.atomic():
                Job.objects.filter(pk=source.pk).update(detail=dict(source.detail, transfer_probe="danger"))
                with self.assertRaises(InventoryError):
                    rental.update(transfer_ack_sent=True)
                transaction.set_rollback(True)
        with transaction.atomic():
            Job.objects.filter(pk=middle.pk).update(actor=None)
            with self.assertRaises(InventoryError):
                rental.update(transfer_ack_sent=True)
            transaction.set_rollback(True)
        self.assertFalse(rental.lease.get("transfer_ack_sent"))
        rental.update(transfer_ack_sent=True)
        self.assertTrue(rental.lease["transfer_ack_sent"])

    def test_heading_chain_cannot_skip_a_receipt_or_use_incomplete_evidence(self):
        grant, original, slot, prior, middle = self.checked_heading_retry()
        last = self.append_heading_retry(grant, original, slot, middle, affix=True)
        receipt = middle.detail["operatorReceipt"]
        frame, = middle.detail["transfer_checks"]
        word, = last.detail["transfer_checks"]
        for source, change in (
                (last, dict(operatorReceipt=dict(last.detail["operatorReceipt"], job=str(prior.pk)))),
                (middle, dict(operatorReceipt=dict(receipt, job=str(original)))),
                (middle, dict(operatorReceipt=dict(receipt, at=receipt["at"]-91))),
                (middle, dict(transfer_checks=[{k: v for k, v in frame.items() if k != "frame_rim"}])),
                (middle, dict(transfer_checks=[dict(frame, pair=False)])),
                (middle, dict(transfer_checks=[dict(frame, frame_control=True)])),
                (last, dict(transfer_checks=[{k: v for k, v in word.items() if k != "frame_affix_s"}])),
                (last, dict(transfer_checks=[dict(word, frame_single_word=1)])),
                (last, dict(transfer_checks=[dict(word, frame_affix_other=True)])),
                (prior, dict(transfer_probe="button_text"))):
            with self.subTest(change=change), transaction.atomic():
                Job.objects.filter(pk=source.pk).update(detail={**source.detail, **change})
                with self.assertRaises(Problem):
                    self.launch_checked_transfer(grant, original, last)
                transaction.set_rollback(True)

    def test_checked_heading_retry_requires_the_direct_safe_crossing_and_only_one_ordered_frame(self):
        grant, original, _, prior, last = self.checked_heading_retry()
        receipt = last.detail["operatorReceipt"]
        frame, = last.detail["transfer_checks"]
        before, = prior.detail["transfer_checks"]
        legacy = dict(frame, frame_print=True, frame_other_symbol=False)
        legacy.update(dict.fromkeys(("band_single band_ok band_inside band_covers band_center "
                                     "button_single button_ok button_inside button_covers button_center").split(), True))
        for source, change in (
                (prior, dict(transfer_probe="button_text")),
                (prior, dict(transfer_checks=[dict(before, crossing=True)])),
                (prior, dict(recheckTransfer=str(uuid4()))),
                (last, dict(operatorReceipt=None)),
                (last, dict(operatorReceipt=dict(receipt, job=str(original)))),
                (last, dict(operatorReceipt=dict(receipt, at=receipt["at"]-91))),
                (last, dict(transfer_checks=[legacy])),
                (last, dict(transfer_checks=[frame, frame])),
                (last, dict(transfer_checks=[dict(frame, frame_other_letter=True)])),
                (last, dict(transfer_checks=[dict(frame, digit=True)])),
                (last, dict(transfer_checks=[dict(frame, fresh=False)])),
                *((last, dict(transfer_checks=[dict(frame, **{k: False})])) for k in
                  ("frame_extra", "frame_ordered_ok", "frame_pair", "frame_rim", "frame_other_symbol"))):
            with self.subTest(change=change), transaction.atomic():
                Job.objects.filter(pk=source.pk).update(detail={**source.detail, **change})
                with self.assertRaises(Problem):
                    self.launch_checked_transfer(grant, original, last)
                transaction.set_rollback(True)

    def downloaded_transfer(self, *, events=False):
        from . import pool

        grant, original, slot, checked = self.checked_transfer(events=events)
        self.launch_checked_transfer(grant, original, checked)
        job, rental = self.claim()
        rental.runner.same_slot = job.options["sameSlot"]
        rental.runner.recheck_transfer = job.options["recheckTransfer"]
        rental.runner.operator_receipt = job.options["operatorReceipt"]
        rental.prepare()
        rental.update(transfer_ack_sent=True, event="準備確認一次已核對的遊戲引繼完成提示")
        rental.update(transfer_confirmed=True, event="遊戲確認引繼完成")
        rental.update(download_sent=True, event="確認一次已核對的遊戲資源下載")
        jobs.persist(job, rental.runner, "end", dict(done=0, phase="off", result="incomplete"),
                     {"state": "leased"}, self.t.profile)
        job.refresh_from_db()
        slot.refresh_from_db()
        self.assertFalse(pool.transfer_not_attempted(job))
        return grant, original, slot, job

    def test_calendar_receipt_binds_login_to_one_bonus_nonce_and_observation_window(self):
        from .provision import SetupError

        grant, original, slot, downloaded = self.downloaded_transfer(events=True)
        nonce, proof, now = uuid4(), "a9"*32, int(time.time())
        receipt = dict(proof=proof, at=now-70)
        params = dict(home_only=True, resume_login=True, calendar_proof=proof, observed_at=receipt["at"])
        for change in (dict(home_only=False), dict(resume_login=False), dict(calendar_proof=None),
                       dict(calendar_proof=proof.upper()), dict(calendar_proof=proof[:-1]), dict(observed_at=None),
                       dict(observed_at=True), dict(observed_at=now-121), dict(observed_at=now+60),
                       dict(checked_job=downloaded.pk), dict(proof=proof)):
            with self.subTest(change=change), self.assertRaises(Problem):
                jobs.start_test_operation(grant, "sync", nonce, original, **(params | change))
        task = jobs.start_test_operation(grant, "sync", nonce, original, **params)
        grant.job_ids.append(str(task.pk))
        grant.save()
        self.assertEqual(task.detail["calendarReceipt"], receipt)
        self.assertEqual(task.options["calendarReceipt"], receipt)
        for change in (dict(calendar_proof="0"*64), dict(observed_at=now-69),
                       dict(calendar_proof=None, observed_at=None)):
            with self.subTest(change=change), self.assertRaises(Problem):
                jobs.start_test_operation(grant, "sync", nonce, original, **(params | change))
        job, rental = self.claim()
        self.assertEqual(job.options["sameSlot"], str(slot.pk))
        rental.runner.same_slot = job.options["sameSlot"]
        rental.runner.recheck_transfer = job.options["recheckTransfer"]
        rental.runner.recheck_home = rental.runner.resume_login = True
        rental.runner.vmos_transfer = rental.runner.vmos_download = False
        with self.assertRaises(InventoryError):
            rental.update()
        rental.runner.calendar_receipt = job.options["calendarReceipt"]
        rental.prepare()
        self.assertEqual(rental.operator_calendar, (str(nonce), proof))
        with self.assertRaises(InventoryError):
            rental.update(login_prompt="reward")
        with patch("portal.vmos_runtime.time.time", return_value=receipt["at"]+241), self.assertRaises(InventoryError):
            rental.update(login_prompt="bonus")
        with transaction.atomic():
            Job.objects.filter(pk=job.pk).update(request_key=uuid4())
            with self.assertRaises(InventoryError):
                rental.update(login_prompt="bonus")
            transaction.set_rollback(True)
        with transaction.atomic():
            tampered = dict(job.detail, calendarReceipt=dict(receipt, at=now))
            Job.objects.filter(pk=job.pk).update(detail=tampered)
            with self.assertRaises(SetupError):
                rental.update(login_prompt="bonus")
            transaction.set_rollback(True)
        self.assertNotIn("login_prompts", rental.lease)
        rental.update(login_prompt="bonus")
        self.assertEqual(rental.lease["login_prompts"], ["bonus"])
        rental.update(verified=True)
        jobs.persist(job, rental.runner, "end", dict(done=0, phase="off", result="success", calendarReceipt={}),
                     {"state": "leased"}, self.t.profile)
        job.refresh_from_db()
        self.assertEqual(job.result, "success")
        self.assertEqual(job.detail["calendarReceipt"], receipt)
        self.assertFalse(job.options)
        self.assertEqual(jobs.start_test_operation(grant, "sync", nonce, original, **params).pk, task.pk)
        with self.assertRaises(Problem):
            jobs.start_test_operation(grant, "sync", nonce, original, home_only=True, resume_login=True)

    def test_resume_login_requires_explicit_consent_and_keeps_intent_after_an_unknown_reply(self):
        from .provision import SetupError
        from .vmos_panels import BUTTONS
        from .vmos_runtime import handset

        grant, original, slot, downloaded = self.downloaded_transfer(events=True)
        orders = list(self.cloud.submissions)
        options = dict(home_only=True, resume_login=True)
        for invalid in (dict(resume_login=True), dict(home_only=True, resume_login=1),
                        dict(options, checked_job=downloaded.pk, observed_at=int(timezone.now().timestamp()))):
            with self.subTest(invalid=invalid), self.assertRaises(Problem):
                jobs.start_test_operation(grant, "sync", uuid4(), original, **invalid)
        taps = []

        def act(action, *, frame, before_input):
            before_input()
            lease = Tenant.objects.get(pk=self.t.pk).handover["vmos"]
            self.assertEqual(lease["login_prompts"], ["bonus"])
            taps.append(action)

        for retry in (False, True):
            nonce = uuid4()
            task = jobs.start_test_operation(grant, "sync", nonce, original, **options)
            grant.job_ids.append(str(task.pk))
            grant.save()
            with self.assertRaises(Problem):
                jobs.start_test_operation(grant, "sync", nonce, original, home_only=True)
            job, rental = self.claim()
            self.assertEqual((job.pk, job.options["sameSlot"], rental.t.device), (task.pk, str(slot.pk), slot.device))
            self.assertTrue(jobs.matches_home_request(job, True, str(original), resume_login=True))
            rental.runner.same_slot = job.options["sameSlot"]
            rental.runner.recheck_transfer = job.options["recheckTransfer"]
            rental.runner.recheck_home = job.options["recheckHome"]
            rental.runner.vmos_download = rental.runner.vmos_transfer = False
            with self.assertRaises(InventoryError):
                rental.update()
            rental.runner.resume_login = job.options["resumeLogin"]
            rental.prepare()
            with self.assertRaises(InventoryError):
                rental.update(login_prompts=[])
            with patch("scripts.vmos_android.connect") as connect:
                phone = connect.return_value.__enter__.return_value
                phone.act.side_effect = act
                with handset(rental, deadline=time.monotonic()+120) as reader:
                    self.assertIsNone(phone.screen_log)
                    self.assertFalse(hasattr(reader, "act"))
                    with self.assertRaises(Unrecognized):
                        reader.login_tap("download", frame=Mock(), before_input=Mock())
                    if not retry:
                        with transaction.atomic():
                            type(grant).objects.filter(pk=grant.pk).update(scan_events=False)
                            with self.assertRaises(SetupError):
                                reader.login_tap("bonus", frame=Mock(), before_input=Mock())
                            transaction.set_rollback(True)
                        self.assertFalse(taps)
                        self.assertIsNone(reader.login_tap("bonus", frame=Mock(), before_input=Mock()))
                    with self.assertRaises(InventoryError):
                        reader.login_tap("bonus", frame=Mock(), before_input=Mock())
            if retry:
                rental.update(verified=True)
            self.complete(job, rental)
            slot.refresh_from_db()
            self.assertEqual(slot.receipt["login_prompts"], ["bonus"])
            self.assertEqual((job.result, slot.state), ("success", "idle") if retry else ("incomplete", "quarantined"))
            self.assertEqual(jobs.start_test_operation(grant, "sync", nonce, original, **options).pk, task.pk)
            with self.assertRaises(Problem):
                jobs.start_test_operation(grant, "sync", nonce, original, home_only=True)
        x, y = BUTTONS["bonus"]
        self.assertEqual(taps, [dict(op="tap", x=2*x, y=2*y)])
        self.assertEqual(self.cloud.submissions, orders)

    def test_reward_ack_requires_an_earlier_reward_and_cannot_replay_after_an_unknown_reply(self):
        from .vmos_runtime import _LoginReader

        grant, original, _, _ = self.downloaded_transfer(events=True)
        task = jobs.start_test_operation(grant, "sync", uuid4(), original, home_only=True, resume_login=True)
        grant.job_ids.append(str(task.pk))
        grant.save()
        job, rental = self.claim()
        rental.runner.same_slot = job.options["sameSlot"]
        rental.runner.recheck_transfer = job.options["recheckTransfer"]
        rental.runner.recheck_home = rental.runner.resume_login = True
        rental.runner.vmos_transfer = rental.runner.vmos_download = False
        rental.prepare()
        taps = []

        def act(action, *, frame, before_input):
            before_input()
            taps.append(Tenant.objects.get(pk=self.t.pk).handover["vmos"]["login_prompts"])

        phone = Mock()
        phone.act.side_effect = act
        reader = _LoginReader(phone, rental)
        with self.assertRaises(InventoryError):
            reader.login_tap("reward_ack", frame=Mock(), before_input=Mock())
        self.assertNotIn("login_prompts", rental.lease)
        rental.update(login_prompt="reward")
        rental.update(login_prompt="ticket")
        self.assertIsNone(reader.login_tap("reward_ack", frame=Mock(), before_input=Mock()))
        with self.assertRaises(InventoryError):
            reader.login_tap("reward_ack", frame=Mock(), before_input=Mock())
        self.assertEqual(taps, [["reward", "ticket", "reward_ack"]])
        rental.update(login_prompt="notice")
        self.assertEqual(rental.lease["login_prompts"], ["reward", "ticket", "reward_ack", "notice"])
        for sent in (["reward_ack"], ["reward_ack", "reward"], ["reward", "reward_ack", "reward_ack"]):
            with self.subTest(sent=sent):
                rental.lease["login_prompts"] = sent
                rental.t.save(update_fields=["handover"])
                with self.assertRaises(InventoryError):
                    rental.update(login_prompt="notice")

    def test_confirmed_transfer_rechecks_only_home_until_identity_verified(self):
        from . import pool

        grant, original, slot, downloaded = self.downloaded_transfer()
        orders = list(self.cloud.submissions)
        with self.assertRaises(Problem):
            self.launch_checked_transfer(grant, original, downloaded)
        with self.assertRaises(Problem):
            jobs.start_test_operation(grant, "sync", uuid4(), original, home_only=True,
                                      checked_job=downloaded.pk, observed_at=int(timezone.now().timestamp()))
        for action, previous, mode in (("sync", None, True), ("events", original, True), ("sync", original, 1)):
            with self.subTest(action=action, previous=previous, mode=mode), self.assertRaises(Problem):
                jobs.start_test_operation(grant, action, uuid4(), previous, home_only=mode)
        for verified in (False, True):
            with self.assertRaises(Problem):
                jobs.start_test_run(self.u, self.t.pk, "grass", 1, uuid4(), grant)
            with self.assertRaises(Problem):
                jobs.start_test_operation(grant, "sync", uuid4(), original)
            nonce = uuid4()
            task = jobs.start_test_operation(grant, "sync", nonce, original, home_only=True)
            grant.job_ids.append(str(task.pk))
            grant.save()
            self.assertEqual(jobs.start_test_operation(grant, "sync", nonce, original, home_only=True).pk, task.pk)
            with self.assertRaises(Problem):
                jobs.start_test_operation(grant, "sync", nonce, original, home_only=True, resume_login=True)
            with self.assertRaises(Problem):
                jobs.start_test_operation(grant, "sync", nonce, original)
            job, rental = self.claim()
            self.assertEqual((job.pk, job.options["sameSlot"], rental.t.device), (task.pk, str(slot.pk), slot.device))
            for data in (job.options, job.detail):
                self.assertIs(data["recheckHome"], True)
                self.assertEqual(data["recheckTransfer"], str(original))
                self.assertNotIn("operatorReceipt", data)
            for key in ("vmosTransfer", "vmosDownload", "rentVmos"):
                self.assertIs(job.options[key], False)
            rental.runner.same_slot = str(slot.pk)
            rental.runner.recheck_transfer = str(original)
            rental.runner.recheck_home = True
            rental.runner.vmos_download = rental.runner.vmos_transfer = False
            rental.prepare()
            with self.assertRaises(InventoryError):
                rental.update(login_prompt="bonus")
            for key in ("submitted", "clone_sent", "transfer_sent", "transfer_ack_sent", "transfer_confirmed", "download_sent"):
                with self.subTest(key=key), self.assertRaises(InventoryError):
                    rental.update(**{key: True})
            if verified:
                rental.update(verified=True)
            self.complete(job, rental)
            self.t.refresh_from_db()
            slot.refresh_from_db()
            self.assertIs(job.detail["recheckHome"], True)
            self.assertFalse(pool.transfer_not_attempted(job))
            self.assertEqual(jobs.start_test_operation(grant, "sync", nonce, original, home_only=True).pk, task.pk)
            with self.assertRaises(Problem):
                jobs.start_test_operation(grant, "sync", nonce, original)
            self.assertEqual(self.cloud.submissions, orders)
            if not verified:
                self.assertEqual((job.result, slot.state, self.t.device), ("incomplete", "quarantined", None))
                self.assertTrue(self.t.pool["paused"])
                with transaction.atomic():
                    Job.objects.filter(pk=job.pk).update(detail=dict(job.detail, recheckHome=False))
                    with self.assertRaises(Problem):
                        jobs.start_test_operation(grant, "sync", nonce, original)
                    with self.assertRaises(Problem):
                        jobs.start_test_operation(grant, "sync", uuid4(), original, home_only=True)
                    transaction.set_rollback(True)
        self.assertEqual((job.result, slot.state, self.t.device), ("success", "idle", slot.device))
        self.assertFalse(self.t.pool["paused"])

    def test_confirmed_transfer_requires_exact_receipt_and_ordered_audit(self):
        grant, original, slot, downloaded = self.downloaded_transfer()
        for change in ({"download_sent": False}, {"transfer_ack_sent": False}, {"transfer_confirmed": False},
                       {"order": "wrong"}, {"verified": True}):
            with self.subTest(change=change), transaction.atomic():
                PoolSlot.objects.filter(pk=slot.pk).update(receipt={**slot.receipt, **change})
                with self.assertRaises(Problem):
                    jobs.start_test_operation(grant, "sync", uuid4(), original, home_only=True)
                transaction.set_rollback(True)
        ack, confirmed, download = ("準備確認一次已核對的遊戲引繼完成提示", "遊戲確認引繼完成", "確認一次已核對的遊戲資源下載")
        trail = Audit.objects.filter(tenant=self.t, at__gte=downloaded.created)
        for names in ((), (ack, confirmed, confirmed), (ack, download, confirmed)):
            with self.subTest(names=names), transaction.atomic():
                rows = list(trail.filter(event__in=(ack, confirmed, download)).order_by("pk"))
                self.assertEqual([r.event for r in rows], [ack, confirmed, download])
                if not names:
                    trail.filter(event__in=(ack, confirmed, download)).delete()
                for row, name in zip(rows, names):
                    trail.filter(pk=row.pk).update(event=name)
                with self.assertRaises(Problem):
                    jobs.start_test_operation(grant, "sync", uuid4(), original, home_only=True)
                transaction.set_rollback(True)

    def test_checked_transfer_requires_fresh_latest_safe_sync(self):
        grant, original, slot, checked = self.checked_transfer()
        at = int(timezone.now().timestamp())
        for source, stamp in ((None, at), (checked.pk, None), (checked.pk, True), (original, at), (uuid4(), at),
                              (checked.pk, at+60), (checked.pk, int(checked.updated.timestamp())-1)):
            with self.subTest(source=source, at=stamp), self.assertRaises(Problem):
                jobs.start_test_operation(grant, "sync", uuid4(), original, checked_job=source, observed_at=stamp)
        with self.assertRaises(Problem):
            jobs.start_test_operation(grant, "sync", uuid4(), checked_job=checked.pk, observed_at=at)
        with self.assertRaises(Problem):
            jobs.start_test_operation(grant, "sync", checked.request_key, original, checked_job=checked.pk, observed_at=at)
        frame, = checked.detail["transfer_checks"]
        for change in ({"transfer_probe": "danger"}, {"transfer_checks": []},
                       *({"transfer_checks": [dict(frame, **{k: not frame[k]})]} for k in
                         ("panel", "frame_rim", "button_ok", "band_ok", "glyph_pair", "control", "digit", "frame_danger"))):
            with self.subTest(change=change), transaction.atomic():
                Job.objects.filter(pk=checked.pk).update(detail={**checked.detail, **change})
                with self.assertRaises(Problem):
                    jobs.start_test_operation(grant, "sync", uuid4(), original, checked_job=checked.pk, observed_at=at)
                transaction.set_rollback(True)
        now = timezone.now().replace(microsecond=0)
        with patch("portal.jobs.timezone.now", return_value=now + timedelta(seconds=91)), self.assertRaises(Problem):
            jobs.start_test_operation(grant, "sync", uuid4(), original, checked_job=checked.pk, observed_at=at)
        with patch("portal.jobs.timezone.now", return_value=now + timedelta(seconds=90)):
            task = jobs.start_test_operation(grant, "sync", uuid4(), original, checked_job=checked.pk,
                                             observed_at=int(now.timestamp()))
        self.assertEqual(task.options["sameSlot"], str(slot.pk))

    def test_transfer_recheck_rejects_ambiguous_receipts_and_unverified_identity(self):
        from . import pool

        grant, original, slot = self.paused_transfer()
        for change in ({"order": "wrong"}, {"transfer_confirmed": True}, {"transfer_ack_sent": True},
                       {"transfer_sent": False}, {"verified": True}, {"download_sent": True}):
            with self.subTest(change=change), transaction.atomic():
                PoolSlot.objects.filter(pk=slot.pk).update(receipt={**slot.receipt, **change})
                with self.assertRaises(Problem):
                    jobs.start_test_operation(grant, "sync", uuid4(), original)
                transaction.set_rollback(True)
        task = jobs.start_test_operation(grant, "sync", uuid4(), original)
        grant.job_ids.append(str(task.pk))
        grant.save()
        with transaction.atomic():
            type(grant).objects.filter(pk=grant.pk).update(sync_role=False)
            self.assertFalse(dispatch._claim("worker", 4, offer=self.cloud.offer()))
            transaction.set_rollback(True)
        job, rental = self.claim()
        rental.runner.same_slot = job.options["sameSlot"]
        rental.runner.recheck_transfer = job.options["recheckTransfer"]
        rental.update(transfer_ack_sent=True)
        self.complete(job, rental)
        self.t.refresh_from_db()
        slot.refresh_from_db()
        self.assertTrue(self.t.pool["paused"])
        self.assertEqual((slot.state, self.t.device, job.result), ("quarantined", None, "incomplete"))
        self.assertFalse(pool.transfer_not_attempted(job))
        with self.assertRaises(Problem):
            jobs.start_test_operation(grant, "sync", uuid4(), original)

    def test_transfer_recheck_only_revisits_an_untouched_original_dialog(self):
        from . import pool

        grant, original, slot = self.paused_transfer()
        orders = list(self.cloud.submissions)
        for _ in range(2):
            task = jobs.start_test_operation(grant, "sync", uuid4(), original)
            grant.job_ids.append(str(task.pk))
            grant.save()
            job, rental = self.claim()
            self.assertEqual(job.options["sameSlot"], str(slot.pk))
            rental.runner.same_slot = job.options["sameSlot"]
            rental.runner.recheck_transfer = job.options["recheckTransfer"]
            rental.prepare()
            detail = dict(job.detail, phase="off", result="incomplete", done=0, message="未能核對遊戲引繼，沒有重送。")
            jobs.persist(job, rental.runner, "end", detail, {"state": "leased"}, self.t.profile)
            job.refresh_from_db()
            self.assertTrue(pool.transfer_not_attempted(job))
        self.assertEqual(orders, self.cloud.submissions)
        with transaction.atomic():
            Audit.objects.filter(tenant=self.t, event="接續原機，禁止新租及還原").update(note="mismatch")
            self.assertFalse(pool.transfer_not_attempted(job))
            with self.assertRaises(Problem):
                jobs.start_test_operation(grant, "sync", uuid4(), original)
            transaction.set_rollback(True)
        Audit.objects.create(who=self.u.username, tenant=self.t, event="準備確認一次已核對的遊戲引繼完成提示")
        self.assertFalse(pool.transfer_not_attempted(job))
        with self.assertRaises(Problem):
            jobs.start_test_operation(grant, "sync", uuid4(), original)

    def test_mcp_dispatch_checks_current_owner_consent_even_on_existing_phone(self):
        self.link(self.t)
        grant = SimpleNamespace(user_id=self.u.pk, tenant_id=self.t.pk, stage_ids=["grass"],
                                rounds=1, job_ids=[], pool_grant=self.t.pool["grant"])
        for changes in (dict(grant="changed"), dict(saved=False), dict(automatic=False),
                        dict(paused=True), dict(bound=False), dict(owner=-1)):
            self.t.refresh_from_db()
            before = self.t.pool.copy()
            self.t.pool.update(changes)
            self.t.save()
            with self.subTest(changes=changes), self.assertRaises(Problem):
                jobs.start_test_run(self.u, self.t.pk, "grass", 1, uuid4(), grant)
            self.t.pool.update(before)
            self.t.save()
        self.assertFalse(Job.objects.filter(active=True).exists())

    def test_mcp_test_stop_and_retry_do_not_touch_a_console_run(self):
        self.link(self.t)
        grant = SimpleNamespace(user_id=self.u.pk, tenant_id=self.t.pk, pool_grant=None, stage_ids=["grass"], rounds=1, job_ids=[])
        task = jobs.start_test_run(self.u, self.t.pk, "grass", 1, uuid4(), grant)
        grant.job_ids.append(str(task.pk))
        stopped = jobs.stop_test_run(self.u, self.t.pk, task.pk, grant)
        self.assertEqual(stopped.result, "stopped")
        console = self.launch(self.t, "run")
        self.assertFalse(jobs.stop_test_run(self.u, self.t.pk, task.pk, grant).active)
        with self.assertRaises(Problem):
            jobs.stop_test_run(self.u, self.t.pk, console.pk, grant)
        with self.assertRaises(Problem):
            jobs.start_test_run(self.u, self.t.pk, "grass", 1, console.request_key, grant)
        console.refresh_from_db()
        self.assertTrue(console.active and not console.stop)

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

    def offline_task(self, action, session, *, closed=True, verified=True, tenant=None):
        tenant = tenant or self.t
        self.launch(tenant, action)
        job, rental = self.claim()
        rental.prepare()
        if not verified:
            rental.update(verified=False)
        runner = jobs.Runner(rental.t, action)
        runner.job_id, runner.execution = job.pk, job.execution

        def run(args, stop):
            try:
                return session(args)
            finally:
                runner.pool_closed = closed
                runner.update(phase="off")

        with self.settings(TESTING=False), patch("portal.jobs.keep_awake"), \
                patch("portal.jobs.reader_available", return_value=True), patch.object(VMOS, "run", side_effect=run):
            runner.work("run", "grass", 1, "off")
        while not runner.updates.empty():
            jobs.persist(job, runner, *runner.updates.get_nowait())
        job.refresh_from_db()
        tenant.refresh_from_db()
        self.assertFalse(job.active)
        return job

    def fail_navigation(self, action, error, *, stopped=None, **flags):
        def fail(args):
            if stopped:
                args.report(stopped=stopped)
            raise error

        job = self.offline_task(action, fail, **flags)
        self.assertEqual((job.result, job.detail["done"]), ("incomplete", 0))
        self.assertIn(str(error), job.detail["message"])
        return job

    @staticmethod
    def event_list():
        from drapo.discovery import snapshot
        from .cloud_vision import event_key

        tier = dict(jp="魔法祭", level="初級", row=0, cost=12, until=(timezone.now()+timedelta(days=1)).isoformat())
        key = event_key(tier)
        verified = snapshot([dict(title=tier["jp"], until=tier["until"], status="ready", levels=[key])])
        verified["events"] = {key: tier}
        return verified

    def test_pool_interruption_preserves_pre_action_memory_evidence(self):
        from .experiment import start_memory

        self.publish_image()
        self.link(self.t)
        recorded = []

        def interrupt(args):
            runner = args.inspect_account.runner
            runner.track_memory = True
            start_memory(runner)
            recorded.append(dict(runner.current["memory_start"]))
            runner.memory.record("home", "dungeon", "everyone")
            raise Unrecognized("scan interrupted")

        job = self.offline_task("events", interrupt, closed=False)
        self.assertEqual(job.result, "incomplete", job.detail)
        self.assertEqual(job.detail["memory_start"], recorded[0])
        self.assertEqual(recorded[0]["game_version"], "321")
        self.assertNotIn("memory_start", jobs.job_info(job, True))
        self.assertFalse(self.t.transitions.exists())

    def test_only_verified_pool_close_shares_menu_hint_and_event_cost(self):
        from .models import StageKnowledge

        self.publish_image()
        self.link(self.t)
        activities = self.event_list()

        def scan(args):
            args.visual_route.memory.record("home", "dungeon", "everyone")
            args.inspect_account.activities = activities
            return 1

        hints = []

        def sync(args):
            hints.append(args.screen_log.game.hint("dungeon"))
            return 1

        with patch("portal.vmos_visit.VmosVisit.read", return_value=None):
            for flags in (dict(closed=False), dict(verified=False)):
                with self.subTest(**flags), transaction.atomic():
                    job = self.offline_task("events", scan, **flags)
                    self.assertEqual(job.result, "incomplete", job.detail)
                    self.assertFalse(self.t.transitions.exists())
                    self.assertFalse(StageKnowledge.objects.exists())
                    transaction.set_rollback(True)

            job = self.offline_task("events", scan)
            self.assertEqual(job.result, "success", job.detail)
            stage = StageKnowledge.objects.get()
            self.assertEqual((stage.game_version, stage.stp), ("321", 12))
            self.link(self.other)
            job = self.offline_task("sync", sync, tenant=self.other)
            self.assertEqual(job.result, "success", job.detail)
            self.assertEqual(hints, ["home -> everyone"])
            self.assertFalse(self.other.transitions.exists())

    def test_events_save_a_verified_list_without_hud_and_keep_it_when_next_scan_is_empty(self):
        from .game import record

        self.link(self.t)
        profile = self.t.profile = record({}, dict(stp=27, capacity=45), "device")
        self.t.save(update_fields=["profile"])
        verified = self.event_list()

        def scan(args):
            visit = args.inspect_account
            visit.activities = activities
            visit.scan_error = "" if activities else "未能核對活動清單或橫幅。"
            return 1

        for activities, result, message in (
            (verified, "success", "保留上次角色資料"),
            (None, "incomplete", "未能核對活動清單或橫幅。保留上次活動紀錄。"),
        ):
            with self.subTest(result=result), patch("portal.vmos_visit.VmosVisit.read",
                                                    side_effect=Unrecognized("HUD OCR failed")) as read:
                job = self.offline_task("events", scan)
                read.assert_called_once()
                self.assertEqual(job.result, result, job.detail)
                self.assertIn(message, job.detail["message"])
                self.assertEqual(self.t.profile, profile)
                self.assertEqual(self.t.activities, verified)
                self.assertFalse(self.t.pool["paused"])

    def pre_home_failure(self, shades, seen):
        from scripts.vmos_android import V08

        self.link(self.t)
        phone = V08("offline", "test")
        phone.size = (720, 1600)
        phone.pin, phone.foreground = Mock(), Mock(return_value=PACKAGE)
        phone.cmd = Mock(side_effect=[
            cv.imencode(".png", np.full((1600, 720, 3), shade, np.uint8))[1].tobytes() for shade in shades
        ])

        def session(args):
            visit = args.inspect_account
            runner = visit.runner
            args.vmos_until = time.monotonic() + 300
            visit.rental = Mock(lease={"verified": True})

            def login(device, options, stop):
                visit.phone, visit.args, visit.guard, visit.sequence = device, options, stop, None
                visit.pause = Mock()
                visit.advance()

            with (patch("portal.vmos_visit.seen", side_effect=seen),
                  patch("portal.vmos_visit.time", monotonic=lambda: time.monotonic() + 9)):
                VMOS(runner.tenant, runner).session(phone, visit.rental, args, login, runner.stop)

        with patch("portal.diagnostic_image.recognize", return_value=[{"text": "TOUCH START"}]):
            job = self.offline_task("sync", session)
        self.assertEqual([c.args for c in phone.cmd.call_args_list],
                         [("exec-out", "screencap", "-p")] * len(shades))
        incident = job.screen_incidents.get()
        self.assertEqual((incident.job_id, incident.phase), (job.pk, "login"))
        self.assertIsNotNone(incident.screenshot)
        image = decode(incident.screenshot)
        self.assertAlmostEqual(image[600, 270].mean(), shades[-1], delta=2)
        return job, incident

    def test_sync_stale_title_keeps_the_last_observation_without_another_capture(self):
        job, incident = self.pre_home_failure([90, 170], lambda im, cue: cue == "title")
        self.assertIn("未送出點擊", job.detail["message"])
        self.assertEqual(incident.decisions[0]["reason"], "stale")
        self.assertGreater(incident.decisions[0]["elapsed_ms"], 8000)

    def test_sync_failure_after_adb_close_keeps_the_pre_home_frame_and_phase(self):
        _, incident = self.pre_home_failure([125], RuntimeError("local recognition failed"))
        self.assertEqual(incident.decisions[0]["reason"], "worker_error")

    def test_unrecognized_screen_is_not_reported_as_a_protected_prompt(self):
        self.link(self.t)
        job = self.fail_navigation("events", Unrecognized("未能核對畫面。"))
        incident = job.screen_incidents.get()
        self.assertEqual(incident.decisions[0]["reason"], "unknown_screen")
        self.assertIsNone(incident.screenshot)
        self.assertTrue(self.t.pool["paused"])

    def test_unconfirmed_event_input_pauses_management_even_on_a_verified_phone(self):
        from .menus import UnsafeMenu
        self.link(self.t)
        reason = "未收到 VMOS 操作確認，沒有重送。"

        def unsafe_scan(args):
            visit = args.inspect_account
            visit.login = Mock()
            visit.scan = Mock(side_effect=UnsafeMenu(reason))
            return visit.session()

        job = self.offline_task("events", unsafe_scan)
        self.assertEqual((job.result, job.detail["phase"]), ("incomplete", "paused"))
        self.assertIn(reason, job.detail["message"])
        self.assertTrue(self.t.pool["paused"])

    def test_agent_scan_timeout_keeps_the_verified_phone_and_prior_events(self):
        from types import SimpleNamespace
        from threading import Event
        from .test_vmos_navigation import Phone, decision, screen

        self.link(self.t)
        self.t.activities = self.event_list()
        self.t.save(update_fields=["activities"])
        previous = self.t.activities

        def scan(args):
            visit = args.inspect_account
            visit.guard, visit.sequence, visit.phone = Event(), None, Phone(screen(), screen())
            visit.identity = Mock()
            visit.identity.owns.return_value = True
            visit.read = Mock(return_value={})
            now = time.monotonic()
            visit.args = SimpleNamespace(vmos_until=now + 125)

            def pause(seconds):
                nonlocal now
                if seconds == 1:
                    now += 125

            visit.pause = pause
            with (patch("portal.vmos_visit.time", monotonic=lambda: now),
                  patch("portal.menu_session.recognize", return_value=[]),
                  patch("portal.vmos_scan.monotonic", side_effect=lambda: now),
                  patch("portal.vmos_visit.read_menu", return_value=decision("home")),
                  patch("drapo.vision_agent.recover", return_value=decision("wait"))):
                result = visit.session()
            self.assertFalse(visit.phone.actions)
            return result

        job = self.offline_task("events", scan)
        self.assertEqual(job.result, "incomplete")
        self.assertIn("活動掃描已達工作時限。", job.detail["message"])
        self.assertEqual(self.t.activities, previous)
        self.assertFalse(self.t.pool["paused"])
        self.assertEqual(job.screen_incidents.latest("pk").decisions[-1]["reason"], "timeout")

    def test_clean_menu_failure_ends_only_the_task_and_next_request_reuses_phone(self):
        from .vmos_route import NavigationIncomplete
        device = self.link(self.t)
        lease = self.t.handover["vmos"]
        for action in ("sync", "events", "run"):
            with self.subTest(action=action):
                error = NavigationIncomplete("未能辨認選單，沒有出發。")
                job = self.fail_navigation(action, error)
                self.assertEqual(job.detail["message"], str(error))
                self.assertFalse(self.t.pool["paused"])
                self.assertEqual(self.t.device, device)
                slot = PoolSlot.objects.get()
                self.assertEqual((slot.state, slot.tenant_id, slot.receipt), ("idle", self.t.pk, lease))
                self.assertFalse(Job.objects.filter(active=True).exists())
        self.assertEqual(len(self.cloud.submissions), 2)

    def test_unconfirmed_close_or_existing_conflict_still_pauses_management(self):
        from .vmos_route import NavigationIncomplete
        self.link(self.t)
        for error, flags, state in (
            (NavigationIncomplete("未能辨認選單。"), dict(closed=False), "quarantined"),
            (NavigationIncomplete("未能辨認選單。"), dict(verified=False), "quarantined"),
            (NavigationIncomplete("未能辨認選單。"), dict(stopped="session_conflict"), "idle"),
            (NavigationIncomplete("未能辨認選單。"), dict(stopped="clear_unverified"), "idle"),
            (Unrecognized("未收到出發確認，沒有重送。"), {}, "idle"),
        ):
            with self.subTest(error=error, **flags), transaction.atomic():
                job = self.fail_navigation("run", error, **flags)
                self.assertEqual(job.detail["phase"], "paused")
                self.assertTrue(self.t.pool["paused"])
                self.assertEqual(PoolSlot.objects.get().state, state)
                transaction.set_rollback(True)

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
        body = self.edit_data(self.other, "Rowan", "other-password")
        self.assertEqual(send(self.client, url(self.other, "pool"), body).json(),
                         {"duplicateAccount": str(self.t.pk)})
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

    def test_missing_vision_key_neither_rents_nor_quarantines_a_verified_slot(self):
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
            self.assertIn("雲端辨認服務未就緒", task.detail["message"])
            self.assertEqual(list(PoolSlot.objects.values()), before)
            self.t.refresh_from_db()
            self.assertFalse(self.t.pool["paused"])

    def test_invalid_signature_does_not_claim_a_verified_slot(self):
        self.link(self.t)
        task = self.launch(self.t, "run", 2)
        Tenant.objects.filter(pk=self.t.pk).update(signature=b"invalid")
        before = list(PoolSlot.objects.values())
        with transaction.atomic():
            self.assertFalse(dispatch._claim("worker", 4, offer=self.cloud.offer()))
        task.refresh_from_db()
        self.assertEqual((task.active, task.result), (False, "incomplete"))
        self.assertEqual(list(PoolSlot.objects.values()), before)

    def test_last_leg_prepares_vision_once_before_launch(self):
        self.link(self.t)
        task = self.launch(self.t, "run", 2)
        task.detail["done"] = 1
        task.save(update_fields=["detail"])
        with patch("portal.cloud_vision.prepare") as prepare:
            job, _ = self.claim()
            prepare.assert_called_once_with(job.tenant)
            with patch("portal.dispatch.Thread") as thread:
                dispatch._launch(job)
            thread.return_value.start.assert_called_once()
            prepare.assert_called_once()

    def test_both_equipment_groups_survive_initial_link_and_requeue(self):
        self.launch(self.t, "run", deckGroup=4, spGroup=7)
        job, rental = self.claim()
        rental.prepare()
        self.complete(job, rental)
        nxt, _ = self.claim()
        self.assertEqual((nxt.action, nxt.detail["deckGroup"], nxt.detail["spGroup"]), ("run", 4, 7))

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

    def legacy_reservation(self):
        pending = dict(new_pool(self.u), pendingLookup=lookup.for_code("Unfinished"),
                       lookupUntil=int(time.time()) + 600)
        return Tenant.objects.create(name="legacy-pending", alias="待保存", owner=self.u, enrollee=self.u,
                                     provider="vmos", handover={"pool": pending})

    def test_active_legacy_link_prevents_create_or_edit_until_it_has_closed(self):
        tag = lookup.for_code("InFlight")
        job = Job.objects.create(tenant=self.other, actor=self.u, action="link", execution="worker",
                                 result="running", options={"pendingLookup": tag})
        create = self.account_data("InFlight", "Solo")
        edit = self.edit_data(self.t, "InFlight", "new-password")
        for endpoint, data in (("/api/my-games", create), (url(self.t, "pool"), edit)):
            denied = send(self.client, endpoint, data)
            self.assertEqual(denied.status_code, 409, denied.content)
            for private in (tag, str(job.pk), str(self.other.pk), "InFlight"):
                self.assertNotIn(private, str(denied.json()))
        self.assertEqual(pool_secret.read(self.t), ["Rowan", "synthetic-pass"])
        Job.objects.filter(pk=job.pk).update(active=False, result="stopped")
        self.assertTrue(send(self.client, "/api/my-games", create).json()["saved"])

    def test_legacy_queued_save_is_cancelled_without_starting_a_worker_or_purchasing(self):
        t = self.legacy_reservation()
        job = Job.objects.create(tenant=t, actor=self.u, action="credentials",
                                 options=dict(pool=t.pool["grant"], revision=t.revision))
        with transaction.atomic():
            dispatch.lock()
            self.assertFalse(dispatch._claim("worker", 1, offer=self.cloud.offer()))
        job.refresh_from_db()
        t.refresh_from_db()
        self.assertEqual((job.active, job.result, job.execution), (False, "stopped", ""))
        self.assertNotIn("pendingLookup", t.pool)
        self.assertFalse(PoolCredential.objects.filter(tenant=t).exists())
        self.assertFalse(PoolSlot.objects.exists() or self.cloud.submissions)

    def test_legacy_reservation_can_only_be_completed_by_matching_code(self):
        t = self.legacy_reservation()
        wrong = self.edit_data(t, "Mismatched", "new-password")
        self.assertEqual(send(self.client, url(t, "pool"), wrong).status_code, 409)
        self.assertFalse(PoolCredential.objects.filter(tenant=t).exists())
        self.save(t, "Unfinished", "new-password")
        self.assertNotIn("pendingLookup", t.pool)
        self.assertNotIn("lookupUntil", t.pool)
        self.assertEqual(pool_secret.read(t), ["Unfinished", "new-password"])
        self.assertFalse(Job.objects.exists() or PoolSlot.objects.exists())

    def test_legacy_reservation_is_private_until_it_expires(self):
        t = self.legacy_reservation()
        self.client.force_login(User.objects.create_user("friend"))
        data = self.account_data("Unfinished", "New")
        denied = send(self.client, "/api/my-games", data)
        self.assertEqual(denied.status_code, 409, denied.content)
        self.assertEqual(set(denied.json()), {"error"})
        self.assertNotIn(str(t.pk), denied.json()["error"])
        self.assertNotIn(t.alias, denied.json()["error"])
        t.pool["lookupUntil"] = 1
        t.save(update_fields=["handover"])
        retry = send(self.client, "/api/my-games", data)
        self.assertEqual(retry.status_code, 200, retry.content)
        self.assertNotEqual(retry.json()["id"], str(t.pk))
        self.assertFalse(Job.objects.exists() or PoolSlot.objects.exists())

    def test_revoke_releases_legacy_reservation_without_launching_a_save(self):
        t = self.legacy_reservation()
        response = send(self.client, url(t, "pool"), dict(action="revoke", revision=t.revision))
        self.assertEqual(response.status_code, 200, response.content)
        t.refresh_from_db()
        self.assertNotIn("pendingLookup", t.pool)
        self.assertNotIn("lookupUntil", t.pool)
        self.account("Unfinished", "重新新增")
        self.assertFalse(Job.objects.exists() or PoolSlot.objects.exists())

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

    def test_removed_account_rejects_late_save_without_restoring_credentials(self):
        before = self.edit_data(self.t, "Late", "ignored-password")
        self.remove_account()
        response = send(self.client, url(self.t, "pool"), before)
        self.assertEqual(response.status_code, 404)
        self.assertFalse(PoolCredential.objects.filter(tenant=self.t).exists())
        self.assertFalse(Job.objects.exists() or PoolSlot.objects.exists() or self.cloud.submissions)

    def test_heartbeat_recovers_removal_only_after_job_and_dispatcher_exit(self):
        job = Job.objects.create(tenant=self.t, actor=self.u, action="credentials",
                                 result="running", execution="worker", options={"pool": self.t.pool["grant"]})
        with transaction.atomic():
            row = dispatch.lock()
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
        pending = self.legacy_reservation()
        self.launch(self.t)
        answer = send(self.admin, "/api/admin/users", dict(id=self.u.pk, role="user",
                      active=True, reset=True, tenants=[]))
        self.assertEqual(answer.status_code, 200)
        self.assertFalse(PoolCredential.objects.filter(tenant__owner=self.u).exists())
        pending.refresh_from_db()
        self.assertNotIn("pendingLookup", pending.pool)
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

    def test_operator_receipt_is_checked_at_intent_but_does_not_expire_during_binding(self):
        grant, original, slot, checked = self.checked_transfer()
        task = self.launch_checked_transfer(grant, original, checked)
        job, rental = self.claim()
        self.assertEqual(task.pk, job.pk)
        with patch("portal.cloud_vision.prepare"), patch("portal.dispatch.Thread"), \
                patch("portal.jobs.Runner", return_value=rental.runner):
            runner, _ = dispatch._launch(job)
        receipt = task.detail["operatorReceipt"]
        self.assertEqual(runner.operator_receipt, receipt)
        rental.prepare()
        for now in (receipt["at"] - 1, receipt["at"] + 181):
            with self.subTest(now=now), patch("portal.vmos_runtime.time") as clock:
                clock.time.return_value = now
                with self.assertRaises(InventoryError):
                    rental.update(transfer_ack_sent=True)
        for replacement in (None, False, dict(receipt, at=float(receipt["at"])), dict(receipt, job=str(original))):
            with self.subTest(replacement=replacement), transaction.atomic():
                Job.objects.filter(pk=job.pk).update(detail=dict(job.detail, operatorReceipt=replacement))
                with self.assertRaises(InventoryError):
                    rental.update(transfer_ack_sent=True)
                transaction.set_rollback(True)
        with transaction.atomic():
            Job.objects.filter(pk=receipt["job"]).update(result="success")
            with self.assertRaises(InventoryError):
                rental.update(transfer_ack_sent=True)
            transaction.set_rollback(True)
        self.assertFalse(rental.lease.get("transfer_ack_sent"))
        with patch("portal.vmos_runtime.time") as clock:
            clock.time.return_value = receipt["at"] + 180
            rental.update(transfer_ack_sent=True)
            clock.time.return_value += 1
            rental.update(transfer_confirmed=True)
            rental.update(verified=True)
        self.assertTrue(rental.lease["verified"])
        self.assertEqual(rental.t.device, slot.device)

    def test_operator_receipt_is_rejected_outside_a_transfer_recheck(self):
        self.launch(self.t)
        job, rental = self.claim()
        receipt = {"job": str(uuid4()), "at": int(time.time())}
        rental.runner.operator_receipt = receipt
        Job.objects.filter(pk=job.pk).update(options=dict(job.options, operatorReceipt=receipt),
                                             detail=dict(job.detail, operatorReceipt=receipt))
        with self.assertRaises(InventoryError):
            rental.update()
