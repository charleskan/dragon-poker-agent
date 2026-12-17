"""Offline release gate, actual Android package parsing and mandatory update checks."""
from unittest.mock import Mock, patch

import numpy as np
from django.test import SimpleTestCase

from drapo.device import PACKAGE
from drapo.registration import Unrecognized
from . import vmos_update as updates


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
