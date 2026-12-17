"""Offline release gate, actual Android package parsing and mandatory update checks."""
from unittest.mock import Mock, patch

import numpy as np
from django.test import SimpleTestCase, TestCase, override_settings

from drapo.device import PACKAGE
from drapo.registration import Unrecognized
from . import jobs, test_pool, vmos_update as updates
from .models import Job, MasterImage, PoolSlot
from .provision import SetupError


class VersionChecks(SimpleTestCase):
    def test_one_installed_android_version_required(self):
        phone = Mock()
        ok = b"  versionCode=123 minSdk=23 targetSdk=35\r\n    versionName=5.6.7\r\n"
        phone.cmd.return_value = ok
        self.assertEqual(updates.installed_version(phone), ("5.6.7", 123))
        phone.cmd.assert_called_once_with("shell", "dumpsys", "package", PACKAGE)
        phone.pin.assert_called_once()
        for raw in (b"", ok + ok, ok.replace(b"123", b"0"), ok.replace(b"123", b"true"),
                    ok.replace(b"5.6.7", b"bad"), ok.replace(b"5.6.7", b"5.6.7-dev")):
            phone.cmd.return_value = raw
            with self.subTest(raw=raw), self.assertRaises(Unrecognized):
                updates.installed_version(phone)

    def test_version_independent_local_cues_must_agree(self):
        im = np.zeros((1200, 540, 3), dtype=np.uint8)
        def detected(heading, logo):
            with patch.object(updates, "recognize", side_effect=[[dict(text=heading)], [dict(text=logo)]]):
                return updates.mandatory_update(im)
        self.assertTrue(detected("新しいバージョンにアップデートしてください", "GooglePlay"))
        self.assertFalse(detected("更新してください", "Cancel"))
        self.assertFalse(detected("データダウンロード", "GooglePlay"))
        self.assertFalse(detected("アップデートのお知らせ", "GooglePlay"))
        with patch.object(updates, "rectangles", return_value=[(1, 2)]), patch.object(updates, "recognize") as ocr:
            self.assertFalse(updates.mandatory_update(im))
            ocr.assert_not_called()

    def test_unstable_prompt_or_cancel_never_blocks_or_opens_play(self):
        phone, rental = Mock(), Mock()
        phone.image.return_value = im = np.zeros((1200, 540, 3), dtype=np.uint8)
        for stopped in (False, True):
            rental.stop.wait.return_value = stopped
            with patch.object(updates, "mandatory_update", side_effect=[True, False]), \
                    patch.object(updates, "suspend") as suspend, self.assertRaises(Unrecognized):
                updates.check_prompt(phone, rental, im)
            suspend.assert_not_called()
        phone.act.assert_not_called()
        phone.cmd.assert_not_called()


@override_settings(CLOUD=True, LOCAL=False, COMPONENT="worker")
class ForcedUpdateTests(TestCase):
    setUp = test_pool.PoolTest.setUp
    account_data = staticmethod(test_pool.PoolTest.account_data)
    account = test_pool.PoolTest.account
    launch = test_pool.PoolTest.launch
    claim = test_pool.PoolTest.claim
    complete = test_pool.PoolTest.complete
    link = test_pool.PoolTest.link
    publish_image = test_pool.PoolTest.publish_image

    def reuse(self):
        self.link(self.t)  # Legacy phone with no version metadata.
        self.publish_image()
        self.launch(self.t, "events")
        job, rental = self.claim()
        rental.prepare()
        self.assertFalse(job.options.get("upgrade") or rental.just_restored)
        return job, rental

    def test_forced_update_on_legacy_phone_schedules_upgrade_on_next_job(self):
        job, rental = self.reuse()
        before = rental.lease.copy()
        phone = Mock()
        phone.image.return_value = im = np.zeros((1200, 540, 3), dtype=np.uint8)
        phone.cmd.return_value = b"versionCode=320 minSdk=20\nversionName=6.7.7\n"
        with patch.object(updates, "mandatory_update", return_value=True) as prompt, \
                self.assertRaisesRegex(updates.UpdateRequired, "已保留原機"):
            updates.check_prompt(phone, rental, im)
        self.assertEqual(prompt.call_count, 2)
        phone.cmd.assert_called_once_with("shell", "dumpsys", "package", PACKAGE)
        phone.act.assert_not_called()
        self.assertEqual(rental.lease, dict(before, installed_code=320))
        self.assertFalse(MasterImage.blocked())
        jobs.persist(job, rental.runner, "end", dict(job.detail, result="incomplete", phase="off", done=0),
                     {"state": "leased"}, rental.t.profile)
        slot = PoolSlot.objects.get(tenant=self.t)
        self.assertEqual((slot.state, slot.receipt), ("idle", rental.lease))
        self.launch(self.t, "events")
        again, _ = self.claim()
        self.assertIs(again.options["upgrade"], True)
        self.assertEqual(again.options["slot"], str(slot.pk))
        self.assertEqual(len(self.cloud.submissions), 2)

    def test_stopped_or_revoked_job_cannot_record_or_block(self):
        job, rental = self.reuse()
        for change in (dict(stop="stop"), dict(stop="", options=dict(job.options, pool="revoked"))):
            Job.objects.filter(pk=job.pk).update(**change)
            with self.subTest(change=change), self.assertRaises(SetupError):
                updates.suspend(rental, ("6.7.8", 321))
            self.t.refresh_from_db()
            self.assertNotIn("installed_code", self.t.handover["vmos"])
            self.assertFalse(MasterImage.blocked())

    def test_stale_restore_fresh_clone_unverified_or_expired_cannot_record(self):
        _, rental = self.reuse()
        old = ("6.7.7", 320)
        self.assertFalse(updates.suspend(rental, old, stale_restore=True))
        self.assertNotIn("installed_code", rental.lease)
        rental.just_restored = True
        self.assertFalse(updates.suspend(rental, old))
        self.assertNotIn("installed_code", rental.lease)
        rental.just_restored = False
        rental.update(verified=False)
        self.assertFalse(updates.suspend(rental, old))
        self.assertNotIn("installed_code", rental.lease)
        rental.update(verified=True, expires="2000-01-01T00:00:00+00:00")
        self.assertFalse(updates.suspend(rental, old))
        self.assertNotIn("installed_code", rental.lease)
        self.assertFalse(MasterImage.blocked())
