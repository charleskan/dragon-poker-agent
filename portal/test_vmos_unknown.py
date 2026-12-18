from unittest.mock import Mock, patch

from django.test import SimpleTestCase
import numpy as np

from drapo.device import Frame, PACKAGE
from drapo.jev import Box, Decision
from drapo.registration import Unrecognized
from drapo.vision_agent import RecoveryDecision, VisionError
from .menu_session import Observation
from .vmos_unknown import consult, ground_recovery, has_category, learned_recovery, recover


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
        self.close = RecoveryDecision("notice", .97, .99, Box(.4, .6, .6, .64, .98), expected="event_list")
        self.agent.return_value = self.close

    @staticmethod
    def label(text, y=720):
        return dict(text=text, x=224, y=y, w=90, h=48, confidence=.99)

    def ask(self, phase="event_list", option="observe"):
        return recover(self.frames, goal="Inspect the list", options={option: ("activity list", None)},
                       last_action="special", hint="", phase=phase, screen_log=self.log, timeout=10.)

    def test_recovery_reports_only_evidence_sent_and_permitted_actions(self):
        self.assertEqual(self.ask(), self.close)
        frames, actions = self.agent.call_args.args
        self.assertEqual(frames, tuple(self.frames))
        self.assertEqual(actions, {"notice", "home", "back", "category", "scroll"})
        self.assertEqual(self.log.counts, {"vision": 1})
        entry = self.log.decision.call_args.kwargs
        self.assertEqual((entry["action"], entry["outcome"]), ("notice", "proposed"))
        self.assertEqual((entry["frame_ids"], entry["frame_ages_ms"]), ([4, 7], [1000, 0]))
        self.assertEqual((entry["duplicates"], entry["span_ms"]), (2, 2000))
        self.ask("home", "special")
        self.assertEqual(self.agent.call_args.args[1], {"notice"})

    def test_no_second_home_tap_and_no_shortcut_when_navigation_is_disabled(self):
        self.ask("return_home", "home")
        self.assertEqual(self.agent.call_args.args[1], {"notice"})
        with patch.dict("os.environ", DRAPO_MENU_NAVIGATION="off"):
            self.ask()
        self.assertEqual(self.agent.call_args.args[1], {"notice", "home", "back"})

    def test_recovery_cannot_cross_task_or_public_frame_boundary(self):
        for phase in ("login", "transfer", "download", "battle", "confirm", "results"):
            self.assertEqual(self.ask(phase).choice, "stop")
        self.assertEqual(self.ask("menu", "depart").choice, "stop")
        self.image[65, 80] = 255
        self.assertEqual(self.ask().choice, "stop")
        self.agent.assert_not_called()

    def test_mismatched_goal_low_confidence_late_or_timeout_withhold_operations(self):
        for action, confidence, reason in (("depart", .99, "invalid"), ("entrance", .99, "invalid"),
                                           ("notice", .89, "low_confidence")):
            self.agent.return_value = RecoveryDecision(action, confidence, 1, self.close.box, expected="event_list")
            self.assertEqual(self.ask().choice, "unknown")
            self.assertEqual(self.log.decision.call_args.kwargs["reason"], reason)
        self.agent.return_value = self.close
        with patch("portal.vmos_unknown.monotonic", side_effect=[5., 16., 16.]):
            self.assertEqual(self.ask().choice, "unknown")
        self.assertEqual(self.log.decision.call_args.kwargs["reason"], "late")
        self.agent.side_effect = VisionError("timeout", called=True)
        self.assertEqual(self.ask().choice, "unknown")
        self.assertEqual(self.log.decision.call_args.kwargs["reason"], "model_timeout")

    def test_grounding_requires_matching_unique_local_label_on_both_frames(self):
        for action, label in (("home", "ホーム"), ("back", "戻る"), ("category", "期間限定イベント"),
                              ("entrance", "ダンジョンへ"), ("notice", "閉じる")):
            with self.subTest(action=action):
                decision = RecoveryDecision(action, 1, 1, self.close.box, expected="menu")
                rows = [self.label(label)]
                if action == "notice":
                    rows.append(self.label("お知らせ", 200))
                self.local.return_value = rows
                self.assertTrue(ground_recovery(decision, self.image, self.image.copy()))
                for wrong in ([self.label(label, 620)], rows + [self.label(label, 721)],
                              rows + [self.label("OK")], rows + [self.label("コンティニュー")]):
                    self.local.side_effect = [rows, wrong]
                    self.assertFalse(ground_recovery(decision, self.image, self.image.copy()))
                self.local.side_effect = None

    def test_scroll_needs_independent_evidence_of_a_list_inside_the_viewport(self):
        scroll = RecoveryDecision("scroll", 1, 1, Box(.22, .2, .88, .8, 1), expected="event_list")
        self.local.return_value = [self.label("ダンジョンA", 350), self.label("ダンジョンB", 520)]
        self.assertTrue(ground_recovery(scroll, self.image, self.image.copy()))
        self.local.return_value = [self.label("ダンジョンA", 350), self.label("ダンジョンB", 210)]
        self.assertFalse(ground_recovery(scroll, self.image, self.image.copy()))

    def test_intermediate_category_requires_one_visible_unobstructed_entry(self):
        category = self.label("イベント一覧")
        self.assertTrue(has_category([category]))
        for text in ("お知らせ", "閉じる", "購入", "OK", "イベント"):
            self.assertFalse(has_category([category, self.label(text)]))
        self.local.return_value = [category]
        decision = RecoveryDecision("category", 1, 1, self.close.box, expected="event_list")
        with patch("portal.vmos_unknown.seen", side_effect=lambda image, cue: cue == "home"):
            self.assertFalse(ground_recovery(decision, self.image, self.image.copy()))

    def test_reuse_requires_task_permission_and_uses_the_observed_destination(self):
        self.local.return_value = [self.label("期間限定イベント")]
        step = self.frames, "category", "event_list"
        self.assertIsNone(learned_recovery(*step, phase="menu", options={"stage": None}))
        self.assertIsNone(learned_recovery(self.frames, "category", "unknown", phase="event_list"))
        direct = learned_recovery(self.frames, "category", "difficulty", phase="event_list")
        self.assertEqual(direct.expected, "difficulty")
        learned = learned_recovery(*step, phase="event_list")
        self.assertEqual(learned.expected, "event_list")
        self.assertTrue(ground_recovery(learned, self.image, self.image.copy()))
        self.local.return_value.append(self.label("コラボ"))
        self.assertIsNone(learned_recovery(*step, phase="event_list"))
        self.agent.assert_not_called()

    def test_verified_notice_relocates_and_requires_a_fresh_matching_control(self):
        self.local.return_value = [self.label("お知らせ", 200), self.label("閉じる", 550)]
        proposal = learned_recovery(self.frames, "notice", "event_list")
        self.assertEqual(proposal.box.top, 550/1200)
        self.assertTrue(ground_recovery(proposal, self.image, self.image.copy()))
        changed = self.image.copy()
        changed[550:598, 224:314] = 42
        self.assertFalse(ground_recovery(proposal, self.image, changed))
        self.local.return_value = [self.label("閉じる"), self.label("期間限定 竜石を購入", 220)]
        self.assertIsNotNone(learned_recovery(self.frames, "notice", "event_list"))
        self.local.return_value = [self.label("お知らせ", 200), self.label("OK")]
        self.assertIsNone(learned_recovery(self.frames, "notice", "event_list"))
        self.agent.assert_not_called()

    def test_learned_actions_are_limited_by_the_task_and_current_control(self):
        for action, text in (("home", "ホーム"), ("back", "戻る"), ("entrance", "ダンジョンへ")):
            self.local.return_value = [self.label(text)]
            self.assertIsNone(learned_recovery(self.frames, action, "menu", phase="login"))
            proposal = learned_recovery(self.frames, action, "menu", phase="collab")
            self.assertEqual(proposal.choice, action)
            self.assertTrue(ground_recovery(proposal, self.image, self.image.copy()))
            self.local.return_value = [self.label("OK")]
            self.assertIsNone(learned_recovery(self.frames, action, "menu", phase="collab"))
        self.agent.assert_not_called()
