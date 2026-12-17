"""Administrator-scoped MCP credentials using only isolated test users."""
from hashlib import sha256
from types import SimpleNamespace

from django.contrib.auth.models import User
from django.contrib.sessions.models import Session
from django.test import Client, TestCase, override_settings

from .http import Problem
from .mcp_access import authenticate, token
from .models import MCPToken
from .tests import FAST, STRONG, send


URL = "/api/mcp/token"


@override_settings(PASSWORD_HASHERS=FAST)
class MCPAccess(TestCase):
    def setUp(self):
        self.owner = User.objects.create_superuser("owner", password=STRONG)
        self.client.force_login(self.owner)

    def issue(self, browser):
        response = send(browser, URL, {"action": "issue"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response["Cache-Control"])
        self.assertIsNone(response.json()["expires"])
        return response.json()["token"]

    def test_database_and_sessions_do_not_hold_the_bearer(self):
        value = self.issue(self.client)
        row = MCPToken.objects.get(user=self.owner)
        self.assertEqual(row.digest, sha256(value.encode()).hexdigest())
        self.assertNotIn(value, str(vars(row)))
        self.assertNotIn(value, str(dict(self.client.session)))
        Session.objects.all().delete()
        self.assertEqual(authenticate("bearer " + value), self.owner)
        self.assertIsNone(authenticate("Bearer " + row.digest))

    def test_rotation_and_revocation_span_browsers_but_not_administrators(self):
        other_admin = User.objects.create_superuser("other", password=STRONG)
        other, second = Client(), Client()
        other.force_login(other_admin)
        second.force_login(self.owner)
        first = self.issue(self.client)
        independent = self.issue(other)
        new = self.issue(second)
        self.assertEqual(MCPToken.objects.count(), 2)
        self.assertIsNone(authenticate("Bearer " + first))
        self.assertEqual(authenticate("Bearer " + new), self.owner)
        for _ in range(2):
            self.assertEqual(send(self.client, URL, {"action": "revoke"}).json(), {"revoked": True})
        self.assertIsNone(authenticate("Bearer " + new))
        self.assertEqual(authenticate("Bearer " + independent), other_admin)

    def test_password_change_invalidates_even_with_an_updated_login_session(self):
        value = self.issue(self.client)
        response = send(self.client, "/api/password", {"oldPassword": STRONG, "password": STRONG + "-new"})
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(authenticate("Bearer " + value))
        self.assertFalse(MCPToken.objects.exists())
        self.assertEqual(authenticate("Bearer " + self.issue(self.client)), self.owner)

    def test_loss_of_admin_access_or_password_revokes_current_bearer(self):
        for field in ("is_active", "is_superuser", "password"):
            with self.subTest(field=field):
                self.client.force_login(self.owner)
                value = self.issue(self.client)
                users = User.objects.filter(pk=self.owner.pk)
                users.update(**{field: "!reset" if field == "password" else False})
                self.assertIsNone(authenticate("Bearer " + value))
                users.update(**{field: getattr(self.owner, field)})
                self.assertIsNone(authenticate("Bearer " + value))

    def test_issue_rechecks_login_after_password_reset(self):
        request = SimpleNamespace(user=self.owner, session=self.client.session, data={"action": "issue"})
        User.objects.filter(pk=self.owner.pk).update(password="!reset")
        with self.assertRaises(Problem):
            token.operation.call(request)
        self.assertFalse(MCPToken.objects.exists())

    def test_malformed_and_legacy_bearers_and_invalid_operations(self):
        value = self.issue(self.client)
        for header in (None, 12, "", "Bearer gAAAAABlegacy==", "Basic " + value, "Bearer  " + value,
                       "Bearer " + value + "\n", "Bearer " + "x" * 1200, "Bearer " + value[:-1] + "é"):
            self.assertIsNone(authenticate(header))
        self.assertEqual(send(self.client, URL, {"action": "issue", "user": 2}).status_code, 400)
        self.assertEqual(send(Client(), URL, {"action": "issue"}).status_code, 401)
        self.client.force_login(User.objects.create_user("viewer", password=STRONG))
        self.assertEqual(send(self.client, URL, {"action": "revoke"}).status_code, 403)
        self.client.force_login(User.objects.create_superuser("bootstrap", password=None))
        self.assertEqual(send(self.client, URL, {"action": "issue"}).status_code, 403)
        self.assertEqual(authenticate("Bearer " + value), self.owner)
