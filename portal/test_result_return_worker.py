from dataclasses import replace
from threading import Event
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import numpy as np
from django.test import SimpleTestCase

from drapo.device import Frame, PACKAGE
from drapo.trial import RETURN_LOCKED_STATES, RETURN_POST_STATES, RETURN_PRE_STATES, RETURN_STATES
from drapo.vision_agent import RecoveryDecision, SPLIT_RESULTS_GOAL
from . import result_return as worker
from .screen_log import ScreenLog


def _assert_masked(case, view, original):
    case.assertFalse(np.shares_memory(view, original))
    case.assertFalse(view[:96].any())
    case.assertFalse(view[1176:].any())
    case.assertTrue(np.array_equal(view[96:1176], original[96:1176]))


class ResultReturnTests(SimpleTestCase):
    def setUp(self):
        self.log = log = ScreenLog(uuid4(), "execution")
        self.stop = Event()
        self.stop.wait = Mock(return_value=False)
        memory = SimpleNamespace(version="v", signature=b"owner", borrowed={}, _context=Mock(return_value=(0, 0, [])))
        self.runner = SimpleNamespace(
            action="sync", job_id=log.job_id, execution=log.execution, screen_log=log, result_from=str(uuid4()),
            finish=Event(), return_allowed=Mock(return_value=True), claim_return=Mock(side_effect=self.claim),
            memory=memory)
        self.rental = SimpleNamespace(runner=self.runner, lease={"verified": True}, result_claimed=False)
        self.args = SimpleNamespace(identity=SimpleNamespace(raw=b"owner", owns=Mock(return_value=True)), screen_log=log)
        self.result = np.full((1200, 540, 3), 60, np.uint8)
        self.menu = np.full_like(self.result, 90)
        self.frames = [self.result, self.result, self.menu, self.menu]
        self.inputs = []
        self.phone = SimpleNamespace(sequence=0, screen_log=log, live_guard=None, deadline=monotonic()+120,
                                     observe=self.observe, act=self.act, image=Mock(return_value=self.result))
        anchor = (object(), (245, 930))
        self.mock("keyboard_hidden", return_value=True)
        self.mock("game_visible", return_value=True)
        self.mock("split_next", side_effect=lambda m, image: anchor if image is self.result else None)
        self.point = self.mock("split_tap_point", return_value=anchor[1])
        self.screen = self.mock("_screen_rejection", return_value=None)
        self.vector = self.mock("menu_vector", side_effect=lambda image: int(image[500, 300, 0]))
        self.mock("similar", side_effect=lambda a, b, whole: a == b)
        self.seen = self.mock("seen", side_effect=lambda image, key: image is self.menu and key == "home")
        self.classify = self.mock("read_menu", return_value=SimpleNamespace(choice="unknown"))
        self.decision = RecoveryDecision("tap", 1, 1, None, points=(250, 935), state="results_with_retry",
                                         target="次へ", intent="return_only", level_progress=True, cost=.000012,
                                         target_box=(140, 920, 350, 950), retry_box=(650, 920, 860, 950))
        self.model = self.enterContext(patch("drapo.vision_agent.recover", return_value=self.decision))

    def mock(self, key, **kwargs):
        return self.enterContext(patch.object(worker, key, **kwargs))

    def claim(self):
        self.rental.result_claimed = True
        return True

    def observe(self):
        self.assertIsNone(self.phone.screen_log)
        self.phone.sequence += 1
        return Frame(self.frames.pop(0), PACKAGE, 1080, 2400, self.phone.sequence)

    def act(self, action, *, frame, before_input):
        self.assertEqual(frame.seq, self.phone.sequence)
        before_input()
        self.assertTrue(self.rental.result_claimed)
        self.inputs.append(action)
        self.phone.sequence += 1
        return {"seq": self.phone.sequence}

    def run_return(self):
        return worker.return_results(self.phone, self.rental, self.args, self.stop)

    def refused(self, state, inputs=0):
        with self.assertRaises(worker.NavigationIncomplete):
            self.run_return()
        self.assertEqual(self.runner.return_state, state)
        self.assertIn(state, RETURN_STATES)
        if state in RETURN_LOCKED_STATES | RETURN_PRE_STATES:
            self.assertFalse(self.rental.result_claimed)
            self.assertFalse(self.inputs)
        if state in RETURN_POST_STATES:
            self.assertTrue(self.rental.result_claimed)
            self.assertEqual(len(self.inputs), 1)
        self.assertEqual(len(self.inputs), inputs)
        self.assertIs(self.phone.screen_log, self.log)

    def test_already_menu_no_input_or_model(self):
        self.frames = [self.menu, self.menu]
        self.assertEqual(self.run_return(), 1)
        self.assertEqual(self.runner.return_state, "already_menu")
        self.assertFalse(self.inputs)
        self.runner.claim_return.assert_not_called()
        self.model.assert_not_called()
        self.classify.assert_not_called()

    def test_once_locked_template_masked_and_priced(self):
        self.assertEqual(self.run_return(), 1)
        self.assertEqual(self.runner.return_state, "returned")
        self.assertEqual(self.inputs, [dict(op="tap", x=264, y=2232)])
        self.runner.claim_return.assert_called_once_with()
        self.phone.image.assert_called_once_with()
        self.assertEqual(self.point.call_count, 2)
        self.assertIs(self.phone.screen_log, self.log)
        self.assertIsNone(self.log._latest)
        self.model.assert_called_once()
        observation, = self.model.call_args.args[0]
        _assert_masked(self, observation.image, self.result)
        self.assertIs(self.args.identity.owns.call_args_list[0].args[0], self.result)
        self.assertIs(self.point.call_args.args[3], self.result)
        self.assertEqual([c.args[0][95, 0, 0] for c in self.vector.call_args_list], [60, 90, 90])
        self.assertTrue((self.result == 60).all())
        self.assertEqual(self.model.call_args.kwargs["goal"], SPLIT_RESULTS_GOAL)
        self.assertEqual(self.log.usage["0"]["outcome_micro_usd"], 12)
        self.assertEqual(self.log.usage["0"]["calls"], 1)
        self.refused("session", 1)
        self.runner.claim_return.assert_called_once_with()

    def test_model_stop_charged_no_claim(self):
        self.model.return_value = replace(self.decision, choice="stop")
        self.refused("pre_model")
        self.assertEqual(self.log.usage["0"]["outcome_micro_usd"], 12)
        self.runner.claim_return.assert_not_called()

    def test_content_rejections_never_send(self):
        for reason in ("credentials", "conflict", "charge", "account", "symbol", "symbol_joined", "unsafe_text"):
            self.frames = [self.result]
            self.screen.return_value = reason
            self.refused("pre_" + reason)
            self.assertIn("locked_" + reason, RETURN_LOCKED_STATES)
            self.assertIn("post_" + reason, RETURN_POST_STATES)
        self.assertIn("pre_sensitive", RETURN_STATES)
        self.runner.claim_return.assert_not_called()
        self.model.assert_not_called()
        self.classify.assert_not_called()

    def test_no_model_or_claim_if_preflight_or_pair_fails(self):
        self.rental.lease["verified"] = False
        self.refused("session")
        self.rental.lease["verified"] = True
        self.frames = [self.result, self.menu]
        self.refused("pre_anchor")
        self.frames = [self.result, self.result]
        self.screen.side_effect = [None, "marker"]
        self.refused("pre_marker")
        self.model.assert_not_called()
        self.runner.claim_return.assert_not_called()

    def test_no_split_match_is_not_a_menu_and_pair_interval_is_bounded(self):
        self.frames = [self.menu, self.result, self.result]
        self.screen.side_effect = ["no_split_match", None]
        self.refused("pre_no_split_match")
        with patch.object(worker, "monotonic", return_value=monotonic()):
            self.refused("pre_interval")
        self.runner.claim_return.assert_not_called()
        self.model.assert_not_called()

    def test_motion_at_top_of_model_view_prevents_request(self):
        second = self.result.copy()
        second[96:120] = 210
        self.frames = [self.result, second]
        with patch.object(worker, "split_next", return_value=(object(), (245, 930))):
            self.refused("pre_motion")
        self.model.assert_not_called()
        self.runner.claim_return.assert_not_called()

    def test_changed_under_lock_and_foreign_owner(self):
        self.point.side_effect = [(245, 930), None]
        self.refused("locked_target")
        self.frames = [self.result, self.result]
        self.point.side_effect = None
        self.args.identity.owns.side_effect = [True, True, False]
        self.refused("locked_identity")
        self.runner.claim_return.assert_not_called()

    def test_screen_rejection_before_and_after_claim(self):
        self.screen.side_effect = [None, None, "side_cross"]
        self.refused("locked_side_cross")
        self.runner.claim_return.assert_not_called()
        self.frames = [self.result, self.result, self.menu]
        self.screen.side_effect = [None, None, None, "prompt"]
        self.refused("post_prompt", 1)
        self.runner.claim_return.assert_called_once_with()
        self.assertTrue((RETURN_PRE_STATES | RETURN_LOCKED_STATES).isdisjoint(
            RETURN_POST_STATES | {"claim", "claimed", "ack", "unsafe", "session", "returned", "already_menu"}))

    def test_conflict_and_post_claim_expiry(self):
        self.runner.claim_return.side_effect = None
        self.runner.claim_return.return_value = False
        self.refused("claim")
        self.frames = [self.result, self.result]
        self.runner.claim_return.side_effect = self.claim
        self.runner.return_allowed.side_effect = lambda seconds: not self.rental.result_claimed
        self.refused("claimed")

    def test_no_ack_and_no_retry(self):
        self.phone.act = lambda *a, **kw: self.act(*a, **kw) and {}
        self.refused("ack", 1)
        self.refused("session", 1)

    def test_unchanged_or_unverified_return(self):
        self.frames = [self.result] * 3
        self.refused("post_unchanged", 1)

    def test_no_menu_proof(self):
        self.frames = [self.menu, self.menu]
        self.seen.return_value = False
        self.seen.side_effect = None
        self.refused("pre_menu")
        _assert_masked(self, self.classify.call_args.args[0], self.menu)
        self.assertTrue((self.menu == 90).all())
        self.assertTrue(all(control is None for _, control in self.classify.call_args.kwargs["options"].values()))
        self.model.assert_not_called()


