"""Exercise the real VMOS preparation and Android version checks with an offline rental."""
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import numpy as np
from django.test import SimpleTestCase, override_settings

from drapo.device import PACKAGE
from drapo.quests import CATALOGUE
from drapo.registration import Unrecognized
from .models import Tenant
from .test_vmos_cloud import Offline
from .tests import synthetic_identity
from .vmos import device_key
from .vmos_route import V08Identity
from .vmos_runtime import Client, Rental, VMOS, expiry, fingerprint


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
        self.enterContext(patch("portal.pool_secret.read", return_value=[]))
        self.enterContext(patch("portal.master.active_image", return_value=dict(image, name="current")))
        self.enterContext(patch("portal.vmos_runtime.warm_policy"))
        # Restored phones can be online with DP absent from VMOS's app inventory.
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
        self.session.return_value = 1  # Stop at the boundary before the new binding.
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
