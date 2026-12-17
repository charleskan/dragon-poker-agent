"""Offline owner entry and GitHub metadata boundaries, with synthetic credentials only."""
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest
from unittest.mock import Mock, patch
import warnings

import owner
import package
import release

ORG = "org-example"
PROJECT = dict(org_id=ORG, id="project-123", name=owner.PROJECT, region_id=owner.REGION)
FREE = {"organizations": [dict(id=ORG, name="Test", plan="free")]}
URI = "postgresql://drapo_owner:unprintable@ep-test.ap-southeast-1.aws.neon.tech/drapo?sslmode=require"
SAVED = URI.split("?")[0] + "?sslmode=verify-full&channel_binding=require"


class Owner(unittest.TestCase):
    def setUp(self):
        self.output = self.enterContext(redirect_stdout(StringIO()))
        self.neon = self.enterContext(patch.object(owner, "neon"))

    def test_empty_free_organization(self):
        self.neon.side_effect = [FREE, dict(projects=[]), dict(project=PROJECT, connection_uris=[dict(connection_uri=URI)])]
        self.assertEqual(owner.database_url("token"), SAVED)
        body = self.neon.call_args.kwargs["data"]["project"]
        self.assertEqual(body["region_id"], "aws-ap-southeast-1")
        self.assertEqual(body["org_id"], ORG)
        self.assertEqual(body["branch"], dict(database_name="drapo", role_name="drapo_owner"))
        self.assertNotIn("unprintable", self.output.getvalue())

    def test_retry_uses_explicit_id_and_direct_uri(self):
        self.neon.side_effect = [FREE, dict(projects=[], pagination={}), dict(project=PROJECT, connection_uris=[]),
                                 dict(uri=URI)]
        self.assertEqual(owner.database_url("token"), SAVED)
        self.neon.reset_mock()
        self.neon.side_effect = [FREE, dict(projects=[PROJECT]), dict(uri=URI)]
        with patch("builtins.input", return_value=PROJECT["id"]):
            self.assertEqual(owner.database_url("token"), SAVED)
        self.assertTrue(all("data" not in call.kwargs for call in self.neon.call_args_list))
        self.assertEqual(self.neon.call_args.kwargs["query"]["pooled"], "false")

    def test_fail_closed(self):
        for sequence in [
            [{"organizations": [dict(plan="launch")]}],
            [FREE, dict(projects=[PROJECT, PROJECT])],
            [FREE, dict(projects=[], unavailable_project_ids=["partial"])],
            [FREE, dict(projects=[PROJECT])],
            [FREE, dict(projects=[dict(PROJECT, org_id="another")])],
            [FREE, dict(projects=[dict(PROJECT, region_id="us-east-1")])],
            [FREE, dict(projects=[]), dict(project=PROJECT,
                connection_uris=[dict(connection_uri=URI.replace("neon.tech", "neon.tech.invalid"))])],
        ]:
            self.neon.side_effect = sequence
            with self.assertRaises(owner.SetupError), patch("builtins.input", return_value=""):
                owner.database_url("token")

    def test_secret_values_stdin_only_and_rerun(self):
        stored = {}
        def run(command, *, input, capture_output, text):
            self.assertEqual(command[:3], ["gcloud", "--project=" + owner.PROJECT, "--quiet"])
            key = command[6]
            if command[5] == "list":
                data = [dict(name="versions/1", state="ENABLED")] if key in stored else []
                return Mock(returncode=0, stdout=json.dumps(data))
            self.assertEqual(command[5], "add")
            self.assertIn("--data-file=-", command)
            self.assertNotIn(input, " ".join(command))
            self.assertNotIn(key, stored)
            stored[key] = input
            return Mock(returncode=0, stdout="")
        self.neon.side_effect = [FREE, dict(projects=[]), dict(project=PROJECT, connection_uris=[dict(connection_uri=URI)])]
        with patch.object(owner.subprocess, "run", side_effect=run), patch.object(
                owner.getpass, "getpass", side_effect=["fake-neon-key", "fake-phone-key", "fake-router-key"]) as reader:
            owner.provision()
            owner.provision()
        self.assertEqual(reader.call_count, 3)
        self.assertIn("OpenRouter", reader.call_args.args[0])
        self.assertEqual(set(stored), set(owner.KEYS))
        self.assertEqual(stored[owner.KEYS[0]], SAVED)
        self.assertEqual(stored[owner.KEYS[1]], "fake-phone-key")
        self.assertEqual(stored["drapo-openrouter-key"], "fake-router-key")
        self.assertRegex(stored["drapo-transfer-lookup-key"], r"^[0-9a-f]{64}$")
        self.assertGreaterEqual(len(stored[owner.KEYS[2]]), 64)
        for secret in [*stored.values(), "fake-neon-key", "unprintable"]:
            self.assertNotIn(secret, self.output.getvalue())

    def test_lookup_upgrade_generates_only_the_missing_key(self):
        with (patch.object(owner, "missing_versions", side_effect=[[owner.LOOKUP], [], [], []]),
              patch.object(owner, "save") as save, patch.object(owner, "prompt") as prompt,
              patch.object(owner.secrets, "token_hex", return_value="ab"*32) as generate):
            owner.provision()
            owner.provision()
        generate.assert_called_once_with(32)
        save.assert_called_once_with("drapo-transfer-lookup-key", "ab"*32)
        prompt.assert_not_called()
        self.neon.assert_not_called()

    def test_openrouter_upgrade_requires_owner_input_only(self):
        with patch.object(owner, "missing_versions", side_effect=[[owner.OPENROUTER], []]), \
                patch.object(owner, "save") as save, patch.object(owner.secrets, "token_urlsafe") as generate, \
                patch.object(owner, "prompt", return_value="router-key"):
            owner.provision()
            save.assert_called_once_with("drapo-openrouter-key", "router-key")
            generate.assert_not_called()
            self.neon.assert_not_called()
        for invalid in ("", "broken key", "two\nlines"):
            with self.subTest(invalid=invalid), patch.object(owner, "missing_versions", return_value=[owner.OPENROUTER]), \
                    patch.object(owner, "prompt", return_value=invalid), patch.object(owner, "save") as save:
                with self.assertRaises(owner.SetupError):
                    owner.provision()
                save.assert_not_called()

    def test_no_echo_fallback_or_disabled_secret_overwrite(self):
        def echo(*args):
            warnings.warn("no hidden input", owner.getpass.GetPassWarning)
        with patch.object(owner.getpass, "getpass", side_effect=echo), self.assertRaises(owner.SetupError):
            owner.prompt("Never echo")
        with patch.object(owner, "gcloud", return_value='[{"name":"1","state":"DISABLED"}]'), self.assertRaises(owner.SetupError):
            owner.provision()

    def test_wrong_project_number_and_package(self):
        with patch.object(owner.sys.stdin, "isatty", return_value=True), patch.object(
                owner.sys.stdout, "isatty", return_value=True), patch.object(owner, "gcloud", return_value="111"), patch.object(
                owner.subprocess, "run") as runner, self.assertRaises(owner.SetupError):
            owner.main()
        runner.assert_not_called()
        with TemporaryDirectory() as d:
            file = package.write(Path(d)/"setup.py")
            self.assertEqual(file.stat().st_mode & 0o777, 0o600)
            namespace = {"__name__": "verify"}
            exec(compile(file.read_text(), str(file), "exec"), namespace)
            self.assertEqual(namespace["BOOTSTRAP"], Path("bootstrap.sh").read_text())
            self.assertEqual(namespace["NUMBER"], release.NUMBER)
            self.assertIn("drapo-openrouter-key", namespace["KEYS"])
            self.assertIn("worker:openrouter-key", namespace["BOOTSTRAP"])
            self.assertNotIn("web:openrouter-key", namespace["BOOTSTRAP"])
            self.assertIn("drapo-transfer-lookup-key", namespace["KEYS"])
            for component in ("web", "worker"):
                self.assertIn(f"{component}:transfer-lookup-key", namespace["BOOTSTRAP"])


