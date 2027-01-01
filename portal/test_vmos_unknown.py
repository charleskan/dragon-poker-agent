from unittest.mock import Mock, patch

from django.test import SimpleTestCase
import numpy as np

from drapo.device import Frame, PACKAGE
from drapo.jev import Decision
from drapo.registration import Unrecognized
from drapo.vision_agent import REFILL_GOAL, RecoveryDecision, VisionError
from .menu_session import MenuSession, Observation, _landmarks
from .vmos_unknown import consult, recover


class PassiveUnknown(SimpleTestCase):
    def setUp(self):
        self.phone, self.log, self.identity = Mock(), Mock(), Mock()
        self.phone.cmd.return_value = b"mInputShown=false"
        self.identity.owns.return_value = True
        self.image = np.full((1200, 540, 3), 180, dtype=np.uint8)
        self.image[500:600, 100:440] = 20
        self.frame = Frame(self.image, PACKAGE, 1080, 2400, 1)
        self.local = self.enterContext(patch("portal.vmos_unknown.recognize", return_value=[]))
        self.rects = self.enterContext(patch("portal.vmos_unknown.rectangles", return_value=[]))
        self.agent = self.enterContext(patch("drapo.vision_agent.decide"))

    def ask(self):
        answer = consult(self.phone, self.frame, self.identity, self.log, phase="sync")
        self.phone.act.assert_not_called()
        return answer

    def test_unknown_keeps_predecision_frame_and_never_sends_name(self):
        def model(safe, actions, *, phase):
            self.assertEqual(phase, "sync")
            self.assertEqual(actions, set())
            self.log.unknown.assert_called_once()
            saved = self.log.unknown.call_args.kwargs["image"]
            self.assertIs(saved, self.image)
            self.assertTrue(saved[:70, :136].all() and saved[-24:].all())
            self.assertFalse(np.shares_memory(saved, safe))
            self.assertFalse(safe[:70, :136].any())
            self.assertFalse(safe[-24:].any())
            self.assertEqual(safe[550, 200, 0], 20)
            return Decision("wait", .95, 0, None)
        self.agent.side_effect = model
        self.assertEqual(self.ask(), "wait")
        self.assertEqual(self.log.decision.call_args.kwargs["outcome"], "waiting")

    def test_ocr_noise_does_not_hide_game_frame_or_expose_identity_to_observer(self):
        self.local.side_effect = [[{"text": "p@", "confidence": .01}],
                                  [{"text": "@abc", "confidence": .01}]]
        with patch("portal.vmos_unknown.observe_menu", return_value="stable") as observer:
            self.assertEqual(consult(self.phone, self.frame, self.identity, self.log,
                                     previous=self.image.copy(), elapsed_ms=500), "wait")
        self.log.unknown.assert_called_once_with("menu", image=self.image)
        for image in observer.call_args.args:
            self.assertFalse(image[:71, :137].any() or image[-24:].any())
        self.agent.assert_not_called()
        self.phone.act.assert_not_called()

    def test_login_and_transfer_never_use_gameplay_advice(self):
        for phase in ("login", "transfer", "download"):
            self.assertEqual(consult(self.phone, self.frame, self.identity, self.log, phase), "stop")
            self.log.unknown.assert_called_with(phase, image=None)
        self.agent.assert_not_called()
        self.phone.act.assert_not_called()

    def test_title_on_a_gameplay_route_is_withheld_even_without_recognized_text(self):
        with patch("portal.vmos_unknown.seen", side_effect=lambda image, cue: cue == "title"):
            self.assertEqual(self.ask(), "stop")
        self.local.assert_not_called()
        self.log.unknown.assert_called_once_with("sync", image=None)
        self.agent.assert_not_called()

    def test_risk_or_failure_ends_without_acting(self):
        self.agent.side_effect = [Decision("stop", .99, 0, None), VisionError("timeout", called=True)]
        for reason in ("risk", "timeout"):
            self.assertEqual(self.ask(), "stop")
            self.assertEqual(self.log.decision.call_args.kwargs["reason"], reason)

    def test_protected_context_keeps_no_pixels(self):
        for text in ("パスワード", "player@example.org", "機種変更"):
            with self.subTest(text=text):
                self.local.return_value = [{"text": text, "confidence": .99}]
                self.assertEqual(self.ask(), "stop")
        self.local.return_value = []
        self.phone.cmd.return_value = b"mInputShown=true"
        self.assertEqual(self.ask(), "stop")
        self.phone.cmd.return_value = b"mInputShown=false"
        self.identity.owns.return_value = False
        self.assertEqual(self.ask(), "stop")
        self.assertTrue(all(c.kwargs["image"] is None for c in self.log.unknown.call_args_list))
        self.agent.assert_not_called()

    def test_public_words_do_not_force_a_wait_or_veto_the_model(self):
        self.local.return_value = [{"text": "Loading"}, {"text": "竜石を購入"}]
        self.agent.return_value = Decision("stop", .99, 0, None)
        self.assertEqual(self.ask(), "stop")
        self.agent.assert_called_once()
        self.phone.act.assert_not_called()

    def test_sensitive_history_withholds_both_images(self):
        self.local.side_effect = [[], [{"text": "パスワード"}]]
        with patch("portal.vmos_unknown.observe_menu") as observer:
            self.assertEqual(consult(self.phone, self.frame, self.identity, self.log, previous=self.image.copy(),
                                     elapsed_ms=500, last_action="dungeon"), "stop")
            observer.assert_not_called()
        self.log.unknown.assert_called_once_with("menu", image=None)
        self.agent.assert_not_called()

    def test_failed_local_read_never_sends_pixels(self):
        self.local.side_effect = Unrecognized("could not read")
        with patch("portal.vmos_unknown.observe_menu") as observer:
            self.assertEqual(self.ask(), "unknown")
            observer.assert_not_called()
        self.log.unknown.assert_called_once_with("sync")
        self.agent.assert_not_called()


