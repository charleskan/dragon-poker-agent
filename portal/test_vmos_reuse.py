import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch

import numpy as np
from django.test import SimpleTestCase, override_settings

from drapo.device import Frame, PACKAGE
from drapo.quests import CATALOGUE
from drapo.registration import Unrecognized
from .models import Tenant
from .provision import SetupError
from .test_vmos_cloud import Offline
from .tests import synthetic_identity
from .vmos import device_key
from .vmos_route import V08Identity
from .vmos_runtime import Client, Rental, VMOS, expiry, fingerprint
from .vmos_visit import VmosVisit


@override_settings(CLOUD=True, LOCAL=False, COMPONENT="worker")
class ReuseTests(SimpleTestCase):
    def setUp(self):
        self.cloud = Offline()
        self.cloud._use_active_image = True
        child = self.cloud.created
        self.cloud.rows.append(child)
        key = device_key(child)
        image = dict(generation=2, template=fingerprint(self.cloud.backup),
                     game_version="4.14.0", version_code=225)
        self.lease = dict(image, assigned=key, order="dp" + "a" * 32, expires=expiry(child), submitted=True)
        tenant = Tenant(provider="vmos", device=key, signature=synthetic_identity().raw,
                        handover=dict(pool=dict(bound=True, saved=True), vmos=self.lease))
        self.runner = SimpleNamespace(stop=self.cloud.stop, update=Mock(), set_device=Mock(), leg_count=2,
                                      upgrade=False)
        self.vm = VMOS(tenant, self.runner)
        self.enterContext(patch.dict(os.environ, DRAPO_COMPONENT="worker"))
        self.enterContext(patch.object(Client, "worker", return_value=self.cloud))
        self.enterContext(patch.object(Rental, "update", side_effect=self.lease.update))
        self.secret = self.enterContext(patch("portal.pool_secret.read", return_value=[]))
        self.enterContext(patch("portal.master.active_image", return_value=dict(image, name="current")))
        self.enterContext(patch("portal.vmos_runtime.warm_policy"))
        self.inventory = self.enterContext(patch.object(self.cloud, "_request", return_value=[
            dict(padCode=child["padCode"], apps=[])]))
        self.phone = self.enterContext(patch("scripts.vmos_android.connect")).return_value.__enter__.return_value
        self.phone.foreground.return_value = PACKAGE
        self.session = self.enterContext(patch.object(self.vm, "session", wraps=self.vm.session))

    def execute(self, action):
        self.runner.action = action
        self.runner.vmos_transfer = not self.lease.get("verified")
        args = SimpleNamespace(quest="grass", quest_entry=CATALOGUE["grass"], calibrated=Mock(),
                               identity=V08Identity(self.vm.t.signature), sp="off", seconds=300, team="cpu", runs=2,
                               inspect_account=None if action == "run" else AsyncMock(return_value=1))
        return self.vm.run(args, self.runner.stop)

    def test_verified_phone_needs_no_provider_or_android_version_lookup(self):
        self.lease.update(clone_sent=True, batch="previous", restored=True, transfer_sent=True,
                          transfer_confirmed=True, verified=True)
        self.phone.image.return_value = np.zeros((1200, 540, 3), dtype=np.uint8)
        self.enterContext(patch("portal.vmos_update.seen", return_value=True))
        self.enterContext(patch("portal.vmos_runtime.run_live", new=AsyncMock(return_value=1)))
        bind = self.enterContext(patch("portal.vmos_visit.VmosVisit.bind"))
        for recorded in (True, False):
            if not recorded:
                self.lease["template"] = fingerprint("legacy")
                for key in ("generation", "game_version", "version_code"):
                    self.lease.pop(key)
            for action in ("events", "sync", "run"):
                with self.subTest(action=action, recorded=recorded):
                    self.session.reset_mock()
                    self.assertEqual(self.execute(action), 1)
                    self.session.assert_called_once()
                    self.assertFalse(self.session.call_args.args[1].just_restored)
                    self.inventory.assert_not_called()
                    self.phone.cmd.assert_not_called()
                    bind.assert_not_called()
                    self.assertFalse(self.cloud.submissions)

    def test_events_on_reassigned_phone_checks_android_once_before_session(self):
        self.session.return_value = 1
        self.phone.cmd.return_value = b"versionName=4.14.0\nversionCode=225\n"
        self.assertEqual(self.execute("events"), 1)
        self.assertEqual([op for op, _ in self.cloud.submissions], ["clonePadBackup"])
        self.phone.cmd.assert_called_once_with("shell", "dumpsys", "package", PACKAGE)
        self.session.assert_called_once()
        self.assertTrue(self.session.call_args.args[1].just_restored)

    def test_events_on_mismatched_restore_never_enters_session(self):
        self.phone.cmd.return_value = b"versionName=4.15.0\nversionCode=226\n"
        with self.assertRaises(Unrecognized):
            self.execute("events")
        self.phone.cmd.assert_called_once_with("shell", "dumpsys", "package", PACKAGE)
        self.session.assert_not_called()

    def transfer_recheck(self):
        self.lease.update(clone_sent=True, batch="original-batch", restored=True, transfer_sent=True)
        self.runner.action = "sync"
        self.runner.tenant = self.vm.t
        self.runner.memory = Mock()
        self.runner.same_slot = "a" * 32
        self.runner.recheck_transfer = "previous"
        self.runner.vmos_transfer, self.runner.vmos_download = False, True
        self.phone.cmd.return_value = b"versionName=4.14.0\nversionCode=225\n"
        identity = V08Identity(self.vm.t.signature)
        visit = VmosVisit(identity, self.runner.update)
        visit.advance = Mock()
        visit.pause = Mock()
        visit.home_pair = Mock(return_value=(identity, None, SimpleNamespace(image=self.phone.image.return_value)))
        return SimpleNamespace(identity=identity, inspect_account=visit, screen_log=Mock())

    def test_transfer_recheck_resumes_only_after_confirmation(self):
        args = self.transfer_recheck()
        visit = args.inspect_account

        def confirm():
            self.assertIsNone(self.phone.screen_log)
            visit.rental.update(transfer_ack_sent=True)
            visit.rental.update(transfer_confirmed=True)

        with (patch("portal.vmos_transfer.Transfer.resume_complete", side_effect=confirm) as complete,
              patch("portal.vmos_transfer.Transfer.run") as submit):
            self.assertEqual(self.vm.run(args, self.runner.stop), 1)
        complete.assert_called_once()
        submit.assert_not_called()
        visit.advance.assert_called_once()
        visit.home_pair.assert_called_once()
        self.assertIs(self.phone.screen_log, args.screen_log)
        self.assertTrue(self.lease["verified"])
        self.secret.assert_not_called()
        self.assertFalse(self.cloud.submissions)

    def test_home_recheck_exposes_only_native_read_operations(self):
        args = self.transfer_recheck()
        visit = args.inspect_account
        del visit.home_pair
        self.runner.recheck_home = True
        self.runner.vmos_download = False
        self.lease.update(transfer_ack_sent=True, transfer_confirmed=True, download_sent=True)
        image = np.zeros((1200, 540, 3), np.uint8)
        image[43:63, 18:126] = synthetic_identity().label[:, :, None]
        self.phone.observe.side_effect = [Frame(image, PACKAGE, 1080, 2400, n) for n in (1, 2)]
        self.phone.cmd.side_effect = [self.phone.cmd.return_value, b"mInputShown=false"]
        with (patch("portal.vmos_visit.seen", side_effect=lambda im, key: key == "home"),
              patch("portal.vmos_visit.rectangles", return_value=()),
              patch("portal.vmos_visit.transfer_title", return_value=False),
              patch("portal.vmos_visit.read_menu") as model,
              patch("portal.vmos_transfer.Transfer.resume_complete") as confirm):
            self.assertEqual(self.vm.run(args, self.runner.stop), 1)
        self.assertTrue(self.lease["verified"])
        self.assertEqual(self.phone.observe.call_count, 2)
        self.assertEqual(self.phone.check_game.call_count, 2)
        self.assertEqual(self.phone.deadline, args.vmos_until)
        self.assertIsNone(self.phone.screen_log)
        self.assertIsNone(visit.phone.screen_log)
        with self.assertRaises(AttributeError):
            visit.phone.screen_log = args.screen_log
        for op in ("act", "call", "video", "image", "stop_app", "install"):
            self.assertFalse(hasattr(visit.phone, op))
        for cmd in (("shell", "input", "tap", "3", "4"), ("shell", "dumpsys", "package", "other"),
                    ("shell", "dumpsys", "input_method", "extra"), ("install", "app.apk")):
            with self.assertRaises(Unrecognized):
                visit.phone.cmd(*cmd)
        self.assertEqual(self.phone.cmd.call_args_list, [call("shell", "dumpsys", "package", PACKAGE),
                                                       call("shell", "dumpsys", "input_method")])
        for mock in (model, confirm, visit.advance, self.phone.act, args.screen_log.remember, self.secret):
            mock.assert_not_called()
        self.assertFalse(self.cloud.submissions)

    def test_transfer_recheck_never_falls_back_to_a_new_transfer(self):
        args = self.transfer_recheck()
        for changes in (dict(transfer_sent=False), dict(transfer_confirmed=True), dict(transfer_ack_sent=True),
                        dict(verified=True), dict(batch="other"), dict(order="dp" + "b"*32),
                        dict(expires="expired"), {}):
            with (self.subTest(changes=changes), patch.dict(self.lease, changes),
                  patch("portal.vmos_transfer.Transfer.resume_complete") as complete,
                  self.assertRaises(SetupError)):
                self.vm.run(args, self.runner.stop)
            self.assertEqual(complete.call_count, int(not changes))
            self.assertNotIn("verified", self.lease)
        args.inspect_account.advance.assert_not_called()
        args.inspect_account.home_pair.assert_not_called()
        self.secret.assert_not_called()
        self.phone.act.assert_not_called()
        self.assertFalse(self.cloud.submissions)
