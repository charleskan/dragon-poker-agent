"""Offline checks for post-transfer update and resource prompts."""
from hashlib import sha256
import time
from unittest.mock import Mock, call, patch

import numpy as np
from django.test import SimpleTestCase

from drapo.device import PACKAGE
from drapo.registration import Unrecognized
from .vmos_panels import DOWNLOAD, crop, download_size, digest
from .vmos_update import MARKET, update_game, verified_listing
from .vmos_visit import VmosVisit


LISTING = f"""<hierarchy>
<node package="{MARKET}" bounds="[243,209][675,288]" text="ドラゴンポーカー"/>
<node package="{MARKET}" bounds="[243,262][366,338]" text="ASOBISM,Inc."/>
<node package="{MARKET}" bounds="[502,436][564,481]" enabled="true" text="更新" content-desc="更新"/>
</hierarchy>"""


class UpdateTests(SimpleTestCase):
    def setUp(self):
        self.v = v = Mock()
        v.runner.vmos_download = True
        v.rental.lease = dict(restored=True, transfer_confirmed=True)
        v.phone.size = (720, 1600)
        v.phone.foreground.return_value = MARKET
        v.args.vmos_until = time.monotonic() + 1000
        self.old = b"versionName=4.13.0\n"
        self.new = b"versionName=4.14.0\n"
        self.tap = call("shell", "input", "tap", "533", "458")

    def test_exact_free_listing(self):
        self.assertTrue(verified_listing(LISTING.encode()))
        for old, new in (("更新", "購入"), ("更新", "ログイン"), ("true", "false"),
                         ("ドラゴンポーカー", "ドラゴンポーカー 2"), ("ASOBISM", "wrong"),
                         (MARKET, "wrong"), ("502", "503"), ("</hierarchy>", LISTING[11:].replace("502", "503"))):
            self.assertFalse(verified_listing(LISTING.replace(old, new).encode()))
        self.assertFalse(verified_listing(b""))

    def test_two_reads_then_one_tap_and_return_to_game(self):
        phone = self.v.phone
        phone.cmd.side_effect = [self.old, b"", LISTING.encode(), LISTING.encode(), b"", self.old, self.new, self.new]
        update_game(self.v)
        self.assertEqual(phone.cmd.call_args_list.count(self.tap), 1)
        phone.act.assert_called_once_with(dict(op="open_app", package=PACKAGE))
        self.assertTrue(self.v.rental.update.call_args_list[1].kwargs["play_update_sent"])

    def test_reject_drift_and_replay(self):
        self.v.phone.cmd.side_effect = [self.old, b"", LISTING.encode(), LISTING.replace("更新", "購入").encode()]
        with self.assertRaises(Unrecognized):
            update_game(self.v)
        self.assertNotIn(self.tap, self.v.phone.cmd.call_args_list)
        self.v.phone.reset_mock()
        for flag, value in (("play_update_sent", True), ("transfer_confirmed", False), ("restored", False)):
            with patch.dict(self.v.rental.lease, {flag: value}), self.assertRaises(Unrecognized):
                update_game(self.v)
            self.v.phone.cmd.assert_not_called()

    def test_changed_size_or_cancel_button_invalidates_fingerprint(self):
        image = np.zeros((1200, 540, 3), dtype=np.uint8)
        body, *controls = [crop(image, box) for box in DOWNLOAD]
        expected = sha256(body[:, :, 0].tobytes() + b"".join(x.tobytes() for x in controls)).hexdigest()
        with patch("portal.vmos_panels.DOWNLOAD_928", expected):
            self.assertEqual(download_size(image), 928)
            image[505, 174] = 15
            self.assertEqual(download_size(image), 928)
            for x, y in ((271, 590), (159, 645), (330, 648), (239, 450), (177, 494)):
                altered = image.copy()
                altered[y, x] = 255
                self.assertIsNone(download_size(altered))
        with patch("portal.vmos_panels.patterns", return_value={"download": digest(image)}):
            self.assertEqual(download_size(image), 923)
            for x, y in ((271, 590), (159, 645), (330, 648), (239, 450), (177, 494)):
                altered = image.copy()
                altered[y, x] = 255
                self.assertIsNone(download_size(altered))

    def test_pool_only_928_and_no_duplicate_confirmation(self):
        v = self.v
        v.capture.return_value.image = np.zeros((1200, 540, 3), dtype=np.uint8)
        with patch("portal.vmos_visit.seen", side_effect=lambda im, key: key == "download"), \
                patch("portal.vmos_visit.download_size", return_value=928):
            v.rental.t.pool = {}
            with self.assertRaises(Unrecognized):
                VmosVisit.advance(v)
            v.tap.assert_not_called()
            v.rental.t.pool = {"bound": False}
            with self.assertRaisesRegex(Unrecognized, "相同提示"):
                VmosVisit.advance(v)
            v.tap.assert_called_once()
            self.assertTrue(v.rental.update.call_args.kwargs["download_sent"])
            v.rental.lease["download_sent"] = True
            with self.assertRaisesRegex(Unrecognized, "沒有重送"):
                VmosVisit.advance(v)
            v.tap.assert_called_once()
