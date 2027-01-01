from unittest import TestCase
from unittest.mock import Mock, patch

import numpy as np

from scripts import login_frame as login


def token(text, x=240, y=785, confidence=.9):
    return dict(text=text, x=x, y=y, w=50, h=20, confidence=confidence)


class LoginFrameTests(TestCase):
    def setUp(self):
        self.image = np.zeros((1600, 720, 3), np.uint8)
        self.refs = {name: [False]*len(boxes) for name, boxes in login.BOXES.items()}
        self.enterContext(patch.object(login, "patterns", return_value=self.refs))
        self.enterContext(patch.object(login, "same", side_effect=lambda _, ref: ref))
        self.seen = self.enterContext(patch.object(login, "seen", return_value=False))
        self.info_layout = self.enterContext(patch.object(login, "info_layout", return_value=False))
        self.fields = self.enterContext(patch.object(login, "rectangles", return_value=[]))

    def inspect(self, full=(), reward=(), ticket=(), notice=()):
        read = Mock(side_effect=[full, reward, ticket, notice])
        flags = login.inspect_login(self.image, read)
        self.assertEqual(set(flags), login.LOGIN_FLAGS)
        self.assertTrue(all(type(value) is bool for value in flags.values()))
        self.assertFalse(flags["ocr_error"])
        shapes = [call.args[0].shape[:2] for call in read.call_args_list]
        self.assertEqual(shapes, [(1200, 540), (249, 705), (249, 693), (123, 126)])
        return {key for key, value in flags.items() if value}

    def test_full_and_crops_identify_only_fixed_categories(self):
        full = [token("ログイン ９日目"), token("ボーナスをプレゼント"), token("イベント開催"),
                token("お知らせ"), token("チケット"), token("Ｏ Ｋ"), token("opaque")]
        flags = self.inspect(full, [token("受け取る")], [token("確認")], [token("閉じる")])
        self.assertEqual(flags, {"login_bonus", "day", "gift", "event", "notice", "ticket", "ok",
                                 "button_unique", "popup", "reward_crop_receive", "reward_crop_gift",
                                 "reward_crop_button_unique", "ticket_crop_confirm", "ticket_crop_button_unique",
                                 "notice_crop_close", "notice_crop_button_unique"})

    def test_unique_multiple_moved_and_unclear_buttons(self):
        flags = self.inspect([token("ＴＡＰ！ SCREEN！", 350, 720)])
        self.assertTrue({"tap", "button_unique"} <= flags)
        self.assertNotIn("button_shifted", flags)
        flags = self.inspect([token("次へ", 10, 400)])
        self.assertTrue({"next", "button_unique", "button_shifted"} <= flags)
        flags = self.inspect([token("OK"), token("確認", confidence=.1)])
        self.assertTrue({"button_multiple", "ok"} <= flags)
        self.assertFalse({"button_unique", "confirm"} & flags)
        self.assertNotIn("button_unique", self.inspect([token("NOOK")]))

    def test_risk_is_independent_of_confidence_or_region(self):
        for i, prefix in enumerate(("", "reward_crop_", "ticket_crop_", "notice_crop_")):
            rows = [[] for _ in range(4)]
            rows[i] = [token("購入", confidence=.1)]
            flags = self.inspect(*rows)
            self.assertTrue({"risk", "risk_spend", prefix+"risk"} <= flags)
        self.assertIn("risk_choice", self.inspect([token("キャンセル")]))
        self.assertIn("risk_session", self.inspect([token("別の端末")]))
        self.assertIn("risk_at_mark", self.inspect([token("＠", y=40)]))

    def test_known_and_partial_templates_match_worker_blockers(self):
        self.refs["home"] = [True]*3
        self.refs["reward"][1] = True
        flags = self.inspect()
        self.assertTrue({"template_home", "home", "template_reward_1", "unreadable"} <= flags)
        self.assertFalse({"template_reward", "blocked"} & flags)
        for name in ("bonus", "ticket", "notice", "reward", "reminder", "milestone"):
            with patch.dict(self.refs, {name: [True]*len(login.BOXES[name])}):
                flags = self.inspect()
                self.assertTrue({"template_"+name, "popup", "blocked"} <= flags)
                self.assertNotIn("home", flags)
        self.fields.return_value = [True]
        self.seen.side_effect = lambda im, name: name == "depart"
        self.assertTrue({"fields", "other_screen", "blocked"} <= self.inspect())

    def test_ticket_anchors_block_home_even_when_the_ticket_and_count_change(self):
        self.refs["home"] = [True]*3
        for item, count in ((False, False), (False, True), (True, False), (True, True)):
            self.refs["ticket"] = [True, True, item, count, True]
            flags = self.inspect()
            self.assertTrue({"template_home", "popup", "blocked"} <= flags)
            self.assertNotIn("home", flags)
            self.assertEqual("template_ticket" in flags, item and count)
        for missing in (0, 1, 4):
            self.refs["ticket"] = [i != missing for i in range(5)]
            flags = self.inspect()
            self.assertIn("home", flags)
            self.assertFalse({"template_ticket", "popup", "blocked"} & flags)

    def test_reward_ack_blocks_home_without_template_cells_or_text(self):
        self.refs["home"] = [True]*3
        self.seen.side_effect = lambda im, name: name == "reward_ack"
        flags = self.inspect()
        self.assertTrue({"template_reward_ack", "template_home", "popup", "blocked", "unreadable"} <= flags)
        self.assertFalse({"home", "other_screen", "template_reward"} & flags)
        self.assertFalse(any(key.startswith("template_reward_ack_") for key in login.LOGIN_FLAGS))
        self.assertNotIn("button_shifted", self.inspect([token("OK")]))
        self.seen.side_effect = None
        self.assertFalse({"template_reward_ack", "popup", "blocked"} & self.inspect())

    def test_login_info_or_only_its_panel_and_close_control_block_home(self):
        self.refs["home"] = [True]*3
        self.assertFalse(any(key.startswith("template_login_info_") for key in login.LOGIN_FLAGS))
        for match, layout in ((True, True), (True, False), (False, True), (False, False)):
            self.seen.side_effect = lambda im, name: name == "login_info" and match
            self.info_layout.return_value = layout
            flags = self.inspect()
            self.assertIn("template_home", flags)
            self.assertEqual("template_login_info" in flags, match)
            self.assertEqual("popup" in flags, match or layout)
            self.assertEqual("blocked" in flags, match or layout)
            self.assertEqual("home" in flags, not (match or layout))
        self.info_layout.return_value = True
        self.assertTrue({"risk", "risk_spend", "blocked"} <= self.inspect([token("購入")]))

    def test_login_info_checks_accept_only_whitelisted_booleans_and_keep_older_receipts(self):
        from scripts.dorapo_harness import job

        checks = dict(info_layout=True, info_content=False, info_control=True, info_outside=True)
        current = dict(action="sync", resume_login=True, login_probe="login_info", login_checks=checks)
        self.assertEqual(job(current), current)
        old = dict(current, login_probe="reward_ack", login_checks=dict(gift_notice=True))
        self.assertEqual(job(old), old)
        for invalid in (dict(checks, info_layout=1), dict(checks, info_text="private")):
            self.assertNotIn("login_checks", job(dict(current, login_checks=invalid)))

    def test_invalid_frame_and_reader_failure_disclose_no_text(self):
        read = Mock(side_effect=RuntimeError("private"))
        for image in (None, self.image[:, :0], self.image[:500], self.image[:, :, 0], self.image):
            flags = login.inspect_login(image, read)
            self.assertEqual(set(flags), login.LOGIN_FLAGS)
            self.assertTrue(all(type(value) is bool for value in flags.values()))
            self.assertTrue(flags["ocr_error"])
        read.assert_called_once()