class SplitSafetyTests(SimpleTestCase):
    @staticmethod
    def row(text, x=55, y=320, w=60, h=16):
        raw = (2*x, 2*y, 2*(x+w), 2*(y+h), 1080, 2400)
        return dict(text=text, x=x, y=y, w=w, h=h, _row_raw=raw, _at_raw=raw,
                    single_word=True, words_complete=True)

    def test_symbol_review_resource_and_control_word_bounds(self):
        point = (245, 930)
        row = self.row("@12", 10, 1042, h=11)
        review = worker._symbol_review([row], point)
        self.assertEqual(review, dict(split_mark="merged", split_region="resource", split_slot="shape",
                                      split_isolation="adjacent", split_extra="none"))
        row = self.row("@12", 10, 1044)
        row.update(single_word=False, coin_mark_box=(10, 1044, 10, 16),
                   _at_raw=(20, 2088, 40, 2120, 1080, 2400))
        self.assertEqual(worker._symbol_review([row], point),
                         dict(split_mark="prefix", split_region="controls", split_slot="icon",
                              split_isolation="separate", split_extra="none"))
        row = self.row("再戦@", 90, 1098)
        row["_at_raw"] = (192, 2202, 290, 2220, 1080, 2400)
        review = worker._symbol_review([row], point)
        self.assertEqual((review["split_region"], review["split_extra"]), ("controls", "retry_conflict"))
        row.pop("_at_raw")
        self.assertEqual(worker._symbol_review([row], point)["split_region"], "unknown")

    def test_symbol_review_contact_and_incomplete_geometry(self):
        point = (245, 930)
        mark = self.row("@")
        self.assertEqual(worker._symbol_review([mark], point),
                         dict(split_mark="standalone", split_region="body", split_slot="none",
                              split_isolation="separate", split_extra="none"))
        for others, expected in (([self.row("!", x=120)], "adjacent"), ([self.row("!", y=920)], "separate"),
                                 ([dict(text="!")], "unknown"), ([self.row("電話")], "contact")):
            self.assertEqual(worker._symbol_review([mark, *others], point)["split_isolation"], expected)
        contact = worker._symbol_review([self.row("x"), mark, self.row("y")], point)
        self.assertEqual(contact["split_isolation"], "contact")
        multiple = worker._symbol_review([mark, self.row("@"), self.row("復活")], point)
        self.assertEqual((multiple["split_mark"], multiple["split_extra"]), ("multiple", "prompt"))

    def test_opposite_retry_only_and_screen_risks(self):
        image = np.ones((1200, 540, 3), np.uint8)
        for key in ("_blocked", "rectangles", "seen", "reward_panel"):
            self.enterContext(patch.object(worker, key, return_value=False))
        board = self.enterContext(patch.object(worker, "Reader")).return_value
        board.read.return_value = None
        board.detail = {"marker": .1}
        hud = self.enterContext(patch.object(worker, "SkillReader")).return_value.battle_indicators
        hud.return_value = {"cpu_seats": 0, "sp_label": .1}
        rows = self.enterContext(patch.object(worker, "recognize"))
        rows.return_value = [dict(text="再戦", x=340, w=100), dict(text="次へ", x=100, w=100)]
        self.assertTrue(worker.safe_split_result(image, (250, 925)))
        _assert_masked(self, rows.call_args.args[0], image)
        self.assertTrue(image.all())
        self.assertFalse(worker.safe_split_result(image, (750, 925)))
        self.assertEqual(worker._screen_rejection(image, None), "no_split_match")
        self.assertEqual(worker._split_rejection(image, (750, 925)), "retry_side")
        rows.return_value = [dict(text="次へ", x=340, w=100)]
        self.assertEqual(worker._split_rejection(image, (250, 925)), "next_side")
        rows.return_value = [dict(text="次へ再戦", x=100, w=340)]
        self.assertEqual(worker._split_rejection(image, (250, 925)), "side_cross")
        rows.return_value = [dict(text=t) for t in ("1!", "@", "!")]
        self.assertEqual(worker._split_rejection(image, (250, 925)), "symbol")
        rows.return_value = [dict(text="1@")]
        self.assertEqual(worker._split_rejection(image, (250, 925)), "symbol_joined")
        self.assertFalse(rows.call_args.kwargs)
        rows.reset_mock()
        diagnostic = {}
        self.assertEqual(worker._split_rejection(image, (250, 925), diagnostic=diagnostic), "symbol_joined")
        rows.assert_called_once()
        self.assertEqual(rows.call_args.kwargs, dict(mark_words=True, calendar_bounds=True))
        self.assertEqual(diagnostic["split_mark"], "uncertain")
        diagnostic.clear()
        with patch.object(worker, "_symbol_review", side_effect=ValueError):
            self.assertEqual(worker._split_rejection(image, (250, 925), diagnostic=diagnostic), "symbol_joined")
        self.assertFalse(diagnostic)
        rows.return_value = [dict(text="購入@")]
        self.assertEqual(worker._split_rejection(image, (250, 925), diagnostic=diagnostic), "charge")
        self.assertFalse(diagnostic)
        for text in ("パスワード", "購入", "復活", "キャンセル", "OK", "再戦"):
            rows.return_value = [dict(text=text, x=100, w=100)]
            self.assertFalse(worker.safe_split_result(image, (250, 925)))
        rows.return_value = [dict(text="次へ", x=100, w=100)]
        board.detail = {"marker": .58}
        self.assertEqual(worker._split_rejection(image, (250, 925)), "marker")
        self.assertFalse(worker.safe_split_result(image, (250, 925)))
        board.detail = {"marker": .1}
        hud.return_value["cpu_seats"] = 1
        self.assertFalse(worker.safe_split_result(image, (250, 925)))
