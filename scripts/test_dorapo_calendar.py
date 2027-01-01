from contextlib import contextmanager, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

from scripts import dorapo_calendar as calendar
from scripts import dorapo_stp as stp


class CalendarOperatorTests(TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.job, self.nonce, self.created = uuid4(), uuid4(), uuid4()
        self.row = dict(userId=1, equipmentId=2, createTime=10, signExpirationTime=20, padCode="device")
        self.rows = [self.row, dict(self.row, padCode="different")]
        self.scope = dict(calendar_device_proof=self.proof(self.row), device_proof=self.proof(self.rows[1]))
        self.inventory = Mock()
        self.inventory._request.return_value = self.rows
        self.tools = SimpleNamespace(Inventory=Mock(return_value=self.inventory), load_keys=Mock(return_value=()),
                                     _matches_proof=stp._matches_proof, device_key=stp.device_key, read=Mock())
        self.phone = Mock()
        self.phone.cmd.return_value = b"mInputShown=false"
        self.closed = True
        self.calls = []
        self.digest = "a" * 64
        self.reply = dict(job_id=str(self.created), action="sync", resume_login=True, active=True, result="pending")
        self.connect = self.enterContext(patch.object(calendar, "connect", side_effect=self.connection))
        self.bright = self.enterContext(patch.object(calendar, "bright_control", return_value=True))
        self.classify = self.enterContext(patch.object(calendar, "classify", return_value=(self.digest, True)))
        self.enterContext(patch.object(calendar.time, "sleep"))
        self.clock = self.enterContext(patch.object(calendar.time, "time", return_value=1000))

    def proof(self, row):
        return dict(salt="1"*32, digest=stp.device_digest("1"*32, stp.device_key(row)))

    @contextmanager
    def connection(self, trial, report, *, preserve_geometry, production):
        self.assertTrue(preserve_geometry and production)
        self.assertEqual(trial.pad, "device")
        trial.ready()
        print("private")
        try:
            yield self.phone
        finally:
            trial.adb_closed = self.closed

    def call(self, name, **params):
        self.calls.append((name, params))
        if name == "get_test_scope":
            self.assertEqual(params, {"calendar_job_id": str(self.job)})
            return self.scope
        self.assertEqual(name, "resume_test_login")
        return dict(self.reply, private="private", calendar_proof=self.digest, nonce=str(self.nonce))

    def confirm(self, **options):
        return calendar.confirm_calendar(options.get("job", self.job), self.nonce, call=options.get("call", self.call),
                                         directory=self.directory, tools=self.tools)

    def rejected(self):
        self.assertIn("error", self.confirm())
        self.assertFalse(any(name == "resume_test_login" for name, _ in self.calls))
        self.assertFalse(list(self.directory.iterdir()))

    def test_two_consecutive_lit_frames_and_private_intent_before_submit(self):
        self.bright.side_effect = [True, False, False, True, True]
        frames = [SimpleNamespace(image=object()) for _ in range(5)]
        self.phone.observe.side_effect = frames
        self.clock.side_effect = [1000, 1001, 1002, 1003, 1004, 1005]
        expected = dict(job_id=str(self.job), calendar_proof=self.digest, observed_at=1003)

        def submit(name, **params):
            if name == "resume_test_login":
                path, = self.directory.iterdir()
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertEqual(json.loads(path.read_text()), expected)
                self.assertEqual(params, dict(expected, nonce=str(self.nonce)))
            return self.call(name, **params)

        with redirect_stdout(StringIO()) as sink:
            self.assertEqual(self.confirm(call=submit), self.reply)
        self.assertEqual(sink.getvalue(), "")
        self.assertEqual([name for name, _ in self.calls], ["get_test_scope", "get_test_scope", "resume_test_login"])
        self.assertEqual(self.phone.observe.call_count, 5)
        self.assertEqual([c.args for c in self.classify.call_args_list],
                         [(f.image, str(self.nonce), self.tools.read) for f in frames[-2:]])

    def test_lost_reply_reuses_exact_intent_and_rejects_different_job(self):
        def lost(name, **params):
            result = self.call(name, **params)
            if name == "resume_test_login":
                raise TimeoutError("private")
            return result

        self.assertEqual(self.confirm(call=lost), {"error": "calendar_submit_unconfirmed"})
        original = self.calls[-1]
        self.calls.clear()
        self.clock.return_value = 5000
        self.assertEqual(self.confirm(), self.reply)
        self.assertEqual(self.confirm(job=uuid4()), {"error": "calendar_nonce_conflict"})
        self.assertEqual(self.calls, [original])
        self.connect.assert_called_once()

    def test_invalid_existing_intent_does_not_reobserve(self):
        self.assertEqual(self.confirm(), self.reply)
        path, = self.directory.iterdir()
        self.calls.clear()
        path.write_text("null")
        self.assertIn("error", self.confirm())
        path.unlink()
        path.symlink_to(self.directory / "absent")
        self.assertIn("error", self.confirm())
        self.assertFalse(self.calls)
        self.connect.assert_called_once()

    def test_missing_calendar_proof_and_ambiguous_device(self):
        proof = self.scope.pop("calendar_device_proof")
        self.rejected()
        self.tools.load_keys.assert_not_called()
        self.scope["calendar_device_proof"] = proof
        self.rows.append(dict(self.row, equipmentId=3))
        self.rejected()
        self.rows[-1] = self.row
        self.rejected()
        self.connect.assert_not_called()

    def test_proof_must_still_match_after_adb_is_closed(self):
        def changed(*args):
            self.scope["calendar_device_proof"] = self.proof(self.rows[1])
            return self.digest, True
        self.classify.side_effect = changed
        self.rejected()
        self.assertEqual(self.phone.observe.call_count, 2)

    def test_closed_keyboard_and_fresh_pair_required(self):
        for reply in (b"", b"mInputShown=true", b"mInputShown=false mInputShown=true"):
            self.phone.cmd.return_value = reply
            self.rejected()
        self.phone.observe.assert_not_called()
        self.phone.cmd.return_value = b"mInputShown=false"
        self.closed = False
        self.rejected()
        self.closed = True
        self.clock.side_effect = [1000, 1001, 1095]
        self.rejected()

    def test_dark_timeout_and_unknown_never_submit(self):
        self.bright.return_value = False
        self.rejected()
        self.assertEqual(self.bright.call_count, 18)
        self.classify.assert_not_called()
        self.bright.return_value = True
        for second in (None, ("b"*64, True), (self.digest, False), (self.digest, 1)):
            self.classify.side_effect = [(self.digest, True), second]
            self.rejected()
        self.assertEqual(self.classify.call_count, 8)

    def observe_login(self, scope, *, after=None):
        def read(name, **params):
            self.calls.append((name, params))
            self.assertEqual((name, params), ("get_test_scope", {"login_job_id": str(self.job)}))
            return after if after is not None and len(self.calls) > 1 else scope

        self.calls.clear()
        return calendar.login_status(self.job, call=read, tools=self.tools, directory=self.directory)

    def test_login_readback_without_input_only_returns_two_whitelisted_observations(self):
        scope = dict(login_device_proof=self.proof(self.row), login_prompts=["bonus"])
        flags = [dict(gift=True, notice=True, close=False), dict(gift=True, close=True, notice=False)]
        with patch("scripts.login_frame.inspect_login", side_effect=flags):
            observed = self.observe_login(scope)
        self.assertEqual(observed, dict(observed_at=[1000, 1000], recorded_steps=["bonus"], read_only=True,
                                        adb_closed=True, both=["gift"], first_only=["notice"], second_only=["close"]))
        self.assertEqual([k for k, _ in self.calls], ["get_test_scope"]*2)
        self.phone.act.assert_not_called()
        self.classify.assert_not_called()
        self.assertFalse(list(self.directory.iterdir()))

    def test_login_readback_never_uses_a_calendar_or_general_proof_or_a_changed_lease(self):
        scope = dict(login_device_proof=self.proof(self.row), login_prompts=["bonus"])
        for invalid in (dict(self.scope, login_prompts=["bonus"]), dict(scope, login_prompts=[]),
                        dict(scope, login_prompts=["bonus", "private"]), dict(scope, login_prompts=["bonus"]*2)):
            self.assertIn("error", self.observe_login(invalid))
        self.connect.assert_not_called()
        with patch("scripts.login_frame.inspect_login", return_value=dict(gift=True)) as inspect:
            for changed in (dict(scope, login_prompts=["bonus", "reward"]),
                            dict(scope, login_device_proof=self.proof(self.rows[1]))):
                self.assertIn("error", self.observe_login(scope, after=changed))
            for malformed in (dict(private=False), dict(ok="private"), dict(ok=1), {}):
                inspect.return_value = malformed
                self.assertIn("error", self.observe_login(scope))
            inspect.return_value = dict(gift=True)
            self.closed = False
            self.assertIn("error", self.observe_login(scope))
            self.closed = True
            self.phone.cmd.return_value = b"mInputShown=true"
            self.assertIn("error", self.observe_login(scope))
        self.phone.act.assert_not_called()
        self.assertFalse(list(self.directory.iterdir()))

    def test_sdk_added_only_for_operator_connection(self):
        with patch.object(calendar.shutil, "which", return_value=None), patch.object(calendar.os, "access", return_value=True):
            previous = os.environ.get("PATH")
            with calendar._operator_io():
                self.assertEqual(os.environ["PATH"].split(os.pathsep)[0], str(Path.home() / "Library/Android/sdk/platform-tools"))
            self.assertEqual(os.environ.get("PATH"), previous)
