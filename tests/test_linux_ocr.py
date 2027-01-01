from unittest import TestCase
from unittest.mock import patch

import numpy as np

from drapo.linux_ocr import BUTTON_RIM, PANEL_LAYOUT, lines, literal_button
from drapo.registration import clean, recognize


def word(n, text, x=24, w=32, confidence=95, line=1, *, y=2088, h=32):
    return f"5\t1\t3\t2\t{line}\t{n}\t{x}\t{y}\t{w}\t{h}\t{confidence}\t{text}"


def marked(*words):
    return lines("\n".join(("header", *words)), 1080, 2400, mark_words=True)


class WordEvidenceTests(TestCase):
    def test_calendar_native_bounds_require_opt_in_and_preserve_original_word_checks(self):
        for words, bounds, at in (
            ((word(1, "名"), word(2, "Ａ＠", 54, y=2080)), (24, 2080, 86, 2120), (54, 2080, 86, 2112)),
            ((word(1, "@"), word(2, "12345678", 151, 95)), (24, 2088, 246, 2120), (24, 2088, 56, 2120)),
        ):
            tsv = "\n".join(("header", *words))
            plain, = marked(*words)
            self.assertIs(plain["words_complete"], False)
            self.assertTrue({"_row_raw", "_at_raw", "_extent_raw"}.isdisjoint(plain))
            self.assertEqual(lines(tsv, 1080, 2400, calendar_bounds=True), lines(tsv, 1080, 2400))
            row, = lines(tsv, 1080, 2400, mark_words=True, calendar_bounds=True)
            self.assertEqual(row, dict(plain, _row_raw=(*bounds, 1080, 2400), _at_raw=(*at, 1080, 2400)))

    def test_calendar_native_bounds_reject_incomplete_or_unordered_tsv(self):
        for bad in (word(2, "", 60), word(2, " ", 60), word(2, "a b", 60), word(2, " a", 60),
                    word(2, "x", 60, confidence=-1), word(2, "x", 60, confidence=101),
                    word(2, "x", 60, confidence="nan"), word(2, "x", 60, confidence="1_2"),
                    word(2, "x", 60, w=0), word(2, "x", 1070), word(2, "x", 60, y=2390),
                    word(3, "x", 60), word(1, "x", 60), word("bad", "x", 60), "5\t1\t3\t2\t1"):
            with self.subTest(bad=bad):
                tsv = "\n".join(("header", word(1, "@"), bad, word(1, "OK", line=2)))
                row, other = lines(tsv, 1080, 2400, mark_words=True, calendar_bounds=True)
                self.assertTrue({"_row_raw", "_at_raw", "_extent_raw"}.isdisjoint(row))
                self.assertNotIn("_at_raw", other)
                self.assertEqual(other, dict(marked(word(1, "OK"))[0], _row_raw=(24, 2088, 56, 2120, 1080, 2400)))
        for words in ((word(1, "@"), word(2, "＠", 60)), (word(1, "@＠"),)):
            tsv = "\n".join(("header", *words))
            row, = lines(tsv, 1080, 2400, mark_words=True, calendar_bounds=True)
            self.assertIn("_row_raw", row)
            self.assertNotIn("_at_raw", row)

    def test_calendar_extent_covers_every_word_when_only_horizontal_order_fails(self):
        for second, limits in ((word(2, "x", 20, 60), (20, 80)), (word(2, "x", 24), (24, 56)),
                               (word(2, "x", 24, 48), (24, 72)), (word(2, "x", 26, 30), (24, 56)),
                               (word(2, "x", 27, 4), (24, 56)), (word(2, "x", 5, 10), (5, 56))):
            with self.subTest(second=second):
                words = word(1, "@"), second
                tsv = "\n".join(("header", *words))
                plain, = marked(*words)
                self.assertTrue({"_row_raw", "_at_raw", "_extent_raw"}.isdisjoint(plain))
                row, = lines(tsv, 1080, 2400, mark_words=True, calendar_bounds=True)
                self.assertEqual(row, dict(plain, _extent_raw=(limits[0], 2088, limits[1], 2120, 1080, 2400)))

    def test_calendar_extent_cannot_hide_a_near_word_or_incomplete_line(self):
        words = (word(1, "a", 900, y=2000), word(2, "b", 28, y=94), word(3, "c", 700, y=2100))
        tsv = "\n".join(("header", *words))
        row, = lines(tsv, 1080, 2400, mark_words=True, calendar_bounds=True)
        self.assertEqual(row, dict(marked(*words)[0], _extent_raw=(28, 94, 932, 2132, 1080, 2400)))
        for bad in (word(4, ""), word(4, "a b"), word(4, "x", confidence=101), word(5, "x"),
                    word(4, "x", w=0), word(4, "x", 1079), word(1, "", line=2)):
            with self.subTest(bad=bad):
                rows = lines(tsv+"\n"+bad, 1080, 2400, mark_words=True, calendar_bounds=True)
                self.assertEqual(rows, marked(*words, bad))

    def test_entire_filtered_line_invalidates_all_calendar_bounds(self):
        for dropped in (word(1, "", line=2), word(1, "a", line=2, confidence=-1),
                        word(1, "a", line=2, x=1070), "5\t1\t3\t2\t2"):
            with self.subTest(dropped=dropped):
                words = word(1, "@"), dropped, word(1, "OK", line=3)
                tsv = "\n".join(("header", *words))
                rows = lines(tsv, 1080, 2400, mark_words=True, calendar_bounds=True)
                self.assertEqual(rows, marked(*words))
                self.assertEqual(len(rows), 2)
                self.assertTrue(rows[0]["words_complete"] and rows[1]["_literal_button"])
                for row in rows:
                    self.assertTrue({"_row_raw", "_at_raw", "_extent_raw"}.isdisjoint(row))

    @patch.dict("os.environ", DRAPO_OCR="tesseract")
    @patch("drapo.linux_ocr.subprocess.run")
    def test_calendar_native_bounds_use_the_actual_resized_crop(self, run):
        screen = np.zeros((40, 108, 3), np.uint8)
        run.return_value.stdout = ("header\n"+word(1, "＠", 11, 12, y=8, h=40)).encode()
        row, = recognize(screen, mark_words=True, calendar_bounds=True)
        self.assertEqual(row["_at_raw"], (11, 8, 23, 48, 216, 80))
        self.assertEqual(row["_row_raw"], row["_at_raw"])
        self.assertTrue({"_row_raw", "_at_raw", "_extent_raw"}.isdisjoint(recognize(screen, mark_words=True)[0]))

    def test_non_ok_words_have_outward_rounded_boxes_only_with_complete_evidence(self):
        row, = marked(word(1, "ＯＫ"), word(2, "Ｘ", 61, y=2091))
        self.assertEqual(row["_other_letter_boxes"], ((30, 1045, 17, 17),))
        self.assertNotIn("_other_letter_boxes", marked(word(1, "OK"), word(3, "X", 60))[0])
        self.assertNotIn("_other_letter_boxes", marked(word(1, "[OK]"))[0])

    def test_digit_top_requires_complete_words_and_rounds_down(self):
        rim = word(1, "─")
        digit = word(2, "３", 60, y=2101)
        self.assertEqual(marked(rim, digit)[0]["_digit_top"], 1050)
        self.assertEqual(marked(word(1, "0", h=17), word(2, "─", 60))[0]["_digit_end"], 1053)
        self.assertEqual(marked(rim, digit, word(3, "②", 100, y=2098))[0]["_digit_top"], 1049)
        for invalid in (word(2, "一", 60), word(2, "1", 60), word(3, "3", 60, y=2101)):
            self.assertNotIn("_digit_top", marked(rim, invalid)[0])
        partial, = marked(word(1, "0", h=17), word(3, "─", 60))
        self.assertFalse(partial["words_complete"])
        self.assertEqual(partial["_digit_end"], 1053)

    def test_literal_button_requires_one_complete_raw_word(self):
        for text, affix in (("OK", None), ("[OK]", (True, False, False)), ("【OK】", (True, False, False)),
                            ("─━「OK」·•", (True, True, False)), ("|OK_", (True, True, False)),
                            ("OK。", (True, False, False))):
            with self.subTest(text=text):
                plain, = lines("header\n"+word(1, text), 1080, 2400)
                self.assertTrue({"_literal_button", "_button_affix"}.isdisjoint(plain))
                expected = dict(plain, single_word=True, words_complete=True, _literal_button=True)
                if affix:
                    expected["_button_affix"] = affix
                self.assertEqual(marked(word(1, text)), [expected])
        for words in ((word(1, "O"), word(2, "K", 60)), (word(1, "OK"), word(2, "", 60)),
                      (word(1, "OK", w=1),), (word(2, "OK"),), (word(1, "OK", confidence=101),)):
            with self.subTest(words=words):
                self.assertNotIn("_literal_button", marked(*words)[0])

    def test_button_rim_survives_normalization_and_only_wraps_contiguous_ok(self):
        extra = "〔〕〖〗│┃═║‐–—、・"
        self.assertEqual(set(BUTTON_RIM) - set(PANEL_LAYOUT), set(extra))
        for mark in extra:
            with self.subTest(mark=mark):
                text = f"【{mark}OK{mark}】"
                row, = marked(word(1, text))
                self.assertIs(row["_literal_button"], True)
                self.assertEqual(clean(row["text"]).strip(BUTTON_RIM), "OK")
                self.assertNotEqual(clean(row["text"]).strip(PANEL_LAYOUT), "OK")
                self.assertNotIn("_literal_button", marked(word(1, f"O{mark}K"))[0])
        for mark in "¥￥$€£/\\／?!？！→←↑↓▶◀×✕✓+@#*○〇0ⅠIＯKー一":
            with self.subTest(mark=mark):
                self.assertNotIn("_literal_button", marked(word(1, f"│OK{mark}│"))[0])
        self.assertNotIn("_literal_button", marked(word(1, "│O"), word(2, "K│", 60))[0])

    def test_literal_button_checks_each_original_mark_and_its_expansion(self):
        for text in ("（OK）", "“OK”", "«OK»", "〘OK〙", "‑‒﹘OK﹣－", "․‥OK…"):
            with self.subTest(text=text):
                self.assertTrue(literal_button(text))
                self.assertTrue(literal_button(clean(text)))
                self.assertIs(marked(word(1, text))[0]["_literal_button"], True)
        for text in ("：OK", "OK※", "OK⁇", "⁉OK", "【OK！】", "OK／", "⁄OK", "OK∕", "OK￥",
                     "OK→", "OK…確認", "OK取消", "BUYOK", "ＯＫ", "OK", "O…K", "OK…OK"):
            with self.subTest(text=text):
                self.assertFalse(literal_button(text))
                self.assertNotIn("_literal_button", marked(word(1, text))[0])

    def test_raw_affix_categories_do_not_authorize_the_button(self):
        for text, flags in (("OK?", (True, False, False)), ("¥OK", (False, True, False)),
                            ("OK0", (False, False, True)), (" OK ", (False, False, True)),
                            ("【OK→X】", (True, True, True))):
            with self.subTest(text=text):
                row, = marked(word(1, text))
                self.assertEqual(row["_button_affix"], flags)
                self.assertNotIn("_literal_button", row)
        for words in ((word(1, "【ＯＫ】"),), (word(1, "OK-OK"),), (word(1, "?OK", w=1),),
                      (word(1, "OK"), word(2, "?", 60)), (word(1, "?OK"), word(2, "", 60))):
            self.assertNotIn("_button_affix", marked(*words)[0])

    @patch.dict("os.environ", DRAPO_OCR="tesseract")
    @patch("drapo.linux_ocr.subprocess.run")
    def test_normalization_cannot_create_a_literal_button(self, run):
        screen = np.zeros((1200, 540, 3), np.uint8)
        for text in ("[OK]", "ＯＫ", "OK", "O K", " OK ", "（OK）", "【ＯＫ】", "ok", "<OK>", "O-K", "O【K】"):
            with self.subTest(text=text):
                run.return_value.stdout = ("header\n"+word(1, text)).encode()
                row, = recognize(screen, mark_words=True)
                if text in ("[OK]", "（OK）"):
                    self.assertIs(row["_literal_button"], True)
                else:
                    self.assertNotIn("_literal_button", row)

    def test_marking_adds_only_the_original_first_symbol_box(self):
        for symbol in ("@", "＠"):
            words = word(1, symbol), word(2, "12345678", 60, 192)
            plain, = lines("\n".join(("header", *words)), 1080, 2400)
            self.assertEqual(plain, dict(x=12, y=1044, w=114, h=16, confidence=.95, text=symbol+"12345678"))
            self.assertEqual(marked(*words), [dict(plain, single_word=False, words_complete=True,
                                                    coin_mark_box=(12, 1044, 16, 16))])

    def test_omitted_or_malformed_words_invalidate_only_their_line(self):
        for bad in (word(3, ""), word(3, "   "), word(3, "x", w=0), word(3, "x", x=1070),
                    word(3, "x", confidence=-1), "5\t1\t3\t2\t1\t3", word(3, "1 2"), word(3, "1\t2"),
                    word(3, "x", confidence=101), word(4, "x"), word(2, "x"), word("bad", "x")):
            with self.subTest(bad=bad):
                row, other = marked(word(1, "@"), word(2, "123", 60), bad, word(1, "CPU", line=2))
                self.assertIs(row["words_complete"], False)
                self.assertIs(row["single_word"], False)
                self.assertNotIn("coin_mark_box", row)
                self.assertIs(other["words_complete"], True)
                self.assertIs(other["single_word"], True)

    def test_a_joined_repeated_or_late_mark_is_not_isolated(self):
        for words in ((word(1, "@123"),), (word(1, "123"), word(2, "@", 60)),
                      (word(1, "@"), word(2, "1＠", 60))):
            with self.subTest(words=words):
                row, = marked(*words)
                self.assertIs(row["words_complete"], True)
                self.assertIs(row["single_word"], len(words) == 1)
                self.assertNotIn("coin_mark_box", row)

    def test_word_boxes_must_be_ordered_and_disjoint_at_both_scales(self):
        for words in ((word(1, "1234", 60, 80), word(2, "1234", 60, 80)),
                      (word(1, "1234", 96), word(2, "5678", 60)),
                      (word(1, "1234", 60), word(2, "5678", 91)),
                      (word(1, "1234", 63, 31), word(2, "5678", 94)),
                      (word(1, "1234", 63, 31), word(2, "5678", 93)),
                      (word(1, "1234", 61, 1), word(2, "5678", 64)),
                      (word(1, "@"), word(2, "123", 54)),
                      (word(1, "@"), word(2, "123", 60), word(3, "123", 60))):
            with self.subTest(words=words):
                plain, = lines("\n".join(("header", *words)), 1080, 2400)
                self.assertEqual(marked(*words), [dict(plain, single_word=False, words_complete=False)])
        touching, = marked(word(1, "1234", 60), word(2, "5678", 92))
        self.assertIs(touching["words_complete"], True)

    def test_word_containment_preserves_accepted_rows_and_checks_rounding_overflow(self):
        for words in ((word(1, "1234", 61), word(2, "5678", 93, 33)),
                      (word(1, "1234", 60, 90), word(2, "5678", 151, 95)),
                      (word(1, "1234", 60, 90), word(2, "5678", 152, 94, y=2091, h=31))):
            with self.subTest(words=words):
                plain, = lines("\n".join(("header", *words)), 1080, 2400)
                expected = dict(plain, single_word=False, words_complete=True)
                if plain["y"] + plain["h"] > 1060:
                    expected["_digit_end"] = 1060
                self.assertEqual(marked(*words), [expected])

    def test_overflow_requires_all_four_native_edges_inside_the_published_row(self):
        for words in ((word(1, "1234", 60, 90), word(2, "5678", 151, 114)),
                      (word(1, "1234", 60, 90), word(2, "5678", 152, 94, y=2091, h=42)),
                      (word(1, "1234", 63, 90), word(2, "5678", 156, 94, y=2091, h=31)),
                      (word(1, "1234", 60, 90, y=2087), word(2, "5678", 151, 95)),
                      (word(1, "1234", 60, 90), word(2, "5678", 151, 95, y=2089))):
            with self.subTest(words=words):
                row, = marked(*words)
                self.assertIs(row["words_complete"], False)

    def test_marked_lines_keep_the_original_symbol_width_and_overlap_check(self):
        for symbol in ("@", "＠"):
            first = word(1, symbol, 23, 34)
            row, = marked(first, word(2, "12345678", 60, 192))
            self.assertEqual(row["coin_mark_box"], (12, 1044, 17, 16))
            touching, = marked(first, word(2, "12345678", 57, 192))
            self.assertIs(touching["words_complete"], False)
            self.assertNotIn("coin_mark_box", touching)
            overflow, = marked(word(1, symbol), word(2, "12345678", 151, 95))
            self.assertIs(overflow["words_complete"], False)
            self.assertNotIn("coin_mark_box", overflow)

    def test_a_truncated_group_or_collapsed_box_cannot_prove_completeness(self):
        for words in ((word(1, "@"), "5\t1\t3\t2"), (word(1, "@", w=1),)):
            row, = marked(*words)
            self.assertIs(row["single_word"], True)
            self.assertIs(row["words_complete"], False)
            self.assertNotIn("coin_mark_box", row)

    def test_malformed_coordinates_still_fail_recognition(self):
        for mark in (False, True):
            with self.assertRaises(ValueError):
                lines("header\n"+word(1, "@", x="bad"), 1080, 2400, mark_words=mark)

    @patch.dict("os.environ", DRAPO_COMPONENT="", DRAPO_OCR="")
    @patch("drapo.stamina.subprocess.run")
    def test_non_tsv_reader_cannot_supply_word_metadata(self, run):
        run.return_value.stdout = (b'[{"text":"OK","single_word":true,"words_complete":true,'
                                   b'"_literal_button":true,"_button_affix":[true,false,false],'
                                   b'"_row_raw":[1,2,3,4,5,6],"_at_raw":[1,2,3,4,5,6],"_extent_raw":[1,2,3,4,5,6],'
                                   b'"_other_letter_boxes":[[1,2,3,4]],"_digit_end":true,"_digit_top":true,"coin_mark_box":[1,2,3,4]}]')
        screen = np.zeros((16, 16, 3), np.uint8)
        self.assertEqual(recognize(screen, mark_words=True), [dict(text="OK")])
        self.assertEqual(recognize(screen, mark_words=True, calendar_bounds=True), [dict(text="OK")])
        self.assertTrue({"_row_raw", "_at_raw", "_extent_raw"}.isdisjoint(recognize(screen)[0]))
        self.assertTrue({"_literal_button", "_button_affix", "_digit_top", "_digit_end", "_other_letter_boxes"}.isdisjoint(recognize(screen)[0]))
