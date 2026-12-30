from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, call, patch
from uuid import uuid4

import numpy as np

from scripts import dorapo_stp as stp


class TestPhoneProof(TestCase):
    def setUp(self):
        now = datetime.now(timezone.utc)
        start = int(now.timestamp() * 1000) - 1000
        self.job = dict(created=now.isoformat())
        self.pad = dict(userId=1, equipmentId="first", padCode="one", countryCode="HK", configName="V08",
                        androidVersion="13", status=1, shareStatus="not_sharing", isTrialEquipment=False,
                        createTime=start, signExpirationTime=start + 86400000)
        self.other = dict(self.pad, equipmentId="second", padCode="two")
        salt = "a" * 32
        self.proof = dict(salt=salt, digest=stp.device_digest(salt, stp.device_key(self.pad)))
        self.enterContext(patch.object(stp, "load_keys", return_value=()))
        self.enterContext(patch.object(stp, "Inventory"))
        self.api = self.enterContext(patch.object(stp.Phone, "api"))

    def test_only_matching_phone_gets_a_preview(self):
        for pads, scope in (([self.other, self.pad], dict(device_proof=self.proof)), ([self.pad], {})):
            self.api.side_effect = [pads, [dict(success=True, padCode="one", url="https://test.armcloud.net/view")]]
            phone = stp.Phone(Path(), self.job, None, scope)
            self.assertEqual(phone.device, stp.device_key(self.pad))
            self.assertEqual(self.api.call_args.kwargs["padCodes"], ["one"])

    def test_bad_proof_or_ambiguous_inventory_never_requests_preview(self):
        for pads, scope in (([self.other, self.pad], {}), ([self.other], dict(device_proof=self.proof)),
                            ([self.pad, self.pad], dict(device_proof=self.proof)),
                            ([self.pad, dict(self.other, padCode="one")], dict(device_proof=self.proof)),
                            ([self.pad], dict(device_proof=None)), ([self.pad], dict(device_proof={})),
                            ([self.pad], dict(device_proof=dict(self.proof, salt="")))):
            self.api.reset_mock()
            self.api.return_value = pads
            with self.assertRaises(stp.Halt):
                stp.Phone(Path(), self.job, None, scope)
            self.api.assert_called_once_with("userPadList")


class TestRefillRecognition(TestCase):
    def setUp(self):
        self.frame = np.zeros((1200, 540, 3), np.uint8)
        self.read = self.enterContext(patch.object(stp, "read"))
        self.enterContext(patch.object(stp, "read_stats", return_value=dict(stones=20)))

    @staticmethod
    def value(y, text="5/832", confidence=.9):
        return dict(text=text, confidence=confidence, y=y, h=60)

    def test_batched_low_and_overflow(self):
        self.read.side_effect = [[self.value(50), self.value(850)], [],
                                 [self.value(450, "845/832"), self.value(850, "845/832")]]
        self.assertEqual(stp.balance(self.frame), dict(stp=5, maximum=832, stones=20))
        self.assertEqual(self.read.call_count, 1)
        self.assertEqual(self.read.call_args.args[0].shape, (504, 840))
        self.assertEqual(stp.balance(self.frame), dict(stp=845, maximum=832, stones=20))
        self.assertEqual(self.read.call_count, 3)

    def test_no_cross_band_or_cross_pass_votes(self):
        a, b = self.value(50), self.value(450)
        for first, second in (([a], [b]), ([a, a, b], []), ([a, b, self.value(850, "6/832")], []),
                              ([a, self.value(740)], []), ([a, self.value(450, confidence=.8)], [])):
            self.read.side_effect = [first, second]
            with self.assertRaisesRegex(stp.Halt, "stp_unclear"):
                stp.balance(self.frame)

    def intro(self, buttons, diagnostics, shift=0):
        zoom = [dict(text=name, x=x, y=628) for name, x in
                (("キャンセル", 73), ("デッキ選択", 195 + shift), ("OK", 397))]
        self.read.side_effect = [[dict(text="上級", x=240, y=170), *buttons], zoom]
        return stp.choose(self.frame, self.frame, dict(level="上級"), [], dict(sent=["tier"]), diagnostics)

    def test_intro_requires_visible_target_and_two_consistent_anchors(self):
        cancel = dict(text="キャンセル", x=91, y=659)
        deck = dict(text="デッキ選択", x=203, y=658)
        ok = dict(text="OK", x=388, y=657)
        diagnostics = {}
        self.assertEqual(self.intro([deck, ok], diagnostics), ("intro", ok))
        self.assertEqual(self.intro([cancel, ok], diagnostics), ("intro", ok))
        self.assertEqual(diagnostics["intro_missing"], [["cancel"], ["deck"]])
        for buttons in ([ok], [cancel, deck], [deck, ok, ok], [deck, dict(ok, y=700)], [cancel, ok, dict(deck, x=410)]):
            with self.assertRaisesRegex(stp.Halt, "unrecognized_intro"):
                self.intro(buttons, {})
        with self.assertRaisesRegex(stp.Halt, "unrecognized_intro"):
            self.intro([deck, ok], {}, shift=20)


