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

    def read(self, word="DUNGEON CLEAR", *, second=None, other=None, last=None, first_risk=None):
        region = self.angled if word == "GAME OVER" else self.flat
        second = second or word
        words = (word, word, other, None, second, last or second, None, None)
        self.line.side_effect = [(text, .98) if text else None for text in words]
        return paired_caption(self.a, region, self.b, region.copy(), first_risk=first_risk)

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