class Release(unittest.TestCase):
    def test_openrouter_and_lookup_versions_are_required_and_enabled(self):
        def fake_version(url, token):
            self.assertNotIn(":access", url)
            self.assertTrue(url.endswith("/versions/latest"))
            name = url.split("/secrets/")[1].split("/")[0]
            metadata = dict(name=f"projects/{release.NUMBER}/secrets/{name}/versions/12", state="ENABLED")
            if name == secret:
                metadata.update(change)
            return metadata

        with patch.object(release, "digest", return_value="sha256:" + "c"*64):
            for secret in ("drapo-openrouter-key", "drapo-transfer-lookup-key"):
                for change in ({"state": "DISABLED"}, {"name": f"projects/{release.NUMBER}/secrets/wrong/versions/12"},
                               {"name": f"projects/{release.NUMBER}/secrets/{secret}/versions/latest"}):
                    with self.subTest(secret=secret, change=change), self.assertRaises(ValueError):
                        release.release("sha", "ephemeral", fake_version)

    def test_metadata_only(self):
        sha = "a"*40
        digest = "sha256:" + "b"*64
        path = f"projects/{release.PROJECT}/{release.PACKAGE}"
        def fetch(url, token):
            self.assertNotIn(":access", url)
            self.assertEqual(token, "ephemeral")
            if "artifactregistry" in url:
                return dict(name=path+"/tags/"+sha, version=path+"/versions/"+digest.replace(":", "%3A"))
            name = url.split("/secrets/")[1].split("/")[0]
            self.assertIn(name, release.SECRET_NAMES.values())
            return dict(name=f"projects/{release.NUMBER}/secrets/{name}/versions/23", state="ENABLED")
        data = release.release(sha, "ephemeral", fetch)
        self.assertEqual(data, dict(digest=digest, db_version=23, django_version=23, admin_version=23,
                                    clousd_version=23, vmos_version=23, openrouter_version=23, lookup_version=23))
        def disabled(url, token):
            return {**fetch(url, token), "state": "DISABLED"}
        with self.assertRaises(ValueError):
            release.release(sha, "ephemeral", disabled)
        with self.assertRaises(ValueError):
            release.digest("latest", "ephemeral", fetch)
        with self.assertRaises(ValueError):
            release.digest(sha, "ephemeral", lambda *_: dict(name=path+"/tags/"+sha, version="other/versions/"+digest))