class TestRefillRead(TestCase):
    def setUp(self):
        self.state = dict(stage="level", cost=30, sent=["tier"], device="original")
        self.result = {}
        self.phone = Mock(device="original")
        self.phone.frame.side_effect = [np.full((1200, 540), i, np.uint8) for i in (1, 2, 2)]
        self.verify = Mock()
        self.balance = self.enterContext(patch.object(stp, "balance", return_value=dict(stp=5, maximum=100, stones=20)))
        self.choose = self.enterContext(patch.object(stp, "choose", return_value=("intro", "ok")))
        self.save = self.enterContext(patch.object(stp, "save"))
        self.enterContext(patch.object(stp, "matches", return_value=True))

    def advance(self):
        stp.advance(self.phone, dict(id="level", stp=30), [], self.result, self.state, None, True, self.verify)

    def test_retry_intro_uses_new_frame_then_verifies_once(self):
        def choose(frame, base, stage, stages, state, diagnostics):
            if frame[0, 0] == 1:
                state["subtitle"] = "discard"
                raise stp.Halt("unrecognized_intro")
            self.assertNotIn("subtitle", state)
            return "intro", "ok"

        self.choose.side_effect = choose
        self.advance()
        self.assertEqual(self.result["read_retries"], [dict(sent=1, phase="choose", reason="unrecognized_intro")])
        self.assertEqual(self.phone.frame.call_count, 3)
        self.verify.assert_called_once_with()
        self.phone.touch.assert_called_once_with("ok")

    def test_retry_exhausted_before_dispatch(self):
        self.choose.side_effect = stp.Halt("unrecognized_intro")
        self.balance.side_effect = [self.balance.return_value, subprocess.TimeoutExpired("ocr", 10)]
        with self.assertRaises(subprocess.TimeoutExpired):
            self.advance()
        self.assertNotIn("current", self.result)
        self.assertEqual(self.phone.frame.call_count, 2)
        self.save.assert_not_called()
        self.phone.touch.assert_not_called()

    def test_balance_retry_does_not_retry_dispatch(self):
        self.balance.side_effect = [subprocess.TimeoutExpired("ocr", 10), self.balance.return_value, self.balance.return_value]
        self.phone.touch.side_effect = subprocess.TimeoutExpired("dispatch", 10)
        with self.assertRaises(subprocess.TimeoutExpired):
            self.advance()
        self.assertEqual(self.result["read_retries"], [dict(sent=1, phase="balance", reason="TimeoutExpired")])
        self.assertTrue(self.state["uncertain"])
        self.phone.touch.assert_called_once_with("ok")


