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
                owner.getpass, "getpass", side_effect=["fake-neon-key", "fake-phone-key"]) as reader:
            owner.provision()
            owner.provision()
        self.assertEqual(reader.call_count, 2)
        self.assertEqual(set(stored), set(owner.KEYS))
        self.assertEqual(stored[owner.KEYS[0]], SAVED)
        self.assertEqual(stored[owner.KEYS[1]], "fake-phone-key")
        self.assertGreaterEqual(len(stored[owner.KEYS[2]]), 64)
        for secret in [*stored.values(), "fake-neon-key", "unprintable"]:
            self.assertNotIn(secret, self.output.getvalue())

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


class Release(unittest.TestCase):
    def test_optional_jev_pins_use_metadata_only(self):
        seen = []

        def fetch(url, token):
            self.assertNotIn(":access", url)
            name, selector = url.split("/secrets/")[1].split("/versions/")
            if name in release.SECRET_NAMES.values():
                self.assertEqual(selector, "latest")
                selector = "1"
            else:
                seen.append((name, selector))
            return dict(name=f"projects/{release.NUMBER}/secrets/{name}/versions/{selector}", state="ENABLED")

        with patch.object(release, "digest", return_value="sha256:" + "c"*64):
            for invalid in ("1", "1,", ",1", "4,0", "1,2,3", "latest,2", "1,2\n"):
                with self.subTest(pair=invalid), self.assertRaises(ValueError):
                    release.release("sha", "ephemeral", fetch, jev_versions=invalid)
            self.assertNotIn("jev_versions", release.release("sha", "ephemeral", fetch))
            self.assertEqual(seen, [])
            data = release.release("sha", "ephemeral", fetch, jev_versions="7,12")
            self.assertEqual(seen, [("drapo-jev-tenant", "7"), ("drapo-openrouter-key", "12")])
            self.assertEqual(data["jev_versions"], {"tenant": 7, "key": 12})
            for change in ({"state": "DISABLED"}, {"name": f"projects/{release.NUMBER}/secrets/drapo-openrouter-key/versions/13"}):
                def wrong_key(url, token):
                    return {**fetch(url, token), **(change if "openrouter" in url else {})}
                with self.assertRaises(ValueError):
                    release.release("sha", "ephemeral", wrong_key, jev_versions="7,12")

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
        self.assertEqual(data, dict(digest=digest, db_version=23, django_version=23, admin_version=23, clousd_version=23, vmos_version=23))
        def disabled(url, token):
            return {**fetch(url, token), "state": "DISABLED"}
        with self.assertRaises(ValueError):
            release.release(sha, "ephemeral", disabled)
        with self.assertRaises(ValueError):
            release.digest("latest", "ephemeral", fetch)
        with self.assertRaises(ValueError):
            release.digest(sha, "ephemeral", lambda *_: dict(name=path+"/tags/"+sha, version="other/versions/"+digest))
