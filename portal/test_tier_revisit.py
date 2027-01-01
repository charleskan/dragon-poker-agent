from contextlib import nullcontext
from threading import Event
from time import monotonic, time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch
from uuid import uuid4

import numpy as np
from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from drapo.device import PACKAGE
from drapo.stream import SessionGuard
from scripts.vmos_android import V08
from .jobs import Runner
from .menus import UnsafeMenu
from .screen_log import ScreenLog
from .tier_revisit import _empty_review, _safe, revisit_tier
from .vmos_route import V08Identity
from .vmos_runtime import Rental, VMOS


@override_settings(CLOUD=True)
class TierRevisitTests(SimpleTestCase):
    def setUp(self):
        self.log = log = ScreenLog(uuid4(), "execution")
        log.trace_selection = log.review_outcome = True
        log.start_round(1)
        self.before = np.zeros((1200, 540, 3), np.uint8)
        self.returned = self.before.copy()
        pick = dict(frame=8, seq=5, x=327, y=274, source="model")
        log.record_selections([(("row_context", "$difficulty"), pick, self.before, timezone.now())])
        log.tier_prefix = SimpleNamespace(seq=5, x=327, y=274)
        log.remember(self.returned)
        log.seal_caption(log.caption_at_review(3), True)
        log.counts["nav_menu_confirmed"] = 1
        self.quest = quest = SimpleNamespace(key="stage", event=True, until=None)
        self.lease = dict(order="order", verified=True, assigned="device")
        tenant = SimpleNamespace(device="device", signature=b"fixture", pool=dict(bound=True),
                                 handover=dict(vmos=self.lease))
        identity = V08Identity.__new__(V08Identity)
        identity.raw = tenant.signature
        identity.owns = Mock(return_value=True)
        router = SimpleNamespace(counts=log.counts, agent=None)
        memory = SimpleNamespace(quest=quest, set_version=Mock())
        route = SimpleNamespace(quest=quest, memory=memory, screen_log=log, identity=identity)
        self.data = dict(id="stage", phase="returned", done=1, count=1, victories=0, sent=1, verified=1,
                         outcome_unknown=True, plays=[dict(seq=1, round=1, outcome="seen_on_field")])
        self.runner = runner = SimpleNamespace(
            action="run", job_id=log.job_id, execution=log.execution, tenant=tenant, screen_log=log, current=self.data,
            memory=memory, router=router, stop=Event(), finish=Event(), leg_count=1, round_offset=0, allow_codex=False,
            tier_preflight=True, tier_revisit_enabled=True, trace_selection=True, upgrade=False, vmos_transfer=False,
            neutral_returned=True, tier_revisit_allowed=Mock(return_value=True),
            neutral_conflict=False, loss_returned=False, update=Mock(), set_device=Mock(), worker_until=monotonic()+1200)
        runner.stop.wait = Mock(return_value=False)
        runner._verified_return = Runner._verified_return.__get__(runner)
        self.vm = VMOS(tenant, runner)
        self.rental = Rental(tenant, runner, SimpleNamespace())
        self.phone = phone = V08("offline", "fixture")
        phone.foreground = Mock(return_value=PACKAGE)
        phone.cmd = Mock(return_value=b"fixture")
        phone.sequence = 10
        phone.deadline = monotonic()+1500
        phone.screen_log = log
        phone.image = Mock(side_effect=lambda: self.returned.copy())
        self.args = SimpleNamespace(runs=1, seconds=630, identity=identity, quest=quest.key, quest_entry=quest,
                                    router=router, screen_log=log, visual_route=route, vmos_until=phone.deadline)
        self.guard = SessionGuard(runner.stop, self.args.seconds)
        self.live = self.enterContext(patch("portal.vmos_runtime.run_live", new=AsyncMock(return_value=1)))
        self.enterContext(patch("portal.game_memory.game_version"))
        self.enterContext(patch("portal.vmos_update.check_prompt"))
        self.enterContext(patch.object(Rental, "update"))
        self.enterContext(patch("portal.tier_revisit.rectangles", return_value=[]))
        self.enterContext(patch("portal.tier_revisit._blocked", return_value=False))
        self.read = self.enterContext(patch("portal.tier_revisit.recognize", return_value=[dict(text="イベント")]))
        self.auth = runner.tier_revisit_allowed
        self.visible = self.enterContext(patch("portal.tier_revisit.game_visible", return_value=True))
        self.length = self.enterContext(patch("portal.tier_revisit.prefix_length", return_value=3))
        self.target = self.enterContext(patch("portal.tier_revisit.prefix_target",
                                               side_effect=lambda p, i, im: (100+i, 200+i)))
        self.readable = self.enterContext(patch("portal.tier_revisit.tier_readable", return_value=True))
        self.review = self.enterContext(patch("portal.tier_revisit.tier_review", return_value=(True, "advanced")))

    def revisit(self):
        self.runner._worker_session = self.log.job_id, self.log.execution, self.lease["order"], "device"
        revisit_tier(self.phone, self.rental, self.args, self.guard)

    def taps(self):
        return [c for c in self.phone.cmd.call_args_list if c.args[:2] == ("shell", "input")]

    def test_single_session_exact_acknowledged_prefix_keeps_original_return_and_result(self):
        del self.runner.worker_until
        def snapshot():
            self.assertIsNone(self.phone.screen_log)
            self.assertLess(self.phone.deadline, self.args.vmos_until)
            return self.returned.copy()

        self.phone.image.side_effect = snapshot
        self.assertEqual(self.vm.session(self.phone, self.rental, self.args, None, self.runner.stop), 1)
        self.live.assert_awaited_once_with(self.phone, self.args, self.runner.stop)
        self.assertEqual(self.taps(), [call("shell", "input", "tap", 200+2*i, 400+2*i) for i in range(3)])
        self.assertEqual(self.phone.image.call_count, 8)
        self.assertEqual(self.phone.sequence, 21)
        before, point, first, second = self.review.call_args.args
        self.assertEqual(self.review.call_args.kwargs, {"revisit": True})
        self.assertIs(before, self.log.tier_sample()[0])
        self.assertEqual(point, (327, 274))
        self.assertIsNot(first, second)
        self.assertIs(self.log._latest, self.returned)
        self.assertIs(self.phone.screen_log, self.log)
        self.assertEqual(self.phone.deadline, self.args.vmos_until)
        self.assertEqual(self.runner._tier_revisit_verified, self.runner._worker_session)
        self.assertEqual(self.runner.tier_revisit, dict(status="advanced", steps=3))
        self.assertTrue(self.data["outcome_unknown"])
        self.assertEqual(self.data["victories"], 0)
        self.assertNotIn("outcome_source", self.data)
        self.revisit()
        self.assertEqual(len(self.taps()), 3)

    def test_no_hook_without_explicit_mode(self):
        del self.runner.tier_revisit_enabled
        self.assertEqual(self.vm.session(self.phone, self.rental, self.args, None, self.runner.stop), 1)
        self.assertFalse(hasattr(self.runner, "tier_revisit"))
        self.auth.assert_not_called()
        self.phone.image.assert_not_called()

    def test_empty_review_includes_real_no_candidate_but_never_a_pending_or_opposed_review(self):
        log = self.log
        self.assertTrue(_empty_review(log))
        log._neutral_caption = None
        log.observe_clear(1., played=True, epoch=2, frame_number=8, seq=6, connection=0)
        log.seal_caption(log.caption_at_review(2), False, seq=7, connection=0)
        log.note_pair_return(7, 0)
        self.assertTrue(_empty_review(log))
        for name, value in (("_neutral_caption", None), ("_neutral_caption", ("gap_before_review", True, True)),
                            ("_neutral_caption", (("candidate",), False, False)), ("_return_pending", True),
                            ("_opposed", {"clear"}), ("_saw_clear", True), ("_caption", object()),
                            ("_pair_sealed", (7, 0, object())), ("_pair_review", object()), ("paired_block", "hard"),
                            ("gap_pair", "defeat"), ("pair_decision", "clear"), ("review_outcome", False)):
            with self.subTest(name=name), patch.object(log, name, value):
                self.assertFalse(_empty_review(log))

    def test_no_input_without_a_verified_original_unassisted_round(self):
        for obj, name, value in (
                (self.runner, "tier_revisit_enabled", False), (self.runner, "tier_preflight", False),
                (self.runner, "leg_count", 2), (self.runner, "allow_codex", True),
                (self.runner, "neutral_conflict", True), (self.runner, "loss_returned", True),
                (self.runner, "execution", "other"), (self.runner, "worker_until", monotonic()+5),
                (self.runner.router, "agent", object()), (self.log, "failed", True), (self.log, "_caption", object()),
                (self.phone, "sequence", 5), (self.rental, "just_restored", True),
                (self.args.visual_route, "identity", object()), (self.length, "return_value", 0)):
            with self.subTest(name=name), patch.object(obj, name, value):
                self.revisit()
                self.assertEqual(self.runner.tier_revisit, dict(status="skipped", steps=0))
                del self.runner.tier_revisit
        for changes in (dict(plays=[]), dict(plays_truncated=True), dict(victories=1), dict(outcome_unknown=False),
                        dict(phase="battle"), dict(id="other"), dict(outcome_source="model")):
            with self.subTest(changes=changes), patch.dict(self.data, changes):
                self.revisit()
                del self.runner.tier_revisit
        self.phone.image.assert_not_called()
        self.assertFalse(self.taps())

    def test_detector_rejects_danger_and_unknown_but_keeps_ordinary_stage_prices(self):
        for text in ("", "いいえ", "購入", "別の端末", "機種変更", "入力", "出発する", "竜石を消費"):
            with self.subTest(text=text):
                self.read.return_value = [dict(text=text)]
                self.assertFalse(_safe(self.before))
        self.read.return_value = [dict(text="STP36消費")]
        self.assertTrue(_safe(self.before))
        with patch("portal.tier_revisit._blocked", return_value=True):
            self.assertFalse(_safe(self.before))

    def test_ambiguous_or_unreadable_initial_state_never_moves(self):
        for override, stage in (
                (patch("portal.tier_revisit.tier_readable", return_value=False), "read"),
                (patch("portal.tier_revisit.game_visible", return_value=False), "auth"),
                (patch.object(self.args.identity, "owns", return_value=False), "return"),
                (patch.object(self.runner, "tier_revisit_allowed", side_effect=ValueError), "auth"),
                (patch("portal.tier_revisit.prefix_target", side_effect=[(1, 250), (1, 250), (2, 250)]), "match")):
            with self.subTest(stage=stage), override as probe:
                self.revisit()
                probe.assert_called()
                self.assertEqual(self.runner.tier_revisit_stage, stage)
                status = "unreadable" if stage == "read" else "skipped"
                self.assertEqual(self.runner.tier_revisit, dict(status=status, steps=0))
                del self.runner.tier_revisit
        self.assertFalse(self.taps())

    def test_no_retry_on_lost_acknowledgement(self):
        self.phone.act = Mock(return_value={})
        with self.assertRaises(UnsafeMenu):
            self.revisit()
        self.phone.act.assert_called_once()
        self.assertEqual(self.runner.tier_revisit, dict(status="uncertain", steps=0))
        self.assertTrue(self.runner.pool_conflict)
        self.assertIs(self.phone.screen_log, self.log)
        self.assertIs(self.log._latest, self.returned)

    def test_precommit_revocation_does_not_quarantine_or_send(self):
        self.auth.side_effect = [True, True, False]
        self.revisit()
        self.assertEqual(self.auth.call_count, 3)
        self.assertFalse(self.taps())
        self.assertFalse(getattr(self.runner, "pool_conflict", False))
        self.assertEqual(self.runner.tier_revisit, dict(status="skipped", steps=0))

    def test_changed_role_after_first_input_is_uncertain(self):
        self.args.identity.owns.side_effect = [True, True, True, True, False]
        with self.assertRaises(UnsafeMenu):
            self.revisit()
        self.assertEqual(self.runner.tier_revisit, dict(status="uncertain", steps=1))
        self.assertEqual(len(self.taps()), 1)
        self.review.assert_not_called()

    def test_lease_or_worker_near_end_prevents_the_first_input(self):
        self.runner.worker_until = monotonic()+60
        self.revisit()
        self.assertFalse(self.taps())
        self.phone.image.assert_not_called()
        self.assertEqual(self.runner.tier_revisit, dict(status="skipped", steps=0))

    def test_after_first_tap_new_page_must_be_the_expected_menu(self):
        self.target.side_effect = [(100, 200)]*3 + [None]
        with self.assertRaises(UnsafeMenu):
            self.revisit()
        self.assertEqual(len(self.taps()), 1)
        self.assertEqual(self.runner.tier_revisit, dict(status="uncertain", steps=1))
        self.assertTrue(self.runner.pool_conflict)
        self.review.assert_not_called()

    def test_finish_after_input_does_not_repeat_it(self):
        self.runner.stop.wait.side_effect = lambda delay: self.runner.finish.set() if delay > 1 else None
        with self.assertRaises(UnsafeMenu):
            self.revisit()
        self.assertEqual(len(self.taps()), 1)
        self.assertEqual(self.runner.tier_revisit, dict(status="uncertain", steps=1))

    def test_two_step_path_has_no_difficulty_tap_and_no_inferred_loss(self):
        self.length.return_value = 2
        for status in ("unchanged", "unreadable", "conflict"):
            with self.subTest(status=status):
                self.review.return_value = True, status
                self.revisit()
                self.assertEqual(self.runner.tier_revisit, dict(status=status, steps=2))
                self.assertFalse(self.runner.loss_returned)
                self.assertTrue(self.data["outcome_unknown"])
                self.assertEqual(len(self.taps()), 2)
                self.phone.cmd.reset_mock()
                del self.runner.tier_revisit

    def test_first_of_the_final_frames_must_still_be_fresh_after_review(self):
        from .tier_revisit import MENU_MAX_AGE, _Revisit

        pair = _Revisit.pair_at

        def delayed(visit, prefix, index):
            frames, point = pair(visit, prefix, index)
            if index is None:
                now = monotonic()
                frames[0].captured = now - MENU_MAX_AGE - 1
                frames[1].captured = now - 2
            return frames, point

        self.review.return_value = True, "conflict"
        with patch.object(_Revisit, "pair_at", delayed), self.assertRaises(UnsafeMenu):
            self.revisit()
        self.review.assert_called_once()
        self.assertEqual(len(self.taps()), 3)
        self.assertEqual(self.phone.image.call_count, 8)
        self.assertEqual(self.runner.tier_revisit, dict(status="uncertain", steps=3))
        self.assertFalse(hasattr(self.runner, "_tier_revisit_verified"))

    def test_unverified_last_table_is_not_reported_as_a_known_lobby_after_close(self):
        self.review.return_value = False, "conflict"
        self.args.team = "cpu"
        self.enterContext(patch("portal.pool_secret.read"))
        self.enterContext(patch("portal.vmos_runtime.Client.worker", return_value=SimpleNamespace(expires=time()+1500)))
        self.enterContext(patch.object(Rental, "prepare"))
        self.enterContext(patch.object(self.vm, "prepare_image", return_value=None))
        self.enterContext(patch("portal.vmos_runtime.warm_policy"))
        handset = self.enterContext(patch("portal.vmos_runtime.handset", return_value=nullcontext(self.phone)))
        with self.assertRaises(UnsafeMenu):
            self.vm.run(self.args, self.runner.stop)
        handset.assert_called_once()
        self.assertEqual(self.runner.tier_revisit, dict(status="uncertain", steps=3))
        self.assertTrue(self.runner.pool_conflict)
        self.assertTrue(self.runner.pool_closed)
        self.runner.set_device.assert_called_with("unknown")
        self.assertIs(self.phone.screen_log, self.log)
        self.assertIs(self.log._latest, self.returned)
