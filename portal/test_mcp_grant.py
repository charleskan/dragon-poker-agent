from datetime import timedelta

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.utils import timezone

from .mcp_access import authenticate, authenticate_test
from .models import Job, MCPTestGrant, Tenant
from .tests import FAST, STRONG, send


URL = "/api/mcp/test-grant"


@override_settings(PASSWORD_HASHERS=FAST, CLOUD=True)
class TestGrantAccess(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser("admin", password=STRONG)
        self.client.force_login(self.admin)
        self.game = Tenant.objects.create(name="only", provider="vmos")
        self.data = dict(action="issue", game_id=str(self.game.pk), stage_ids=["grass"],
                         rounds=3, hours=1, budget_micro_usd=500000)

    def issue(self):
        response = send(self.client, URL, self.data)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn("no-store", response["Cache-Control"])
        self.assertTrue(response.json()["endpoint"].endswith("/mcp/test"))
        return "Bearer " + response.json()["token"]

    def test_persistent_scope_requires_explicit_consent(self):
        old = authenticate_test(self.issue())
        self.assertIsNotNone(old.expires)
        self.assertEqual(old.actions, ["run"])
        self.assertFalse(old.all_stages)
        self.data.update(persistent=True, all_stages=True, stage_ids=[], scan_events=True, sync_role=True)
        self.data.pop("hours")
        token = self.issue()
        row = authenticate_test(token)
        self.assertIsNone(row.expires)
        self.assertTrue(row.all_stages)
        self.assertEqual(row.actions, ["run", "events", "sync"])
        send(self.client, URL, {"action": "revoke"})
        self.assertIsNone(authenticate_test(token))

    def test_separate_credentials_rotation_revocation_and_submitted_rounds(self):
        read = "Bearer " + send(self.client, "/api/mcp/token", {"action": "issue"}).json()["token"]
        token = self.issue()
        self.assertIsNone(authenticate(token))
        self.assertIsNone(authenticate_test(read))
        row = authenticate_test(token, lock=True)
        self.assertNotIn(token[7:], str(vars(row)))
        self.assertEqual(row.tenant, self.game)
        self.assertEqual(row.stage_ids, ["grass"])
        row.job_ids = [str(Job.objects.create(tenant=self.game, actor=self.admin, action="run",
                                              active=False, detail={"count": 3}).pk) for _ in range(2)]
        row.save(update_fields=["job_ids"])
        status = send(self.client, URL, {"action": "status"}).json()
        self.assertNotIn("token", status)
        self.assertEqual(status["grant"]["used_rounds"], 6)
        self.assertNotIn("max_rounds", status["grant"])
        new = self.issue()
        self.assertIsNone(authenticate_test(token))
        self.assertEqual(authenticate_test(new).used_rounds, 0)
        self.assertEqual(send(self.client, URL, {"action": "revoke"}).json(), {"grant": None})
        self.assertIsNone(authenticate_test(new))
        self.assertEqual(authenticate(read), self.admin)

    def test_automatic_dispatch_requires_explicit_consent_and_never_returns_pool_grant(self):
        from .pool_api import new_pool

        old = self.issue()
        self.assertIsNone(authenticate_test(old).pool_grant)
        self.data["automatic_pool"] = True
        self.assertEqual(send(self.client, URL, self.data).status_code, 403)
        self.assertIsNone(authenticate_test(old).pool_grant)
        self.game.handover["pool"] = dict(new_pool(self.admin), saved=True, bound=True)
        self.game.signature = b"linked"
        self.game.save()
        token = self.issue()
        self.assertEqual(authenticate_test(token).pool_grant, self.game.pool["grant"])
        status = send(self.client, URL, {"action": "status"})
        self.assertTrue(status.json()["grant"]["automatic_pool"])
        self.assertNotIn(self.game.pool["grant"], status.content.decode())
        self.data.pop("automatic_pool")
        self.assertIsNone(authenticate_test(self.issue()).pool_grant)

    def test_only_selected_scanned_tiers_are_authorized(self):
        from .cloud_vision import event_key
        stages = [dict(jp="Event", level=name, row=i, cost=10, until=None)
                  for i, name in enumerate(("A", "B"))]
        events = {event_key(stage, vmos=True): stage for stage in stages}
        self.game.activities = dict(keys=list(events), events=events)
        self.game.save()
        self.data["stage_ids"] = [next(iter(events))]
        row = authenticate_test(self.issue())
        self.assertEqual(row.stage_ids, self.data["stage_ids"])

    def test_invalid_campaign_does_not_reset_existing_budget(self):
        token = self.issue()
        for changes in (dict(automatic_pool=1), dict(budget_micro_usd=0), dict(hours=False), dict(max_rounds=2), dict(rounds=11),
                        dict(stage_ids=[]), dict(stage_ids=["*"]), dict(stage_ids=[{}]), dict(hours=169),
                        dict(job_ids=[]), dict(game_id="bad")):
            with self.subTest(changes=changes):
                self.assertEqual(send(self.client, URL, {**self.data, **changes}).status_code, 400)
        self.assertIsNotNone(authenticate_test(token))

    def test_password_change_revokes_before_dispatch(self):
        self.issue()
        response = send(self.client, "/api/password", dict(oldPassword=STRONG, password=STRONG + "new"))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(MCPTestGrant.objects.filter(user=self.admin).exists())

    def test_expiration_or_loss_of_authority(self):
        token = self.issue()
        MCPTestGrant.objects.update(expires=timezone.now()-timedelta(seconds=1))
        self.assertIsNone(authenticate_test(token))
        token = self.issue()
        User.objects.filter(pk=self.admin.pk).update(is_superuser=False)
        self.assertIsNone(authenticate_test(token))
        self.assertEqual(send(self.client, URL, self.data).status_code, 403)
        User.objects.filter(pk=self.admin.pk).update(is_superuser=True)
        self.assertIsNone(authenticate_test(token))
        token = self.issue()
        Tenant.objects.update(enabled=False)
        self.assertIsNone(authenticate_test(token))
