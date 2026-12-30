from unittest import TestCase
from unittest.mock import patch

import numpy as np

from drapo.registration import Unrecognized
from .diagnostic_image import image_safety
from .vmos_panels import caption_bands, paired_caption


class PairedCaptionTests(TestCase):
    def setUp(self):
        self.a = np.zeros((1200, 540, 3), np.uint8)
        self.b = self.a.copy()
        self.flat, self.angled = caption_bands(self.a[:, :, 0])
        self.line = self.enterContext(patch("drapo.linux_ocr.single_line"))
        self.full = self.enterContext(patch("portal.diagnostic_image.recognize", return_value=[dict(text="CPU")]))
        self.hud = self.enterContext(patch("portal.vmos_panels._strong_caption_hud", return_value=True))

    def read(self, word="DUNGEON CLEAR", *, second=None, other=None, last=None, first_risk=None, rejection=None):
        region = self.angled if word == "GAME OVER" else self.flat
        second = second or word
        words = (word, word, other, None, second, last or second, None, None)
        self.line.side_effect = [(text, .98) if text else None for text in words]
        return paired_caption(self.a, region, self.b, region.copy(), first_risk=first_risk, rejection=rejection)

    def test_block_source_uses_both_pages_without_changing_the_original_veto(self):
        for left, right, block in (
            (("チャット", "123456"), ("＠",), "masked"),
            (("フレンド",), (), "masked"),
            (("CPU@",), ("チャット",), "other"),
            (("チャット", "不明"), ("@",), "other"),
            (("12345678",), ("@",), "other"),
            (("123", "456"), ("@",), "other"),
            (("CP", "@", "U"), (), "other"),
            (("購入",), ("不明", "チャット"), "hard"),
            (("ログイン",), ("GAME OVER", "購入"), "conflict"),
            (("チャット",), ("未クリア", "購入"), "conflict"),
        ):
            for first, second in ((left, right), (right, left)):
                with self.subTest(first=first, second=second):
                    self.full.reset_mock()
                    self.full.side_effect = [[dict(text=t) for t in ("CPU", *page)] for page in (first, second)]
                    risk, rejection = {}, {}
                    image_safety(self.a, caption=True, pair_risk=risk)
                    self.assertTrue(all(type(v) is bool for v in risk.values()))
                    self.assertEqual(self.read(first_risk=risk, rejection=rejection), "blocked")
                    self.assertEqual(rejection, dict(block=block))
                    self.assertEqual(self.full.call_count, 2)
                    self.assertIs(self.full.call_args.args[0], self.b)

    def test_boxed_ocr_only_refines_blocked_diagnostics_without_exposing_content(self):
        def row(text, **box):
            return dict(text=text, x=0, y=1040, w=80, h=16) | box

        hud = row("CPU", y=240)
        number = row("ABC123456")
        long_number = row("12345678", x=460, y=1104)
        symbol = row("CPU＠", x=190)
        joined = [row("123"), row("456", x=90)]
        cases = [
            ("missing", [hud], Unrecognized("unavailable")),
            ("missing", [hud, number], Unrecognized("unavailable")),
            ("numbers", [hud, number], [hud]),
            ("symbol", [hud, symbol], [hud]),
            ("joined", [hud, *joined], [hud, *joined]),
            ("mixed", [hud, number], [hud, symbol]),
            ("mixed", [hud, symbol, *joined], [hud, symbol, *joined]),
            ("resource_numbers", [hud, number], [hud, long_number]),
            ("resource_symbol", [hud, symbol], [hud, symbol]),
            ("resource_mixed", [hud, number, symbol], [hud, symbol, long_number]),
            ("mixed", [hud, number, symbol], [hud, symbol, dict(long_number, y=1105)]),
            ("other", [hud, number], [hud, dict(text="12345678")]),
            ("other", [hud, number], [hud, long_number, row("チャット")]),
            ("masked", [hud, row("チャット"), row("123456")], [hud, row("@")]),
            ("hard", [hud, number], [hud, number, row("購入")]),
            ("conflict", [hud, number], [hud, number, row("GAME OVER")]),
        ]
        for change in (dict(x=-1), dict(x=461), dict(y=1039), dict(y=1105), dict(w=0), dict(h=True)):
            cases.append(("numbers", [hud, number], [hud, long_number | change]))
        for block, left, right in cases:
            for first, second in ((left, right), (right, left)):
                with self.subTest(block=block, first=first):
                    self.full.reset_mock()
                    self.full.side_effect = [first, second]
                    risk, rejection = {}, {}
                    image_safety(self.a, caption=True, pair_risk=risk)
                    self.assertLessEqual(risk.keys(), {"dungeon", "quest", "loss", "blocked", "hard", "masked",
                                                       "other", "missing", "numbers", "symbol", "joined", "resource"})
                    self.assertTrue(all(type(v) is bool for v in risk.values()))
                    self.assertEqual(self.read(first_risk=risk, rejection=rejection), "blocked")
                    self.assertEqual(rejection, {"block": block})
                    self.assertEqual(self.full.call_count, 2)

    def test_protected_contacts_fields_and_actions_outrank_an_isolated_label(self):
        for labels in (("name", "@", "example.org"), ("パス", "チャット", "ワード"), ("ユーザーID",),
                       ("入力",), ("電話",), ("090-1234-5678",), ("購入",), ("別の端末",), ("再試行",)):
            with self.subTest(labels=labels):
                self.full.side_effect = [[dict(text="CPU"), dict(text="@")], [dict(text=t) for t in labels]]
                rejection = {}
                self.assertEqual(self.read(rejection=rejection), "blocked")
                self.assertEqual(rejection, dict(block="hard"))
        self.full.reset_mock()
        self.full.side_effect = [[dict(text="CPU"), dict(text="チャット")]]
        self.b[300:330, 90:450] = 255
        self.assertEqual(self.read(rejection=rejection), "blocked")
        self.assertEqual(rejection, dict(block="hard"))
        self.full.assert_called_once_with(self.a)

    def test_optional_second_read_failure_preserves_block_and_cannot_prove_masking(self):
        for failure in (Unrecognized("unavailable"), OSError(), ValueError()):
            self.full.side_effect = [[dict(text="CPU"), dict(text="@")], failure]
            rejection = {}
            self.assertEqual(self.read(rejection=rejection), "blocked")
            self.assertEqual(rejection, dict(block="other"))
        self.full.reset_mock()
        self.full.side_effect = [[dict(text="GAME OVER")]]
        self.assertEqual(self.read(rejection=rejection), "conflict")
        self.assertEqual(rejection, {})
        self.full.assert_called_once_with(self.a)
        self.full.reset_mock()
        self.assertEqual(self.read(last="fragment", rejection=rejection), "words")
        self.full.assert_not_called()

    def test_opposite_page_can_explain_a_block_but_not_reverse_a_defeat_veto(self):
        rejection = {}
        self.full.side_effect = [[dict(text="復活")], [dict(text="QUEST CLEAR")]]
        self.assertEqual(self.read("GAME OVER", rejection=rejection), "blocked")
        self.assertEqual(rejection, dict(block="conflict"))
        self.full.reset_mock()
        self.full.side_effect = [[dict(text="QUEST CLEAR")]]
        self.assertEqual(self.read("GAME OVER", rejection=rejection), "conflict")
        self.assertEqual(rejection, {})
        self.full.assert_called_once_with(self.a)

    def test_both_frames_need_independent_strict_reads_strong_hud_and_full_page(self):
        for word, status in (("DUNGEON CLEAR", "clear"), ("QUEST CLEAR!", "clear"), ("GAME OVER", "defeat")):
            with self.subTest(word=word):
                self.full.return_value = [dict(text=t) for t in ("CPU", word, "123456")]
                self.assertEqual(self.read(word), status)
                self.assertEqual(self.line.call_count, 8)
                self.assertTrue(all(c.kwargs == {"strict": True} for c in self.line.call_args_list))
                self.assertEqual(self.hud.call_count, 2)
                self.assertEqual(self.full.call_count, 2)
                rejection = {}
                image_safety(self.a, caption=True, rejection=rejection)
                self.assertEqual(rejection["local_reason"], "private")
                for mock in (self.hud, self.line, self.full):
                    mock.reset_mock()

    def test_full_page_veto_in_either_frame_even_after_game_over(self):
        for prompt in ("復活", "コンティニュー", "CONTINUE", "もう一回", "再試行", "次へ", "ＯＫ", "GAME OVER?", "購入", "ログイン",
                       "入力", "電話", "アカウント", "ID:", "name@example.org", "他の端末", "ABC123456"):
            with self.subTest(prompt=prompt):
                clean = [dict(text="CPU"), dict(text="GAME OVER")]
                unsafe = [*clean, dict(text=prompt), dict(text="123456")]
                for pages in ((clean, unsafe), (unsafe, clean)):
                    self.full.side_effect = pages
                    self.assertEqual(self.read("GAME OVER"), "blocked")

    def test_number_has_to_be_a_separate_short_label(self):
        for parts in (("12345678",), ("090", "1234", "5678"), ("090-1234-5678",), ("ABC123", "456")):
            with self.subTest(parts=parts):
                self.full.return_value = [dict(text=t) for t in ("CPU", *parts)]
                self.assertEqual(self.read(), "blocked")

    def test_unreadable_page_or_field_blocks_and_no_extra_ocr_on_a_field(self):
        self.full.side_effect = Unrecognized("unavailable")
        self.assertEqual(self.read(), "blocked")
        self.full.reset_mock()
        self.a[300:330, 90:450] = 255
        self.assertEqual(self.read(), "blocked")
        self.full.assert_not_called()

    def test_conflicts_unknown_words_and_directions(self):
        self.assertEqual(self.read(second="QUEST CLEAR"), "conflict")
        self.assertEqual(self.read(last="GAME OVER"), "conflict")
        self.assertEqual(self.read(last="fragment"), "words")
        self.assertEqual(self.read(second="fragment"), "unknown")
        self.assertEqual(self.read(other="GAME OVER"), "direction")
        self.assertEqual(self.read(other="QUEST CLEAR"), "direction")
        self.full.return_value = [dict(text="CPU GAME OVER")]
        self.assertEqual(self.read(), "conflict")
        for word in ("QUEST CLEAR", "CLEAR", "WIN"):
            self.full.return_value = [dict(text="CPU " + word)]
            self.assertEqual(self.read("GAME OVER"), "conflict")
        for word in ("NOT CLEAR", "未クリア"):
            self.full.return_value = [dict(text="CPU " + word)]
            self.assertEqual(self.read(), "conflict")

    def test_prior_hard_veto_is_used_only_after_both_bands_and_hud(self):
        risk = {}
        self.full.return_value = [dict(text="CPU 購入")]
        image_safety(self.a, caption=True, pair_risk=risk)
        self.full.reset_mock()
        self.full.return_value = [dict(text="CPU")]
        self.assertEqual(self.read(first_risk=risk, last="fragment"), "words")
        self.hud.side_effect = (True, False, True, True)
        self.assertEqual(self.read(first_risk=risk), "hud")
        self.assertEqual(self.read(first_risk=risk), "blocked")
        self.full.assert_not_called()

    def test_reuse_valid_risk_without_text_and_prior_opposing_signals(self):
        risk = {}
        image_safety(self.a, caption=True, pair_risk=risk)
        self.assertTrue(all(type(value) is bool for value in risk.values()))
        self.assertEqual(self.read(first_risk=risk), "clear")
        self.assertEqual(self.full.call_count, 2)
        self.assertEqual(self.read(first_risk=dict(risk, blocked=True)), "blocked")
        self.assertEqual(self.read(first_risk=dict(risk, saw_defeat=True)), "conflict")
        self.assertEqual(self.read("GAME OVER", first_risk=dict(risk, saw_clear=True)), "conflict")
        self.assertEqual(self.full.call_count, 2)

    def test_same_frame_mixed_source_and_missing_hud_never_qualify(self):
        self.assertEqual(paired_caption(self.a, self.flat, self.a, self.flat), "unknown")
        self.hud.side_effect = (True, False)
        self.assertEqual(self.read(), "hud")
        self.flat[3, 2] = 1
        self.assertEqual(self.read(), "direction")
