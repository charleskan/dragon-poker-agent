"""Offline BuildKit layouts and a simulated Artifact Registry."""
import gzip
import hashlib
import json
import os
import sys
import tempfile
import unittest
from contextlib import nullcontext, redirect_stdout
from io import BytesIO, StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import layers
import release

COMMIT = "b" * 40
OTHER = "sha256:" + "0" * 64


def error(code):
    return HTTPError("", code, "", {}, None)


def tag(digest):
    package = f"projects/{release.NUMBER}/{release.PACKAGE}"
    data = {"name": package + "/tags/" + COMMIT, "version": package + "/versions/" + digest}
    return BytesIO(json.dumps(data).encode())


class Delivery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.layout = Path(tmp.name) / "oci"
        self.out = Path(tmp.name) / "out"
        self.output = Path(tmp.name) / "outputs"
        self.summary = Path(tmp.name) / "summary"
        self.store = self.layout / "blobs/sha256"
        self.store.mkdir(parents=True)
        (self.layout / "oci-layout").write_text('{"imageLayoutVersion":"1.0.0"}')
        (self.layout / "manifest.json").write_text("ignored")
        self.big = self.blob(layers.TAR, b"b" * layers.MIB)
        self.tiny = self.blob(layers.TAR + "+gzip", gzip.compress(b"app", mtime=0))
        diffs = [self.big["digest"], layers.sha256(b"app"), self.big["digest"]]
        config = dict(os="linux", architecture="amd64", rootfs=dict(type="layers", diff_ids=diffs))
        self.config = self.blob(layers.CONFIG, json.dumps(config).encode())
        self.manifest = dict(schemaVersion=2, mediaType=layers.MANIFEST, config=self.config,
                             layers=[self.big, self.tiny, self.big])
        self.write_manifest()
        self.env = dict(TESTED_IMAGE_ID=self.config["digest"], MANIFEST_DIGEST=self.entry["digest"],
                        GITHUB_OUTPUT=str(self.output), GITHUB_STEP_SUMMARY=str(self.summary),
                        PROJECT_NUMBER=release.NUMBER,
                        STATE_TOKEN="token", GITHUB_SHA=COMMIT, RUNNER_TEMP=tmp.name)
        self.lookup = self.start_patch(release, "build_opener").return_value.open
        self.connect = self.start_patch(layers, "HTTPSConnection")
        self.oras = self.start_patch(layers.subprocess, "run")

    def start_patch(self, obj, name):
        p = patch.object(obj, name)
        self.addCleanup(p.stop)
        return p.start()

    def blob(self, media, data):
        digest = layers.sha256(data)
        (self.store / digest[7:]).write_bytes(data)
        return dict(mediaType=media, size=len(data), digest=digest)

    def write_manifest(self):
        self.raw = json.dumps(self.manifest, indent=2).encode() + b"\n"
        self.entry = self.blob(layers.MANIFEST, self.raw)
        index = dict(schemaVersion=2, mediaType=layers.INDEX, manifests=[self.entry])
        (self.layout / "index.json").write_text(json.dumps(index))

    def cli(self, action, **changes):
        args = ["layers.py", action] + ([str(self.layout)] if action == "prepare" else []) + [str(self.out)]
        self.output.write_text("")
        with patch.dict(os.environ, {**self.env, **changes}, clear=True), patch.object(sys, "argv", args):
            with redirect_stdout(StringIO()):
                layers.main()
        return dict(line.split("=", 1) for line in self.output.read_text().splitlines())

    def test_split_and_verify_full_or_small(self):
        result = self.cli("prepare")
        key = hashlib.sha256(self.big["digest"].encode()).hexdigest()
        self.assertEqual(result, dict(large_count="1", large_key=key, manifest_digest=self.entry["digest"]))
        self.assertEqual({p.name for p in (self.out / "large").rglob("*") if p.is_file()},
                         {self.big["digest"][7:]})
        self.assertEqual({p.name for p in (self.out / "small").rglob("*") if p.is_file()},
                         {"oci-layout", "index.json", *(d["digest"][7:] for d in
                                                       (self.tiny, self.config, self.entry))})
        self.cli("verify", LAYER_KEY=key)
        (self.out / "large").rename(self.out / "omitted")
        self.cli("verify", LAYER_KEY=key)
        for invalid in [dict(LAYER_KEY="0" * 64), dict(MANIFEST_DIGEST=OTHER), dict(TESTED_IMAGE_ID=OTHER)]:
            with self.subTest(invalid), self.assertRaises(ValueError):
                self.cli("verify", **invalid)
        self.lookup.assert_not_called()
        self.connect.assert_not_called()

    def test_key_is_over_the_unique_sorted_large_set(self):
        a, b = [layers.Blob(layers.sha256(c), layers.MIB, None, True) for c in [b"a", b"b"]]
        small = layers.Blob(OTHER, layers.MIB - 1, None, False)
        self.assertEqual(layers.large_key([a, small, b, a]), layers.large_key([b, a]))
        self.assertNotEqual(layers.large_key([a, b]), layers.large_key([a]))

    def test_prepare_rejects_replaced_layers_even_with_recomputed_digests(self):
        self.manifest["layers"][1] = self.blob(layers.TAR + "+gzip", gzip.compress(b"replacement"))
        self.write_manifest()
        with self.assertRaisesRegex(ValueError, "root filesystem"):
            self.cli("prepare")
        self.assertFalse(self.out.exists())

    def test_malformed_or_external_descriptor(self):
        for bad in [dict(size=True), dict(size=-1), dict(size=123), dict(mediaType=layers.CONFIG),
                    dict(urls=["https://evil.invalid"]), dict(data="eA=="), dict(digest="sha256:../escape")]:
            with self.subTest(bad), patch.dict(self.tiny, bad), self.assertRaises(ValueError):
                self.write_manifest()
                self.cli("prepare")

    def test_only_one_tested_image(self):
        with self.assertRaisesRegex(ValueError, "TESTED_IMAGE_ID"):
            self.cli("prepare", TESTED_IMAGE_ID=OTHER)
        index = self.layout / "index.json"
        index.write_text(json.dumps(dict(schemaVersion=2, manifests=[self.entry, self.entry])))
        with self.assertRaisesRegex(ValueError, "single"):
            self.cli("prepare")

    def test_duplicate_keys_and_directory_links_are_rejected(self):
        index = self.layout / "index.json"
        original = index.read_text()
        index.write_text('{"manifests":[],' + original[1:])
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            self.cli("prepare")
        index.write_text(original)
        dest = self.store.rename(self.layout / "outside")
        self.store.symlink_to(dest, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "Unsafe"):
            self.cli("prepare")

    def test_integrity_before_authentication(self):
        self.cli("prepare")
        for desc in (self.entry, self.config, self.tiny, self.big):
            path, = self.out.rglob(desc["digest"][7:])
            original = path.read_bytes()
            with self.subTest(desc), self.assertRaises(ValueError):
                path.write_bytes(b"!" + original[1:])
                self.cli("publish")
            path.unlink()
            with self.assertRaises(ValueError):
                self.cli("verify")
            path.symlink_to(self.store / path.name)
            with self.assertRaises(ValueError):
                self.cli("publish")
            path.unlink()
            path.write_bytes(original)
        self.lookup.assert_not_called()
        self.connect.assert_not_called()

    def registry(self, present, status=201):
        self.lookup.side_effect = [error(404), tag(self.entry["digest"])]
        calls = []

        def connect(host, **kwargs):
            self.assertEqual(host, "asia-northeast1-docker.pkg.dev")
            connection = Mock()

            def request(method, path, body, headers):
                self.assertEqual(headers["Authorization"], "Bearer token")
                data = body.read() if hasattr(body, "read") else body
                calls.append((method, path, data, headers))
                if method == "HEAD":
                    digest = path.split("/")[-1]
                    response = SimpleNamespace(status=200 if digest in present else 404,
                                               headers={"Content-Length": str(present.get(digest, 0))})
                else:
                    response = SimpleNamespace(status=status, headers={})
                connection.getresponse.return_value = nullcontext(response)

            connection.request = request
            return connection

        def upload(command, **options):
            self.assertEqual(command[0], str(Path(self.env["RUNNER_TEMP"]) / "oras"))
            self.assertEqual(command[1:-2], ["blob", "push", "--descriptor", "--username",
                                           "oauth2accesstoken", "--password-stdin"])
            self.assertEqual(options["input"], "token\n")
            self.assertEqual(options["env"], {"HOME": self.env["RUNNER_TEMP"]})
            data = Path(command[-1]).read_bytes()
            desc = dict(size=len(data), digest=layers.sha256(data))
            self.assertEqual(command[-2], "asia-northeast1-docker.pkg.dev/drapo-prod-12345/drapo/app@" + desc["digest"])
            return SimpleNamespace(returncode=0, stdout=json.dumps(desc))

        self.oras.side_effect = upload
        self.connect.side_effect = connect
        return calls

    def test_incremental_publish_keeps_original_manifest_and_uses_pinned_client(self):
        self.cli("prepare")
        (self.out / "large").rename(self.out / "omitted")
        calls = self.registry({self.big["digest"]: layers.MIB})
        self.assertEqual(self.cli("publish"), dict(digest=self.entry["digest"], confirmed="true"))
        self.assertCountEqual([c[1] for c in calls[:3]], [layers.REPO + "/blobs/" + d["digest"]
                                                          for d in (self.config, self.big, self.tiny)])
        self.assertCountEqual([c.args[0][-2].split("@")[1] for c in self.oras.call_args_list],
                              [self.config["digest"], self.tiny["digest"]])
        self.assertEqual(calls[-1][:3], ("PUT", layers.REPO + "/manifests/" + COMMIT, self.raw))
        self.assertEqual(calls[-1][3]["Content-Type"], layers.MANIFEST)
        self.assertIn("2/3", self.summary.read_text())
        self.assertNotIn("token", self.summary.read_text())

    def test_stale_receipt_stops_before_any_upload(self):
        self.cli("prepare")
        (self.out / "large").rename(self.out / "omitted")
        calls = self.registry({})
        with self.assertRaisesRegex(ValueError, "manually"):
            self.cli("publish")
        self.oras.assert_not_called()
        self.assertEqual([c[0] for c in calls], ["HEAD"] * 3)
        self.assertFalse(self.output.read_text())

    def test_existing_tag_never_written_and_only_same_digest_confirmed(self):
        self.cli("prepare")
        for digest, confirmed in [(OTHER, "false"), (self.entry["digest"], "true")]:
            self.lookup.return_value = tag(digest)
            self.assertEqual(self.cli("publish"), dict(digest=digest, confirmed=confirmed))
        self.lookup.side_effect = error(403)
        with self.assertRaises(HTTPError):
            self.cli("publish")
        self.connect.assert_not_called()

    def test_reject_invalid_publish_identity_before_network(self):
        self.cli("prepare")
        for bad in [dict(PROJECT_NUMBER="0"), dict(GITHUB_SHA="latest"), dict(STATE_TOKEN="")]:
            with self.subTest(bad), self.assertRaises(ValueError):
                self.cli("publish", **bad)
        self.lookup.assert_not_called()
        self.connect.assert_not_called()

    def test_inconsistent_remote_size_fails_before_upload(self):
        self.cli("prepare")
        calls = self.registry({self.big["digest"]: layers.MIB - 1})
        with self.assertRaisesRegex(ValueError, "Unexpected registry blob"):
            self.cli("publish")
        self.assertTrue(all(c[0] == "HEAD" for c in calls))
        self.assertFalse(self.output.read_text())

    def test_reject_bad_upload_without_printing_registry_errors(self):
        self.cli("prepare")
        for result in [dict(returncode=0, stdout=json.dumps(dict(digest=OTHER, size=1))),
                       dict(returncode=1, stderr="HTTP 403 private url")]:
            calls = self.registry({})
            self.oras.side_effect = None
            self.oras.return_value = SimpleNamespace(**result)
            with self.assertRaises(ValueError) as failure:
                self.cli("publish")
            self.assertNotIn("private", str(failure.exception))
            self.assertTrue(all(c[0] == "HEAD" for c in calls))
            self.assertFalse(self.output.read_text())

    def test_registry_failure_never_confirms_or_tags_partial_upload(self):
        self.cli("prepare")
        for options in [dict(status=307), dict(status=403)]:
            calls = self.registry({}, **options)
            with self.subTest(options), self.assertRaises(ValueError):
                self.cli("publish")
            self.assertEqual(calls[-1][0], "PUT")
            self.assertFalse(self.output.read_text())

    def test_new_tag_must_match_after_upload(self):
        self.cli("prepare")
        calls = self.registry({})
        self.lookup.side_effect = [error(404), tag(OTHER)]
        with self.assertRaisesRegex(ValueError, "Published tag"):
            self.cli("publish")
        self.assertEqual([c[0] for c in calls].count("PUT"), 1)
        self.assertFalse(self.output.read_text())
