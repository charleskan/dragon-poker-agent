"""Concurrent and interrupted requests for the direct transfer form."""
from concurrent.futures import ThreadPoolExecutor
import os
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

from django.db import connections, transaction
from django.test import Client, TransactionTestCase, override_settings, skipUnlessDBFeature

from . import dispatch
from .models import Dispatch, Job, PoolCredential, Tenant
from .tests import fixtures, send, url


@override_settings(CLOUD=True, LOCAL=False, COMPONENT="web")
class DirectSaveTests(TransactionTestCase):
    def setUp(self):
        fixtures(self)
        self.enterContext(patch.dict(os.environ, DRAPO_TRANSFER_LOOKUP_KEY="ab" * 32))
        self.enterContext(patch.object(dispatch, "invoke", side_effect=AssertionError("unexpected worker")))
        self.enterContext(patch("requests.Session.request", side_effect=AssertionError("unexpected HTTP")))
        Dispatch.objects.get_or_create(pk=1)
        self.form = dict(alias="single", nonce=str(uuid4()), code="sample-code", password="sample-secret",
                         confirmed=True)

    def test_lost_reply_is_replayable_but_changed_password_is_a_conflict(self):
        first = send(self.client, "/api/my-games", self.form)
        self.assertTrue(first.json()["saved"])
        retry = Client()
        retry.force_login(self.u)
        self.assertEqual(send(retry, "/api/my-games", self.form).json(), first.json())
        response = send(retry, "/api/my-games", dict(self.form, password="different"))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(PoolCredential.objects.get().transfer_password, self.form["password"])
        self.assertFalse(Job.objects.exists())

    def test_old_incomplete_create_and_background_save_routes_are_closed(self):
        old = dict(alias="old", nonce=str(uuid4()), lookup="a" * 64, confirmed=True)
        self.assertEqual(send(self.client, "/api/my-games", old).status_code, 400)
        self.assertFalse(Tenant.objects.filter(alias="old").exists())
        result = send(self.client, "/api/my-games", self.form).json()
        t = Tenant.objects.get(pk=result["id"])
        payload = dict(action="credentials", revision=t.revision, confirmed=True,
                       nonce=str(uuid4()), poolConsent=t.pool["grant"])
        self.assertEqual(send(self.client, url(t, "launch"), payload).status_code, 400)
        self.assertFalse(Job.objects.exists())
        legacy = Job.objects.create(tenant=t, actor=self.u, action="credentials",
                                    options={"pool": t.pool["grant"], "revision": t.revision})
        with transaction.atomic():
            dispatch.lock()
            self.assertFalse(dispatch._claim("worker", 1))
        legacy.refresh_from_db()
        self.assertFalse(legacy.active)
        self.assertEqual(legacy.result, "stopped")
        self.assertEqual(legacy.options, {})
        self.assertEqual(PoolCredential.objects.get().transfer_password, self.form["password"])

    def race(self, path, left, right):
        clients = [Client(), Client()]
        for client in clients:
            client.force_login(self.u)
        start = Barrier(2)

        def run(client, payload):
            try:
                start.wait(timeout=5)
                response = send(client, path, payload)
                return response.status_code, response.json()
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as executor:
            return list(executor.map(run, clients, [left, right]))

    @skipUnlessDBFeature("has_select_for_update")
    def test_two_tabs_submit_the_same_create(self):
        first, second = self.race("/api/my-games", self.form, self.form)
        self.assertEqual(first, second)
        self.assertEqual(first[0], 200)
        self.assertEqual(Tenant.objects.filter(owner=self.u, alias="single").count(), 1)
        self.assertEqual(PoolCredential.objects.count(), 1)
        self.assertFalse(Job.objects.exists())

    @skipUnlessDBFeature("has_select_for_update")
    def test_two_tabs_cannot_overwrite_the_same_revision(self):
        result = send(self.client, "/api/my-games", self.form).json()
        t = Tenant.objects.get(pk=result["id"])
        left = dict(action="save", code=self.form["code"], password="first",
                    confirmed=True, revision=t.revision)
        right = dict(left, password="second")
        responses = self.race(url(t, "pool"), left, right)
        self.assertEqual(sorted(x[0] for x in responses), [200, 409])
        expected = left if responses[0][0] == 200 else right
        self.assertEqual(PoolCredential.objects.get().transfer_password, expected["password"])
        self.assertFalse(Job.objects.exists())
