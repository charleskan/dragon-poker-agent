"""Offline coverage of the worker-only lookup migration for existing grants."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
import sys
from unittest.mock import patch

from django.test import TestCase, override_settings

from . import cloud, dispatch, lookup, pool_secret
from .models import PoolCredential, Tenant


@override_settings(COMPONENT="worker", CLOUD=True)
class LookupBackfillTests(TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {
            "DRAPO_COMPONENT": "worker",
            "VMOS_CREDENTIALS": json.dumps({"secret": "synthetic-only" * 3}),
            "DRAPO_TRANSFER_LOOKUP_KEY": "ab" * 32,
        }, clear=True))
        self.enterContext(patch.object(sys, "argv", ["portal.cloud", "backfill-lookups"]))
        self.enterContext(patch("os.umask"))
        self.setup_django = self.enterContext(patch("django.setup"))
        self.dispatch = self.enterContext(patch.object(dispatch, "main"))
        self.http = self.enterContext(patch("requests.Session.request", side_effect=AssertionError("Unexpected HTTP")))
        self.output = self.enterContext(redirect_stdout(StringIO()))
        self.errors = self.enterContext(redirect_stderr(StringIO()))

    def tearDown(self):
        self.dispatch.assert_not_called()
        self.http.assert_not_called()
        self.assertEqual(self.errors.getvalue(), "")

    def grant(self, n, code, lookup_tag=None):
        tenant = Tenant.objects.create(name=f"fixture-{n}", provider="vmos",
                                       handover={"pool": dict(grant="fixture", owner=n, membership=None,
                                                              shared=True, saved=True)})
        cipher, _, aad = pool_secret.keys(tenant)
        nonce = os.urandom(12)
        data = json.dumps([code, "fake-password"]).encode()
        return PoolCredential.objects.create(tenant=tenant, account_tag=f"{n:064x}", lookup_tag=lookup_tag,
                                             sealed=nonce + cipher.encrypt(nonce, data, aad))

    def test_indexes_only_missing_without_changing_ciphertext_or_reopening(self):
        old = self.grant(1, "fake-code")
        indexed = self.grant(2, "other-code", "f" * 64)
        before = list(PoolCredential.objects.order_by("pk").values_list("pk", "account_tag", "sealed"))
        with (patch.object(dispatch, "lock", wraps=dispatch.lock) as lock,
              patch.object(pool_secret, "read", wraps=pool_secret.read) as read):
            cloud.main()
            cloud.main()
            self.assertEqual(lock.call_count, 2)
            read.assert_called_once_with(old.tenant)
        self.assertEqual(self.setup_django.call_count, 2)
        old.refresh_from_db()
        indexed.refresh_from_db()
        self.assertEqual(old.lookup_tag, lookup.for_code("fake-code"))
        self.assertEqual(indexed.lookup_tag, "f" * 64)
        self.assertEqual(before, list(PoolCredential.objects.order_by("pk").values_list("pk", "account_tag", "sealed")))
        self.assertEqual(self.output.getvalue(), "Lookup backfill OK updated=1 remaining=0\n"
                                                "Lookup backfill OK updated=0 remaining=0\n")

    def test_empty_backfill_still_checks_key(self):
        with (patch.dict(os.environ, DRAPO_TRANSFER_LOOKUP_KEY=""),
              self.assertRaisesRegex(RuntimeError, "^Lookup backfill failed$")):
            cloud.main()
        self.assertEqual(self.output.getvalue(), "")

    def test_collision_rolls_back_the_entire_batch(self):
        self.grant(1, "duplicate")
        self.grant(2, "duplicate")
        with self.assertRaisesRegex(RuntimeError, "^Lookup backfill failed$"):
            cloud.main()
        self.assertEqual(PoolCredential.objects.filter(lookup_tag__isnull=True).count(), 2)
        self.assertEqual(self.output.getvalue(), "")

    def test_invalid_ciphertext_and_removed_account_fail_closed(self):
        row = self.grant(1, "fake-code")
        PoolCredential.objects.filter(pk=row.pk).update(sealed=b"broken")
        with self.assertRaisesRegex(RuntimeError, "^Lookup backfill failed$"):
            cloud.main()
        row.tenant.handover["removed"] = True
        row.tenant.save(update_fields=["handover"])
        with patch.object(pool_secret, "read") as read, self.assertRaisesRegex(RuntimeError, "^Lookup backfill failed$"):
            cloud.main()
        read.assert_not_called()
        self.assertIsNone(PoolCredential.objects.get().lookup_tag)
        self.assertEqual(self.output.getvalue(), "")

    def test_invalid_grant_does_not_print_secrets_or_keep_values(self):
        self.grant(1, "fake-code")
        values = ["fake-code", "fake-password"]
        with (patch.object(pool_secret, "read", return_value=values),
              patch.object(lookup, "for_code", side_effect=ValueError("fake-code fake-password")),
              self.assertRaisesRegex(RuntimeError, "^Lookup backfill failed$")):
            cloud.main()
        self.assertEqual(values, [])
        self.assertIsNone(PoolCredential.objects.get().lookup_tag)
        self.assertEqual(self.output.getvalue(), "")

    def test_rejects_web_and_command_arguments_without_opening_grants(self):
        with patch.object(cloud, "_backfill_lookups") as backfill, patch.object(cloud, "initialize") as initialize:
            for component, args in (("web", []), ("worker", ["extra"])):
                with (self.subTest(component=component), patch.dict(os.environ, DRAPO_COMPONENT=component),
                      patch.object(sys, "argv", sys.argv + args), self.assertRaises(RuntimeError)):
                    if component == "web":
                        del os.environ["VMOS_CREDENTIALS"]
                    cloud.main()
            backfill.assert_not_called()
            initialize.assert_not_called()
        self.assertEqual(self.output.getvalue(), "")
