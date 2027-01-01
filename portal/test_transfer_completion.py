from hashlib import sha256
import subprocess
from unittest import TestCase
from unittest.mock import Mock, patch

import cv2 as cv
import numpy as np

from drapo.linux_ocr import lines
from drapo.registration import Unrecognized, recognize
from scripts.vmos_android import V08
from .screen_log import ScreenLog
from .transfer_screen import OPERATOR_HEADING, TRANSFER_CHECKS, TRANSFER_PROBES, Field, Page, classify, completion_panels
from .vmos_transfer import Transfer, read_page


OK = ("OK", 270, 640)
PHRASE = "ユーザー情報の変更が完了致しました"
TOKEN = ("OK", 158, 19, 44, 22, 96)
CORE = ("OK", 8, 8, 39, 17, 96)
RECEIPT = {"job": "00000000-0000-4000-8000-000000000001", "at": 1800000000}


def tsv(*tokens):
    header = "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
    words = "".join(f"5\t1\t1\t1\t1\t{i}\t{x*3}\t{y*3}\t{w*3}\t{h*3}\t{conf}\t{text}\n"
                    for i, (text, x, y, w, h, conf) in enumerate(tokens, 1))
    return Mock(stdout=(header + words).encode())


def dialog(*lines, buttons=(OK,), keyboard=False):
    labels = [(line, 270, 330 + i * 35) for i, line in enumerate(lines)]
    return classify([*labels, *buttons], (), buttons, keyboard)


