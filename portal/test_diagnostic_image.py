from unittest import TestCase
from unittest.mock import patch

import numpy as np

from drapo.registration import Unrecognized
from .diagnostic_image import image_safety, sensitive


class DiagnosticImageTests(TestCase):
    def setUp(self):
        self.image = np.zeros((1200, 540, 3), np.uint8)
        self.read = self.enterContext(patch("portal.diagnostic_image.recognize"))

    def assert_caption_blocked(self, reason):
        rejection = {}
        self.assertEqual(image_safety(self.image, caption=True, rejection=rejection), "blocked")
        self.assertEqual(rejection["reason"], reason)
        self.assertIs(rejection["local_safe"], False)
        self.assertTrue(rejection["local_reason"])

    def test_public_or_unknown_frames_remain_visible(self):
        for lines in ((), ("TOUCH START", "機種変更はこちらから"), ("ログイン", "ダウンロード"),
                      ("メニュー", "機種変更", "パスキー発行"), ("機種変更が完了しました",),
                      ("購入", "認証失敗", "別の端末", "エラー"), ("@abc", "123456789", "p@")):
            with self.subTest(lines=lines):
                self.read.return_value = [{"text": line} for line in lines]
                self.assertFalse(sensitive(self.image))

    def test_displayed_codes_and_passwords_are_withheld_without_a_form(self):
        for lines in (("パスキー：AB1234",), ("パスワード", "●●●●"), ("引き継ぎコード", "1234"),
                      ("ユーザー認証", "••••••"), ("ＰＡＳＳ", "ＷＯＲＤ"), ("Transfer Code",),
                      ("引繼碼",), ("密碼",)):
            with self.subTest(lines=lines):
                self.read.return_value = [{"text": line, "confidence": .01} for line in lines]
                self.assertTrue(sensitive(self.image))

    def test_fixed_transfer_fields_are_withheld_before_ocr(self):
        for y in (512, 579):
            self.image[y:y+30, 95:441] = 255
        self.assertTrue(sensitive(self.image))
        self.image[585:593, 102:180:8] = 0
        self.assertTrue(sensitive(self.image))
        self.assert_caption_blocked("fields")
        self.read.assert_not_called()

    def test_generic_overlay_needs_transfer_context_and_ocr_skips_input(self):
        self.image[444:480, 110:400] = 255
        self.image[452:468, 140:260] = 0
        original = self.image.copy()
        self.read.return_value = [{"text": "機種変更はこちら"}]
        self.assertFalse(sensitive(self.image))
        self.assertTrue(self.read.call_args.args[0][444:480, 110:400].all())
        self.assertTrue(np.array_equal(self.image, original))
        self.read.return_value = [{"text": "ユーザー認証"}]
        self.assertTrue(sensitive(self.image))

    def test_missing_local_reader_does_not_suppress_an_unrelated_error(self):
        self.read.side_effect = Unrecognized("unavailable")
        self.assertFalse(sensitive(self.image))
        self.assertTrue(sensitive(self.image, caption=True))

    def test_caption_requires_battle_context_and_no_private_input(self):
        for text in ("", "メニュー", "CPU チャット", "CPU 別の端末", "CPU パスキー", "CPU name@example.com"):
            self.read.return_value = [dict(text=text)]
            self.assertTrue(sensitive(self.image, caption=True))
        self.read.return_value = [dict(text="CPU")]
        self.assertFalse(sensitive(self.image, caption=True))
        self.image[444:478, 110:400] = 255
        self.assertTrue(sensitive(self.image, caption=True))

    def test_local_clear_keeps_social_labels_protected_and_uses_the_same_ocr_read(self):
        for label in ("", "チャット", "フレンド", "メッセージ", "CHAT"):
            with self.subTest(label=label):
                rows = [dict(text=t) for t in ("CPU", "DUNGEON CLEAR!", label) if t]
                self.read.reset_mock()
                self.read.return_value = rows
                rejection = {}
                self.assertEqual(image_safety(self.image, caption=True, rejection=rejection),
                                 "blocked" if label else "safe")
                self.read.assert_called_once_with(self.image)
                self.assertIs(rejection["local_safe"], True)
                self.assertIsNone(rejection["local_reason"])
                if label:
                    self.assertEqual(rejection["reason"], "sensitive")
                    self.assertTrue(sensitive(self.image, caption=True))

    def test_local_clear_rejects_conflicts_with_or_without_social_labels(self):
        for reason, prompts in (
            ("private", ("別の端末", "電話番号", "ユーザーID", "パスワード", "入力", "ログイン", "name@example.org")),
            ("transaction", ("購入", "竜石1個消費", "課金", "支払い", "コンティニュー", "ＢＵＹ")),
            ("defeat", ("全滅", "敗北", "GAME OVER")),
            ("prompt", ("復活", "再挑戦", "リトライ", "次へ", "送信", "ＯＫ", "メニュー")),
        ):
            for text in prompts:
                for label in ("", "チャット"):
                    with self.subTest(text=text, label=label):
                        self.read.return_value = [dict(text=t) for t in ("CPU", label, *text) if t]
                        rejection = {}
                        image_safety(self.image, caption=True, rejection=rejection)
                        self.assertIs(rejection["local_safe"], False)
                        self.assertEqual(rejection["local_reason"], reason)
        for text in ("チャット", "CPUチャット本文", "フレンド:abc CPU", "不明"):
            self.read.return_value = [dict(text=text)]
            rejection = {}
            image_safety(self.image, caption=True, rejection=rejection)
            self.assertIs(rejection["local_safe"], False)
            self.assertEqual(rejection["local_reason"], "unknown")
        self.read.return_value = [dict(text=t) for t in ("CPU", "パス", "機種変更はこちら", "ワード")]
        rejection = {}
        self.assertEqual(image_safety(self.image, caption=True, rejection=rejection), "blocked")
        self.assertEqual(rejection, dict(reason="sensitive", local_safe=False, local_reason="private", private_kind="other"))

    def test_private_kind_uses_only_the_current_ocr_and_never_changes_local_rejection(self):
        rejection = {}
        for lines, safety, kind in (
            (("CPU", "１２３４５６", "QUEST CLEAR!"), "safe", "digits"),
            (("現在TURN", "1234567"), "safe", "digits"),
            (("CPU!", "@", "!"), "blocked", "symbol"),
            (("CPU!", "@", "!123456"), "blocked", "other"),
            (("CPU", "123456", "SPスキル", "654321"), "safe", "other"),
            (("CPU", "09012345678"), "safe", "other"),
            (("CPU", "+81-90-123456"), "safe", "other"),
            (("CPU", "a@example.org"), "blocked", "other"),
            (("CPU", "チャット", "123456"), "blocked", "other"),
            (("CPU", "パスワード", "123456"), "blocked", "other"),
            (("CPU", "電話", "123456"), "safe", "other"),
            (("CPU", "未判読", "123456"), "safe", "other"),
            (("CPU", "復活", "123456"), "safe", "other"),
            (("CP", "123456", "U"), "hud_unreadable", "other"),
            (("123456",), "hud_unreadable", "other"),
        ):
            with self.subTest(kind=kind, safety=safety):
                self.read.reset_mock()
                self.read.return_value = [dict(text=t) for t in lines]
                self.assertEqual(image_safety(self.image, caption=True, rejection=rejection), safety)
                self.read.assert_called_once_with(self.image)
                self.assertIs(rejection["local_safe"], False)
                self.assertEqual(rejection["local_reason"], "private")
                self.assertEqual(rejection["private_kind"], kind)
                self.assertFalse(set(rejection) - {"reason", "local_safe", "local_reason", "private_kind"})
        for word in ("CPU12345", "CPU購入123456", "GAME OVER", ""):
            self.read.return_value = [dict(text=word)]
            image_safety(self.image, caption=True, rejection=rejection)
            self.assertNotIn("private_kind", rejection)

    def test_standalone_symbol_next_to_battle_text_is_still_sensitive(self):
        for lines, kind in (
            (("CPU", "@"), "symbol"),
            (("CPU", "＠", "現在TURN"), "symbol"),
            (("CPU", "@", "QUEST CLEAR!"), "symbol"),
            (("CPU@", "現在TURN"), "other"),
            (("CPU", "@", "example.org"), "other"),
            (("CPU", "user", "@", "example", ".", "org"), "other"),
            (("CPU", "@", "account"), "other"),
            (("CPU", "@", "player"), "other"),
            (("CPU", "@", "123456"), "other"),
            (("CPU", "@", "SPスキル", "@"), "other"),
            (("CPUパス", "@", "ワード"), "other"),
            (("CPU", "@", "復活"), "other"),
        ):
            with self.subTest(kind=kind):
                self.read.reset_mock()
                self.read.return_value = [dict(text=t) for t in lines]
                rejection = {}
                self.assertEqual(image_safety(self.image, caption=True, rejection=rejection), "blocked")
                self.assertEqual(rejection, dict(reason="sensitive", local_safe=False,
                                                 local_reason="private", private_kind=kind))
                self.read.assert_called_once_with(self.image)

    def test_isolated_symbol_is_still_blocked_and_never_overrides_other_protection(self):
        symbol = ("CPU!", "@", "!")
        for lines in (symbol, ("CPU", "@"), ("CPU!", "@", "b"), ("a@",), ("@b",), ("a", "@", "example.com"),
                      symbol + ("@",), symbol + ("チャット",), symbol + ("購入",), symbol + ("別の端末",),
                      ("パス", "@", "ワード")):
            with self.subTest(lines=lines):
                self.read.reset_mock()
                self.read.return_value = [dict(text=t) for t in lines]
                self.assert_caption_blocked("symbol_only" if lines == symbol else "sensitive")
                self.read.assert_called_once()

    def test_caption_missing_hud_never_overrides_protected_or_unreadable_content(self):
        for text in ("", "?!", "別の端末", "パスワード", "ログイン", "チャット", "test@example.com"):
            self.read.return_value = [dict(text=text)]
            self.assert_caption_blocked("unreadable" if text in ("", "?!") else "sensitive")
        self.read.return_value = [dict(text="GAME OVER")]
        rejection = {}
        self.assertEqual(image_safety(self.image, caption=True, rejection=rejection), "hud_unreadable")
        self.assertEqual(rejection, {"local_safe": False, "local_reason": "defeat"})
        self.assertTrue(sensitive(self.image, caption=True))
        self.read.side_effect = Unrecognized("timeout")
        self.assert_caption_blocked("unreadable")