class TestClosedRefill(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.source, self.resume = str(uuid4()), str(uuid4())
        self.path = self.root / f"stp-{self.source}.json"
        self.state = dict(stage="level", cost=30, job_id=self.resume, nonce="retry", sent=["shortage", "free"],
                          device="original", before=dict(stp=5, maximum=100, stones=20))
        self.path.write_text(json.dumps(self.state))
        self.after = dict(stp=72, maximum=100, stones=20)
        now = datetime.now(timezone.utc)

        def stamp(minutes):
            return (now - timedelta(minutes=minutes)).isoformat()

        job = dict(action="run", active=False, phase="off", count=1, id="level")
        self.original = dict(job, job_id=self.source, result="incomplete", created=stamp(9), updated=stamp(8),
                             incidents=[dict(phase="menu", has_image=True, incident_id=1)])
        self.run = dict(job, job_id=self.resume, result="success", done=1, victories=1, created=stamp(7),
                        updated=stamp(1), moreIncidents=False,
                        incidents=[dict(created=stamp(2), phase="results", has_image=True, incident_id=2)])
        self.scope = dict(sync_role=True, original_device_available=True, all_stages=True,
                          stages=[dict(id="level", stp=30)])
        self.status = dict(blockers=[], recent=[self.run, self.original])
        self.frame = np.random.default_rng(3).integers(0, 250, (1200, 540, 3), dtype=np.uint8)
        self.enterContext(patch.object(stp, "decode", return_value=self.frame))
        self.enterContext(patch.object(stp, "read_stats", return_value={"stones": 20}))
        self.enterContext(patch.object(stp.time, "sleep"))
        self.balance = self.enterContext(patch.object(stp, "balance", side_effect=stp.Halt("stp_unclear")))
        self.phone = self.enterContext(patch.object(stp, "Phone"))
        self.phone.return_value.device = "original"
        self.phone.return_value.frame.return_value = self.frame

    def request(self, method, **params):
        if method == "get_job_screenshot":
            return {"jpeg": b"frame"}
        if method == "get_job_log":
            return {self.source: self.original, self.resume: self.run}[params["job_id"]]
        return {"get_test_scope": self.scope, "get_test_diagnostics": self.status}[method]

    def recover(self):
        return stp.recover(self.request, self.root, self.source, "retry", False)

    def loss_menu(self):
        self.run["victories"] = 0
        last = self.run["incidents"][0]
        last.update(phase="loss_return", decisions=[dict(model="local", action="finish", outcome="proposed",
                                                         called=False, reason="memory_hit")])
        return last

    def test_unknown_return_is_not_a_loss_or_a_refill_trigger(self):
        self.loss_menu()
        self.run["outcome_unknown"] = True
        self.assertFalse(stp.is_loss_menu(self.run))
        self.assertTrue(stp.is_return_menu(self.run))
        with self.assertRaisesRegex(stp.Halt, "no_menu_reference"):
            stp.menu_frame(self.request, self.run)
        self.balance.side_effect = [self.after]
        receipt = self.recover()
        self.assertEqual((receipt["status"], receipt["outcome_unknown"], receipt["victories"]), ("recovered", True, 0))
        self.phone.assert_not_called()

    def test_unknown_return_timeout_requires_matching_live_reads(self):
        self.loss_menu()
        self.run["outcome_unknown"] = True
        timeout = subprocess.TimeoutExpired("ocr", 10)
        self.balance.side_effect = [timeout, self.after, dict(self.after, stones=19)]
        self.assertEqual(self.recover()["status"], "check_balance")
        self.assertNotIn("after", json.loads(self.path.read_text()))
        self.balance.side_effect = [timeout, self.after, self.after]
        receipt = self.recover()
        self.assertEqual((receipt["status"], receipt["after_source"], receipt["outcome_unknown"]),
                         ("recovered", "live_original", True))
        self.assertEqual(self.recover()["observed_at"], receipt["observed_at"])
        self.assertEqual(self.phone.return_value.method_calls, [call.frame(inspect=True)] * 4)

    def test_loss_return_receipt_uses_only_completed_resume(self):
        from scripts import dorapo_harness as harness

        last = self.loss_menu()
        with self.assertRaisesRegex(stp.Halt, "no_menu_reference"):
            stp.menu_frame(self.request, self.run)
        self.balance.side_effect = [self.after]
        receipt = self.recover()
        self.assertEqual((receipt["status"], receipt["after_source"], receipt["observed_at"]),
                         ("recovered", "retained_menu", last["created"]))
        self.assertEqual(self.recover()["after"], self.after)
        with patch.object(harness, "token_path", self.root / "token"):
            item, = harness.recent_refills(self.scope, self.status["recent"])
        self.assertEqual(item["observed_at"], receipt["observed_at"])
        self.phone.assert_not_called()

    def test_loss_stamina_requires_latest_unambiguous_finish(self):
        from scripts import dorapo_harness as harness

        last = self.loss_menu()
        last["decisions"][0].update(model="google/gemini-4-neon", called=True, reason="")
        with patch.object(harness, "request", side_effect=self.request) as request, \
                patch.object(stp, "observed_balance", return_value=self.after):
            self.assertEqual(harness.observed_stamina(self.run, {})["incident_id"], last["incident_id"])
            for changes in (dict(moreIncidents=True), dict(done=0), dict(victories=1), dict(active=True),
                            dict(result="incomplete"), dict(updated=self.run["created"]),
                            dict(incidents=[dict(last, phase="battle"), last]),
                            dict(incidents=[dict(last, has_image=False), last]),
                            dict(incidents=[dict(last, decisions=[dict(last["decisions"][0], action="tap")])]),
                            dict(incidents=[dict(last, decisions=[])])):
                job = dict(self.run, **changes)
                self.assertEqual(harness.observed_stamina(job, {}), {})
                with self.assertRaisesRegex(stp.Halt, "no_menu_reference"):
                    stp.menu_frame(self.request, job, resumed=True)
            request.assert_called_once()

    def test_live_read_only_then_idempotent(self):
        from scripts import dorapo_harness as harness

        self.balance.side_effect = [stp.Halt("stp_unclear"), self.after, self.after]
        receipt = self.recover()
        self.assertEqual(receipt["status"], "recovered")
        self.assertEqual(receipt["after_source"], "live_original")
        self.assertEqual(receipt["after"], self.after)
        self.assertEqual(self.recover()["observed_at"], receipt["observed_at"])
        self.assertEqual(self.phone.return_value.method_calls, [call.frame(inspect=True)] * 2)
        with patch.object(harness, "token_path", self.root / "token"):
            recent, = harness.recent_refills(self.scope, self.status["recent"])
        self.assertEqual(recent["observed_at"], receipt["observed_at"])
        self.assertEqual(recent["after_source"], "live_original")

    def test_valid_history_and_conflicts_do_not_consult_phone(self):
        self.balance.side_effect = None
        for after in (dict(self.after, stones=19), dict(self.after, stp=12), dict(self.after, stp=10000),
                      dict(self.after, maximum=101)):
            self.balance.return_value = after
            self.assertEqual(self.recover()["status"], "check_balance")
            self.assertNotIn("after", json.loads(self.path.read_text()))
        self.balance.side_effect = stp.Halt("stones_unclear")
        self.assertEqual(self.recover()["status"], "stones_unclear")
        self.balance.side_effect = None
        self.balance.return_value = dict(self.after, stp=101)
        self.assertEqual(self.recover()["after_source"], "retained_menu")
        self.phone.assert_not_called()

    def test_live_overflow_and_frame_spacing(self):
        self.state["before"]["maximum"] = 832
        self.path.write_text(json.dumps(self.state))
        with patch.object(stp.time, "monotonic", side_effect=[20, 32]):
            self.assertEqual(self.recover()["status"], "stale_frame")
        self.assertNotIn("after", json.loads(self.path.read_text()))
        overflow = dict(self.after, maximum=832, stp=845)
        self.balance.side_effect = [stp.Halt("stp_unclear"), overflow, overflow]
        self.assertEqual(self.recover()["after"], overflow)
        self.assertEqual(self.recover()["status"], "recovered")

    def test_timeout_requires_agreeing_readings_and_unchanged_latest_job(self):
        timeout = subprocess.TimeoutExpired("ocr", 10)
        self.balance.side_effect = [timeout, self.after, dict(self.after, stp=73)]
        self.assertEqual(self.recover()["status"], "check_balance")
        self.balance.side_effect = [timeout, self.after, self.after]
        self.phone.return_value.frame.side_effect = lambda **kw: self.status.update(recent=[]) or self.frame
        self.assertEqual(self.recover()["status"], "job_changed")
        self.assertNotIn("after", json.loads(self.path.read_text()))

    def test_unavailable_original_and_natural_growth_are_not_receipts(self):
        self.scope["sync_role"] = False
        self.assertEqual(self.recover()["status"], "original_device_unavailable")
        self.phone.assert_not_called()
        self.scope["sync_role"] = True
        self.phone.return_value.device = "other"
        self.assertEqual(self.recover()["status"], "device_changed")
        self.phone.return_value.device = "original"
        self.original["created"] = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        self.balance.side_effect = [stp.Halt("stp_unclear"), self.after, self.after]
        self.assertEqual(self.recover()["status"], "natural_recovery_possible")
        self.assertNotIn("after", json.loads(self.path.read_text()))

    def test_closing_proof_must_still_match_the_same_device(self):
        def proof(key):
            return dict(salt="a" * 32, digest=stp.device_digest("a" * 32, key))

        self.scope["device_proof"] = proof("original")
        self.balance.side_effect = [stp.Halt("stp_unclear"), self.after, self.after]
        self.phone.return_value.frame.side_effect = lambda **kw: self.scope.update(device_proof=proof("other")) or self.frame
        self.assertEqual(self.recover()["status"], "device_changed")
        self.assertNotIn("after", json.loads(self.path.read_text()))