class TransferCompletion(TestCase):
    def setUp(self):
        self.keyboard = self.enterContext(patch("portal.vmos_transfer.keyboard", return_value=False))

    def test_only_the_transfer_reader_recognizes_the_title_control_and_rejects_addresses(self):
        title = ("機種変更はこちら", 410, 1100)
        rows = [dict(text=title[0], x=310, y=1090, w=200, h=20, confidence=.9)]
        image = Mock()
        self.assertEqual(classify([title], (), [title], False, image=image, rows=rows), Page("title", title[1:]))
        rows.append(dict(rows[0], text="a@example.org", confidence=.1))
        self.assertEqual(classify([title], (), [title], False, image=image, rows=rows).kind, "blocked")

    def test_affirmative_sentence_or_transfer_heading(self):
        for lines in (("機種変更完了",), ("機種変更", "完了"), ("ユーザー情報の変更が完了致しました。",),
                      ("引き継ぎが完了", "しました!"), ("引継ぎは完了いたしました。", "タイトルに戻ります。")):
            with self.subTest(lines=lines):
                self.assertEqual(dialog(*lines), Page("complete", OK[1:]))

    def test_incomplete_or_unrelated_dialog(self):
        for lines in (("完了",), ("ダウンロード完了",), ("機種変更が完了していません",),
                      ("機種変更が完了", "するまでお待ちください"), ("引き継ぎが完了", "しませんでした。"),
                      ("機種変更が完了しましたか?",), ("機種変更完了", "ではありません"),
                      ("引き継ぎが完了しました。", "認証失敗")):
            with self.subTest(lines=lines):
                self.assertNotEqual(dialog(*lines).kind, "complete")

    def test_completion_requires_one_unambiguous_ok(self):
        for buttons in ((), (("OK", 100, 200),), (OK, ("OK", 380, 640)), (("移行する", 270, 640),)):
            with self.subTest(buttons=buttons):
                self.assertNotEqual(dialog("機種変更完了", buttons=buttons).kind, "complete")
        self.assertNotEqual(dialog("機種変更完了", keyboard=True).kind, "complete")

    def completed_screen(self):
        image = np.zeros((1200, 540, 3), dtype=np.uint8)
        image[603:638, 218:315, 2] = 180
        rows = [dict(text=PHRASE + "。", x=120, y=510, w=300, h=22, confidence=.95),
                dict(text="利用規約", x=110, y=1078, w=85, h=16, confidence=.9)]
        self.reader = self.enterContext(patch("portal.vmos_transfer.recognize", return_value=rows))
        self.body = self.enterContext(patch("portal.transfer_screen.recognize", return_value=[]))
        self.band = self.enterContext(patch("portal.transfer_screen.subprocess.run",
                                            side_effect=lambda cmd, **kw: tsv(CORE if cmd[-2] == "8" else TOKEN)))
        line = self.enterContext(patch("portal.transfer_screen.line", return_value="OK"))
        return image, rows, line

    def test_submitted_reads_the_only_red_button_below_the_completion_sentence(self):
        image, rows, line = self.completed_screen()
        with patch("portal.vmos_transfer.transfer_title", return_value=True):
            self.assertEqual(read_page(image).kind, "title")
            page = read_page(image, submitted=True)
        self.assertEqual(page.completion, PHRASE)
        self.assertEqual(page.kind, "complete")
        self.assertTrue(265 <= page.target[0] <= 268 and page.target[1] == 620)
        self.assertEqual(line.call_args.args[0].shape, (30, 60))
        self.assertEqual(line.call_args.kwargs, {"scale": 6})
        image[603:638, 50:147, 2] = 180
        self.assertNotEqual(read_page(image, submitted=True).kind, "complete")
        line.assert_called_once()

    def test_completion_rejects_non_ok_fields_and_conflicting_labels(self):
        image, rows, line = self.completed_screen()
        for text in ("", "0K", "OK!", "YES"):
            line.return_value = text
            self.assertNotEqual(read_page(image, submitted=True).kind, "complete")
        line.return_value = "OK"
        for text in ("購入", "キャンセル", "最終確認", "認証失敗", "パスワード", "OK", "移行する", PHRASE + "。"):
            rows.append(dict(text=text, x=125, y=561, w=60, h=20, confidence=.95))
            with self.subTest(text=text):
                self.assertNotEqual(read_page(image, submitted=True).kind, "complete")
            rows.pop()
        image[512:542, 95:441] = 255
        with patch("portal.vmos_transfer.recognize") as reader:
            self.assertNotEqual(read_page(image, submitted=True).kind, "complete")
            reader.assert_not_called()

    def resume(self, receipt=None, *, route="button_text", panel=None, reference=None):
        visit = Mock()
        visit.runner.operator_receipt = receipt
        visit.rental.operator_probe = route if type(receipt) is dict else None
        visit.rental.operator_panel = panel
        visit.rental.operator_reference = reference
        visit.runner.tenant.pool = {"saved": True}
        visit.runner.current = {}
        visit.phone.screen_log = None
        visit.rental.lease = dict(transfer_sent=True, restored=True)
        visit.rental.update.side_effect = visit.rental.lease.update
        transfer = Transfer(visit)
        transfer.enter = Mock()
        return transfer

    def refused(self, image, reason, captures=1, *, following=None, **options):
        transfer = self.resume(**options)
        visit = transfer.visit
        images = [image, following] if following is not None else [image] * captures
        visit.capture.side_effect = [Mock(image=im) for im in images]
        with self.assertRaises(Unrecognized):
            transfer.resume_complete()
        self.assertIn(reason, TRANSFER_PROBES)
        current = visit.runner.current.copy()
        checks = current.pop("transfer_checks", [])
        self.assertEqual(current, {"transfer_probe": reason})
        self.assertIsInstance(checks, list)
        self.assertLessEqual(len(checks), min(2, len(images)))
        for row in checks:
            self.assertTrue(row and row.keys() <= TRANSFER_CHECKS | {"pair", "fresh"})
            self.assertTrue(all(type(value) is bool for value in row.values()))
        self.assertEqual(visit.capture.call_count, len(images))
        self.assertEqual(visit.rental.lease, dict(transfer_sent=True, restored=True))
        visit.tap.assert_not_called()
        visit.rental.receive.assert_not_called()
        return checks

    def test_probe_needs_both_local_reads_on_each_frame_and_a_stable_phrase(self):
        image, rows, line = self.completed_screen()
        weak = dict(text="K", x=260, y=614, w=9, h=12, confidence=.3)
        other = [dict(rows[0], text="機種変更完了。")]
        with patch("portal.vmos_transfer.recognize", side_effect=[rows + [weak], other]):
            first, second = self.refused(image, "pair_mismatch", captures=2)
            self.assertNotIn("pair", first)
            self.assertIs(second["pair"], False)
            self.assertNotIn("fresh", second)
        self.assertEqual(line.call_count, 4)
        with patch("portal.vmos_transfer.recognize", side_effect=[rows + [weak], rows + [dict(weak, text="購入")]]):
            earlier, = self.refused(image, "danger", captures=2)
            self.assertEqual(earlier, first)
        self.assertEqual(line.call_count, 6)
        rows.append(weak)
        line.reset_mock()
        self.assertEqual(read_page(image, submitted=True).kind, "blocked")
        line.assert_not_called()
        line.side_effect = ["OK", "OK", "OK", "0K"]
        first, second = self.refused(image, "crop_disagree", captures=2)
        self.assertTrue(first["crop1"] and first["crop2"] and second["crop1"])
        self.assertFalse(second["crop2"])
        self.assertNotIn("pair", second)
        line.side_effect = ["", "OK"]
        self.refused(image, "crop_disagree")
        line.side_effect = None
        line.return_value = "0K"
        self.refused(image, "crop_non_ok")

    def test_probe_rejects_danger_before_local_ocr_and_other_ambiguous_rows(self):
        image, rows, line = self.completed_screen()
        for word, reason in (("@", "isolated_at"), ("?", "isolated_question"), ("a@example.org", "danger"),
                             ("購入", "danger"), ("認証", "danger"), ("認証失敗", "denied"),
                             ("最終確認", "confirm"), ("ていません", "negative"),
                             ("0K", "row_digit"), ("四", "row_digit"), ("XY", "row_text"),
                             ("YES", "row_control"), ("NO", "row_control"), ("×", "row_control"),
                             ("X", "row_control"), ("次", "row_control"), ("Y", "row_control"),
                             ("閉じる", "row_control"), ("移行する", "row_control")):
            with self.subTest(word=word):
                rows.append(dict(text=word, x=260, y=614, w=9, h=12, confidence=.3))
                line.reset_mock()
                self.refused(image, reason)
                if reason != "row_text":
                    line.assert_not_called()
                rows.pop()
        for change in (dict(x=230), dict(y=601), dict(w=60), dict(h=30), dict(confidence=.5)):
            rows.append(dict(dict(text="O", x=260, y=614, w=9, h=12, confidence=.3), **change))
            self.refused(image, "row_strong" if "confidence" in change else "panel_missing")
            rows.pop()
        with patch("portal.vmos_transfer.recognize", return_value=rows + [
            dict(text=s, x=x, y=614, w=9, h=12, confidence=.3) for s, x in (("O", 250), ("K", 270))
        ]):
            self.refused(image, "panel_missing")
        for y in (590, 627):
            rows.append(dict(text="NO", x=252, y=y, w=26, h=24, confidence=.3))
            self.refused(image, "panel_missing")
            rows.pop()
        rows.append(dict(rows[0]))
        line.reset_mock()
        self.refused(image, "duplicate_completion")
        rows.pop()
        image[512:542, 95:441] = 255
        self.assertEqual(self.refused(image, "fields"), [])
        line.assert_not_called()

    def panel(self):
        image, rows, line = self.completed_screen()
        cv.rectangle(image, (81, 456), (458, 670), (255, 255, 255), 3)
        image[614:631, 250:269] = image[614:631, 272:289] = 255
        rows[:] = [dict(rows[0], text="ユーザー情報の"), dict(rows[0], text="変更が完了致しました。", y=540),
                   dict(text="abc", x=10, y=610, w=45, h=14, confidence=.25)]
        return image, rows, line

    def test_recheck_confines_weak_background_to_outside_a_stable_dialog(self):
        image, rows, line = self.panel()
        self.assertEqual(read_page(image, submitted=True).kind, "blocked")
        for dy, edge in ((0, None), (32, None), (0, "frame")):
            with self.subTest(dy=dy, edge=edge):
                frame = Mock(image=np.roll(image, dy, axis=0))
                if edge == "frame":
                    cv.rectangle(frame.image, (211, 601), (321, 639), (255, 255, 255), 3)
                transfer = self.resume()
                visit = transfer.visit
                visit.capture.side_effect = [Mock(image=frame.image.copy()), frame]
                shifted = [dict(r, y=r["y"] + dy) for r in rows]
                line.reset_mock()
                with patch("portal.vmos_transfer.recognize", return_value=shifted):
                    transfer.resume_complete()
                line.assert_not_called()
                visit.check_frame.assert_called_once_with(frame)
                visit.tap.assert_called_once_with(frame, (267, 620 + dy))
                visit.rental.receive.assert_not_called()
                self.assertNotIn("transfer_checks", visit.runner.current)

    def test_color_row_and_word_are_read_on_each_confirmed_panel(self):
        image, rows, line = self.panel()
        for text in ("OK", "(OK)", "【OK】", ".."):
            with self.subTest(text=text):
                rows[-1] = dict(text=text, x=247, y=612, w=46, h=21, confidence=.97)
                self.band.reset_mock()
                line.reset_mock()
                transfer = self.resume()
                frame = Mock(image=image)
                transfer.visit.capture.side_effect = [Mock(image=image.copy()), frame]
                transfer.resume_complete()
                self.assertEqual([c.args[0][-2] for c in self.band.call_args_list], ["7", "8", "7", "8"])
                line.assert_not_called()
                transfer.visit.tap.assert_called_once_with(frame, (267, 620))
                self.assertFalse(transfer.visit.runner.current)
        for args, kwargs in self.band.call_args_list[::2]:
            self.assertEqual(args[0][-5:], ["-l", "eng", "--psm", "7", "tsv"])
            src = cv.imdecode(np.frombuffer(kwargs["input"], np.uint8), cv.IMREAD_UNCHANGED)
            self.assertEqual(src.shape[0], (35 + 2 * (35 // 3)) * 3)
            self.assertGreater(src.shape[1], 300 * 3)
            self.assertEqual(src.shape[2], 3)
            self.assertTrue((src[:, :, 2] > src[:, :, 0]).any())

    def test_entire_row_rejects_extra_words_split_letters_and_unrelated_boxes(self):
        image, rows, line = self.panel()
        rows[-1] = dict(text="OK", x=247, y=612, w=46, h=21, confidence=.97)
        for tokens in ((), (("YES", *TOKEN[1:]),), (("O K", *TOKEN[1:]),),
                       (("O", 160, 20, 19, 19, 99), ("K", 182, 20, 17, 19, 99)),
                       (TOKEN, ("NO", 18, 20, 22, 19, 1)), (("OK", 18, 19, 44, 22, 98),),
                       (("OK", 160, 20, 21, 19, 98),), (("OK", 158, 30, 44, 1, 98),),
                       (("OK", 131, 19, 62, 22, 98),), (("OK", 116, 19, 112, 22, 98),),
                       (("OK", 158, 11, 44, 21, 98),), (("OK", 158, 19, 44, 31, 98),)):
            with self.subTest(tokens=tokens):
                self.band.side_effect = [tsv(*tokens), tsv(CORE)]
                self.refused(image, "band_conflict")
        self.band.side_effect = [tsv(TOKEN), tsv(CORE), tsv(TOKEN, ("x", 10, 10, 15, 15, 0)), tsv(CORE)]
        first, second = self.refused(image, "band_conflict", captures=2)
        self.assertTrue(first["band_single"] and first["band_ok"] and first["band_covers"])
        self.assertFalse(second["band_single"])
        self.assertNotIn("pair", second)
        self.band.side_effect = subprocess.TimeoutExpired("ocr", 1.8)
        self.refused(image, "ocr_timeout")
        line.assert_not_called()

    def test_wide_row_still_requires_two_matching_readings_on_the_same_glyphs(self):
        image, rows, line = self.panel()
        rows[-1] = dict(text="[]", x=247, y=612, w=46, h=21, confidence=.97)
        wide = tsv(("OK", 135, 15, 88, 27, 95))
        self.band.side_effect = [wide, tsv(CORE)] * 2
        transfer = self.resume()
        transfer.visit.capture.return_value = Mock(image=image)
        transfer.resume_complete()
        transfer.visit.tap.assert_called_once()
        for text in ("0K", "NO", "AK", "次", "ok"):
            with self.subTest(text=text):
                self.band.side_effect = [wide, tsv(CORE), tsv((text, 135, 15, 88, 27, 95)), tsv(CORE)]
                first, second = self.refused(image, "band_conflict", captures=2)
                self.assertTrue(first["band_ok"] and first["band_inside"] and first["band_covers"])
                self.assertFalse(second["band_ok"])
                self.assertNotIn("pair", second)
        self.band.side_effect = [wide, tsv(CORE), subprocess.TimeoutExpired("ocr", 1.8)]
        self.refused(image, "ocr_timeout", captures=2)
        self.band.side_effect = [wide, tsv(CORE), tsv(TOKEN), tsv(CORE)]
        _, second = self.refused(image, "panel_mismatch", captures=2)
        self.assertFalse(second["pair"])
        moved = image.copy()
        moved[614:631, 250:252] = (0, 0, 180)
        self.band.side_effect = [wide, tsv(CORE)] * 2
        first, second = self.refused(image, "panel_mismatch", following=moved)
        self.assertTrue(first["band_covers"] and second["band_covers"])
        self.assertFalse(second["pair"])
        line.assert_not_called()

    def test_only_bound_punctuation_can_explain_a_full_screen_reading(self):
        image, rows, line = self.panel()
        center = dict(text="[]", x=247, y=612, w=46, h=21, confidence=.97)
        rows[-1] = center
        for text in ("$", "→", "×", "!", "取消", "0K", "GO", "YES", "AK", "次", "変更", "?", "@"):
            with self.subTest(text=text):
                reason = {"?": "isolated_question", "@": "isolated_at"}.get(text, "button_text")
                with patch("portal.vmos_transfer.recognize", side_effect=[rows, rows[:-1] + [dict(center, text=text)]]):
                    checks = self.refused(image, reason, captures=2)
                self.assertTrue(checks[0]["band_ok"])
                self.assertNotIn("pair", checks[-1])
        for change in (dict(w=18), dict(x=208, w=89)):
            with self.subTest(change=change):
                rows[-1] = dict(center, **change)
                check, = self.refused(image, "button_text")
                self.assertFalse(check["frame_button"] and check["frame_covers"])
        line.assert_not_called()

    def framed_label(self, word):
        image, rows, line = self.panel()
        cv.rectangle(image, (211, 600), (321, 640), (255, 255, 255), 3)
        right = int(np.flatnonzero(image[620, :400, 0])[-1]) + 1
        rows[-1] = dict(text=word, x=222, y=614, w=right-222, h=17, confidence=.97)
        return image, rows, line

    def test_single_letter_requires_pixels_of_the_same_closed_rim_and_two_exact_reads(self):
        image, rows, line = self.framed_label("[K]")
        label = rows[-1]
        for word in ("O", "K", "[k]", "[K]", "OK", "[]"):
            with self.subTest(word=word):
                rows[-1] = dict(label, text=word)
                self.band.reset_mock()
                transfer = self.resume()
                frame = Mock(image=image)
                transfer.visit.capture.side_effect = [Mock(image=image.copy()), frame]
                transfer.resume_complete()
                transfer.visit.tap.assert_called_once_with(frame, (267, 620))
                self.assertEqual([c.args[0][-2] for c in self.band.call_args_list], ["7", "8", "7", "8"])
                self.assertFalse(transfer.visit.runner.current)
        for end in (307, 318):
            with self.subTest(end=end):
                rows[-1] = dict(label, w=end-222)
                check, = self.refused(image, "button_text")
                self.assertTrue(check["frame_button"] and check["frame_covers"])
                self.assertFalse(check["frame_rim"])
        rows[-1] = label
        with patch("portal.vmos_transfer.recognize", return_value=rows + [dict(label, text="A", x=125, w=18)]):
            check, = self.refused(image, "panel_text")
            self.assertFalse(check["frame_single"])
        for text in ("A", "[A]", "Ⅰ", "0", "AK", "XY", "X", "NO", "B.U.Y", "SEND", "QUIT", "→", "$", "0K", "次"):
            with self.subTest(text=text):
                other = rows[:-1] + [dict(label, text=text)]
                with patch("portal.vmos_transfer.recognize", side_effect=[rows, other]):
                    first, second = self.refused(image, "button_text", captures=2)
                self.assertTrue(first["frame_rim"] and first["band_ok"] and first["words"] and first["frame_print"])
                self.assertTrue(second["frame_rim"])
                self.assertTrue(second["frame_opposed"])
                if text == "AK":
                    self.assertTrue(second["frame_pair"])
                    self.assertTrue(second["frame_other_letter"] and second["button_ok"])
                if text == "Ⅰ":
                    self.assertFalse(second["frame_ascii"])
                if text == "B.U.Y":
                    self.assertTrue(second["frame_control"])
                self.assertNotIn("pair", second)
        for raw in ("Ⅰ", "０", "①"):
            with self.subTest(raw=raw), patch("portal.vmos_transfer.recognize", recognize):
                with patch("drapo.registration.text_lines", return_value=rows[:-1] + [dict(label, text=raw)]):
                    check, = self.refused(image, "button_text")
                self.assertTrue(check["frame_ascii"] and check["frame_rim"] and check["frame_opposed"])
        self.band.side_effect = [tsv(TOKEN), tsv(CORE), tsv(("0K", *TOKEN[1:])), tsv(CORE)]
        _, second = self.refused(image, "band_conflict", captures=2)
        self.assertFalse(second["band_ok"])
        self.assertTrue(second["button_ok"])
        line.assert_not_called()

    def test_weak_decorated_fragment_needs_two_matching_rim_proofs(self):
        image, rows, line = self.framed_label("[A]")
        label = rows[-1]
        reads = [tsv(TOKEN), tsv(CORE)]
        for confidence, word in ((0, "OK"), (.499, "[K]")):
            with self.subTest(confidence=confidence):
                rows[-1] = dict(label, confidence=confidence)
                other = rows[:-1] + [dict(label, text=word)]
                self.band.reset_mock()
                self.band.side_effect = reads * 2
                transfer = self.resume()
                frame = Mock(image=image)
                transfer.visit.capture.side_effect = [Mock(image=image.copy()), frame]
                with patch("portal.vmos_transfer.recognize", side_effect=[rows, other]):
                    transfer.resume_complete()
                self.assertEqual([c.args[0][-2] for c in self.band.call_args_list], ["7", "8", "7", "8"])
                transfer.visit.tap.assert_called_once_with(frame, (267, 620))
        rows[-1] = dict(label, confidence=.25)
        with patch("portal.vmos_transfer.recognize", return_value=rows[:-1] + [dict(rows[-1], w=79)]):
            self.band.side_effect = reads
            check, = self.refused(image, "button_text")
            self.assertFalse(check["frame_rim"])
            self.assertTrue(check["button_ok"])
        for change in (dict(confidence=.5), dict(confidence=-1), dict(text="A"), dict(text="[AK]"),
                       dict(text="[X]"), dict(text="[Y]"), dict(text="[N]"), dict(text="[A$]"),
                       dict(text="[A1]"), dict(text="[A→]")):
            with self.subTest(change=change):
                other = rows[:-1] + [dict(rows[-1], **change)]
                self.band.side_effect = reads * 2
                with patch("portal.vmos_transfer.recognize", side_effect=[rows, other]):
                    first, second = self.refused(image, "button_text", captures=2)
                self.assertTrue(first["frame_rim"] and first["button_ok"] and first["band_ok"])
                self.assertTrue(second["frame_opposed"])
        self.band.side_effect = reads + [tsv(TOKEN), tsv(("0K", *CORE[1:]))]
        self.refused(image, "button_read", captures=2)
        line.assert_not_called()

    def test_layout_through_the_rim_needs_independent_row_and_core_reads(self):
        image, rows, line = self.framed_label("[O.K]")
        for text in ("[O.K]", "O─K"):
            with self.subTest(text=text):
                rows[-1]["text"] = text
                self.band.reset_mock()
                self.band.side_effect = [tsv(TOKEN), tsv(CORE)] * 2
                transfer = self.resume()
                frame = Mock(image=image)
                transfer.visit.capture.side_effect = [Mock(image=image.copy()), frame]
                transfer.resume_complete()
                self.assertEqual([c.args[0][-2] for c in self.band.call_args_list], ["7", "8", "7", "8"])
                call = self.band.call_args_list[1]
                self.assertEqual(call.args[0][-5:], ["-l", "eng", "--psm", "8", "tsv"])
                src = cv.imdecode(np.frombuffer(call.kwargs["input"], np.uint8), cv.IMREAD_UNCHANGED)
                expected = cv.resize(image[606:637, 242:297], None, fx=3, fy=3, interpolation=cv.INTER_CUBIC)
                self.assertTrue(np.array_equal(src, expected))
                transfer.visit.check_frame.assert_called_once_with(frame)
                transfer.visit.tap.assert_called_once_with(frame, (267, 620))
                self.assertFalse(transfer.visit.runner.current)
        self.band.side_effect = [tsv(TOKEN), tsv(CORE)] * 2
        self.assert_stale_refused(image)
        line.assert_not_called()

    def test_rim_core_disagreement_never_acknowledges_a_matching_row(self):
        image, rows, line = self.framed_label("[O.K]")
        with patch("portal.vmos_transfer.recognize", return_value=rows[:-1] + [dict(rows[-1], w=79)]):
            check, = self.refused(image, "button_text")
            self.assertFalse(check["frame_rim"])
            self.assertTrue(check["frame_covers"])
            self.assertTrue(check["button_ok"])
        self.band.side_effect = [tsv(("0K", *TOKEN[1:])), tsv(CORE)]
        check, = self.refused(image, "band_conflict")
        self.assertFalse(check["band_ok"])
        self.assertTrue(check["button_ok"])
        for tokens in ((), (("0K", *CORE[1:]),), (("ok", *CORE[1:]),),
                       (CORE, ("x", 1, 8, 5, 15, 0)), (("OK", 8, 8, 19, 17, 96),),
                       (("OK", 8, 15, 39, 1, 96),)):
            with self.subTest(tokens=tokens):
                self.band.side_effect = [tsv(TOKEN), tsv(CORE), tsv(TOKEN), tsv(*tokens)]
                first, second = self.refused(image, "button_read", captures=2)
                self.assertTrue(first["frame_ordered_ok"] and first["frame_layout"] and first["frame_rim"])
                self.assertTrue(first["button_ok"] and first["button_center"] and first["button_covers"])
                self.assertTrue(second["band_ok"])
                self.assertNotIn("pair", second)
        self.band.side_effect = [tsv(TOKEN), tsv(CORE), tsv(TOKEN), tsv(("OK", 9, 8, 39, 17, 96))]
        _, second = self.refused(image, "panel_mismatch", captures=2)
        self.assertFalse(second["pair"])
        self.band.side_effect = [tsv(TOKEN), subprocess.TimeoutExpired("ocr", 1.8)]
        self.refused(image, "ocr_timeout")
        line.assert_not_called()

    def test_conflicting_ascii_fragment_requires_both_words_fully_inside_the_label_and_face(self):
        image, rows, line = self.framed_label("AK")
        rows[-1].update(y=607, h=28)
        reads = [tsv(TOKEN), tsv(CORE)]
        for text in ("AK", "[AK]", "XY", "ABC"):
            with self.subTest(text=text):
                rows[-1]["text"] = text
                self.band.side_effect = reads * 2
                transfer = self.resume()
                transfer.visit.capture.return_value = Mock(image=image)
                transfer.resume_complete()
                transfer.visit.tap.assert_called_once()
        for change in (dict(w=79), dict(y=614, h=17), dict(text="NO"), dict(text="YES"),
                       dict(text="STOP"), dict(text="B.U.Y"), dict(text="送信"), dict(text="X"),
                       dict(text="0K"), dict(text="A→"), dict(text="A$")):
            with self.subTest(change=change):
                other = rows[:-1] + [dict(rows[-1], **change)]
                self.band.side_effect = reads * 2
                with patch("portal.vmos_transfer.recognize", side_effect=[rows, other]):
                    self.refused(image, "button_text", captures=2)
        for row, core in ((("OK", 158, 13, 44, 28, 96), CORE), (TOKEN, ("OK", 8, 0, 39, 25, 96)),
                          (("OK", 150, 19, 78, 22, 96), CORE)):
            with self.subTest(row=row, core=core):
                self.band.side_effect = [tsv(row), tsv(core)]
                self.refused(image, "button_text")
        line.assert_not_called()

    def test_operator_receipt_cannot_use_the_unframed_grayscale_path(self):
        image, _, line = self.completed_screen()
        self.refused(image, "panel_missing", receipt=RECEIPT.copy())
        line.assert_not_called()
        self.band.assert_not_called()

    def test_operator_receipt_requires_row_inside_rim_and_word_inside_red_face(self):
        image, rows, line = self.framed_label("[AK]")
        rows[-1]["confidence"] = .25
        receipt = RECEIPT.copy()
        self.refused(image, "button_text", receipt=Mock())
        probe = {"operator": True}
        self.assertEqual(read_page(image, submitted=True, probe=probe).kind, "blocked")
        for height in (22, 31):
            with self.subTest(height=height):
                reads = [tsv(("OK", 158, 18, 44, height, 96)), tsv(CORE)]
                self.band.side_effect = reads
                check, = self.refused(image, "button_text")
                self.assertTrue(check["crop_conflict"] and check["band_ok"] and check["button_ok"])
                self.band.side_effect = reads * 2
                transfer = self.resume(receipt)
                frame = Mock(image=image)
                transfer.visit.capture.side_effect = [Mock(image=image.copy()), frame]
                transfer.resume_complete()
                transfer.visit.check_frame.assert_called_once_with(frame)
                transfer.visit.tap.assert_called_once_with(frame, (267, 620))
                transfer.visit.rental.receive.assert_not_called()
                self.assertFalse(transfer.visit.runner.current)
        self.band.side_effect = [tsv(("OK", 158, 18, 44, 35, 96)), tsv(CORE)]
        check, = self.refused(image, "button_text", receipt=receipt)
        self.assertFalse(check["band_inside"])
        self.assertTrue(check["band_covers"] and check["crop_conflict"])
        line.assert_not_called()

    def heading_panel(self, *, rim=False):
        image, rows, line = self.framed_label("OK│") if rim else self.panel()
        rows[0].update(text="ユーザー情報の変更完了", y=457)
        rows[1].update(text=PHRASE + "。")
        if not rim:
            rows[2] = dict(text="OK", x=247, y=612, w=46, h=21, confidence=.97, _literal_button=True)
        return image, rows, line

    def test_only_the_heading_receipt_can_use_two_verified_heading_and_body_frames(self):
        image, rows, line = self.heading_panel(rim=True)
        rows[2].update(text="OK", _literal_button=True)
        for receipt in (None, RECEIPT):
            self.refused(image, "panel_crossing", receipt=receipt)
        self.assertEqual([c.kwargs for c in self.reader.call_args_list], [{}, {}])
        transfer = self.resume(RECEIPT, route=None)
        with self.assertRaises(Unrecognized):
            transfer.resume_complete()
        transfer.visit.capture.assert_not_called()
        self.band.assert_not_called()
        for word in ("OK", "|OK|", "【OK】", "“OK”", "OK…"):
            rows[2]["text"] = word
            self.reader.reset_mock()
            self.band.reset_mock()
            transfer = self.resume(RECEIPT, route="panel_crossing")
            first, second = Mock(image=image.copy()), Mock(image=image)
            transfer.visit.capture.side_effect = [first, second]
            transfer.resume_complete()
            self.assertEqual([c.kwargs for c in self.reader.call_args_list], [{"mark_words": True}] * 2)
            self.assertEqual([c.args[0][-2] for c in self.band.call_args_list], ["7", "8", "7", "8"])
            self.assertEqual([c.args for c in transfer.visit.check_frame.call_args_list], [(first,), (second,)])
            transfer.visit.tap.assert_called_once_with(second, (267, 620))
            transfer.visit.rental.receive.assert_not_called()
        self.body.assert_not_called()
        line.assert_not_called()

    def test_heading_requires_a_single_literal_word_on_the_physical_rim_and_a_separate_title(self):
        image, rows, _ = self.heading_panel(rim=True)
        width = rows[2]["w"]
        route = dict(receipt=RECEIPT, route="panel_crossing")

        def label(*tokens):
            rows[2], = lines(tsv(*tokens).stdout.decode(), 1620, 3600, mark_words=True)

        label(("OK│", 222, 614, width, 17, 96))
        old, = self.refused(image, "panel_crossing", receipt=RECEIPT)
        self.assertTrue(old["frame_conflict"])
        self.assertNotIn("frame_single_word", old)
        rows[0]["y"] = 493
        title, = self.refused(image, "panel_crossing", **route)
        self.assertFalse(title["frame_conflict"])
        self.assertTrue(title["frame_single_word"] and title["frame_affix_s"])
        self.assertTrue(title["band_ok"] and title["button_ok"])
        rows[0]["y"] = 457
        rows[1]["y"] = 470
        body, = self.refused(image, "phrase_position", **route)
        self.assertTrue(body["band_ok"] and body["button_ok"])
        self.assertTrue(body["heading_body_exact"] and body["heading_body_confident"])
        self.assertFalse(body["heading_body_position"])
        self.assertEqual([c.args[0][-2] for c in self.band.call_args_list], ["7", "8"] * 2)
        rows[1]["y"] = 540
        rows[1]["text"] = "ユーザー情報の変更が完了。"
        incomplete, = self.refused(image, "no_completion", **route)
        self.assertFalse(incomplete["heading_body_exact"])
        self.assertTrue(incomplete["heading_body_position"] and incomplete["heading_body_confident"])
        self.assertEqual(self.band.call_count, 4)
        rows[1]["text"] = PHRASE + "。"
        self.band.reset_mock()
        transfer = self.resume(**route)
        transfer.visit.capture.side_effect = [Mock(image=image.copy()), Mock(image=image)]
        transfer.resume_complete()
        transfer.visit.tap.assert_called_once()
        self.assertEqual([c.args[0][-2] for c in self.band.call_args_list], ["7", "8", "7", "8"])
        self.band.reset_mock()
        label(("OK│", 222, 614, 79, 17, 96))
        short, = self.refused(image, "button_text", **route)
        self.assertFalse(short["frame_rim"])
        self.assertTrue(short["band_ok"] and short["button_ok"])
        label(("OK", 222, 614, 79, 17, 96), ("│", 301, 614, width-79, 17, 96))
        split, = self.refused(image, "button_text", **route)
        self.assertTrue(split["frame_rim"])
        self.assertFalse(split["frame_single_word"])
        self.assertNotIn("frame_affix_s", split)
        for text, flags in (("OK!", (True, False, False)), ("OK$", (False, True, False)),
                            ("OK→", (False, True, False)), ("OKA", (False, False, True))):
            label((text, 222, 614, width, 17, 96))
            check, = self.refused(image, "button_text", **route)
            self.assertEqual(tuple(check["frame_affix_" + k] for k in ("p", "s", "other")), flags)
        self.assertEqual([c.args[0][-2] for c in self.band.call_args_list], ["7", "8"] * 6)

    def test_heading_ignores_only_proven_border_marks_and_rechecks_the_remaining_page(self):
        image, rows, _ = self.heading_panel()
        edge = dict(text="│", x=200, y=670, w=20, h=2, confidence=.12)
        route = dict(receipt=RECEIPT, route="panel_crossing")
        rows.append(edge)
        transfer = self.resume(**route)
        transfer.visit.capture.side_effect = [Mock(image=image.copy()), Mock(image=image)]
        transfer.resume_complete()
        transfer.visit.tap.assert_called_once()
        self.band.reset_mock()
        rows[1]["confidence"] = .49
        weak, = self.refused(image, "no_completion", **route)
        self.assertTrue(weak["heading_body_exact"] and weak["heading_body_position"])
        self.assertFalse(weak["heading_body_confident"] or weak["heading_extra_inside"])
        rows[1]["confidence"] = .95
        for extra in (dict(edge, y=647), dict(edge, x=60, y=647, w=420, h=36)):
            rows[-1] = extra
            inside, = self.refused(image, "panel_text", **route)
            self.assertTrue(inside["heading_extra_inside"] and inside["heading_body_exact"])
            self.assertTrue(inside["band_ok"] and inside["button_ok"])
        self.assertEqual([c.args[0][-2] for c in self.band.call_args_list], ["7", "8"] * 2)
        self.band.reset_mock()
        for text in ("別", "0", "「OK」", "→", "$", "★"):
            rows[-1] = dict(edge, text=text)
            outside, = self.refused(image, "background_conflict", **route)
            self.assertFalse(outside["heading_extra_inside"])
            self.assertTrue(outside["background_border"])
        rows[-1:] = [dict(edge, y=1050, text="購"), edge, dict(edge, y=1070, text="入")]
        self.refused(image, "background_conflict", **route)
        self.band.assert_not_called()

    def bound_heading(self):
        image, rows, _ = self.heading_panel(rim=True)
        rows[2]["_literal_button"] = True
        (panel, _, _), = completion_panels(image, (267, 620, 97, 35))
        x, y, w, h = panel[1]
        nonce = "00000000-0000-4000-8000-000000000002"
        digest = sha256(b"dorapo-panel-v1\0" + nonce.encode() + b"\0" + image[y:y+h, x:x+w].tobytes()).hexdigest()
        receipt = dict(RECEIPT, proof=digest)
        route = dict(receipt=receipt, route="panel_crossing", panel=(nonce, digest))
        return image, rows, panel[1], route

    def test_bound_heading_requires_both_local_reads_and_no_conflicting_letter_on_either_glyph(self):
        image, rows, _, route = self.bound_heading()
        moving = image.copy()
        moving[:30] = 255
        right = rows[2]["x"] + rows[2]["w"]

        def label(*words):
            parts = [(text, x, 614, width, 17, 96) for text, x, width in words]
            row, = lines(tsv(*parts).stdout.decode(), 1620, 3600, mark_words=True)
            return row

        mixed = label(("[A", 222, 18), ("K]", 272, right-272))
        self.assertEqual(mixed["_other_letter_boxes"], ((222, 614, 18, 17),))
        self.reader.side_effect = [rows, rows[:2]+[mixed]]
        transfer = self.resume(**route)
        transfer.visit.capture.side_effect = [Mock(image=image), Mock(image=moving)]
        transfer.resume_complete()
        transfer.visit.tap.assert_called_once()
        self.assertEqual([c.args[0][-2] for c in self.band.call_args_list], ["7", "8", "7", "8"])
        self.body.assert_not_called()
        self.reader.side_effect = None
        for wrong in (label(("[A", 222, 29), ("K]", 272, right-272)),
                      label(("[O", 222, 47), ("A]", 288, right-288)),
                      label(("[AK]", 222, right-222))):
            rows[2] = wrong
            failed, = self.refused(image, "button_text", **route)
            self.assertTrue(failed["frame_center_conflict"])
        for wrong in (dict(mixed, words_complete=False), dict(mixed, _other_letter_boxes=()),
                      label(("[KO]", 222, right-222))):
            rows[2] = wrong
            self.refused(image, "button_text", **route)
        rows[2] = mixed
        for band, core, reason in ((("0K", *TOKEN[1:]), CORE, "band_conflict"),
                                   (TOKEN, ("Ok", *CORE[1:]), "button_read")):
            self.band.side_effect = [tsv(band), tsv(core)]
            self.refused(image, reason, **route)

    def test_only_matching_panels_can_treat_border_rows_as_background_without_hiding_conflicts(self):
        image, rows, (x, y, w, h), route = self.bound_heading()
        edge = dict(text="別", x=200, y=670, w=20, h=2, confidence=.12)
        outside = dict(edge, y=1050)
        tail = dict(edge, y=662, h=18, text="─0")
        rows.append(edge)
        rejected, = self.refused(image, "background_conflict", **route)
        self.assertTrue(rejected["background_border"])
        nonce = "00000000-0000-4000-8000-000000000003"
        digest = sha256(b"dorapo-panel-v1\0" + nonce.encode() + b"\0" + image[y:y+h, x:x+w].tobytes()).hexdigest()
        route["reference"] = (nonce, digest)
        rows[-1] = dict(edge, y=647)
        self.refused(image, "panel_text", **route)
        for source in ([dict(edge, text="→")], [dict(edge, text="完了")],
                       [dict(outside, text="完"), edge, dict(outside, text="了")],
                       [dict(outside, text="完"), dict(edge, text="了")],
                       [dict(edge, text="完"), outside, dict(edge, text="了")],
                       [dict(edge, text="完"), tail, dict(outside, text="了")],
                       [dict(tail, text="完"), edge, dict(outside, text="了")],
                       [dict(tail, text="完"), dict(edge, text="了")],
                       [dict(edge, text="チ"), dict(tail, text="ャー"), dict(outside, text="ジ")]):
            rows[3:] = source
            blocked, = self.refused(image, "background_conflict", **route)
            self.assertTrue(blocked.get("background_risk") or blocked.get("background_join"))
        moving = image.copy()
        moving[:20] = 255
        self.reader.side_effect = [rows[:3]+[tail], rows[:3]+[edge]]
        self.band.reset_mock()
        transfer = self.resume(**route)
        transfer.visit.capture.side_effect = [Mock(image=image), Mock(image=moving)]
        transfer.resume_complete()
        self.assertEqual([c.args[0][-2] for c in self.band.call_args_list], ["7", "8", "7", "8"])
        transfer.visit.tap.assert_called_once()

    def test_unlocated_digit_across_bottom_needs_a_matching_prior_panel_on_every_frame(self):
        image, rows, (x, y, w, h), route = self.bound_heading()
        nonce = "00000000-0000-4000-8000-000000000003"
        digest = sha256(b"dorapo-panel-v1\0" + nonce.encode() + b"\0" + image[y:y+h, x:x+w].tobytes()).hexdigest()
        tail, = lines(tsv(("─0", 250, 662, 32, 18, 98)).stdout.decode(), 1620, 3600, mark_words=True)
        rows.append(tail)
        self.refused(image, "panel_text", **route)
        transfer = self.resume(reference=route["panel"], **route)
        with self.assertRaises(Unrecognized):
            transfer.resume_complete()
        transfer.visit.capture.assert_not_called()
        failed, = self.refused(image, "panel_mismatch", reference=(nonce, "a"*64), **route)
        self.assertTrue(failed["panel_match"])
        self.assertFalse(failed["reference_match"])
        route["reference"] = (nonce, digest)
        changed = image.copy()
        changed[665, 260, 1] ^= 1
        first, second = self.refused(image, "panel_mismatch", following=changed, **route)
        self.assertTrue(first["reference_match"] and first["tail_clear"])
        self.assertFalse(first["tail_digit_outside"])
        self.assertFalse(second["reference_match"])
        self.body.return_value = [tail]
        self.refused(image, "panel_text", **route)
        self.body.return_value = []
        for change in (dict(_digit_end=y+h), dict(text="$0"), dict(text="←0"), dict(text="完了0"), dict(y=647, h=24)):
            rows[-1] = dict(tail, **change)
            self.refused(image, "panel_text", **route)
        rows[-1] = tail
        self.band.reset_mock()
        transfer = self.resume(**route)
        transfer.visit.capture.side_effect = [Mock(image=image.copy()), Mock(image=image)]
        transfer.resume_complete()
        self.assertEqual([c.args[0][-2] for c in self.band.call_args_list], ["7", "8", "7", "8"])
        transfer.visit.tap.assert_called_once()

    def test_heading_tail_requires_receipt_bound_to_every_pixel_and_both_frames(self):
        image, rows, (x, y, w, h), route = self.bound_heading()
        nonce, digest = route["panel"]
        tail, = lines(tsv(("─", 250, 662, 32, 18, 98)).stdout.decode(), 1620, 3600, mark_words=True)
        rows.append(tail)
        unbound, = self.refused(image, "panel_text", receipt=RECEIPT, route="panel_crossing")
        self.assertTrue(unbound["tail_below"])
        self.assertNotIn("panel_match", unbound)
        for options in (dict(route, panel=None), dict(route, panel=(nonce, "a"*64)), dict(route, route="button_text")):
            transfer = self.resume(**options)
            with self.assertRaises(Unrecognized):
                transfer.resume_complete()
            transfer.visit.capture.assert_not_called()
            transfer.visit.tap.assert_not_called()
        wrong, = self.refused(image, "panel_mismatch", **dict(route, panel=(RECEIPT["job"], digest)))
        self.assertFalse(wrong["panel_match"])
        for j, i in ((y, x), (y+h-1, x+w-1), (665, 260)):
            changed = image.copy()
            changed[j, i, 0] ^= 1
            first, second = self.refused(image, "panel_mismatch", following=changed, **route)
            self.assertTrue(first["panel_match"] and first["tail_clear"])
            self.assertFalse(second["panel_match"])
        self.band.reset_mock()
        transfer = self.resume(**route)
        transfer.visit.capture.side_effect = [Mock(image=image.copy()), Mock(image=image)]
        transfer.resume_complete()
        transfer.visit.tap.assert_called_once()
        self.assertEqual([c.args[0][-2] for c in self.band.call_args_list], ["7", "8", "7", "8"])
        self.body.return_value = [dict(tail, text="別")]
        local, = self.refused(image, "panel_text", **route)
        self.assertFalse(local["tail_clear"])
        self.body.return_value = []
        rows.append(dict(tail, x=295))
        multiple, = self.refused(image, "panel_text", **route)
        self.assertFalse(multiple["tail_single"])
        self.assertTrue(multiple["band_ok"] and multiple["button_ok"])
        rows.pop()
        for change in (dict(y=647, h=24), dict(y=638, h=66)):
            rows[-1] = dict(tail, **change)
            check, = self.refused(image, "panel_text", **route)
            self.assertTrue(check["tail_single"] and check["band_ok"] and check["button_ok"])
            self.assertFalse(check["tail_below"])
        for digit in (None, y+h-1, True, 680):
            rows[-1] = dict(tail, text="─0", _digit_top=digit)
            check, = self.refused(image, "panel_text", **route)
            self.assertTrue(check["tail_digit"])
            self.assertFalse(check["tail_digit_outside"])
        for text in ("←0", "$0", "OK0", "完了", "チャージ", "アカウント"):
            rows[-1] = dict(tail, text=text, _digit_top=y+h)
            self.refused(image, "panel_text", **route)
        rows[-1:] = [dict(tail, text="チャー", y=1050), dict(tail, text="ジ")]
        risk, = self.refused(image, "background_conflict", **route)
        self.assertTrue(risk["background_risk"])
        rows.pop(-2)
        rows[-1] = dict(tail, text="─0", _digit_top=y+h)
        transfer = self.resume(**route)
        transfer.visit.capture.side_effect = [Mock(image=image.copy()), Mock(image=image)]
        transfer.resume_complete()
        transfer.visit.tap.assert_called_once()
        self.band.reset_mock()
        rows[-1:] = [dict(tail, text="購", y=1050), tail, dict(tail, text="入", y=1080)]
        self.refused(image, "background_conflict", **route)
        self.band.assert_not_called()

    def test_heading_rejects_normalized_ok_without_literal_evidence(self):
        image, rows, _ = self.heading_panel()
        rows[2].pop("_literal_button")
        for raw in ("OK", "ＯＫ", "O K", "OK"):
            rows[2]["text"] = raw
            with self.subTest(raw=raw), patch("portal.vmos_transfer.recognize", recognize):
                with patch("drapo.registration.text_lines", return_value=rows):
                    check, = self.refused(image, "button_text", receipt=RECEIPT, route="panel_crossing")
                    self.assertTrue(check["band_ok"] and check["button_ok"])
        self.assertEqual([c.args[0][-2] for c in self.band.call_args_list], ["7", "8"] * 4)

    def test_heading_rejects_unrelated_text_controls_and_non_contiguous_button_letters(self):
        image, rows, line = self.heading_panel()
        for word in ("[AK]", "O.K", "O K", "0K", "OK?", "OK$", "OK+", "OK→", "NO", "Ok", "OKOK", "[]", "×",
                     "|OK|", "【OK】", "“OK”", "OK…"):
            self.band.reset_mock()
            with self.subTest(word=word), patch("portal.vmos_transfer.recognize",
                                               return_value=[*rows[:2], dict(rows[2], text=word)]):
                self.assertEqual(read_page(image, submitted=True, probe={"operator": OPERATOR_HEADING}).kind, "blocked")
                if word in ("0K", "OK?", "NO", "×"):
                    self.band.assert_not_called()
        for index, change in ((0, dict(text="機種変更完了")), (0, dict(confidence=.49)), (0, dict(y=447)),
                              (0, dict(x=65)), (0, dict(y=493)), (1, dict(text="ユーザー情報の変更が完了。")),
                              (1, dict(y=470)), (1, dict(confidence=.49)), (1, dict(x=65)),
                              (2, dict(w=16)), (2, dict(x=195, w=96))):
            other = rows.copy()
            other[index] = dict(rows[index], **change)
            self.band.reset_mock()
            with self.subTest(change=change), patch("portal.vmos_transfer.recognize", return_value=other):
                self.assertEqual(read_page(image, submitted=True, probe={"operator": OPERATOR_HEADING}).kind, "blocked")
                if index == 2:
                    self.band.assert_not_called()
        for text, y in (("失敗", 90), ("購入", 1075), ("取消", 574), ("別", 574), ("OK", 580), ("@", 1100)):
            extra = dict(rows[1], text=text, y=y, confidence=.1)
            with self.subTest(text=text), patch("portal.vmos_transfer.recognize", return_value=rows + [extra]):
                self.assertEqual(read_page(image, submitted=True, probe={"operator": OPERATOR_HEADING}).kind, "blocked")
        self.body.assert_not_called()
        self.band.assert_not_called()
        line.assert_not_called()

    def test_heading_requires_unchanged_text_geometry_and_two_literal_local_reads(self):
        image, rows, _ = self.heading_panel()
        for other, reason in ((rows[1:], "panel_crossing"),
                              ([dict(rows[0], text="ユーザー情報変更完了"), *rows[1:]], "panel_mismatch"),
                              ([rows[0], dict(rows[1], text="ユーザー情報変更は完了しました"), rows[2]], "panel_mismatch")):
            with patch("portal.vmos_transfer.recognize", side_effect=[rows, other]):
                self.refused(image, reason, captures=2, receipt=RECEIPT, route="panel_crossing")
        for band, core, reason in ((("0K", *TOKEN[1:]), CORE, "band_conflict"),
                                   (TOKEN, ("Ok", *CORE[1:]), "button_read"),
                                   (TOKEN, ("OK", 9, 8, 39, 17, 96), "panel_mismatch")):
            self.band.side_effect = [tsv(TOKEN), tsv(CORE), tsv(band), tsv(core)]
            self.refused(image, reason, captures=2, receipt=RECEIPT, route="panel_crossing")
        self.body.assert_not_called()

    def test_expired_first_heading_frame_cannot_start_a_pair_or_an_ack(self):
        image, _, _ = self.heading_panel()
        transfer = self.resume(RECEIPT, route="panel_crossing")
        visit = transfer.visit
        first = Mock(image=image)
        visit.capture.side_effect = [first]
        visit.check_frame.side_effect = Unrecognized("stale")
        with self.assertRaisesRegex(Unrecognized, "stale"):
            transfer.resume_complete()
        visit.capture.assert_called_once()
        visit.check_frame.assert_called_once_with(first)
        visit.tap.assert_not_called()
        self.assertNotIn("transfer_ack_sent", visit.rental.lease)
        check, = visit.runner.current["transfer_checks"]
        self.assertIs(check["fresh"], False)
        self.assertNotIn("pair", check)

    def test_operator_receipt_cannot_replace_the_second_frame_or_any_safety_check(self):
        image, rows, line = self.framed_label("[AK]")
        rows[-1]["confidence"] = .25
        receipt = RECEIPT.copy()
        for change in (dict(text="AK"), dict(w=79), dict(x=265, w=59), dict(text="[X]"),
                       dict(text="NO|OK"), dict(text="[A1]"), dict(text="[A$]")):
            with self.subTest(change=change):
                other = rows[:-1] + [dict(rows[-1], **change)]
                with patch("portal.vmos_transfer.recognize", side_effect=[rows, other]):
                    self.refused(image, "button_text", captures=2, receipt=receipt)
        with patch("portal.vmos_transfer.recognize", side_effect=[rows, rows + [dict(rows[0], text="購入")]]):
            self.refused(image, "danger", captures=2, receipt=receipt)
        with patch("portal.vmos_transfer.recognize", return_value=rows[:1] + rows[-1:]), patch("portal.vmos_transfer.time") as clock:
            clock.monotonic.side_effect = [0, 0, 66]
            self.refused(image, "no_completion", receipt=receipt)
        for row, core in (("0K", "OK"), ("OK", "0K")):
            self.band.side_effect = [tsv(TOKEN), tsv(CORE), tsv((row, *TOKEN[1:])), tsv((core, *CORE[1:]))]
            self.refused(image, "button_text", captures=2, receipt=receipt)
        self.band.side_effect = [tsv(TOKEN), tsv(CORE), tsv(TOKEN), tsv(("OK", 9, 8, 39, 17, 96))]
        self.refused(image, "panel_mismatch", captures=2, receipt=receipt)
        line.assert_not_called()
        broken = image.copy()
        broken[537:577, 74:90] = 0
        self.refused(broken, "panel_missing", receipt=receipt)

    def test_matching_proofs_survive_a_changed_full_screen_box_but_not_an_extra_command(self):
        image, mixed, line = self.framed_label("AK")
        mixed[-1].update(y=607, h=28)
        plain = mixed[:-1] + [dict(mixed[-1], text="OK", x=247, y=612, w=46, h=21)]
        for pair in ((plain, mixed), (mixed, plain)):
            self.band.reset_mock()
            transfer = self.resume()
            frame = Mock(image=image)
            transfer.visit.capture.side_effect = [Mock(image=image.copy()), frame]
            with patch("portal.vmos_transfer.recognize", side_effect=pair):
                transfer.resume_complete()
            self.assertEqual([c.args[0][-2] for c in self.band.call_args_list], ["7", "8", "7", "8"])
            transfer.visit.tap.assert_called_once_with(frame, (267, 620))
        for text in ("NO|OK", "BUY-OK", "PAY|OK", "SUBMIT", "CONTINUE"):
            self.band.reset_mock()
            other = mixed[:-1] + [dict(mixed[-1], text=text)]
            with self.subTest(text=text), patch("portal.vmos_transfer.recognize", side_effect=[plain, other]):
                _, second = self.refused(image, "button_text", captures=2)
                self.assertTrue(second["frame_control"])
                self.assertEqual([c.args[0][-2] for c in self.band.call_args_list], ["7", "8"])
        line.assert_not_called()

    def test_controls_elsewhere_inside_the_completion_panel_block_before_the_row_read(self):
        image, rows, line = self.panel()
        rows[-1] = dict(text="OK", x=247, y=612, w=46, h=21, confidence=.97)
        for text in ("NO", "BUY", "SEND", "GO", "B.U.Y", "取消", "次", "×"):
            with self.subTest(text=text):
                control = dict(text=text, x=150, y=575, w=54, h=16, confidence=.94)
                with patch("portal.vmos_transfer.recognize", return_value=rows + [control]):
                    check, = self.refused(image, "panel_control")
                self.assertTrue(check["frame_control"])
        self.band.assert_not_called()
        line.assert_not_called()

    def test_centered_row_does_not_override_a_different_full_screen_control(self):
        image, rows, line = self.panel()
        center = dict(text="(OK)", x=247, y=612, w=46, h=21, confidence=.97)
        for change in (dict(text="(OK)GO"), dict(text="(OK]"), dict(text="GO"), dict(w=21)):
            with self.subTest(change=change):
                rows[-1] = dict(center, **change)
                check, = self.refused(image, "button_text")
                self.assertTrue(check["frame_conflict"] or not check["frame_covers"])
        rows[-1] = dict(center, text="OK")
        rows.append(dict(center, text="abc", x=115, confidence=.2))
        self.refused(image, "panel_text")
        rows[-1]["text"] = "購入"
        self.band.reset_mock()
        line.reset_mock()
        self.refused(image, "danger")
        self.band.assert_not_called()
        line.assert_not_called()

    def test_an_open_arc_or_unconnected_wing_cannot_belong_to_the_button(self):
        image, rows, _ = self.panel()
        arc = image.copy()
        cv.ellipse(arc, (265, 604), (53, 9), 0, 180, 360, (255, 255, 255), 2)
        arc[603:616, 212:214] = arc[613:622, 316:318] = 255
        distant = image.copy()
        distant[610:620, 130:143] = 255
        image[599:603, 208:325] = image[602:606, 208:210] = image[608:616, 208:210] = 255
        self.refused(image, "panel_wing")
        rows[-1] = dict(text="(OK)", x=247, y=612, w=46, h=21, confidence=.97)
        for changed in (image, arc):
            check, = self.refused(changed, "panel_wing")
            self.assertFalse(check["wings"])
        check, = self.refused(distant, "panel_wing")
        self.assertTrue(check["wing_far"] and check["wing_outside"])

    def test_two_components_on_separate_lines_cannot_be_one_word(self):
        image, _, _ = self.panel()
        image[614:631, 250:289] = (0, 0, 180)
        image[611:620, 250:269] = image[622:631, 272:289] = 255
        check, = self.refused(image, "button_conflict")
        self.assertTrue(check["glyphs"])
        self.assertFalse(check["glyph_pair"])

    def test_panel_cannot_override_danger_or_ambiguous_text(self):
        image, rows, line = self.panel()
        weak = rows[-1]
        for change, reason in ((dict(x=60, w=50), "panel_crossing"), (dict(x=120), "panel_text"),
                               (dict(text="4"), "background_conflict"), (dict(confidence=.95), "background_conflict"),
                               (dict(text="[]"), "background_conflict"),
                               (dict(text="NO"), "panel_control"), (dict(text="GO"), "panel_control"),
                               (dict(text="B.U.Y"), "panel_control"),
                               (dict(text="購入"), "danger")):
            with self.subTest(change=change):
                rows[-1] = dict(weak, **change)
                line.reset_mock()
                self.refused(image, reason)
                if reason in ("danger", "panel_control"):
                    line.assert_not_called()
        rows[-1] = weak
        for text in ("0K", "次", "XY", "NO!"):
            with self.subTest(text=text):
                rows.append(dict(weak, text=text, x=250, y=614, w=39, h=17))
                self.refused(image, "button_text")
                rows.pop()
        rows[0]["y"] = 403
        self.band.reset_mock()
        self.refused(image, "panel_missing")
        self.band.assert_not_called()
        self.body.assert_not_called()
        line.assert_not_called()

    def test_panel_requires_one_native_ok_and_a_closed_unchanged_outline(self):
        image, _, line = self.panel()
        for x, y, w, h, color, reason in ((130, 614, 24, 17, 255, "panel_wing"),
                                           (130, 613, 2, 9, 255, "panel_wing"),
                                           (211, 606, 4, 23, 255, "panel_wing"),
                                           (74, 537, 16, 40, 0, "panel_missing"),
                                           (100, 603, 73, 35, (0, 0, 180), "button_count"),
                                           (235, 614, 10, 17, 255, "button_conflict")):
            with self.subTest(x=x, y=y, w=w, h=h, reason=reason):
                changed = image.copy()
                changed[y:y+h, x:x+w] = color
                line.reset_mock()
                checks = self.refused(changed, reason)
                if reason == "panel_wing":
                    check, = checks
                    self.assertFalse(check["wings"])
                    self.assertTrue(check["external"] and check["band_ok"])
                    self.assertFalse(any(k.startswith(("button_", "crop")) for k in check))
                    line.assert_not_called()
                if reason == "button_count":
                    line.assert_not_called()
        changed = image.copy()
        changed[450:470] = 0
        cv.rectangle(changed, (81, 470), (458, 670), (255, 255, 255), 3)
        first, second = self.refused(image, "panel_mismatch", following=changed)
        self.assertTrue(first["panel"] and second["panel"])
        self.assertFalse(second["pair"])
        framed = image.copy()
        cv.rectangle(framed, (211, 600), (321, 640), (255, 255, 255), 3)
        first, second = self.refused(image, "panel_mismatch", following=framed)
        self.assertTrue(first["band_ok"] and second["band_ok"])
        self.assertFalse(second["pair"])

    def test_closed_frame_distinguishes_a_side_glyph_from_a_small_highlight(self):
        image, _, _ = self.panel()
        cv.rectangle(image, (208, 599), (324, 641), (255, 255, 255), 2)
        marked = image.copy()
        marked[614:631, 212:214] = 255
        check, = self.refused(marked, "panel_wing")
        self.assertTrue(check["rim"] and check["glyph_pair"] and check["wing_detached"])
        self.assertFalse(check["wing_outside"])
        image[622, 212] = 255
        transfer = self.resume()
        frame = Mock(image=image)
        transfer.visit.capture.side_effect = [Mock(image=image.copy()), frame]
        transfer.resume_complete()
        transfer.visit.tap.assert_called_once_with(frame, (267, 620))

    def test_frame_cannot_extend_into_the_wing_or_the_letter_core(self):
        image, _, line = self.panel()
        cv.rectangle(image, (211, 601), (321, 639), (255, 255, 255), 3)
        for x, y, w, h in ((170, 617, 43, 4), (257, 601, 3, 16)):
            with self.subTest(x=x, y=y, w=w, h=h):
                changed = image.copy()
                changed[y:y+h, x:x+w] = 255
                self.band.side_effect = [tsv(("0K", *TOKEN[1:]))]
                check, = self.refused(changed, "panel_wing")
                self.assertFalse(check["wings"])
                self.assertFalse(check["band_ok"])
                line.assert_not_called()

    def test_probe_distinguishes_button_and_ocr_failures(self):
        image, _, line = self.completed_screen()
        with patch("portal.transfer_screen.red_boxes", return_value=[]):
            self.refused(image, "button_count")
        with patch("portal.transfer_screen.red_boxes", return_value=[(267, 620, 57, 35)]):
            self.refused(image, "button_shape")
        with patch("portal.transfer_screen.red_boxes", return_value=[(267, 490, 97, 35)]):
            self.refused(image, "phrase_position")
        line.return_value = "0K"
        self.refused(image, "crop_non_ok")
        error = Unrecognized("OCR")
        error.__cause__ = subprocess.TimeoutExpired("ocr", 8)
        with patch("portal.vmos_transfer.recognize", side_effect=error):
            self.refused(image, "ocr_timeout")
        with patch("portal.vmos_transfer.recognize", side_effect=Unrecognized("OCR")):
            self.refused(image, "ocr_error")

    def test_resume_needs_two_identical_completions_and_never_submits(self):
        image, rows, line = self.completed_screen()
        transfer = self.resume()
        visit = transfer.visit
        frame = Mock(image=image)
        visit.capture.side_effect = [Mock(image=image), Mock(image=image), frame]
        weak = dict(text="オ", x=260, y=614, w=9, h=12, confidence=.3)
        with patch("portal.vmos_transfer.recognize", side_effect=[[], rows + [weak], rows + [weak]]):
            transfer.resume_complete()
        self.assertEqual(line.call_count, 4)
        visit.check_frame.assert_called_once_with(frame)
        visit.tap.assert_called_once()
        self.assertIs(visit.tap.call_args.args[0], frame)
        self.assertTrue(visit.rental.lease["transfer_ack_sent"])
        self.assertTrue(visit.rental.lease["transfer_confirmed"])
        visit.rental.receive.assert_not_called()
        visit.login_state.assert_not_called()
        transfer.enter.assert_not_called()
        visit.runner.screen_log.known.assert_not_called()
        self.assertNotIn("transfer_probe", visit.runner.current)
        self.assertNotIn("transfer_checks", visit.runner.current)

    def test_resume_rejects_changed_box_even_with_same_center_and_checks_age_before_intent(self):
        image, _, _ = self.completed_screen()
        box = (267, 620, 97, 35)
        for other in ((267, 620, 99, 35), (267, 620, 97, 34), (268, 620, 97, 35)):
            with patch("portal.transfer_screen.red_boxes", side_effect=[[box], [other], [other]]):
                self.refused(image, "pair_mismatch", captures=2)
        self.assert_stale_refused(image)

    def assert_stale_refused(self, image):
        transfer = self.resume()
        visit = transfer.visit
        visit.capture.return_value = Mock(image=image)
        visit.check_frame.side_effect = Unrecognized("stale")
        with self.assertRaisesRegex(Unrecognized, "stale"):
            transfer.resume_complete()
        first, second = visit.runner.current["transfer_checks"]
        self.assertNotIn("fresh", first)
        self.assertIs(second["pair"], True)
        self.assertIs(second["fresh"], False)
        visit.tap.assert_not_called()
        self.assertNotIn("transfer_ack_sent", visit.rental.lease)

    def test_resume_does_not_repeat_a_lost_ack_or_touch_an_open_editor(self):
        transfer = self.resume()
        visit = transfer.visit
        self.keyboard.return_value = True
        with self.assertRaises(Unrecognized):
            transfer.resume_complete()
        visit.capture.assert_not_called()
        self.keyboard.return_value = False
        visit.tap.side_effect = Unrecognized("lost ack")
        page = Page("complete", OK[1:], completion=PHRASE, completion_box=(270, 640, 97, 35))
        with patch("portal.vmos_transfer.read_page", return_value=page):
            for _ in range(2):
                with self.assertRaises(Unrecognized):
                    transfer.resume_complete()
        visit.tap.assert_called_once()
        self.assertTrue(visit.rental.lease["transfer_ack_sent"])
        self.assertNotIn("transfer_confirmed", visit.rental.lease)

    def test_resume_rejects_wrong_lease_and_attached_capture(self):
        for changes in (dict(restored=False), dict(transfer_sent=False), dict(transfer_confirmed=True),
                        dict(verified=True), dict(imported=True), dict(transfer_ack_sent=True), {}):
            transfer = self.resume()
            transfer.visit.rental.lease.update(changes)
            if not changes:
                transfer.phone.screen_log = Mock()
            with self.subTest(changes=changes), self.assertRaises(Unrecognized):
                transfer.resume_complete()
            transfer.visit.capture.assert_not_called()
            transfer.visit.tap.assert_not_called()

    def transfer(self, target):
        visit = Mock()
        visit.phone = V08("offline", "test")
        visit.phone.screen_log = visit.runner.screen_log = ScreenLog(None, None)
        visit.runner.screen_log.unknown = Mock()
        visit.runner.screen_log.remember("public title")
        visit.runner.tenant.pool = {"bound": False, "saved": True}
        visit.runner.current = {}
        visit.args.vmos_until = float("inf")
        visit.rental.receive.return_value = ["", ""]
        transfer = Transfer(visit)
        transfer.enter = Mock()
        empty = tuple(Field((270, y), False, False) for y in (512, 579))
        filled = tuple(Field((270, y), True, False) for y in (512, 579))
        transfer.stable = Mock(side_effect=[
            ("empty", Page("form", fields=empty)),
            ("filled", Page("form", (340, 660), filled)),
            ("result", Page("complete", target, completion=PHRASE)),
        ])
        return transfer

    def test_failure_before_form_keeps_public_title(self):
        transfer = self.transfer(OK[1:])
        transfer.stable.side_effect = [("title", Page("title", (411, 1106))), Unrecognized("no form")]
        with self.assertRaises(Unrecognized):
            transfer.run()
        log = transfer.visit.runner.screen_log
        self.assertIs(transfer.phone.screen_log, log)
        log.failure("transfer", "timeout")
        log.unknown.assert_called_once_with("transfer", "public title", final=True)

    def test_editor_failure_clears_cached_frame_and_leaves_capture_detached(self):
        transfer = self.transfer(OK[1:])

        def enter(values):
            self.assertIsNone(transfer.phone.screen_log)
            transfer.phone.image()
            raise Unrecognized("editor changed")

        transfer.enter.side_effect = enter
        with patch("drapo.adb_runtime.Android.image", return_value="native editor"), self.assertRaises(Unrecognized):
            transfer.run()
        self.assertIsNone(transfer.phone.screen_log)
        log = transfer.visit.runner.screen_log
        log.failure("transfer", "unknown_screen")
        log.unknown.assert_called_once_with("transfer", None, final=True)

    def test_unavailable_or_failed_final_tap_never_records_confirmation(self):
        for target in (None, OK[1:]):
            transfer = self.transfer(target)
            visit = transfer.visit
            visit.tap.side_effect = [None, Unrecognized("lost ack")]
            with self.subTest(target=target), self.assertRaises(Unrecognized):
                transfer.run()
            self.assertIsNone(visit.phone.screen_log)
            self.assertEqual(visit.tap.call_count, 2 if target else 1)
            self.assertFalse(any(c.kwargs.get("transfer_confirmed") for c in visit.rental.update.call_args_list))

    def test_confirmation_recorded_only_after_final_ack(self):
        transfer = self.transfer(OK[1:])
        visit = transfer.visit
        checkpoints = []
        visit.tap.side_effect = lambda frame, point: checkpoints.append(frame)

        def checkpoint(**kw):
            self.assertIsNone(visit.phone.screen_log)
            checkpoints.extend(k for k in kw if k.startswith("transfer_"))

        visit.rental.update.side_effect = checkpoint
        transfer.run()
        self.assertIs(visit.phone.screen_log, visit.runner.screen_log)
        self.assertEqual(checkpoints, ["transfer_sent", "filled", "transfer_ack_sent", "result", "transfer_confirmed"])

    def partial_panel(self):
        image, rows, line = self.panel()
        rows.pop(1)
        return image, rows, line, dict(text=PHRASE + "。", x=40, y=390, w=430, h=150, confidence=.96)

    def test_complete_panel_sentence_is_independent_of_background_and_button_labels(self):
        image, rows, line = self.panel()
        rows[1]["text"] = rows[1]["text"].rstrip("。")
        rows[-1] = dict(text="OK", x=247, y=612, w=46, h=21, confidence=.97)
        rows.append(dict(rows[0], text="イベント", y=820))
        transfer = self.resume()
        transfer.visit.capture.return_value = Mock(image=image)
        transfer.resume_complete()
        self.body.assert_not_called()
        self.assertEqual([c.args[0][-2] for c in self.band.call_args_list], ["7", "8", "7", "8"])
        line.assert_not_called()
        transfer.visit.tap.assert_called_once()

    def test_missing_tail_uses_only_the_current_panel_body_before_the_button(self):
        image, rows, line, phrase = self.partial_panel()
        self.body.return_value = [phrase]
        frames = []
        for value in (35, 70):
            source = image.copy()
            source[602, 250:290] = (value, 20, 15)
            frames.append(Mock(image=source))
        transfer = self.resume()
        transfer.visit.capture.side_effect = frames
        transfer.resume_complete()
        self.assertEqual(self.body.call_count, 2)
        for call, value in zip(self.body.call_args_list, (35, 70)):
            crop = call.args[0]
            self.assertTrue(np.all(crop[-1, crop.shape[1]//2] == (value, 20, 15)))
            self.assertLess(crop[:, :, 2].max(), 180)
        self.assertEqual([c.args[0][-2] for c in self.band.call_args_list], ["7", "8", "7", "8"])
        line.assert_not_called()
        transfer.visit.check_frame.assert_called_once_with(frames[-1])
        transfer.visit.tap.assert_called_once_with(frames[-1], (267, 620))
        transfer.visit.rental.receive.assert_not_called()

    def test_panel_body_cannot_be_completed_from_a_different_read(self):
        image, rows, line, phrase = self.partial_panel()
        planned = [dict(phrase, text="機種変更完了"), dict(phrase, text="予定です", y=620)]
        for local in ([], [dict(phrase, text="変更が完了致しました。")], [dict(phrase, confidence=.49)], planned):
            with self.subTest(local=local):
                self.body.return_value = local
                probe = {}
                self.assertEqual(read_page(image, submitted=True, probe=probe).kind, "unknown")
                self.assertTrue(probe["missing_phrase"])
        self.band.assert_not_called()
        line.assert_not_called()

    def test_missing_tail_and_mixed_button_require_all_three_reads_on_both_frames(self):
        image, rows, line = self.framed_label("AK")
        rows.pop(1)
        rows[-1].update(y=607, h=28)
        self.body.return_value = [dict(text=PHRASE + "。", x=40, y=390, w=430, h=150, confidence=.96)]
        self.band.side_effect = [tsv(TOKEN), tsv(CORE)] * 2
        transfer = self.resume()
        frame = Mock(image=image)
        transfer.visit.capture.side_effect = [Mock(image=image.copy()), frame]
        transfer.resume_complete()
        self.assertEqual(self.body.call_count, 2)
        self.assertEqual([c.args[0][-2] for c in self.band.call_args_list], ["7", "8", "7", "8"])
        transfer.visit.check_frame.assert_called_once_with(frame)
        transfer.visit.tap.assert_called_once_with(frame, (267, 620))
        line.assert_not_called()

    def test_unresolved_body_deadline_keeps_only_the_last_panel_presence(self):
        image, _, _, _ = self.partial_panel()
        bare = np.zeros_like(image)
        bare[603:638, 218:315] = image[603:638, 218:315]
        for source, panel in ((image, True), (bare, False)):
            with self.subTest(panel=panel), patch("portal.vmos_transfer.time") as clock:
                clock.monotonic.side_effect = [0, 0, 66]
                self.assertEqual(self.refused(source, "no_completion"), [{"panel": panel}])
        self.body.assert_called_once()
        self.band.assert_not_called()

    def test_body_recovery_keeps_vetoes_and_never_joins_subjects(self):
        image, rows, line, phrase = self.partial_panel()
        self.body.return_value = [phrase]
        for text, reason in (("購入", "danger"), ("失敗", "negative"), ("NO", "panel_control")):
            with self.subTest(global_text=text):
                control = dict(rows[0], text=text, y=571)
                with patch("portal.vmos_transfer.recognize", return_value=rows + [control]):
                    self.refused(image, reason)
        self.body.assert_not_called()
        for local, reason in (([phrase, dict(phrase, y=620)], "duplicate_completion"),
                              ([dict(phrase, text="機種変更完了。")], "phrase_position"),
                              ([dict(phrase, x=-1)], "panel_crossing"),
                              ([dict(phrase, y=1120)], "panel_crossing"),
                              ([phrase, dict(phrase, text="購入", y=650)], "danger"),
                              ([phrase, dict(phrase, text="未完了", y=650)], "negative"),
                              ([phrase, dict(phrase, text="NO", y=650)], "panel_control")):
            with self.subTest(local=local):
                self.body.return_value = local
                self.refused(image, reason)
        self.band.assert_not_called()
        line.assert_not_called()

    def test_second_body_must_independently_confirm_the_same_subject_in_time(self):
        image, rows, line, phrase = self.partial_panel()
        self.body.side_effect = [[phrase], [dict(phrase, text="機種変更完了。")]]
        other = [dict(rows[0], text="機種変更"), rows[-1]]
        with patch("portal.vmos_transfer.recognize", side_effect=[rows, other]):
            self.refused(image, "pair_mismatch", captures=2)
        self.body.side_effect = [[phrase], subprocess.TimeoutExpired("ocr", 8)]
        self.refused(image, "ocr_timeout", captures=2)
        line.assert_not_called()

    def test_missing_phrase_requires_a_new_uninterrupted_pair(self):
        image, rows, _ = self.completed_screen()
        missing = [dict(rows[0], text="ユーザー情報の")]
        transfer = self.resume()
        visit = transfer.visit
        frames = [Mock(image=image) for _ in range(4)]
        visit.capture.side_effect = frames
        with patch("portal.vmos_transfer.recognize", side_effect=[rows, missing, rows, rows]):
            transfer.resume_complete()
        self.assertEqual([c.args for c in visit.pause.call_args_list], [(.8,)] * 3)
        visit.check_frame.assert_called_once_with(frames[-1])
        visit.tap.assert_called_once_with(frames[-1], (267, 620))
        self.assertTrue(visit.rental.lease["transfer_confirmed"])
        visit.rental.receive.assert_not_called()
        self.assertFalse(visit.runner.current)

    def test_missing_phrase_never_carries_over_to_another_unknown_or_conflict(self):
        image, rows, _ = self.completed_screen()
        missing = [dict(rows[0], text="ユーザー情報の")]
        other = [dict(rows[0], text="機種変更完了。")]
        for final in ([], other):
            with self.subTest(final=final), patch("portal.vmos_transfer.recognize",
                                                 side_effect=[rows, missing, rows, final]):
                checks = self.refused(image, "pair_mismatch", captures=4)
                self.assertEqual(len(checks), 2 if final else 1)
        with patch("portal.vmos_transfer.recognize", side_effect=[rows, missing, [dict(rows[0], text="購入")]]):
            self.assertEqual(self.refused(image, "danger", captures=3), [])

    def test_missing_phrase_does_not_extend_the_observation_deadline(self):
        image, rows, _ = self.completed_screen()
        missing = [dict(rows[0], text="ユーザー情報の")]
        with patch("portal.vmos_transfer.time") as clock:
            clock.monotonic.side_effect = [0, 0, 22, 44, 66]
            with patch("portal.vmos_transfer.recognize", side_effect=[rows, missing, rows]):
                checks = self.refused(image, "pair_mismatch", captures=3)
        self.assertEqual(len(checks), 1)

    def test_deadline_during_last_precheck_stops_before_intent(self):
        image, _, _ = self.completed_screen()
        transfer = self.resume()
        visit = transfer.visit
        visit.capture.return_value = Mock(image=image)
        with patch("portal.vmos_transfer.time") as clock:
            clock.monotonic.return_value = 0
            visit.check_frame.side_effect = lambda _: setattr(clock.monotonic, "return_value", 65)
            with self.assertRaises(Unrecognized):
                transfer.resume_complete()
        self.assertEqual(visit.capture.call_count, 2)
        self.assertFalse(visit.runner.current["transfer_checks"][-1]["fresh"])
        visit.tap.assert_not_called()
        self.assertNotIn("transfer_ack_sent", visit.rental.lease)