class MenuRecovery(SimpleTestCase):
    def setUp(self):
        self.log = Mock(counts={})
        self.agent = self.enterContext(patch("drapo.vision_agent.recover"))
        self.local = self.enterContext(patch("portal.vmos_unknown.recognize"))
        self.image = np.zeros((1200, 540, 3), dtype=np.uint8)
        self.image[150:950:2, 100:500] = 175
        self.frames = [Observation(self.image, 4, 2., 1., 2), Observation(self.image.copy(), 7, 3., 3.)]
        self.close = RecoveryDecision("tap", None, None, None, points=(500, 620))
        self.agent.return_value = self.close

    @staticmethod
    def label(text, y=720):
        return dict(text=text, x=224, y=y, w=90, h=48, confidence=.99)

    def ask(self, phase="event_list"):
        return recover(self.frames, goal="Inspect the list",
                       last_action="special", hint="", phase=phase, screen_log=self.log, timeout=10.)

    def test_rejected_refill_tool_records_one_failed_call_with_its_actual_usage(self):
        from .screen_log import ScreenLog

        for cost, charge, unknown in ((.001, 1000, 0), (0., 0, 0), (None, 0, 1)):
            log = ScreenLog("test", "worker")
            self.agent.side_effect = VisionError("tool_args", called=True, usage=(412, cost))
            result = recover(self.frames[-1:], goal=REFILL_GOAL, phase="event_run", last_action=None,
                             hint="", screen_log=log, timeout=10.)
            self.assertEqual(result.choice, "rescan")
            self.assertEqual(log.counts, {"vision": 1})
            self.assertEqual(log._recent[-1]["outcome"], "failed")
            row = log.snapshot()["0"]
            self.assertEqual((row["calls"], row["navigation"], row["input_tokens"], row["micro_usd"], row["unpriced"]),
                             (1, 1, 412, charge, unknown))

    def test_recovery_reports_only_evidence_sent_and_permitted_actions(self):
        self.assertEqual(self.ask(), self.close)
        frames, = self.agent.call_args.args
        self.assertEqual(frames, tuple(self.frames))
        self.assertNotIn("options", self.agent.call_args.kwargs)
        self.assertEqual(self.log.counts, {"vision": 1})
        entry = self.log.decision.call_args.kwargs
        self.assertEqual((entry["action"], entry["outcome"]), ("tap", "proposed"))
        self.assertEqual((entry["frame_ids"], entry["frame_ages_ms"]), ([4, 7], [1000, 0]))
        self.assertEqual((entry["duplicates"], entry["span_ms"]), (2, 2000))
        self.assertEqual(self.ask("home"), self.close)

    def test_same_gesture_available_in_all_navigation_goals(self):
        for phase in ("login", "home", "menu", "sync", "event_list", "difficulty", "return_home"):
            self.assertEqual(self.ask(phase), self.close)
            self.assertEqual(self.agent.call_args.kwargs["phase"], phase)
            self.assertEqual(len(self.agent.call_args.args), 1)

    def test_results_uses_a_distinct_victory_report(self):
        from .screen_log import sanitize_decision

        self.agent.return_value = RecoveryDecision("victory", None, None, None)
        self.assertEqual(self.ask("results").choice, "victory")
        entry = sanitize_decision(self.log.decision.call_args.kwargs)
        self.assertEqual((entry["action"], entry["outcome"]), ("victory", "proposed"))
        self.assertEqual(self.ask("event_run").choice, "rescan")
        self.agent.return_value = RecoveryDecision("finish", None, None, None)
        self.assertEqual(self.ask("results").choice, "rescan")
        self.assertEqual(self.ask("event_run").choice, "finish")

    def test_no_agent_control_from_unmasked_frame(self):
        self.image[65, 80] = 255
        self.assertEqual(self.ask().choice, "stop")
        self.agent.assert_not_called()

    def test_mismatched_goal_late_or_timeout_withhold_operations(self):
        for action, confidence, reason in (("depart", .99, "invalid"), ("entrance", .99, "invalid")):
            self.agent.return_value = RecoveryDecision(action, confidence, 1, None)
            self.assertEqual(self.ask().choice, "rescan")
            self.assertEqual(self.log.decision.call_args.kwargs["reason"], reason)
        self.agent.return_value = self.close
        with patch("portal.vmos_unknown.monotonic", side_effect=[5., 16., 16.]):
            self.assertEqual(self.ask().choice, "unknown")
        self.assertEqual(self.log.decision.call_args.kwargs["reason"], "late")
        self.agent.side_effect = VisionError("timeout", called=True)
        self.assertEqual(self.ask().choice, "unknown")
        self.assertEqual(self.log.decision.call_args.kwargs["reason"], "model_timeout")

    def test_agent_abstention_is_recorded_without_claiming_a_risk(self):
        self.agent.return_value = RecoveryDecision("stop", None, None, None)
        self.assertEqual(self.ask("login").choice, "stop")
        self.assertEqual(self.log.decision.call_args.kwargs["reason"], "no_action")

    def session(self, rows=(), step=None):
        session = MenuSession(clock=lambda: 4.)
        memory = Mock()
        memory.recommend.return_value = (*step, (), None) if step else None
        session.read(self.image, goal="Explore", options={}, seq=1, at=1, memory=memory, rows=rows,
                     reader=Mock(return_value=Decision("unknown", 0, 0, None)))
        return session

    def test_new_button_does_not_need_a_matching_label_or_template(self):
        for rows in ([], [self.label("受け取る")], [self.label("未知のボタン")]):
            session = self.session(rows)
            action = session.ground(self.close, self.image.copy(), seq=2, at=4, rows=rows)
            self.assertEqual(action, dict(op="tap", x=270, y=744))
        changed = self.image.copy()
        changed[730:756, 245:295] = 40
        self.assertEqual(session.ground(self.close, changed, seq=2, at=4, rows=[]), action)

    def test_swipe_in_any_direction_without_ocr_list_or_keyword(self):
        swipe = RecoveryDecision("swipe", None, None, None, points=(250, 500, 750, 550))
        result = self.session().ground(swipe, self.image.copy(), seq=2, at=4, rows=[])
        self.assertEqual(result, dict(op="swipe", x=135, y=600, x2=405, y2=660, ms=375))

    def test_learned_tap_uses_new_unique_label_and_checks_fresh_position(self):
        row = self.label("未知のボタン", 550)
        key, = _landmarks([row])
        step = ("tap", "home", key)
        for rows in ([], [row, self.label(row["text"], 800)]):
            self.assertIsNone(self.session(rows, step).learned)
        session = self.session([row], step)
        tap = session.review()
        self.assertEqual(tap.gesture(), dict(op="tap", x=269, y=574))
        self.assertEqual(session.ground(tap, self.image, seq=2, at=4, rows=[]), tap.gesture())
        self.assertIsNone(session.ground(tap, self.image, seq=3, at=4, rows=[dict(row, y=900)]))
        self.agent.assert_not_called()

    def test_loop_in_learned_taps_hands_over_instead_of_replaying_again(self):
        row = self.label("扉")
        key, = _landmarks([row])
        session = self.session([row], ("tap", "home", key))
        agent = self.agent
        memory = session.memory
        reader = Mock()
        for seq, image in ((2, np.roll(self.image, 200, axis=0)), (3, self.image // 2 + 45)):
            session.acknowledge(session.review())
            session.read(image, goal="Explore", options={}, seq=seq, at=seq, memory=memory, rows=[row],
                         reader=reader)
        agent.assert_not_called()
        self.assertEqual(session.review(), self.close)
        agent.assert_called_once()
        reader.assert_not_called()
        memory.learn.assert_not_called()

    def test_wait_and_screenshot_keep_control_finish_hands_it_back(self):
        session = self.session()
        session.review_source = "model"
        reader = Mock(return_value=Decision("home", 1, 1, None))

        def observe(n):
            session.clock = lambda: float(n)
            return session.read(self.image, goal="Explore", options={}, seq=n, at=n, memory=None,
                                rows=[], reader=reader).choice

        session.accept(RecoveryDecision("wait", None, None, None, ms=2000))
        self.assertEqual(observe(5), "wait")
        self.assertEqual(observe(6), "unknown")
        session.accept(RecoveryDecision("screenshot", None, None, None))
        self.assertEqual(observe(7), "unknown")
        reader.assert_not_called()
        session.accept(RecoveryDecision("finish", None, None, None))
        self.assertEqual(observe(8), "home")
        reader.assert_called_once()
