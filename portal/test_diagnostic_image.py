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
        self.assertEqual(rejection, {"reason": reason})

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
        self.assertEqual(rejection, {})
        self.assertTrue(sensitive(self.image, caption=True))
        self.read.side_effect = Unrecognized("timeout")
        self.assert_caption_blocked("unreadable")
