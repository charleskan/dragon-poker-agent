from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import numpy as np

from drapo.registration import Unrecognized, recognize as read_image
from .diagnostic_image import image_safety, paired_veto, recognize as read_checked
from .vmos_panels import caption_bands, paired_caption


class ResourceWordTests(TestCase):
    @staticmethod
    def tsv(parts, x=12, w=114):
        rows = ["level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"]
        for i, part in enumerate(parts):
            a, b = 2*w*i//len(parts), 2*w*(i+1)//len(parts)
            rows.append(f"5\t1\t1\t1\t1\t{i+1}\t{2*x+a}\t2088\t{b-a}\t32\t95\t{part}")
        return SimpleNamespace(stdout="\n".join(rows).encode())

    @patch.dict("os.environ", DRAPO_OCR="tesseract")
    @patch("drapo.linux_ocr.subprocess.run")
    def test_tsv_word_proof_does_not_change_normalized_text_boxes_or_veto(self, run):
        image = np.zeros((1200, 540, 3), np.uint8)
        for parts, x, w, single in (
            (("＠12345678",), 12, 114, True),
            (("＠", "12345678"), 12, 114, False),
            (("@1234", "5678"), 12, 114, False),
            (("@1234 5678",), 12, 114, False),
            (("12345678",), 30, 96, True),
            (("1234", "5678"), 30, 96, False),
        ):
            with self.subTest(parts=parts):
                token = "@12345678" if x == 12 else "12345678"
                plain = dict(x=x, y=1044, w=w, h=16, confidence=.95, text=token)
                run.side_effect = None
                run.return_value = self.tsv(parts, x, w)
                self.assertEqual(read_image(image), [plain])
                marked = dict(plain, single_word=single, words_complete=parts != ("@1234 5678",))
                if marked["words_complete"]:
                    step = w // len(parts)
                    marked["_word_boxes"] = tuple((x + i * step, 1044, step, 16) for i in range(len(parts)))
                if parts[0] == "＠":
                    marked["coin_mark_box"] = (12, 1044, 57, 16)
                self.assertEqual(read_checked(image), [marked])
                self.assertEqual(read_image(image), [plain])
                run.reset_mock()
                run.side_effect = [run.return_value, self.tsv((token,), x, w)]
                risk, rejection = {}, {}
                self.assertEqual(image_safety(image, caption=True, pair_risk=risk),
                                 "blocked" if x == 12 else "hud_unreadable")
                self.assertEqual(paired_veto(image, image.copy(), "DUNGEONCLEAR", risk, rejection), "blocked")
                self.assertEqual(rejection, dict(block="resource_mixed" if x == 12 else "resource_numbers",
                                                 resource_check="matched" if single else "token"))
                self.assertEqual(run.call_count, 2)

    @patch.dict("os.environ", DRAPO_OCR="tesseract")
    @patch("drapo.linux_ocr.subprocess.run")
    def test_segmented_tsv_only_changes_the_independent_observation(self, run):
        cpu = b"\n5\t1\t1\t1\t2\t1\t200\t1560\t56\t32\t95\tCPU"
        digits = self.tsv(("1234", "5678"), 30, 96).stdout
        icon = self.tsv(("＠",), 12, 16).stdout + b"\n5\t1\t1\t1\t1\t2\t60\t2088\t192\t32\t95\t87654321"
        image = np.zeros((1200, 540, 3), np.uint8)
        flat, _ = caption_bands(image[:, :, 0])
        for page, block in ((digits, "resource_numbers"), (icon, "resource_mixed")):
            run.reset_mock()
            run.side_effect = [SimpleNamespace(stdout=page + cpu)] * 2
            rejection = {}
            with (patch("portal.vmos_panels._strong_caption_hud", return_value=True),
                  patch("drapo.linux_ocr.single_line", side_effect=([("DUNGEON CLEAR", .99)] * 2 + [None, None]) * 2)):
                self.assertEqual(paired_caption(image, flat, image.copy(), flat.copy(), rejection=rejection), "blocked")
            self.assertEqual(rejection, dict(block=block, resource_check="token", independent_clear=True))
            self.assertEqual(run.call_count, 2)

    @patch.dict("os.environ", DRAPO_OCR="tesseract")
    @patch("drapo.linux_ocr.subprocess.run")
    def test_failed_read_does_not_enable_proof_on_a_later_default_read(self, run):
        run.side_effect = [OSError(), self.tsv(("@12345678",))]
        image = np.zeros((1200, 540, 3), np.uint8)
        with self.assertRaises(Unrecognized):
            read_checked(image)
        self.assertNotIn("single_word", read_image(image)[0])

    @patch.dict("os.environ", DRAPO_OCR="", DRAPO_COMPONENT="")
    @patch("drapo.stamina.subprocess.run")
    def test_non_tsv_reader_cannot_assert_word_proof(self, run):
        run.return_value = SimpleNamespace(stdout=b'[{"text":"@12345678","x":12,"y":1044,"w":114,"h":16,"single_word":true}]')
        image = np.zeros((1200, 540, 3), np.uint8)
        rejection = {}
        self.assertEqual(paired_veto(image, image.copy(), "DUNGEONCLEAR", None, rejection), "blocked")
        self.assertEqual(rejection, dict(block="resource_mixed", resource_check="token"))
        self.assertEqual(run.call_count, 2)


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
                                                       "other", "missing", "numbers", "symbol", "joined", "resource",
                                                       "independent_clear"})
                    self.assertTrue(all(type(v) is bool for v in risk.values()))
                    self.assertEqual(self.read(first_risk=risk, rejection=rejection), "blocked")
                    expected = {"block": block}
                    if block.startswith("resource_"):
                        expected["resource_check"] = "token"
                    self.assertEqual(rejection, expected)
                    self.assertEqual(self.full.call_count, 2)

    def test_resource_check_compares_only_whole_rows_and_their_slots(self):
        def row(text, x, y, w):
            return dict(text=text, x=x, y=y, w=w, h=16, single_word=True, words_complete=True)

        cpu = row("CPU", 100, 780, 28)
        coin = row("12345678", 30, 1045, 96)
        icon = row("@12345678", 12, 1044, 114)
        short = row("@12345", 12, 1044, 68)
        left = row("123456", 215, 1065, 72)
        right = row("1234567", 305, 1065, 74)
        ratio = row("1234567/2345678", 211, 1065, 168)
        bag = row("12345678", 449, 1045, 80)
        cases = [
            ("resource_numbers", "matched", [coin], [dict(coin, text="87654321")]),
            ("resource_numbers", "matched", [bag], [bag]),
            ("resource_numbers", "matched", [ratio], [ratio]),
            ("resource_symbol", "matched", [short], [short]),
            ("resource_mixed", "matched", [icon], [dict(icon, text="＠987654321")]),
            ("resource_mixed", "matched", [icon, cpu, left], [icon, cpu, left]),
            ("resource_numbers", "position", [coin], [bag]),
            ("resource_mixed", "position", [icon, cpu, left], [icon, cpu, right]),
            ("resource_mixed", "position", [icon, cpu, right], [icon]),
            ("resource_mixed", "token", [icon, cpu, dict(text="123456")], [icon]),
            ("resource_mixed", "token", [icon, cpu, dict(left, y=401)], [icon]),
            ("resource_mixed", "token", [icon, cpu, dict(right, w=True)], [icon]),
            ("resource_mixed", "token", [icon, cpu, icon], [icon]),
            ("resource_mixed", "token", [icon, cpu, ratio, cpu, left], [icon]),
            ("resource_mixed", "token", [row("@", 12, 1044, 16), coin], [icon]),
            ("resource_mixed", "token", [dict(icon, x=30, w=95)], [icon]),
            ("resource_mixed", "token", [dict(icon, single_word=1)], [icon]),
            ("resource_mixed", "token", [dict(icon, single_word=False)], [icon]),
            ("resource_mixed", "token", [dict(text="@12345678", x=12, y=1044, w=114, h=16)], [icon]),
            ("resource_mixed", "token", [dict(icon, text="@1234 5678")], [icon]),
            ("resource_symbol", "token", [dict(short, text="CPU@")], [short]),
            ("resource_numbers", "token", [dict(coin, text="ABC123456")], [coin]),
            ("resource_numbers", "token", [dict(coin, text="金貨123456")], [coin]),
            ("resource_numbers", "token", [dict(coin, text="09012345678")], [coin]),
            ("resource_numbers", "token", [dict(coin, w=1)], [coin]),
            ("resource_numbers", "token", [dict(coin, w=179)], [coin]),
            ("resource_numbers", "token", [dict(ratio, text="12345678")], [coin]),
            ("resource_numbers", "token", [dict(bag, y=1080)], [bag]),
            ("joined", None, [dict(coin, text="123"), dict(coin, text="456")],
             [dict(coin, text="123"), dict(coin, text="456")]),
            ("hard", None, [icon, cpu, dict(coin, text="a@example.org")], [icon]),
            ("hard", None, [icon, cpu, dict(coin, text="購入")], [icon]),
            ("conflict", None, [icon, cpu, dict(coin, text="GAME OVER")], [icon]),
        ]
        for block, check, a, b in cases:
            for first, second in ((a, b), (b, a)):
                with self.subTest(block=block, check=check, first=first):
                    self.full.reset_mock()
                    self.full.side_effect = [[cpu, *first], [cpu, *second]]
                    risk, rejection = {}, {"resource_check": "stale", "hud_status": "defeat", "independent_clear": True}
                    image_safety(self.a, caption=True, pair_risk=risk)
                    self.assertTrue(all(type(value) is bool for value in risk.values()))
                    self.assertLessEqual(risk.keys(), {"dungeon", "quest", "loss", "blocked", "hard", "other",
                                                       "numbers", "symbol", "joined", "resource", "coin", "coin_icon",
                                                       "exp_left", "exp_right", "exp_ratio", "bag", "resource_only",
                                                       "independent_clear"})
                    self.assertEqual(self.read(first_risk=risk, rejection=rejection), "blocked")
                    expected = {"block": block}
                    if check:
                        expected["resource_check"] = check
                    if check == "matched":
                        expected["hud_status"] = "clear"
                    if block == "resource_numbers" and check in ("matched", "position"):
                        expected["independent_clear"] = True
                    self.assertEqual(rejection, expected)
                    self.assertEqual(self.full.call_count, 2)

    def test_resource_direction_is_local_to_complete_strict_caption_reads(self):
        icon = dict(text="@12345678", x=12, y=1044, w=114, h=16, single_word=True)
        rejection = {}
        for word, status in (("QUEST CLEAR", "clear"), ("GAME OVER", "defeat")):
            with self.subTest(word=word):
                self.full.reset_mock()
                self.line.reset_mock()
                self.hud.reset_mock()
                self.full.side_effect = [[dict(text=word), icon], [dict(text=word), dict(icon, text="＠87654321")]]
                risk, safety = {}, {}
                self.assertEqual(image_safety(self.a, caption=True, pair_risk=risk, rejection=safety), "blocked")
                self.assertEqual(safety["reason"], "sensitive")
                self.assertNotIn("hud_status", safety)
                self.assertEqual(self.read(word, first_risk=risk, rejection=rejection), "blocked")
                expected = dict(block="resource_mixed", resource_check="matched", hud_status=status)
                self.assertEqual(rejection, expected)
                self.assertEqual((self.line.call_count, self.hud.call_count, self.full.call_count), (8, 2, 2))
        self.full.reset_mock()
        for opts, result in ((dict(last="fragment"), "words"), (dict(second="QUEST CLEAR"), "conflict"),
                             (dict(other="GAME OVER"), "direction"), ({}, "hud")):
            rejection.update(block="resource_mixed", resource_check="matched", hud_status="clear", independent_clear=True)
            if not opts:
                self.hud.side_effect = (True, False)
            self.assertEqual(self.read(rejection=rejection, **opts), result)
            self.assertEqual(rejection, {})
        self.full.assert_not_called()

    def test_matching_slots_do_not_excuse_other_risks_or_unreadable_residue(self):
        icon = dict(text="@12345678", x=12, y=1044, w=114, h=16, single_word=True)
        cpu = dict(text="CPU")
        clean = [cpu, icon]
        for before, after in (("", ""), ("CPU", "HOME"), ("CPU", "ショップ"), ("CPU", "ID"),
                              ("CPU購", "入"), ("CPU復", "活"), ("CPUログ", "イン"), ("CPUユー", "ザーID"),
                              ("CPUGAME", "OVER"), ("CPU未", "クリア"), ("CPUチャ", "ット"),
                              ("CPU", "購入"), ("CPU", "入力"), ("CPU", "別の端末"), ("CPU", "name@example.org")):
            unsafe = [dict(text=before), icon, dict(text=after)]
            for pages in ((clean, unsafe), (unsafe, clean)):
                with self.subTest(before=before, after=after, first=pages[0]):
                    self.full.side_effect = pages
                    rejection = {}
                    self.assertEqual(self.read(rejection=rejection), "blocked")
                    self.assertNotIn("hud_status", rejection)
                    self.assertNotIn("independent_clear", rejection)
        self.full.side_effect = [clean, clean, clean]
        risk, rejection = {}, {}
        image_safety(self.a, caption=True, pair_risk=risk)
        self.assertIs(risk.pop("resource_only"), True)
        self.assertEqual(self.read(first_risk=risk, rejection=rejection), "blocked")
        self.assertEqual(rejection, dict(block="resource_mixed", resource_check="matched"))
        self.assertEqual(self.read(first_risk=dict(risk, resource_only=True, saw_defeat=True),
                                   rejection=rejection), "conflict")
        self.assertEqual(rejection, {})

    def test_resource_control_must_not_share_its_area_with_other_text(self):
        icon = dict(text="@12345678", x=12, y=1044, w=114, h=16, single_word=True)
        for x in (1, 132):
            other = dict(icon, text="ABC", x=x, w=11)
            for pages in (([other, icon], [icon]), ([icon], [other, icon])):
                self.full.side_effect = [[dict(text="CPU"), *page] for page in pages]
                rejection = {}
                self.assertEqual(self.read(rejection=rejection), "blocked")
                expected = dict(block="resource_mixed", resource_check="matched")
                if x == 132:
                    expected["hud_status"] = "clear"
                self.assertEqual(rejection, expected)

    def test_independent_clear_accepts_each_page_only_on_its_own_evidence(self):
        cpu = dict(text="CPU")
        coin = dict(text="12345678", x=30, y=1044, w=96, h=16, single_word=False, words_complete=True)
        icon = dict(coin, text="@12345678", x=12, w=114, coin_mark_box=(12, 1044, 16, 16))
        exp = dict(coin, text="1234567/2345678", x=211, y=1065, w=168)
        for peer, accepted in (([cpu], True), ([cpu, coin], True), ([cpu, dict(coin, words_complete=False)], False),
                               ([cpu, exp], True), ([cpu, dict(exp, text="1234567//2345678")], False),
                               ([cpu, dict(exp, text="1234567/2345678", x=203)], False),
                               ([cpu, dict(coin, text="123456")], True), ([cpu, dict(coin, text="1234567")], True),
                               ([cpu, dict(coin, text="123456", y=370)], False),
                               ([cpu, dict(coin, text="1234567", words_complete=1)], False),
                               ([cpu, dict(coin, text="12345678", x=38)], False),
                               ([cpu, dict(coin, text="ABC12345678")], False),
                               ([cpu, dict(coin, text="123"), dict(coin, text="45678")], False),
                               ([cpu, coin, cpu, dict(text="123456")], False),
                               ([dict(text="CPU購"), coin, dict(text="入")], False),
                               ([dict(text="CPU未"), coin, dict(text="クリア")], False),
                               ([dict(text="CPUチャ"), coin, dict(text="ット")], False),
                               ([dict(text="CPUma"), icon, dict(text="il")], False),
                               ([cpu, dict(text="ユーザーID")], False), ([cpu, dict(text="入力")], False),
                               ([cpu, dict(text="復活")], False), ([cpu, dict(text="ログイン")], False),
                               ([cpu, dict(text="GAME OVER")], False), (Unrecognized("unavailable"), False)):
            for pages in (([cpu, icon], peer), (peer, [cpu, icon])):
                with self.subTest(pages=pages):
                    self.full.reset_mock()
                    self.full.side_effect = pages
                    rejection = {"independent_clear": True}
                    self.assertIn(self.read(rejection=rejection), ("blocked", "conflict"))
                    self.assertIs(rejection.get("independent_clear"), True if accepted else None)
                    if accepted:
                        self.assertEqual(rejection, dict(block="mixed", independent_clear=True))
                        self.assertEqual(self.full.call_count, 2)

    def test_independent_clear_rejects_contact_labels_without_an_at_sign(self):
        cpu = dict(text="CPU")
        coin = dict(text="12345678", x=30, y=1044, w=96, h=16, single_word=False, words_complete=True)
        for before, after in (("TEL", ""), ("con", "tact"), ("ma", "il"), ("アド", "レス")):
            unsafe = [cpu, dict(text=before), coin, dict(text=after)]
            for pages in (([cpu, coin], unsafe), (unsafe, [cpu, coin])):
                with self.subTest(before=before, after=after, first=pages[0]):
                    self.full.side_effect = pages
                    rejection = {"independent_clear": True}
                    self.assertEqual(self.read(rejection=rejection), "blocked")
                    self.assertEqual(rejection, dict(block="resource_numbers", resource_check="token"))

    def test_independent_clear_requires_dungeon_and_an_isolated_coin_mark_inside_its_icon(self):
        cpu = dict(text="CPU")
        icon = dict(text="@12345678", x=12, y=1044, w=114, h=16, single_word=False, words_complete=True,
                    coin_mark_box=(12, 1044, 16, 16))
        for row, accepted in ((icon, True), (dict(icon, coin_mark_box=None), False),
                              (dict(icon, coin_mark_box=(12, 1044, 17, 16)), False),
                              (dict(icon, coin_mark_box=(12, 1043, 16, 16)), False),
                              (dict(icon, coin_mark_box=(12, 1044, True, 16)), False),
                              (dict(icon, text="@12345678.com"), False), (dict(icon, text="@@12345678"), False),
                              (dict(icon, text="a@12345678"), False), (dict(icon, words_complete=False), False)):
            for word in ("DUNGEON CLEAR", "QUEST CLEAR", "GAME OVER"):
                with self.subTest(row=row, word=word):
                    self.full.side_effect = [[cpu, icon], [cpu, row]]
                    rejection = {}
                    self.assertEqual(self.read(word, rejection=rejection), "blocked")
                    self.assertIs(rejection.get("independent_clear"), True if accepted and word == "DUNGEON CLEAR" else None)
                    self.assertNotIn("hud_status", rejection)
        for other in (dict(icon, text="ABC", x=112, w=15), dict(text="TEL"), dict(text="contact")):
            self.full.side_effect = [[cpu, icon], [cpu, icon, other]]
            self.assertEqual(self.read(rejection=rejection), "blocked")
            self.assertEqual(rejection, dict(block="resource_mixed", resource_check="token"))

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
