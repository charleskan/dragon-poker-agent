"""Offline checks for post-transfer update and resource prompts."""
import time
from unittest.mock import Mock, call, patch

from django.test import SimpleTestCase

from drapo.device import PACKAGE
from drapo.registration import Unrecognized
from .vmos_update import MARKET, update_game, verified_listing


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
