from unittest import TestCase
from unittest.mock import patch

import numpy as np

from drapo.linux_ocr import lines
from drapo.registration import recognize


def word(n, text, x=24, w=32, confidence=95, line=1):
    return f"5\t1\t3\t2\t{line}\t{n}\t{x}\t2088\t{w}\t32\t{confidence}\t{text}"


def marked(*words):
    return lines("\n".join(("header", *words)), 1080, 2400, mark_words=True)


class WordEvidenceTests(TestCase):
    @patch.dict("os.environ", DRAPO_OCR="tesseract")
    @patch("drapo.linux_ocr.subprocess.run")
    def test_literal_ok_requires_one_complete_raw_ascii_word(self, run):
        image = np.zeros((1200, 540, 3), np.uint8)
        for words in ((word(1, "OK"),), (word(1, "ＯＫ"),), (word(1, "O K"),), (word(1, " OK "),),
                      (word(1, "O"), word(2, "K", 60)), (word(1, "OK"), word(2, "", 60)),
                      (word(1, "OK", w=1),), (word(2, "OK"),)):
            with self.subTest(words=words):
                run.return_value.stdout = "\n".join(("header", *words)).encode()
                row, = recognize(image, mark_words=True)
                self.assertEqual(row["text"], "OK")
                if words == (word(1, "OK"),):
                    self.assertIs(row["_literal_ok"], True)
                else:
                    self.assertNotIn("_literal_ok", row)
        self.assertNotIn("_literal_ok", marked(word(1, "ok"))[0])
        self.assertNotIn("_literal_ok", lines("header\n"+word(1, "OK"), 1080, 2400)[0])

    def test_marking_adds_only_coordinates_for_the_original_words(self):
        for symbol in ("@", "＠"):
            words = word(1, symbol), word(2, "12345678", 60, 192)
            plain, = lines("\n".join(("header", *words)), 1080, 2400)
            self.assertEqual(plain, dict(x=12, y=1044, w=114, h=16, confidence=.95, text=symbol+"12345678"))
            self.assertEqual(marked(*words), [dict(plain, single_word=False, words_complete=True,
                                                    _word_boxes=((12, 1044, 16, 16), (30, 1044, 96, 16)),
                                                    coin_mark_box=(12, 1044, 16, 16))])

    def test_overlapping_words_keep_diagnostic_geometry_without_resource_proof(self):
        row, = marked(word(1, "連"), word(2, "続", 54))
        self.assertEqual(row["_word_boxes"], ((12, 1044, 16, 16), (27, 1044, 16, 16)))
        self.assertIs(row["words_complete"], False)
        self.assertNotIn("coin_mark_box", row)
        for x in (24, 22):
            self.assertNotIn("_word_boxes", marked(word(1, "連"), word(2, "続", x))[0])

    def test_individually_normalized_words_must_reconstruct_the_line(self):
        row, = marked(word(1, "ｶ"), word(2, "ﾞ", 60))
        self.assertIs(row["words_complete"], True)
        self.assertNotIn("_word_boxes", row)
        tsv = "\n".join(("header", word(1, "12"), word(2, "34", 60)))
        row, = lines(tsv, 1080, 2400, preserve_number_boundaries=True, mark_words=True)
        self.assertEqual(row["text"], "12 34")
        self.assertNotIn("_word_boxes", row)

    def test_omitted_or_malformed_words_invalidate_only_their_line(self):
        for bad in (word(3, ""), word(3, "   "), word(3, "x", w=0), word(3, "x", x=1070),
                    word(3, "x", confidence=-1), "5\t1\t3\t2\t1\t3", word(3, "1 2"), word(3, "1\t2"),
                    word(3, "x", confidence=101), word(4, "x"), word(2, "x"), word("bad", "x")):
            with self.subTest(bad=bad):
                row, other = marked(word(1, "@"), word(2, "123", 60), bad, word(1, "CPU", line=2))
                self.assertIs(row["words_complete"], False)
                self.assertIs(row["single_word"], False)
                self.assertNotIn("_word_boxes", row)
                self.assertNotIn("coin_mark_box", row)
                self.assertIs(other["words_complete"], True)
                self.assertEqual(other["_word_boxes"], ((12, 1044, 16, 16),))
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
                      (word(1, "@"), word(2, "123", 54)),
                      (word(1, "@"), word(2, "123", 60), word(3, "123", 60))):
            with self.subTest(words=words):
                plain, = lines("\n".join(("header", *words)), 1080, 2400)
                row, = marked(*words)
                row.pop("_word_boxes", None)
                self.assertEqual(row, dict(plain, single_word=False, words_complete=False))
        touching, = marked(word(1, "1234", 60), word(2, "5678", 92))
        self.assertIs(touching["words_complete"], True)

    def test_a_truncated_group_or_collapsed_box_cannot_prove_completeness(self):
        for words in ((word(1, "@"), "5\t1\t3\t2"), (word(1, "@", w=1),)):
            row, = marked(*words)
            self.assertIs(row["single_word"], True)
            self.assertIs(row["words_complete"], False)
            self.assertNotIn("_word_boxes", row)
            self.assertNotIn("coin_mark_box", row)

    def test_malformed_coordinates_still_fail_recognition(self):
        for mark in (False, True):
            with self.assertRaises(ValueError):
                lines("header\n"+word(1, "@", x="bad"), 1080, 2400, mark_words=mark)

    @patch.dict("os.environ", DRAPO_COMPONENT="", DRAPO_OCR="")
    @patch("drapo.stamina.subprocess.run")
    def test_non_tsv_reader_cannot_supply_word_metadata(self, run):
        run.return_value.stdout = (b'[{"text":"OK","single_word":true,"words_complete":true,"_literal_ok":true,'
                                   b'"coin_mark_box":[1,2,3,4],"_word_boxes":[[1,2,3,4]]}]')
        screen = np.zeros((16, 16, 3), np.uint8)
        self.assertEqual(recognize(screen, mark_words=True), [dict(text="OK")])
        self.assertTrue({"_word_boxes", "_literal_ok"}.isdisjoint(recognize(screen)[0]))
