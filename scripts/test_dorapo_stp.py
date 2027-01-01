from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, call, patch
from uuid import uuid4, uuid5

import numpy as np

from scripts import dorapo_stp as stp


class TestPhoneProof(TestCase):
    def setUp(self):
        now = datetime.now(timezone.utc)
        start = int(now.timestamp() * 1000) - 1000
        self.job = dict(created=now.isoformat())
        self.pad = dict(userId=1, equipmentId="first", padCode="one", countryCode="HK", configName="V08",
                        androidVersion="13", status=1, shareStatus="not_sharing", isTrialEquipment=False,
                        createTime=start, signExpirationTime=start + 86400000)
        self.other = dict(self.pad, equipmentId="second", padCode="two")
        salt = "a" * 32
        self.proof = dict(salt=salt, digest=stp.device_digest(salt, stp.device_key(self.pad)))
        self.enterContext(patch.object(stp, "load_keys", return_value=()))
        self.enterContext(patch.object(stp, "Inventory"))
        self.api = self.enterContext(patch.object(stp.Phone, "api"))

    def test_only_matching_phone_gets_a_preview(self):
        for pads, scope in (([self.other, self.pad], dict(device_proof=self.proof)), ([self.pad], {})):
            self.api.side_effect = [pads, [dict(success=True, padCode="one", url="https://test.armcloud.net/view")]]
            phone = stp.Phone(Path(), self.job, None, scope)
            self.assertEqual(phone.device, stp.device_key(self.pad))
            self.assertEqual(self.api.call_args.kwargs["padCodes"], ["one"])

    def test_bad_proof_or_ambiguous_inventory_never_requests_preview(self):
        for pads, scope in (([self.other, self.pad], {}), ([self.other], dict(device_proof=self.proof)),
                            ([self.pad, self.pad], dict(device_proof=self.proof)),
                            ([self.pad, dict(self.other, padCode="one")], dict(device_proof=self.proof)),
                            ([self.pad], dict(device_proof=None)), ([self.pad], dict(device_proof={})),
                            ([self.pad], dict(device_proof=dict(self.proof, salt="")))):
            self.api.reset_mock()
            self.api.return_value = pads
            with self.assertRaises(stp.Halt):
                stp.Phone(Path(), self.job, None, scope)
            self.api.assert_called_once_with("userPadList")


class TestRefillRecognition(TestCase):
    def setUp(self):
        self.frame = np.zeros((1200, 540, 3), np.uint8)
        self.read = self.enterContext(patch.object(stp, "read"))
        self.enterContext(patch.object(stp, "read_stats", return_value=dict(stones=20)))

    @staticmethod
    def value(y, text="5/832", confidence=.9):
        return dict(text=text, confidence=confidence, y=y, h=60)

    def test_batched_low_and_overflow(self):
        self.read.side_effect = [[self.value(50), self.value(850)], [],
                                 [self.value(450, "845/832"), self.value(850, "845/832")]]
        self.assertEqual(stp.balance(self.frame), dict(stp=5, maximum=832, stones=20))
        self.assertEqual(self.read.call_count, 1)
        self.assertEqual(self.read.call_args.args[0].shape, (504, 840))
        self.assertEqual(stp.balance(self.frame), dict(stp=845, maximum=832, stones=20))
        self.assertEqual(self.read.call_count, 3)

    def test_no_cross_band_or_cross_pass_votes(self):
        a, b = self.value(50), self.value(450)
        for first, second in (([a], [b]), ([a, a, b], []), ([a, b, self.value(850, "6/832")], []),
                              ([a, self.value(740)], []), ([a, self.value(450, confidence=.8)], [])):
            self.read.side_effect = [first, second]
            with self.assertRaisesRegex(stp.Halt, "stp_unclear"):
                stp.balance(self.frame)

    def intro(self, buttons, diagnostics, shift=0):
        zoom = [dict(text=name, x=x, y=628) for name, x in
                (("キャンセル", 73), ("デッキ選択", 195 + shift), ("OK", 397))]
        self.read.side_effect = [[dict(text="上級", x=240, y=170), *buttons], zoom]
        return stp.choose(self.frame, self.frame, dict(level="上級"), [], dict(sent=["tier"]), diagnostics)

    def test_intro_requires_visible_target_and_two_consistent_anchors(self):
        cancel = dict(text="キャンセル", x=91, y=659)
        deck = dict(text="デッキ選択", x=203, y=658)
        ok = dict(text="OK", x=388, y=657)
        diagnostics = {}
        self.assertEqual(self.intro([deck, ok], diagnostics), ("intro", ok))
        self.assertEqual(self.intro([cancel, ok], diagnostics), ("intro", ok))
        self.assertEqual(diagnostics["intro_missing"], [["cancel"], ["deck"]])
        for buttons in ([ok], [cancel, deck], [deck, ok, ok], [deck, dict(ok, y=700)], [cancel, ok, dict(deck, x=410)]):
            with self.assertRaisesRegex(stp.Halt, "unrecognized_intro"):
                self.intro(buttons, {})
        with self.assertRaisesRegex(stp.Halt, "unrecognized_intro"):
            self.intro([deck, ok], {}, shift=20)


class TestRankedPrice(TestCase):
    def setUp(self):
        self.frame = np.zeros((1200, 540, 3), np.uint8)
        self.frame[550:555, 335:340, 2] = 220
        self.stage = dict(id="rank", title="曜日", event=True, level="曜日 木曜限定 金★2銀★8", stp=114)
        self.heading = dict(text="曜日 木曜限定", x=273, y=507, w=160, h=19)
        self.price = dict(text="STP最大114消費（全3戦）", x=278, y=556)
        self.red = dict(text="STP最大114消費", x=22, y=488)
        self.crop = dict(self.red, text="STP最大］14消費")
        self.read = self.enterContext(patch.object(stp, "read"))
        self.badges = self.enterContext(patch.object(stp, "badge_rows", return_value=[(537, "金★2銀★8")]))

    def tiers(self, full, crop, red):
        self.read.side_effect = [crop, red]
        return stp.visible_tiers(self.frame, [self.stage], [self.heading, *full])

    def test_selection_uses_a_badge_even_when_price_is_unreadable(self):
        self.read.return_value = []
        selection = []
        hits = stp.tier_hits(self.frame, [self.stage], [self.heading, dict(self.price, text="STP最大114?")],
                             selection=selection)
        self.assertEqual(hits, [])
        self.assertEqual(selection, [("rank", 537, "badge")])
        self.read.assert_called_once()
        for badges, level in (([], self.stage["level"]), ([(537, "金★2銀★8")], self.stage["level"]),
                              ([(537, "金★2銀★8")], "曜日 木曜限定 金2銀8")):
            self.badges.return_value = badges
            selection = []
            stp.tier_hits(self.frame, [self.stage], [dict(self.heading, text=level)], selection=selection)
            self.assertEqual(selection, [])

    def test_only_complete_independent_prices_supply_the_amount(self):
        result = self.tiers([self.price], [self.crop], [self.red])
        self.assertEqual(result, [dict(id="rank", level=self.stage["level"], stp=114, stars="金★2銀★8", y=537)])
        self.assertEqual(self.read.call_count, 2)
        self.assertEqual(self.read.call_args.args[0].shape, (1826, 294))
        self.stage["stp"] = 86
        full = dict(self.price, text="STP最大86消費")
        red = dict(self.red, text="STP最大86消費")
        self.assertEqual(self.tiers([full], [dict(self.crop, text="STP最大]6消費")], [red])[0]["stp"], 86)
        self.read.reset_mock()
        self.assertEqual(self.tiers([full], [red], [])[0]["stp"], 86)
        self.assertEqual(self.read.call_count, 1)

    def test_conflicts_and_damage_do_not_become_prices(self):
        full, crop, red = self.price, self.crop, self.red
        for value in ("14", "-14", "+14", "］1 4", "］1.4", "1 14", "］4", "］114", "］15", "］］14", "］14?", "!14"):
            with self.subTest(value=value):
                self.assertEqual(self.tiers([full], [dict(crop, text=f"STP最大{value}消費")], [red]), [])
        for a, b, c in (([], [crop], [red]), ([full]*2, [crop], [red]), ([full], [crop]*2, [red]),
                        ([full], [crop], []), ([full], [crop], [red]*2), ([full, self.heading], [crop], [red]),
                        ([full], [crop], [dict(red, text="STP最大14消費")]), ([full], [crop], [dict(red, y=640)]),
                        ([dict(full, x=255)], [crop], [red]), ([full], [crop], [dict(red, x=135)]),
                        ([full, dict(full, text="遮蔽")], [crop], [red])):
            self.assertEqual(self.tiers(a, b, c), [])
        self.stage["stp"] = 48
        self.assertEqual(self.tiers([dict(full, text="STP最大48消費")], [dict(crop, text="STP最大8消費")],
                                    [dict(red, text="STP最大48消費")]), [])
        self.stage["stp"] = 114
        self.frame[:] = 0
        self.assertEqual(self.tiers([full], [crop], [red]), [])

    def test_rechecked_price_requires_the_same_fresh_row_before_dispatch(self):
        phone, verify = Mock(device="original", base=self.frame), Mock()
        phone.frame.return_value = self.frame
        self.enterContext(patch.object(stp, "balance", return_value=dict(stp=62, maximum=832, stones=220)))
        self.enterContext(patch.object(stp, "matches", return_value=True))
        save = self.enterContext(patch.object(stp, "save"))
        rows = [self.heading, self.price]
        first = [rows, [self.crop], [self.red]]
        for fresh, elapsed, error in (([dict(self.heading, x=275), self.price], 1, "screen_changed"),
                                      (rows, 3, "screen_stale"), (rows, 1, None)):
            state = dict(stage=self.stage["id"], cost=114, device="original", sent=[])
            self.read.side_effect = first + [fresh, [self.crop], [self.red]]
            with patch.object(stp.time, "monotonic", side_effect=[0, elapsed]):
                if error:
                    with self.assertRaisesRegex(stp.Halt, error):
                        stp.advance(phone, self.stage, [self.stage], {}, state, None, True, verify)
                    phone.touch.assert_not_called()
                    save.assert_not_called()
                    self.assertEqual(state["sent"], [])
                else:
                    stp.advance(phone, self.stage, [self.stage], {}, state, None, True, verify)
                    phone.touch.assert_called_once()
                    self.assertEqual(state["sent"], ["tier"])

    def test_missing_price_needs_a_strict_reference_and_two_new_independent_reads(self):
        phone, verify = Mock(device="original", base=self.frame), Mock()
        phone.frame.return_value = self.frame
        self.enterContext(patch.object(stp, "balance", return_value=dict(stp=62, maximum=832, stones=220)))
        self.enterContext(patch.object(stp, "matches", return_value=True))
        save = self.enterContext(patch.object(stp, "save"))
        full = dict(self.price, text="STP最大1］4消失全3戦")
        live = [[self.heading, full], [self.crop], [self.red], [self.red]]
        fragments = [[self.heading, dict(full, text="STP最大1】4所費全3戦")],
                     [dict(self.crop, text="STP最大］ロ4消費")], [self.red], [self.price]]
        prior = [[self.heading, self.price], [self.crop], [self.red]]
        conflict = [dict(self.red, text="STP最大124消費")]
        self.assertEqual(self.tiers([full], [self.crop], [self.red]), [])
        self.assertEqual(self.tiers(fragments[0][1:], fragments[1], fragments[2]), [])
        for reads, enabled, error in (
            (live + live[:2], True, "unconfirmed_price"),
            (live + [[dict(self.heading, y=508), self.price], *prior[1:]], True, "unconfirmed_price"),
            (live + prior, False, "inspect_only"),
            (live + prior + live[:2] + [conflict], True, "ambiguous_tier"),
            (live + prior + live[:3] + [conflict], True, "ambiguous_tier"),
            (live + prior + live, True, None),
            (fragments + fragments[:2], True, "unconfirmed_price"),
            (fragments + prior, False, "inspect_only"),
            (fragments + prior + live, True, "screen_changed"),
            (fragments + prior + fragments[:2] + [conflict, [self.price]], True, "ambiguous_tier"),
            (fragments + prior + fragments[:3] + [[dict(self.price, text="STP最大14消費")]], True, "ambiguous_tier"),
            (fragments + prior + fragments[:3] + [[dict(self.price, text="STP最大114消費全4戦")]], True, "ambiguous_tier"),
            (fragments[:2] + [[dict(self.red, text="STP最大114消費全03戦")], [self.price]], True, "ambiguous_tier"),
            (fragments + prior + fragments[:3] + [[self.price]*2], True, "ambiguous_tier"),
            (fragments + prior + fragments[:3] + [[dict(self.price, x=310)]], True, "ambiguous_tier"),
            (fragments + prior + fragments, True, None),
        ):
            self.read.reset_mock()
            phone.touch.reset_mock()
            save.reset_mock()
            self.read.side_effect = reads
            state = dict(stage=self.stage["id"], cost=114, device="original", sent=[])
            if error:
                with self.assertRaisesRegex(stp.Halt, error):
                    stp.advance(phone, self.stage, [self.stage], {}, state, None, enabled, verify)
                phone.touch.assert_not_called()
                save.assert_not_called()
                self.assertEqual(state["sent"], [])
            else:
                stp.advance(phone, self.stage, [self.stage], {}, state, None, enabled, verify)
                self.assertEqual(self.read.call_count, 11)
                if reads[0] == fragments[0]:
                    self.assertEqual(self.read.call_args.args[0].shape, (1200, 540))
                phone.touch.assert_called_once()
                self.assertEqual(state["sent"], ["tier"])

    def test_fragment_positions_cannot_override_price_or_hide_risk(self):
        full, crop = "STP最大7】56費（全2戦）", "STP最大］ロ56消費"
        self.assertTrue(stp._consistent_fragments(full, crop, "7856"))
        self.assertTrue(stp._consistent_fragments("STP最大2」8費", "STP最大］ロ8消費", "238"))
        for field in ("］ロ5", "］ロ556", "］ロ57", "］ロ５6", "］二56", "］円56", "］金56", "］石56",
                      "］-56", "］+56", "］.56", "］ 56", "］］56", "］ロロ6", "］￥56"):
            with self.subTest(field=field):
                self.assertFalse(stp._consistent_fragments(full, f"STP最大{field}消費", "7856"))
        for field in ("7】66費", "7】56払費", "7】56円費", "7】56入費", "7】56三費", "7】56費全2回",
                      "7】56費全0戦", "7】56費全2戦追加", "7】56費STP最大7856消費"):
            with self.subTest(field=field):
                self.assertFalse(stp._consistent_fragments("STP最大" + field, crop, "7856"))
        self.assertFalse(stp._consistent_fragments("STP最大7ロ56費", "STP最大7856消費", "7856"))
        self.assertFalse(stp._consistent_fragments("STP最大7】56費", "STP最大］ロ56費", "7856"))
        self.assertFalse(stp._consistent_fragments("STP最大】ロ費", "STP最大7］消費", "78"))

    def test_malformed_amount_is_not_treated_as_absent_when_there_is_a_conflict_or_sign(self):
        for text in ("STP最大14消費", "STP最大-14失", "STP最大￥14失", "STP最大1 14失", "STP最大1.14失",
                     "STP最大124所費全3戦", "STP最大124費"):
            self.read.side_effect = [[self.crop], [self.red], [self.red]]
            lines = [self.heading, dict(self.price, text=text)]
            self.assertEqual(stp.tier_hits(self.frame, [self.stage], lines, for_stage=self.stage["id"]), [])
        self.read.side_effect = [[self.crop], [self.red], [self.red]]
        lines = [self.heading, dict(self.price, text="STP最大1］4所費全3戦")]
        self.assertEqual(len(stp.tier_hits(self.frame, [self.stage], lines, for_stage=self.stage["id"])), 1)


class TestNamedTiers(TestCase):
    def setUp(self):
        self.frame = np.zeros((1200, 540, 3), np.uint8)
        self.stages = [dict(id=str(i), title="星空の試練", level=f"星空の試練【{level}】", stp=40, event=True)
                       for i, level in enumerate(("初級", "中級", "上級", "鬼級", "竜級"))]
        self.stage = self.stages[3]
        self.a = dict(text="星空の試練【", x=273, y=619, w=94, h=20)
        self.b = dict(text="鬼級】", x=363, y=622, w=71, h=15)
        self.price = dict(text="STP最大40消費（全3戦）", x=285, y=669, w=180, h=17)
        self.read = self.enterContext(patch.object(stp, "read"))
        self.enterContext(patch.object(stp, "badge_rows", return_value=[]))
        self.enterContext(patch.object(stp, "matches", return_value=True))

    def check(self, rows, expected=None, *, stages=None, stage=None):
        stages, stage = stages or self.stages, stage or self.stage
        self.read.reset_mock()
        self.read.side_effect = [rows, []]
        if expected is None:
            with self.assertRaisesRegex(stp.Halt, "unrecognized_view"):
                stp.choose(self.frame, self.frame, stage, stages, dict(sent=[]))
        else:
            self.assertEqual(stp.choose(self.frame, self.frame, stage, stages, dict(sent=[])), ("tier", expected))
        self.read.assert_called_once_with(self.frame)
        hits = stp.tier_hits(self.frame, stages, rows)
        self.assertEqual([r for item, r in hits if item["id"] == stage["id"]], [] if expected is None else [expected])
        self.assertEqual(self.read.call_count, 2)
        return hits

    def test_seek_requires_the_same_named_ordinary_shortage(self):
        yes = dict(text="YES", x=380, y=669)
        rows = [dict(text="スタミナ不足", y=510), dict(text="スタミナがありません", y=580),
                dict(text="スタミナを回復させますか", y=615), dict(text="NO", x=100, y=669), yes]
        header = [dict(text=self.stage["level"])]
        state = dict(sent=[], seek_shortage=True)
        self.read.side_effect = [rows, rows, header, header]
        self.assertEqual(stp.choose(self.frame, self.frame, self.stage, self.stages, state), ("shortage", yes))
        plain = dict(self.stage, level="星空の試練 鬼級")
        self.read.side_effect = [rows, rows, header, header]
        self.assertEqual(stp.choose(self.frame, self.frame, plain, [plain], state), ("shortage", yes))
        self.read.side_effect = [rows]
        with self.assertRaisesRegex(stp.Halt, "need_full_stage_name"):
            stp.choose(self.frame, self.frame, plain, self.stages + [plain], state)
        for reads in ([[]], [[dict(text=self.stage["level"], y=161)]], [[self.a, self.b, self.price]],
                      [rows[:1] + [dict(text="1日全回復無料残り1回", y=550)] + rows[3:]],
                      [rows, []], [rows, rows, []], [rows, rows, header, [dict(text=self.stages[0]["level"])]],
                      [rows, rows, header, header * 2], [rows[:-1], rows, header, header]):
            self.read.side_effect = reads
            with self.assertRaises(stp.Halt):
                stp.choose(self.frame, self.frame, self.stage, self.stages, state)
        self.read.side_effect = [rows]
        with self.assertRaisesRegex(stp.Halt, "need_full_stage_name"):
            stp.choose(self.frame, self.frame, dict(self.stage, level="星空の試練 金★1"), self.stages, state)

    def refill_rows(self, *body):
        return [dict(text="スタミナ不足", y=510), *(dict(text=text, y=550+35*i) for i, text in enumerate(body)),
                dict(text="ダンジョンを開始します", y=610), dict(text="よろしいですか", y=630),
                dict(text="NO", x=100, y=669), dict(text="YES", x=380, y=669)]

    def test_unknown_refill_reports_only_observed_literal_flags_and_never_dispatches(self):
        for body, flags in (
            ((), ()),
            (("private",), ()),
            (("竜石1個でスタミナを全回復",), ("stone_unit", "single_stone", "stamina_refill")),
            (("龍石を１個", "スタミナを回復"), ("stone_unit", "single_stone", "stamina_refill")),
            (("竜石10個",), ("stone_unit",)),
            (("竜石1", "個"), ("stone_unit",)),
            (("竜石－１個",), ("stone_unit", "signed_price")),
            (("竜石0.1個",), ("stone_unit", "decimal", "mixed_price")),
            (("竜石１．０個",), ("stone_unit", "decimal", "mixed_price")),
            (("竜石1個", "チケット1枚"), ("stone_unit", "mixed_price")),
            (("商品購入 竜石1個", "￥100"), ("stone_unit", "product", "payment", "mixed_price")),
            (("竜石1個", "コンティニュー"), ("stone_unit", "revival")),
        ):
            with self.subTest(body=body):
                self.read.reset_mock()
                self.read.side_effect = [self.refill_rows(*body), [dict(text=self.stage["level"])]]
                phone = Mock(device="original", base=self.frame)
                phone.frame.return_value = self.frame
                state = dict(stage=self.stage["id"], cost=self.stage["stp"], sent=["shortage"], device=phone.device)
                current = dict(stp=5, maximum=100, stones=20)
                verify, result = Mock(), {}
                with patch.object(stp, "balance", return_value=current), patch.object(stp, "save") as save:
                    with self.assertRaisesRegex(stp.Halt, "unrecognized_refill"):
                        stp.advance(phone, self.stage, self.stages, result, state, None, True, verify)
                expected = dict(current=current)
                if flags:
                    expected["refill_checks"] = dict.fromkeys(flags, True)
                self.assertEqual(result, expected)
                self.assertTrue(all(v is True for v in result.get("refill_checks", {}).values()))
                self.assertEqual(state["sent"], ["shortage"])
                self.assertEqual(self.read.call_count, 2)
                phone.frame.assert_called_once_with()
                verify.assert_not_called()
                save.assert_not_called()
                phone.touch.assert_not_called()

    def test_named_header_checks_both_bands_without_hint_and_keeps_branch_punctuation(self):
        stage = dict(self.stage, level="甲＆乙【鬼級】")
        stages = [stage, self.stages[0]]
        exact = [dict(text=stage["level"], y=112, h=20)]
        plain = [dict(text="甲&乙鬼級", y=160, h=20)]
        other = [dict(text=self.stages[0]["level"], y=160, h=20)]
        state, diagnostics = {}, {}
        self.read.side_effect = [[], plain]
        stp._check_named_header(self.frame, [], stage, stages, state, diagnostics, "base")
        self.assertEqual(state["header_band"], "departure")
        self.assertEqual(self.read.call_count, 2)
        self.read.reset_mock()
        self.read.side_effect = [exact]
        stp._check_named_header(self.frame, exact, stage, stages, state, diagnostics, "live")
        self.read.assert_called_once()
        self.assertEqual(self.read.call_args.args[0].shape[:2], (68, 714))
        for hint, reads, reason in (
                (plain, [], "other_band"), (exact + other, [], "multiple"),
                ([], [other, exact], "multiple"), ([], [[], []], "empty"),
                (exact, [exact + [dict(text="!")]], "trailing"),
                ([], [[], other], "other_level"), ([], [[], [dict(text="甲乙【鬼級】")]], "symbol_conflict"),
                ([dict(text="甲乙【鬼級】", y=118)], [], "symbol_conflict"),
                ([], [[], [dict(text="甲&乙】鬼級【")]], "wrap_conflict"),
                ([], [[], [dict(text="甲&乙【【鬼級")]], "wrap_conflict"),
                ([], [[], [dict(text="鬼級")]], "fragment"), ([], [[], [dict(text="他")]], "unknown")):
            self.read.side_effect = reads
            with self.assertRaisesRegex(stp.Halt, "need_full_stage_name"):
                stp._check_named_header(self.frame, hint, stage, stages, state, diagnostics, "fresh")
            self.assertEqual(diagnostics, dict(header_source="fresh", header_status=reason, header_joined=False))

    def test_named_header_allows_directional_brackets_only_around_the_exact_final_grade(self):
        stage = dict(self.stage, level="甲＆乙【鬼級】")
        hint = [dict(text=stage["level"], y=112, h=20)]
        for left, right in ("【】", "「」", "〔〕", "（）", "［］", "〈〉", "《》", "『』", "【)", ("", "】"), ("【", "")):
            line = dict(text=f"甲&乙{left}鬼級{right}", y=112, h=20)
            self.read.side_effect = [[line]]
            state = {}
            stp._check_named_header(self.frame, [line], stage, [stage], state, {}, "base")
            self.assertEqual(state, dict(header_band="departure"))
        for text, reason in (("甲&乙」鬼級【", "wrap_conflict"), ("甲&乙((鬼級", "wrap_conflict"),
                             ("甲&乙鬼級」」", "trailing"), ("甲&乙・鬼級", "separator"),
                             ("甲&乙〔鬼級〕!", "trailing"), ("甲乙〔鬼級〕", "symbol_conflict"),
                             ("甲+乙(鬼級)", "symbol_conflict"), ("甲&乙(鬼・級)", "symbol_conflict")):
            self.read.side_effect = [[dict(text=text)]]
            diagnostics = {}
            with self.assertRaisesRegex(stp.Halt, "need_full_stage_name"):
                stp._check_named_header(self.frame, hint, stage, [stage], {}, diagnostics, "live")
            self.assertEqual(diagnostics, dict(header_source="live", header_status=reason, header_joined=False))

    def test_named_header_only_joins_a_complete_adjacent_pair_in_one_band(self):
        stage = dict(self.stage, level="甲＆乙【鬼級】")
        stages = [stage, self.stages[0]]
        first = dict(text="甲&乙", x=55, y=200, w=120, h=510)
        last = dict(text="【鬼級】", x=180, y=246, w=155, h=468)
        hint = [dict(text="甲&乙【鬼級", y=116, h=20)]
        state, diagnostics = {}, {}
        for suffix in (last, dict(last, text="鬼級"), dict(last, text="〈鬼級〉")):
            self.read.reset_mock()
            self.read.side_effect = [[suffix, first]]
            stp._check_named_header(self.frame, hint, stage, stages, state, diagnostics, "base")
            self.assertEqual(state, dict(header_band="departure"))
            self.read.assert_called_once()
        for left, right, reason in (
                (dict(first, x=0), last, "partial_pair"), (first, dict(last, x=174), "partial_pair"),
                (first, dict(last, x=200), "partial_pair"), (first, dict(last, y=720), "partial_pair"),
                (first, dict(last, h=90), "partial_pair"), (first, dict(last, text="【鬼級"), "wrap_conflict"),
                (first, dict(last, text="【鬼級)"), "wrap_conflict"),
                (dict(first, text="甲乙"), last, "symbol_conflict")):
            self.read.side_effect = [[left, right]]
            with self.assertRaisesRegex(stp.Halt, "need_full_stage_name"):
                stp._check_named_header(self.frame, hint, stage, stages, state, diagnostics, "live")
            self.assertEqual(diagnostics, dict(header_source="live", header_status=reason,
                                               header_joined=reason != "partial_pair"))
        for reads in ([[first], [last]], [[], [first, last, dict(first, text="別")]],
                      [[dict(text=self.stages[0]["level"])], [first, last]]):
            self.read.side_effect = reads
            with self.assertRaisesRegex(stp.Halt, "need_full_stage_name"):
                stp._check_named_header(self.frame, [], stage, stages, state, diagnostics, "fresh")

    def test_named_shortage_only_accepts_a_single_literal_refill(self):
        stage = dict(self.stage, title="別の祭")
        state = dict(named_shortage="job", sent=["shortage"], header_band="preview")
        header = [dict(text=stage["level"])]
        ticket = ("全回復チケット残り3枚", "全回復チケット1枚でスタミナを全回復させて")
        for method, body in (("free", ("1日全回復無料残り1回", "スタミナを全回復させて")), ("ticket", ticket)):
            rows = self.refill_rows(*body)
            self.read.side_effect = [rows, header, []]
            self.assertEqual(stp.choose(self.frame, self.frame, stage, self.stages, state.copy()), (method, rows[-1]))
        for method, body in (("free", ("１日全回復無料残り１回", "スタミナを全回復させて")),
                             ("ticket", ("全回復チケット残り３枚", "全回復チケット１枚でスタミナを全回復させて"))):
            rows = self.refill_rows(*body)
            rows[-1]["text"] = "ＹＥＳ"
            self.read.side_effect = [rows, header, []]
            candidate = state.copy()
            step, target = stp.choose(self.frame, self.frame, stage, self.stages, candidate)
            self.assertEqual((step, target["text"]), (method, "YES"))
            self.assertEqual(candidate.get("tickets_before"), 3 if method == "ticket" else None)
        for amount in ("-1", "－１", "1.0", "１．０", "1 0", "2"):
            self.read.side_effect = [self.refill_rows(ticket[0], ticket[1].replace("1", amount))]
            with self.assertRaisesRegex(stp.Halt, "unrecognized_refill"):
                stp.choose(self.frame, self.frame, stage, self.stages, state.copy())
        self.read.side_effect = [self.refill_rows("全回復チケット残り１ ５枚", ticket[1])]
        with self.assertRaisesRegex(stp.Halt, "unrecognized_refill"):
            stp.choose(self.frame, self.frame, stage, self.stages, state.copy())
        for extra in ("復活", "商品", "竜石1個", "￥120", "1日全回復無料残り1回"):
            self.read.side_effect = [self.refill_rows(*ticket) + [dict(text=extra, y=603)]]
            with self.assertRaisesRegex(stp.Halt, "unrecognized_refill"):
                stp.choose(self.frame, self.frame, stage, self.stages, state.copy())

    def test_named_free_requires_complete_ordered_phrases_with_only_two_literal_ones(self):
        stage = dict(self.stage, title="別の祭")
        state = dict(named_shortage="job", sent=["shortage"], header_band="preview")
        header = [dict(text=stage["level"], y=160, h=20)]
        daily, left, restore = "1日全回復無料", "残り1回", "スタミナを全回復させて"

        def panel(*parts):
            rows = self.refill_rows()
            return header + rows[:1] + [dict(text=text, y=y) for text, y in zip(parts, (550, 566, 585))] + rows[1:]

        for parts in ((daily + "！（" + left + "）", restore), (daily, left, restore),
                      (daily + left + "、" + restore,), ("１日全回復無料：", "残り１回。", restore)):
            rows = panel(*parts)
            self.read.side_effect = [rows, header]
            self.assertEqual(stp.choose(self.frame, self.frame, stage, self.stages, state.copy()), ("free", rows[-1]))
            self.assertTrue(stp._inspect_refill(rows)["free_body"])
        for parts in (("①日全回復無料" + left, restore), (daily, "残り-1回", restore),
                      (daily, "残り１．０回", restore), (daily, "残り１ １回", restore),
                      (daily, "残り①回", restore), (daily + "（" + left + ")", restore),
                      (daily, "残り", "1回" + restore), (daily, restore, left), (daily, left, restore + "竜石"),
                      (daily, left, restore + "チケット"), (daily, left, restore + "商品")):
            rows = panel(*parts)
            self.read.side_effect = [rows]
            with self.assertRaisesRegex(stp.Halt, "unrecognized_refill"):
                stp.choose(self.frame, self.frame, stage, self.stages, state.copy())
            self.assertNotIn("free_body", stp._inspect_refill(rows))
        checks = stp._inspect_refill(self.refill_rows(daily + "★" + left, restore))
        self.assertTrue(all(checks[k] for k in ("free_daily", "free_remaining", "free_restore", "free_legacy")))
        self.assertNotIn("free_body", checks)

    def test_refill_inspection_distinguishes_ticket_counts_from_other_units(self):
        rows = self.refill_rows("全回復チケット残り３枚", "全回復チケット１枚でスタミナを全回復させて")
        checks = stp._inspect_refill(rows)
        self.assertTrue(all(checks[key] for key in ("ticket_unit", "ticket_body", "panel_title", "panel_buttons",
                                                    "start_pair", "named_panel")))
        self.assertNotIn("other_price", checks)
        self.assertNotIn("extra_rows", checks)
        mixed = stp._inspect_refill(rows + [dict(text="竜石1個 商品", y=560)])
        self.assertTrue(all(mixed[key] for key in ("product", "stone_unit", "ticket_body", "extra_rows", "other_price")))
        self.assertNotIn("named_panel", mixed)
        self.assertNotIn("single_stone", mixed)
        self.assertTrue(all(value is True for value in mixed.values()))
        self.assertEqual(stp._inspect_refill([]), {})

    def test_known_refills_do_not_collect_unknown_refill_flags(self):
        for method, body in (("free", ("1日全回復無料残り1回", "スタミナを全回復させて")),
                             ("ticket", ("全回復チケット残り3枚", "全回復チケット1枚でスタミナを全回復させて"))):
            rows = self.refill_rows(*body)
            self.read.side_effect = [rows, [dict(text=self.stage["level"])]]
            state, result = dict(sent=["shortage"]), {}
            step = stp.choose(self.frame, self.frame, self.stage, self.stages, state, result)
            self.assertEqual(step, (method, rows[-1]))
            self.assertEqual(result, {})

    def test_selection_keeps_all_named_anchors_before_price_filtering(self):
        rows = [dict(self.a, text=stage["level"], y=274+115*i) for i, stage in enumerate(self.stages)]
        self.read.return_value = []
        selection = []
        self.assertEqual(stp.tier_hits(self.frame, self.stages, rows, selection=selection), [])
        self.assertEqual(selection, [(stage["id"], 304+115*i, "label") for i, stage in enumerate(self.stages)])

    def test_same_price_rows_use_the_full_name_and_wider_original_box(self):
        rows = [self.b, self.price, self.a]
        for i, stage in enumerate(self.stages):
            if stage != self.stage:
                y = 274 + 115*i
                rows.extend([dict(self.a, y=y, text=stage["level"]), dict(self.price, y=y+50)])
        hits = self.check(rows, self.a)
        self.assertEqual([(item["id"], item["stp"]) for item, _ in hits], [(s["id"], 40) for s in self.stages])
        right = dict(self.b, x=352, w=92)
        self.check([dict(self.a, w=75), right, self.price], right)
        whole = dict(self.a, text=self.stage["level"])
        self.check([whole, self.price], whole)

    def test_ambiguous_or_incomplete_rows_are_rejected_before_price_selection(self):
        a, b, price = self.a, self.b, self.price
        wrong = dict(price, y=554, text="STP最大10消費全3戦")
        for rows in ([a, b], [dict(a, w=5), dict(b, x=a["x"]), price],
                     [a, b, price, price], [a, b, price, dict(price, text="STP最大50消費全3戦")],
                     [a, b, price, dict(a, y=504, text=self.stage["level"]), wrong],
                     [a, b, price, dict(a, y=504), dict(b, y=507), wrong],
                     [a, b, price, dict(b, x=440, text="別")], [a, b, dict(price, x=120)],
                     [a, b, dict(price, y=657)], [a, b, dict(price, y=685)],
                     [a, b, dict(price, text="STP最大4,0消費全3戦")], [a, b, dict(price, text="STP最大40消費全")]):
            self.check(rows)
        for change in (dict(x=402), dict(x=305), dict(y=633), dict(h=9), dict(text="別の鬼級】")):
            self.check([a, dict(b, **change), price])

    def test_one_price_cannot_support_another_heading_or_a_known_fragment(self):
        rows = [self.a, self.b, self.price]
        competing = [*rows, dict(self.a, y=631, text=self.stages[0]["level"])]
        self.check(competing)
        self.check(competing, stage=self.stages[0])
        for part in (self.a, self.b):
            other = dict(self.stage, id="other", level=part["text"])
            self.check(rows, stages=[self.stage, other])
            self.check(rows, stages=[self.stage, other], stage=other)

    def test_named_fragments_must_identify_one_active_event_without_opposing_evidence(self):
        rows = [self.a, self.b, self.price]
        for change in (dict(expired=True), dict(unlock=2), dict(until="2000-01-01T00:00:00+00:00"),
                       dict(title="別の試練"), dict(title=self.stage["level"]), dict(title="")):
            stage = self.stage | change
            self.check(rows, stages=[stage], stage=stage)
        other = dict(self.stage, id="other", title="別の試練")
        for level in (self.a["text"], self.b["text"], self.stage["level"]):
            self.check(rows, stages=[self.stage, dict(other, level=level)])
        other["level"] = "別の試練【中級】"
        self.check([*rows, dict(self.a, y=190, text=other["title"])], stages=[self.stage, other])


class TestRefillRead(TestCase):
    def setUp(self):
        self.state = dict(stage="level", cost=30, sent=["tier"], device="original")
        self.result = {}
        self.phone = Mock(device="original")
        self.phone.frame.side_effect = [np.full((1200, 540), i, np.uint8) for i in (1, 2, 2)]
        self.verify = Mock()
        self.balance = self.enterContext(patch.object(stp, "balance", return_value=dict(stp=5, maximum=100, stones=20)))
        self.choose = self.enterContext(patch.object(stp, "choose", return_value=("intro", "ok")))
        self.save = self.enterContext(patch.object(stp, "save"))
        self.enterContext(patch.object(stp, "matches", return_value=True))

    def advance(self):
        stp.advance(self.phone, dict(id="level", stp=30), [], self.result, self.state, None, True, self.verify)

    def test_retry_intro_uses_new_frame_then_verifies_once(self):
        def choose(frame, base, stage, stages, state, diagnostics):
            if frame[0, 0] == 1:
                state["subtitle"] = "discard"
                raise stp.Halt("unrecognized_intro")
            self.assertNotIn("subtitle", state)
            return "intro", "ok"

        self.choose.side_effect = choose
        self.advance()
        self.assertEqual(self.result["read_retries"], [dict(sent=1, phase="choose", reason="unrecognized_intro")])
        self.assertEqual(self.phone.frame.call_count, 3)
        self.verify.assert_called_once_with()
        self.phone.touch.assert_called_once_with("ok")

    def test_retry_exhausted_before_dispatch(self):
        self.choose.side_effect = stp.Halt("unrecognized_intro")
        self.balance.side_effect = [self.balance.return_value, subprocess.TimeoutExpired("ocr", 10)]
        with self.assertRaises(subprocess.TimeoutExpired):
            self.advance()
        self.assertNotIn("current", self.result)
        self.assertEqual(self.phone.frame.call_count, 2)
        self.save.assert_not_called()
        self.phone.touch.assert_not_called()

    def test_balance_retry_does_not_retry_dispatch(self):
        self.balance.side_effect = [subprocess.TimeoutExpired("ocr", 10), self.balance.return_value, self.balance.return_value]
        self.phone.touch.side_effect = subprocess.TimeoutExpired("dispatch", 10)
        with self.assertRaises(subprocess.TimeoutExpired):
            self.advance()
        self.assertEqual(self.result["read_retries"], [dict(sent=1, phase="balance", reason="TimeoutExpired")])
        self.assertTrue(self.state["uncertain"])
        self.phone.touch.assert_called_once_with("ok")


class TestClosedRefill(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.source, self.resume = str(uuid4()), str(uuid4())
        self.path = self.root / f"stp-{self.source}.json"
        self.state = dict(stage="level", cost=30, job_id=self.resume, nonce="retry", sent=["shortage", "free"],
                          device="original", before=dict(stp=5, maximum=100, stones=20))
        self.path.write_text(json.dumps(self.state))
        self.after = dict(stp=72, maximum=100, stones=20)
        now = datetime.now(timezone.utc)

        def stamp(minutes):
            return (now - timedelta(minutes=minutes)).isoformat()

        job = dict(action="run", active=False, phase="off", count=1, id="level")
        self.original = dict(job, job_id=self.source, result="incomplete", created=stamp(9), updated=stamp(8),
                             incidents=[dict(phase="menu", has_image=True, incident_id=1)])
        self.run = dict(job, job_id=self.resume, result="success", done=1, victories=1, created=stamp(7),
                        updated=stamp(1), moreIncidents=False,
                        incidents=[dict(created=stamp(2), phase="results", has_image=True, incident_id=2)])
        self.scope = dict(sync_role=True, original_device_available=True, all_stages=True,
                          stages=[dict(id="level", stp=30)])
        self.status = dict(blockers=[], recent=[self.run, self.original])
        self.frame = np.random.default_rng(3).integers(0, 250, (1200, 540, 3), dtype=np.uint8)
        self.enterContext(patch.object(stp, "decode", return_value=self.frame))
        self.enterContext(patch.object(stp, "read_stats", return_value={"stones": 20}))
        self.enterContext(patch.object(stp.time, "sleep"))
        self.balance = self.enterContext(patch.object(stp, "balance", side_effect=stp.Halt("stp_unclear")))
        self.phone = self.enterContext(patch.object(stp, "Phone"))
        self.phone.return_value.device = "original"
        self.phone.return_value.frame.return_value = self.frame

    def request(self, method, **params):
        if method == "get_job_screenshot":
            return {"jpeg": b"frame"}
        if method == "get_job_log":
            return {self.source: self.original, self.resume: self.run}[params["job_id"]]
        return {"get_test_scope": self.scope, "get_test_diagnostics": self.status}[method]

    def recover(self):
        return stp.recover(self.request, self.root, self.source, "retry", False)

    def loss_menu(self):
        self.run["victories"] = 0
        last = self.run["incidents"][0]
        last.update(phase="loss_return", decisions=[dict(model="local", action="finish", outcome="proposed",
                                                         called=False, reason="memory_hit")])
        return last

    def return_view(self, *, previous=None, sync=None, device="original", changed=False, intervening=False,
                    source=None, stamina=72):
        run = dict(self.run, result="incomplete", done=0, victories=0, worker_control="vmos_session_v1")
        run.update(source or {})
        first = dict(job_id=str(uuid4()), action="sync", active=False, phase="off", result="incomplete",
                     resultFrom=self.resume, returnClaim="unclaimed", created=run["updated"], updated=run["updated"])
        last = dict(first, job_id=str(uuid4()), result="success", returnClaim="claimed")
        rows = [last, run]
        if previous is not None:
            first.update(previous)
            last["returnAfter"] = first["job_id"]
            rows.insert(1, first)
        last.update(sync or {})
        if intervening:
            rows.insert(1, self.original)
        jobs = {row["job_id"]: row for row in rows}
        reads = []

        def scope(salt, phone):
            return dict(self.scope, device_proof=dict(salt=salt, digest=stp.device_digest(salt, phone)))

        def request(method, **params):
            if method == "get_test_scope":
                return scope("b"*32, device)
            if method == "get_test_diagnostics":
                return dict(recent=rows)
            if method == "get_job_log":
                row = jobs[params["job_id"]]
                if row is run:
                    self.assertEqual(params, dict(job_id=self.resume, inspect_frames=True, metadata_only=True))
                if row is last:
                    reads.append(row)
                    if changed and len(reads) > 1:
                        return dict(row, returnClaim="unclaimed")
                return row
            self.assertEqual((method, params), ("get_job_screenshot", dict(job_id=self.resume, incident_id=2)))
            return dict(jpeg=b"frame")

        with (patch.object(stp, "read", return_value=[]), patch.object(stp, "marker_evidence", return_value={}),
              patch.object(stp, "visible_tiers", return_value=[]),
              patch.object(stp, "observed_balance", side_effect=[self.after, dict(self.after, stp=stamina)])):
            return stp.live_view(request, self.root, scope("a"*32, "original"), last)

    def test_return_reference_requires_adjacent_unclaimed_sync_and_same_device(self):
        for options in ({}, dict(sync=dict(result="incomplete")), dict(previous={})):
            self.assertEqual(self.return_view(**options)["stp"], 72)
        for options in (dict(previous=dict(returnClaim="claimed")), dict(previous=dict(returnClaim=False)),
                        dict(previous=dict(resultFrom=self.source)), dict(previous=dict(result="success")),
                        dict(sync=dict(resultFrom="bad")), dict(sync=dict(result="error")),
                        dict(sync=dict(phase="paused")), dict(sync=dict(created=self.run["created"])),
                        dict(source=dict(worker_control=None)), dict(device="other"), dict(changed=True),
                        dict(intervening=True)):
            with self.subTest(options=options):
                view = self.return_view(**options)
                self.assertIn("error", view)
                self.assertNotIn("stp", view)
        with patch.object(stp, "_live_overflow") as overflow, patch.object(stp, "check") as check:
            self.assertEqual(self.return_view(stamina=110)["error"], "stp_unclear")
            overflow.assert_not_called()
            check.assert_not_called()

    def test_required_seek_cannot_fall_back_to_ordinary_recovery(self):
        self.path.write_text(json.dumps(dict(nonce="retry", sent=[])))
        for change in ({}, dict(seek_shortage=1), dict(seek_shortage=False)):
            self.original.update(change)
            result = stp.recover(self.request, self.root, self.source, "retry", True, require_seek=True)
            self.assertEqual(result["status"], "job_changed")
        self.phone.assert_not_called()

    def test_ordinary_shortage_uses_original_and_live_unique_names_before_both_inputs(self):
        self.original.update(victories=0, sent=0, done=0, usage_total=dict(battle_ms=0))
        self.status["recent"] = [self.original]
        stage = self.scope["stages"][0]
        stage.update(event=True, title="祭", level="甲【鬼級】")
        other = dict(stage, id="other", level="乙【鬼級】")
        self.scope["stages"].append(other)
        self.path.write_text(json.dumps(dict(nonce="retry", sent=[])))
        self.balance.side_effect = None
        self.balance.return_value = self.state["before"]
        phone = self.phone.return_value
        phone.capture.return_value = phone.base = self.frame
        phone.touch.return_value = "task"
        head = [dict(text="甲 【鬼級】")]
        wrong = [dict(text=other["level"])]
        title = dict(text="スタミナ不足", y=510)
        buttons = [dict(text="NO", x=100, y=669), dict(text="YES", x=380, y=669, w=56, h=30)]
        rows = [title, dict(text="スタミナがありません", y=580), dict(text="スタミナを回復させますか？", y=615), *buttons]
        refill = [title, dict(text="1日全回復無料残り1回", y=550), dict(text="スタミナを全回復させて", y=585),
                  dict(text="ダンジョンを開始します", y=610), dict(text="よろしいですか？", y=630), *buttons]
        for panel in (rows, refill):
            panel.insert(0, dict(text="甲鬼級", y=116, h=20))
        with (patch.object(stp, "visible_tiers", return_value=[]), patch.object(stp, "read") as read,
              patch.object(stp, "Reader") as reader, patch.object(stp, "SkillReader") as skills):
            reader.return_value.read.return_value = None
            skills.return_value.battle_indicators.return_value = {}

            def recover(*reads):
                read.side_effect = reads
                return stp.recover(self.request, self.root, self.source, "retry", True)["status"]

            self.assertEqual(recover(), "invalid_device_proof")
            self.scope["device_proof"] = dict(salt="a" * 32, digest=stp.device_digest("a" * 32, "original"))
            other["level"] = "甲 鬼級"
            self.assertEqual(recover(), "need_full_stage_name")
            other["level"] = wrong[0]["text"]
            self.assertEqual(recover(rows, refill), "unrecognized_shortage")
            for bad in ([], wrong, head * 2, head + wrong, [dict(text="甲】鬼級【")]):
                self.assertEqual(recover(rows, rows, bad), "need_full_stage_name")
                self.assertEqual(recover(rows, rows, head, bad), "need_full_stage_name")
                self.assertEqual(recover(rows, rows, head, head, rows, bad), "need_full_stage_name")
            phone.touch.assert_not_called()
            self.assertEqual(recover(rows, rows, head, head, rows, head, refill, head, refill, wrong), "need_full_stage_name")
            self.assertEqual(json.loads(self.path.read_text())["sent"], ["shortage"])
            receipt = self.path.read_bytes()
            with (patch.object(stp, "save") as save, patch.object(stp, "settle") as settle,
                  patch.object(stp, "handoff") as handoff, patch.object(stp, "attach") as attach):
                for marker in ("attaching", "task", "uncertain"):
                    self.path.write_text(json.dumps(dict(json.loads(receipt), **{marker: True})))
                    read.reset_mock()
                    self.assertEqual(self.recover()["status"], "inspect_only")
                    read.assert_not_called()
                self.path.write_bytes(receipt)
                read.side_effect = [refill, head]
                inspected = self.recover()
                self.assertEqual(inspected["status"], "inspect_only")
                self.assertEqual(inspected["view"], "free")
                self.assertTrue(inspected["refill_checks"]["free_body"])
                read.side_effect = [refill[:2] + [dict(text="竜石1個でスタミナを全回復", y=560)] + refill[4:]]
                inspected = self.recover()
                self.assertEqual(inspected["status"], "unrecognized_refill")
                self.assertTrue(inspected["refill_checks"]["single_stone"])
                self.assertEqual(inspected["sent"], ["shortage"])
                self.assertEqual(self.path.read_bytes(), receipt)
                self.assertEqual(phone.touch.call_count, 1)
                for operation in (save, settle, handoff, attach):
                    operation.assert_not_called()
            self.assertEqual(recover(refill, head, refill, head), "verify_departure")
            self.assertEqual(recover(), "verify_departure")
            self.assertEqual(json.loads(self.path.read_text())["sent"], ["shortage", "free"])
            self.assertEqual(phone.touch.call_count, 2)

    def test_seek_does_not_restart_or_repeat_a_refill_while_verifying_departure(self):
        self.original.update(seek_shortage=True, victories=0, sent=0, done=0, usage_total=dict(battle_ms=0))
        self.status["recent"] = [self.original]
        self.scope["stages"][0].update(event=True, title="試練", level="試練【鬼級】")
        self.path.write_text(json.dumps(dict(nonce="retry", sent=[])))
        self.balance.side_effect = None
        self.balance.return_value = self.state["before"]
        phone = self.phone.return_value
        phone.capture.return_value = phone.base = self.frame
        phone.touch.return_value = "task"
        with (patch.object(stp, "Reader") as reader, patch.object(stp, "SkillReader") as skills,
              patch.object(stp, "choose", side_effect=[("intro", {}), ("shortage", {}), ("free", {})])):
            reader.return_value.read.return_value = None
            skills.return_value.battle_indicators.return_value = {}

            def recover():
                return stp.recover(self.request, self.root, self.source, "retry", True)

            self.assertEqual(recover()["status"], "invalid_device_proof")
            self.phone.assert_not_called()
            self.scope["device_proof"] = dict(salt="a" * 32, digest=stp.device_digest("a" * 32, "original"))
            self.assertEqual(recover()["status"], "unexpected_transition")
            phone.touch.assert_not_called()
            reader.return_value.read.return_value = True
            result = recover()
            self.assertEqual(result["status"], "verify_departure")
            self.assertEqual(result["sent"], ["shortage"])
            reader.return_value.read.return_value = None
            for _ in range(2):
                result = recover()
                self.assertEqual(result["status"], "verify_departure")
                self.assertEqual(result["sent"], ["shortage", "free"])
                self.assertEqual(phone.touch.call_count, 2)

    def test_seek_handoff_requires_fresh_matching_proof_then_reuses_pinned_nonce(self):
        self.original["victories"] = 0
        self.status["recent"] = [self.original]
        state = dict(self.state, seek_shortage=True)
        state.pop("job_id")
        result = dict(source_job=self.source)
        phone = self.phone.return_value
        args = (phone, self.request, dict(id="level"), result, state, self.path)
        with patch.object(stp, "Reader") as reader, patch.object(stp, "SkillReader"):
            reader.return_value.read.return_value = True
            with self.assertRaisesRegex(stp.Halt, "invalid_device_proof"):
                stp.handoff(*args)
            self.scope["device_proof"] = dict(salt="b" * 32, digest=stp.device_digest("b" * 32, "other"))
            with self.assertRaisesRegex(stp.Halt, "device_changed"):
                stp.handoff(*args)
            self.assertNotIn("attaching", state)
            self.scope["device_proof"]["digest"] = stp.device_digest("b" * 32, "original")
            request = Mock(side_effect=[self.status, self.scope, {}])
            with self.assertRaisesRegex(stp.Halt, "resume_unconfirmed"):
                stp.handoff(phone, request, *args[2:])
        start = call("start_test_run", stage_id="level", nonce="retry", rounds=1, seek_shortage=True)
        self.assertEqual(request.call_args_list, [call("get_test_diagnostics"), call("get_test_scope"), start])
        self.status["recent"] = [dict(self.run, active=True), self.original]
        for reply, expected in ((dict(self.run, job_id=str(uuid4())), "resume_unconfirmed"),
                                (self.run, "battle_attached")):
            request = Mock(side_effect=[self.status, reply])
            receipt = stp.recover(request, self.root, self.source, "retry", True, require_seek=True)
            self.assertEqual(receipt["status"], expected)
            self.assertEqual(request.call_args_list, [call("get_test_diagnostics"), start])

    def test_free_completion_rechecks_the_same_panel_then_retries_only_the_worker_intent(self):
        self.original.update(victories=0)
        self.status["recent"] = [self.original]
        self.scope["device_proof"] = dict(salt="a"*32, digest=stp.device_digest("a"*32, "original"))
        stage = self.scope["stages"][0]
        stage.update(event=True, title="祭", level="甲【鬼級】")
        state = dict(self.state, named_shortage=self.source, header_band="departure", level=stage["level"])
        del state["job_id"]
        phone = self.phone.return_value
        phone.capture.return_value = phone.base = self.frame
        head = dict(text=stage["level"], x=120, y=114, w=150, h=20)
        title = dict(head, text="スタミナ回復", y=520)
        done = dict(head, text="スタミナが全回復しました！", y=564)
        tail = dict(head, text="不明", y=640)
        rows = [head, title, done, tail]
        hole = np.array([(90, 500), (450, 500), (450, 735), (90, 735)], dtype=np.int32)
        full = dict(state["before"], stp=105)
        self.balance.side_effect = None
        args = (phone, self.request, stage, dict(source_job=self.source), state, self.path)
        with (patch.object(stp, "Reader") as reader, patch.object(stp, "SkillReader") as skills,
              patch.object(stp, "read") as read, patch("portal.transfer_screen.red_boxes", return_value=[]),
              patch("portal.transfer_screen.completion_panels", return_value=[(None, hole, None)]),
              patch("portal.targets.infer_button") as infer):
            reader.return_value.read.return_value = None
            skills.return_value.battle_indicators.return_value = {}
            infer.return_value.target_box = ()
            for bad in (dict(full, stones=19), dict(full, stp=75)):
                self.balance.return_value = bad
                with self.assertRaisesRegex(stp.Halt, "verify_departure"):
                    stp.handoff(*args)
            read.assert_not_called()
            self.balance.return_value = full
            depart = dict(head, text="出発する", x=52, y=1097)
            lobby = dict(head, text="メンバー募集中", y=225)
            for message in ("OK", "閉じる", "画面をタップして閉じる", "不明"):
                read.side_effect = [[head, dict(title, text="無料スタミナ回復"), done,
                                     dict(tail, text=message), depart, lobby], [head]]
                evidence = []
                stp._refill_view(self.frame, stage, [stage], state, evidence=evidence)
                self.assertEqual(len(evidence), 1)
            self.assertEqual(stp._refill_center(self.frame, [dict(title, text="無料"), done])["center"], "refill_done")
            infer.assert_not_called()
            for bad in ([head, done, tail], [*rows, tail], [*rows, dict(tail, text="YES")],
                        [*rows, dict(tail, text="復活")], [*rows, dict(tail, text="もう一度使用しますか？")],
                        [*rows, dict(tail, text="OK"), dict(tail, text="閉じる")]):
                read.side_effect = [rows, [head], bad, [head]]
                with self.assertRaisesRegex(stp.Halt, "verify_departure"):
                    stp.handoff(*args)
            self.assertNotIn("attaching", state)
            read.side_effect = [rows, [head], rows, [head]]
            request = Mock(side_effect=[self.scope, self.status, {}])
            with self.assertRaisesRegex(stp.Halt, "resume_unconfirmed"):
                stp.handoff(phone, request, *args[2:])
        saved = json.loads(self.path.read_text())
        self.assertEqual(saved["pre_departure"], full)
        self.assertEqual(saved["sent"], ["shortage", "free"])
        self.assertNotIn("after", saved)
        start = call("start_test_run", stage_id="level", nonce="retry", rounds=1, refill_done_from=self.source)
        self.assertEqual(request.call_args_list[-1], start)
        self.status["recent"] = [self.run, self.original]
        request = Mock(side_effect=[self.status, self.run])
        receipt = stp.recover(request, self.root, self.source, "retry", True)
        self.assertEqual((receipt["status"], receipt["job_id"]), ("worker_attached", self.resume))
        self.assertEqual(request.call_args_list, [call("get_test_diagnostics"), start])
        phone.touch.assert_not_called()

    def dismissal(self):
        menu = dict(self.original["incidents"][0], attempts=0, created=self.run["updated"],
                    decisions=[dict(model="local", action="stop", outcome="failed", called=False, reason="menu_unverified")])
        event = dict(menu, phase="event_run", attempts=1, incident_id=2,
                     decisions=[dict(model="agent", action="tap", outcome="proposed", called=True, reason="")])
        return dict(refill_stop="dismissal", incidents=[menu, event], moreIncidents=False,
                    usage_total=dict(calls=1, navigation=1, images_sent=1, micro_usd=12339, unpriced=0))

    def test_paid_proposal_only_resumes_when_rejected_before_any_input(self):
        failed = self.dismissal()
        for stop in stp.REFILL_DISMISSALS:
            self.assertTrue(stp._unspent_stop(dict(failed, refill_stop=stop)))
        menu, event = failed["incidents"]
        for bad in (dict(refill_stop="panel"), dict(refill_stop="pre_input"), dict(moreIncidents=True),
                    dict(incidents=[menu]), dict(incidents=[menu, event, event]),
                    dict(incidents=[menu, dict(event, decisions=[dict(event["decisions"][0], outcome="sent")])]),
                    dict(incidents=[dict(menu, attempts=1), event])):
            self.assertFalse(stp._unspent_stop(dict(failed, **bad)))
        for counts in (dict(calls=2), dict(images_sent=0), dict(unpriced=1), dict(navigation=0)):
            self.assertFalse(stp._unspent_stop(dict(failed, usage_total=failed["usage_total"] | counts)))

    def test_explicit_worker_resume_requires_a_stable_unspent_panel_and_reuses_one_intent(self):
        nonce, child = uuid4(), str(uuid4())
        self.run.update(result="incomplete", worker_version="a"*64, worker_control="vmos_session_v1",
                        done=0, victories=0, sent=0, verified=0, recovery_inputs=0, refill_stop="panel")
        self.scope["device_proof"] = dict(salt="a"*32, digest=stp.device_digest("a"*32, "original"))
        self.scope["stages"][0].update(level="甲")
        full = dict(self.state["before"], stp=105)
        state = dict(self.state, nonce=str(nonce), named_shortage=self.source, refill_done_from=self.source,
                     level="甲", header_band="preview", attaching=True, pre_departure=full, after=full,
                     observed_at=self.run["updated"], after_source="retained_menu", entry="unknown", charge="unknown")
        self.path.write_text(json.dumps(state))
        self.balance.side_effect = None
        self.balance.return_value = full
        next_run = dict(self.run, job_id=child, active=True)
        start = Mock(return_value={})

        def send(method, **kw):
            if method == "start_test_run":
                return start(**kw)
            if method == "get_job_log" and kw["job_id"] == child:
                return next_run
            return self.request(method, **kw)

        def resume(prior=self.resume, use=False):
            return stp.recover(send, self.root, self.source, str(nonce), use, resume_from=prior)["status"]

        self.assertEqual(resume(None, True), "refill_observed")
        self.assertEqual(resume(self.source), "resume_unconfirmed")
        self.assertEqual(resume(use=True), "resume_unconfirmed")
        for bad in (dict(refill_stop="pre_input"), dict(refill_stop="dismissal"), dict(refill_stop="interrupted"),
                    dict(recovery_inputs=1), dict(verified=1), dict(active=True), dict(id="other"), dict(done=1)):
            with patch.dict(self.run, bad):
                self.assertEqual(resume(), "resume_unconfirmed")
        with patch.dict(self.status, recent=[next_run, self.run, self.original]):
            self.assertEqual(resume(), "job_changed")
        with patch.dict(self.scope["stages"][0], level="乙"):
            self.assertEqual(resume(), "stage_changed")
        self.phone.assert_not_called()
        with patch.object(stp, "_refill_view") as view:
            self.balance.return_value = dict(full, stones=19)
            self.assertEqual(resume(), "verify_departure")
            self.balance.return_value = full
            self.assertEqual(resume(), "verify_departure")
            start.assert_not_called()
            self.assertEqual(json.loads(self.path.read_text()), state)
            view.side_effect = lambda *args, evidence: evidence.append(((10, 20, 50, 40), "done"))
            self.assertEqual(resume(), "resume_unconfirmed")
            self.assertEqual(json.loads(self.path.read_text()), dict(state, resume_pending=self.resume))
        self.status["recent"].insert(0, next_run)
        start.return_value = next_run
        self.phone.reset_mock()
        self.assertEqual(resume(None), "refill_observed")
        self.assertEqual(resume(), "worker_attached")
        self.assertEqual(resume(), "worker_attached")
        with patch.dict(next_run, active=False, refill_stop="activity"):
            self.assertEqual(resume(child), "resume_unconfirmed")
        self.phone.assert_not_called()
        self.assertEqual(start.call_args_list, [call(stage_id="level", nonce=str(uuid5(nonce, "stp")),
                                                     rounds=1, refill_done_from=self.resume)]*2)
        receipt = json.loads(self.path.read_text())
        self.assertEqual((receipt["job_id"], receipt["worker_nonce"], receipt["nonce"]),
                         (child, str(uuid5(nonce, "stp")), str(nonce)))
        self.assertEqual(receipt["sent"], state["sent"])
        self.assertEqual(receipt["handoffs"][self.resume]["after"], full)
        self.assertNotIn("after", receipt)
        next_run.update(active=False, **self.dismissal())
        newer = str(uuid4())
        start.return_value = dict(next_run, job_id=newer, active=True)
        with patch.object(stp, "_refill_view", side_effect=view.side_effect):
            self.assertEqual(resume(child), "worker_attached")
        start.assert_called_with(stage_id="level", nonce=str(uuid5(uuid5(nonce, "stp"), "stp")),
                                 rounds=1, refill_done_from=child)
        self.assertEqual(resume(), "worker_attached")
        self.assertEqual(start.call_count, 3)
        self.assertEqual(json.loads(self.path.read_text())["handoffs"][child]["job_id"], newer)
        self.phone.return_value.touch.assert_not_called()

    def test_pre_departure_refill_does_not_prove_entry_or_charge(self):
        self.original.update(done=0, sent=0, verified=0, victories=0, usage_total=dict(battle_ms=0))
        self.run.update(sent=2, verified=1, usage_total=dict(battle_ms=9000), plays_truncated=False,
                        plays=[dict(round=1, seq=1, outcome="seen_on_field"), dict(round=1, seq=2, outcome="unverified")])
        start = dict(stp=33, maximum=832, stones=220)
        full = dict(start, stp=865)
        state = dict(self.state, refill_done_from=self.source, named_shortage=self.source,
                     before=start, cost=138, pre_departure=full, attaching=True, level="甲", header_band="preview")
        self.balance.side_effect = None
        for value, charge in ((865, "no_debit_observed"), (727, "compatible"), (730, "compatible"), (780, "unknown")):
            self.path.write_text(json.dumps(state))
            self.balance.return_value = dict(full, stp=value)
            receipt = self.recover()
            self.assertTrue(receipt["refill_observed"])
            self.assertEqual(receipt["pre_departure"], full)
            self.assertEqual((receipt["entry"], receipt["charge"]), ("returned", charge))
            self.assertEqual(receipt["status"], "recovered" if charge == "compatible" else "refill_observed")
            with patch.object(stp, "menu_frame", side_effect=AssertionError):
                self.assertEqual(self.recover()["charge"], charge)
        self.balance.return_value = dict(full, stp=727)
        for changes in (dict(verified=0), dict(usage_total=dict(battle_ms=0)), dict(done=0), dict(plays=[]),
                        dict(incidents=[dict(self.run["incidents"][0], phase="menu")])):
            self.path.write_text(json.dumps(state))
            with patch.dict(self.run, changes):
                receipt = self.recover()
            self.assertEqual((receipt["status"], receipt["entry"], receipt["charge"]),
                             ("refill_observed", "unknown", "unknown"))
        self.path.write_text(json.dumps(dict(state, after=dict(full, stp=727), after_source="retained_menu",
                                             observed_at=self.original["created"])))
        self.assertEqual(self.recover()["charge"], "unknown")
        self.path.write_text(json.dumps(dict(state, after=dict(full, stp=727), after_source="retained_menu",
                                             observed_at=self.run["incidents"][0]["created"])))
        now = datetime.now(timezone.utc)
        with patch.dict(self.original, updated=(now-timedelta(minutes=145)).isoformat()), \
                patch.dict(self.run, created=(now-timedelta(minutes=141)).isoformat()):
            self.assertEqual(self.recover()["charge"], "unknown")
        self.path.write_text(json.dumps(state))
        with patch.object(stp, "matches", return_value=False):
            receipt = self.recover()
            self.assertEqual((receipt["status"], receipt["entry"], receipt["charge"]),
                             ("role_changed", "unknown", "unknown"))
            self.assertNotIn("after", json.loads(self.path.read_text()))
        self.balance.return_value = dict(full, stones=219)
        receipt = self.recover()
        self.assertEqual((receipt["status"], receipt["charge"]), ("check_balance", "unknown"))
        self.assertTrue(receipt["refill_observed"])
        self.path.write_text(json.dumps(dict(state, pre_departure=dict(full, stones=219))))
        self.assertNotIn("refill_observed", self.recover())
        self.phone.assert_not_called()

    def test_unknown_return_is_not_a_loss_or_a_refill_trigger(self):
        self.loss_menu()
        self.run["outcome_unknown"] = True
        self.assertFalse(stp.is_loss_menu(self.run))
        self.assertTrue(stp.is_return_menu(self.run))
        with self.assertRaisesRegex(stp.Halt, "no_menu_reference"):
            stp.menu_frame(self.request, self.run)
        self.balance.side_effect = [self.after]
        receipt = self.recover()
        self.assertEqual((receipt["status"], receipt["outcome_unknown"], receipt["victories"]), ("recovered", True, 0))
        self.phone.assert_not_called()

    def test_unknown_return_timeout_requires_matching_live_reads(self):
        self.loss_menu()
        self.run["outcome_unknown"] = True
        timeout = subprocess.TimeoutExpired("ocr", 10)
        self.balance.side_effect = [timeout, self.after, dict(self.after, stones=19)]
        self.assertEqual(self.recover()["status"], "check_balance")
        self.assertNotIn("after", json.loads(self.path.read_text()))
        self.balance.side_effect = [timeout, self.after, self.after]
        receipt = self.recover()
        self.assertEqual((receipt["status"], receipt["after_source"], receipt["outcome_unknown"]),
                         ("recovered", "live_original", True))
        self.assertEqual(self.recover()["observed_at"], receipt["observed_at"])
        self.assertEqual(self.phone.return_value.method_calls, [call.frame(inspect=True)] * 4)

    def test_loss_return_receipt_uses_only_completed_resume(self):
        from scripts import dorapo_harness as harness

        last = self.loss_menu()
        with self.assertRaisesRegex(stp.Halt, "no_menu_reference"):
            stp.menu_frame(self.request, self.run)
        self.balance.side_effect = [self.after]
        receipt = self.recover()
        self.assertEqual((receipt["status"], receipt["after_source"], receipt["observed_at"]),
                         ("recovered", "retained_menu", last["created"]))
        self.assertEqual(self.recover()["after"], self.after)
        with patch.object(harness, "token_path", self.root / "token"):
            item, = harness.recent_refills(self.scope, self.status["recent"])
        self.assertEqual(item["observed_at"], receipt["observed_at"])
        self.phone.assert_not_called()

    def test_loss_stamina_requires_latest_unambiguous_finish(self):
        from scripts import dorapo_harness as harness

        last = self.loss_menu()
        last["decisions"][0].update(model="google/gemini-4-neon", called=True, reason="")
        with patch.object(harness, "request", side_effect=self.request) as request, \
                patch.object(stp, "observed_balance", return_value=self.after):
            self.assertEqual(harness.observed_stamina(self.run, {})["incident_id"], last["incident_id"])
            for changes in (dict(moreIncidents=True), dict(done=0), dict(victories=1), dict(active=True),
                            dict(result="incomplete"), dict(updated=self.run["created"]),
                            dict(incidents=[dict(last, phase="battle"), last]),
                            dict(incidents=[dict(last, has_image=False), last]),
                            dict(incidents=[dict(last, decisions=[dict(last["decisions"][0], action="tap")])]),
                            dict(incidents=[dict(last, decisions=[])])):
                job = dict(self.run, **changes)
                self.assertEqual(harness.observed_stamina(job, {}), {})
                with self.assertRaisesRegex(stp.Halt, "no_menu_reference"):
                    stp.menu_frame(self.request, job, resumed=True)
            request.assert_called_once()

    def test_live_read_only_then_idempotent(self):
        from scripts import dorapo_harness as harness

        self.balance.side_effect = [stp.Halt("stp_unclear"), self.after, self.after]
        receipt = self.recover()
        self.assertEqual(receipt["status"], "recovered")
        self.assertEqual(receipt["after_source"], "live_original")
        self.assertEqual(receipt["after"], self.after)
        self.assertEqual(self.recover()["observed_at"], receipt["observed_at"])
        self.assertEqual(self.phone.return_value.method_calls, [call.frame(inspect=True)] * 2)
        with patch.object(harness, "token_path", self.root / "token"):
            recent, = harness.recent_refills(self.scope, self.status["recent"])
        self.assertEqual(recent["observed_at"], receipt["observed_at"])
        self.assertEqual(recent["after_source"], "live_original")

    def test_valid_history_and_conflicts_do_not_consult_phone(self):
        self.balance.side_effect = None
        for after in (dict(self.after, stones=19), dict(self.after, stp=12), dict(self.after, stp=10000),
                      dict(self.after, maximum=101)):
            self.balance.return_value = after
            self.assertEqual(self.recover()["status"], "check_balance")
            self.assertNotIn("after", json.loads(self.path.read_text()))
        self.balance.side_effect = stp.Halt("stones_unclear")
        self.assertEqual(self.recover()["status"], "stones_unclear")
        self.balance.side_effect = None
        self.balance.return_value = dict(self.after, stp=101)
        self.assertEqual(self.recover()["after_source"], "retained_menu")
        self.phone.assert_not_called()

    def test_live_results_use_the_same_role_and_only_report_matching_readouts(self):
        marker = dict(hand_detected=False, sp_label=.1, cpu_seats=0)
        title = dict(text="レベルアップまで", x=266, y=529, w=138, h=24)
        items = dict(title, text="入手カード", x=34, y=156)
        button = dict(text="次へ", x=376, y=1108, w=50, h=25)
        retry = dict(button, text="もう一度遊ぶ", x=105)
        rows = [title, items, button, retry]
        phone = self.phone.return_value
        with (patch("portal.vmos_panels.patterns", return_value={"results": [True, False, True]}),
              patch("portal.vmos_panels.same", side_effect=lambda value, ref: ref),
              patch.object(stp, "marker_evidence", return_value=marker),
              patch.object(stp, "read", return_value=rows) as read,
              patch.object(stp, "text_lines", return_value=rows),
              patch.object(stp, "observed_balance", return_value=self.after)):
            live = stp.live_view(self.request, self.root, self.scope, self.run)
            self.assertEqual((live["view"], live["result_pair"], live["result_anchor"], live["result_page"]),
                             ("results", "stable", "both", "both"))
            self.assertEqual(live["result_next"], "right")
            self.assertTrue(live["result_retry"] and live["result_opposite_retry"])
            self.assertFalse(live["result_central"] or live["result_battle"] or live["result_confirm"])
            self.assertEqual(phone.frame.call_args_list, [call(inspect=True)]*2)
            read.return_value = [title, button]
            self.assertEqual(stp._result_pair(phone, self.frame, rows, marker), dict(result_pair="changed"))
            read.return_value = []
            self.assertEqual(stp._result_pair(phone, self.frame, rows, marker), dict(result_pair="unknown"))
            phone.frame.side_effect = stp.Halt("role_changed")
            self.assertEqual(stp._result_pair(phone, self.frame, rows, marker), dict(result_pair="changed"))
            phone.touch.assert_not_called()

    def test_result_guard_uses_only_matching_masked_results(self):
        rows = [dict(text=" Ａ ")]
        phone = self.phone.return_value
        before = self.frame.copy()
        with (patch.object(stp, "_result_markers", return_value={}) as markers,
              patch.object(stp, "marker_evidence", return_value={}),
              patch.object(stp, "read", return_value=rows),
              patch.object(stp, "text_lines", return_value=rows) as read,
              patch("portal.menus.result_content_risk") as risk):
            for label in ("credentials", "conflict", "charge", "account", "symbol", "symbol_joined", "unsafe_text",
                          None, "unexpected"):
                risk.return_value = label
                expected = "unavailable" if label == "unexpected" else label or "none"
                self.assertEqual(stp._result_pair(phone, self.frame, rows, {}),
                                 dict(result_pair="stable", result_guard=expected))
            self.assertIs(risk.call_args.args[0], rows)
            for args in read.call_args_list[-2:]:
                self.assertEqual(args.kwargs, dict(reader=stp.READER, timeout=1.5))
                image = stp.cv.imdecode(np.frombuffer(args.args[0], np.uint8), stp.cv.IMREAD_COLOR)
                self.assertFalse(image[:96].any() or image[1176:].any())
                np.testing.assert_array_equal(image[96:1176], before[96:1176])
            np.testing.assert_array_equal(self.frame, before)
            risk.side_effect = ["symbol", "account", ValueError(), None]
            for _ in range(2):
                self.assertEqual(stp._result_pair(phone, self.frame, rows, {}),
                                 dict(result_pair="stable", result_guard="unavailable"))
            risk.reset_mock()
            read.return_value = [dict(text="@")]
            self.assertEqual(stp._result_guard(self.frame), "unavailable")
            markers.side_effect = [{}, dict(result_next="left")]
            self.assertEqual(stp._result_pair(phone, self.frame, rows, {}), dict(result_pair="changed"))
            risk.assert_not_called()
            read.reset_mock()
            read.side_effect = subprocess.TimeoutExpired("reader", 1.5)
            self.assertEqual(stp._result_guard(self.frame), "unavailable")
            read.assert_called_once()
            phone.touch.assert_not_called()

    def test_results_distinguish_a_merged_row_from_two_controls(self):
        marker = dict(hand_detected=False, marker=.59, sp_label=.1, cpu_seats=0)
        row = dict(text="再挑戦", x=36, y=1112, w=120, h=20)
        with (patch("portal.vmos_panels.patterns", return_value={"results": [False]*3}),
              patch("portal.vmos_panels.same", return_value=False),
              patch("portal.transfer_screen.rectangles", return_value=[])):
            for sample, expected in ((row, "separate"), (dict(row, w=423), "spanning"),
                                     (dict(row, w=423, text="再戦 次へ"), "joint")):
                result = stp._result_markers(self.frame, [sample], marker)
                self.assertEqual(result["result_retry_row"], expected)
                self.assertTrue(result["result_marker_high"])
                self.assertFalse(result["result_fields"])
                self.assertEqual(result["result_next"], "none")
                self.assertNotIn(sample["text"], str(result))

    def test_result_risks_and_next_require_exact_label_and_button_band(self):
        marker = dict(hand_detected=False, sp_label=.1, cpu_seats=0)
        button = dict(text="次へ", x=238, y=1101, w=64, h=30)
        with (patch("portal.vmos_panels.patterns", return_value={"results": [False, True, True]}),
              patch("portal.vmos_panels.same", side_effect=lambda value, ref: ref)):
            for rows, expected in (([button], "central"), ([dict(button, x=50)], "left"),
                                   ([dict(button, text="次へ進む")], "none"), ([button]*2, "multiple"),
                                   ([dict(button, y=400)], "unknown")):
                result = stp._result_markers(self.frame, rows, marker)
                self.assertEqual((result["result_next"], result["result_anchor"], result["result_central"]),
                                 (expected, "third", True))
            for text, flag in (("復活", "revive"), ("コンティニュー", "revive"), ("支払", "payment"),
                               ("再挑戦", "retry"), ("はい", "confirm"), ("出発する", "depart")):
                result = stp._result_markers(self.frame, [button, dict(button, text=text)], marker)
                self.assertTrue(result["result_" + flag])
            for changes in (dict(hand_detected=True), dict(cpu_seats=1), dict(sp_label=.93)):
                self.assertTrue(stp._result_markers(self.frame, [button], marker | changes)["result_battle"])

    def test_worker_panel_diagnostic_only_reports_same_hole_and_consistent_raw_red_components(self):
        frame = np.zeros_like(self.frame)
        hole = np.array([(90, 500), (450, 500), (450, 735), (90, 735)], dtype=np.int32)
        box = (90, 500, 361, 236)
        phrase = dict(text="スタミナが全回復しました！", x=135, y=564, w=270, h=22)
        rows = [dict(phrase, text="スタミナ回復", y=520), phrase, dict(phrase, text="不明", y=640)]
        diagnostic = []
        with (patch("portal.transfer_screen.completion_panels", return_value=[((None, box), hole, None)]),
              patch("portal.transfer_screen.rectangles", return_value=[]),
              patch("portal.transfer_screen.red_boxes", return_value=[]) as red,
              patch.object(stp, "_completion_probe", return_value=("no_box", None))):
            for _ in range(2):
                stp._completion_control(frame, rows, diagnostic=diagnostic)
            evidence = []
            stp._completion_control(frame, rows, evidence=evidence, diagnostic=diagnostic)
            self.assertEqual((len(evidence), len(diagnostic)), (1, 2))
            self.assertEqual(stp._worker_panel(frame, frame, diagnostic), dict(worker_panel="ready", worker_red="none", red_header="none"))
            for y, expected in ((531, "title"), (575, "done"), (651, "hint"), (702, "other")):
                red.return_value = [(270, y, 90, 24)]
                frame.fill(0)
                frame[y-12:y+12, 225:315, 2] = 230
                self.assertEqual(stp._worker_panel(frame, frame, diagnostic),
                                 dict(worker_panel="ready", worker_red="one", red_overlap=expected, red_fill="solid",
                                      red_header="matched" if expected == "title" else "off_center"))
                if expected == "title":
                    broken = frame.copy()
                    broken[:, ::3] = 0
                    self.assertEqual(stp._worker_panel(frame, broken, diagnostic)["red_header"], "matched")
                    for bands, reason in (({}, "missing"), (dict(title=(344, 531, 80, 24)), "off_center"),
                                          (dict(title=(270, 531, 80, 24), done=(118, 540, 24, 20)), "body")):
                        altered = (hole, bands)
                        self.assertEqual(stp._worker_panel(frame, frame, [altered]*2)["red_header"], reason)
                        self.assertEqual(stp._worker_panel(frame, frame, [diagnostic[0], altered])["red_header"], "changed")
            below = (hole, dict(title=(270, 702, 80, 24), done=(270, 725, 80, 10)))
            self.assertEqual(stp._worker_panel(frame, frame, [below]*2)["red_header"], "below_midline")
            scattered = frame.copy()
            scattered[:, ::3] = 0
            self.assertEqual(stp._worker_panel(scattered, scattered, diagnostic)["red_fill"], "scattered")
            self.assertEqual(stp._worker_panel(frame, scattered, diagnostic)["worker_red"], "changed")
            self.assertEqual(stp._worker_panel(frame, frame, [(hole+1, {})]*2)["worker_red"], "unknown")
            red.return_value = [(270, 552, 90, 40)]
            self.assertEqual(stp._worker_panel(frame, frame, diagnostic)["red_overlap"], "mixed")
            self.assertEqual(stp._worker_panel(frame, frame, diagnostic)["red_header"], "mixed")
            red.return_value = [(270, 531, 90, 24), (270, 651, 90, 24)]
            self.assertEqual(stp._worker_panel(frame, frame, diagnostic)["worker_red"], "multiple")
            red.side_effect = [[(270, 531, 90, 24)], [(270, 535, 90, 24)]]
            self.assertEqual(stp._worker_panel(frame, frame, diagnostic)["worker_red"], "changed")
            red.side_effect = ValueError()
            self.assertEqual(stp._worker_panel(frame, frame, diagnostic), dict(worker_panel="unavailable", worker_red="unknown", red_header="unknown"))

    def test_live_overflow_reference_on_latest_unspent_worker_is_bound_to_original_receipt(self):
        self.run.update(result="incomplete", worker_version="a"*64, worker_control="vmos_session_v1",
                        done=0, victories=0, sent=0, verified=0, recovery_inputs=0, **self.dismissal())
        self.scope["device_proof"] = dict(salt="a"*32, digest=stp.device_digest("a"*32, "original"))
        self.scope["stages"][0].update(level="甲")
        self.phone.return_value.base = self.frame
        full = dict(self.state["before"], stp=105)
        middle = str(uuid4())
        self.status["recent"].insert(1, dict(self.run, job_id=middle))
        state = dict(self.state, named_shortage=self.source, refill_done_from=self.source, pre_departure=full,
                     level="甲", header_band="preview", attaching=True, after=full, handoffs={middle: dict(job_id=self.resume)})
        self.path.write_text(json.dumps(state))
        with (patch.object(stp, "observed_balance", return_value=None), patch.object(stp, "save") as save,
              patch.object(stp, "_refill_view", return_value=("dialog", True, "prompt", {}))):
            def inspect(reference=full):
                self.balance.side_effect = [reference, full, full]
                return stp.live_view(self.request, self.root, self.scope, self.run)

            self.assertEqual(inspect()["stp"], 105)
            self.assertEqual(inspect(dict(full, stp=104))["error"], "stp_unclear")
            with patch.dict(self.run, recovery_inputs=1):
                self.assertIn("error", inspect())
            with patch.dict(self.status["recent"][1], id="different"):
                self.assertIn("error", inspect())
            for change in (dict(job_id=middle), dict(after=dict(full, stones=19)), dict(device="other")):
                self.path.write_text(json.dumps(dict(state, **change)))
                self.assertIn("error", inspect())
            save.assert_not_called()
            self.phone.return_value.touch.assert_not_called()

    def test_live_overflow_requires_original_ack_and_identical_balance_without_any_input(self):
        self.original.update(victories=0)
        self.original["incidents"][0]["created"] = self.original["created"]
        self.status["recent"] = [self.original]
        stage = self.scope["stages"][0]
        stage.update(event=True, title="祭", level="甲【鬼級】")
        self.scope["device_proof"] = dict(salt="a" * 32, digest=stp.device_digest("a" * 32, "original"))
        phone = self.phone.return_value
        phone.base = self.frame
        state = dict(self.state, named_shortage=self.source, header_band="departure", level=stage["level"])
        del state["job_id"]
        after = dict(state["before"], stp=105)
        head = dict(text=stage["level"], x=120, y=114, w=150, h=20)
        depart = dict(text="出発する", x=60, y=1096, w=80, h=20)
        lobby = dict(text="メンバー募集中", x=70, y=222, w=110, h=20)
        rows = [head, depart, lobby]
        with (patch.object(stp, "observed_balance", side_effect=lambda frame, stats=None: state["before"] if stats else None),
              patch.object(stp, "read") as read, patch.object(stp, "save") as save):
            def inspect(receipt, second=after):
                self.path.write_text(json.dumps(receipt))
                self.balance.side_effect = [after, second]
                return stp.live_view(self.request, self.root, self.scope, self.original)

            for bad in (dict(task="task"), dict(uncertain=True), dict(sent=["shortage", "ticket"]),
                        dict(named_shortage=self.resume), dict(device="other"),
                        dict(before=dict(state["before"], stp=4)), dict(before=dict(state["before"], stones=19))):
                self.assertEqual(inspect(dict(state, **bad))["error"], "stp_unclear")
            self.assertEqual(inspect(state, dict(after, stp=106))["error"], "stp_unclear")
            read.assert_not_called()
            read.side_effect = [rows, [head], rows, [head]]
            live = inspect(state)
            self.assertEqual((live["observed"], live["header_match"], live["stp"]), ("departure", True, 105))
            outside = dict(lobby, text="確認")
            read.side_effect = [[*rows, outside], [head]] * 2
            live = inspect(state)
            self.assertEqual((live["observed"], live["center"], live["stage_control"]), ("dialog", "none", "departure"))
            yes, no = (dict(lobby, text=t, y=670) for t in ("YES", "NO"))
            start = dict(lobby, text="ダンジョンを開始します。よろしいですか？", y=570)
            with patch("portal.transfer_screen.completion_panels", return_value=[object()]):
                read.side_effect = [[*rows, start, yes, no], [head]] * 2
                live = inspect(state)
                self.assertEqual((live["center"], live["buttons"], live["panel"]), ("start", "no,yes", True))
                read.side_effect = [[*rows, start, yes, no], [head], [*rows, start, yes], [head]]
                live = inspect(state)
                self.assertNotIn("buttons", live)
                self.assertEqual((live["center"], live["stp"], live["observed"]), ("start", 105, "dialog"))
            for text, expected in (("復活", "revival"), ("購入", "payment"), ("無料", "free"),
                                   ("スタミナ不足", "shortage"), ("スタミナが全回復しました", "refill_done"),
                                   ("出発しますか？", "departure"), ("確認", "prompt"), ("外", "other")):
                self.assertEqual(stp._refill_center(self.frame, [dict(start, text=text)])["center"], expected)
            read.side_effect = [[depart, lobby], [], []] * 2
            live = inspect(state)
            self.assertEqual((live["observed"], live["header_match"], live["control"]),
                             ("header_unavailable", False, "departure"))
            for text, expected in (("復活", "risk"), ("購入", "risk"), ("YES", "dialog")):
                read.side_effect = [[*rows, dict(head, text=text)], [head]] * 2 if expected == "dialog" else [
                    [*rows, dict(head, text=text)]] * 2
                self.assertEqual(inspect(state)["observed"], expected)
            read.side_effect = [[head, dict(lobby, text="スタミナが回復しました"), dict(depart, text="OK")], [head]] * 2
            self.assertEqual(inspect(state)["observed"], "refill_ok")
            save.assert_not_called()
            phone.touch.assert_not_called()

    def test_refill_done_uses_the_phrase_frame_and_a_unique_control_below_it(self):
        phrase = dict(text="スタミナが全回復しました！", x=135, y=564, w=270, h=22)
        close = dict(text="閉じる", x=248, y=640, w=44, h=20)
        hole = np.array([(90, 500), (450, 500), (450, 735), (90, 735)], dtype=np.int32)
        with (patch("portal.transfer_screen.completion_panels", return_value=[(None, hole, None)]) as panels,
              patch("portal.transfer_screen.red_boxes", return_value=[]) as red,
              patch.object(stp, "read") as read):
            def observe(*rows):
                return stp._completion_control(self.frame, [phrase, *rows])

            self.assertEqual(observe(), dict(done_frame="unique", done_red=False, done_control="none"))
            panels.assert_called_once_with(self.frame, (270, 575, 270, 22))
            self.assertEqual(observe(close)["done_control"], "close")
            self.assertEqual(observe(phrase), dict(done_frame="multiple"))
            title = dict(close, text="スタミナ回復", y=520)
            amount = dict(close, text="STP＋100", y=602)
            self.assertEqual(observe(title, amount, close), dict(done_frame="unique", done_red=False,
                                                                 done_context="amount,title", done_control="close"))
            for text, category, control in (("画面をタップして閉じる", "tap_close", "none"),
                                             ("TAP SCREEN", "tap_hint", "none"), ("不明", "unknown", "unclear"),
                                             ("復活", "risk", "conflict"), ("キャンセル", "choice", "conflict")):
                value = observe(title, dict(close, text=text))
                self.assertEqual((value["done_context"], value["done_control"]),
                                 (",".join(sorted([category, "title"])), control))
            self.assertEqual(observe(dict(close, x=72))["done_context"], "crossing")
            self.assertEqual(observe(close, dict(close, text="OK"))["done_control"], "multiple")
            unknown = dict(close, text="不明")
            with patch("portal.targets.infer_button") as infer:
                self.assertEqual(observe(dict(unknown, y=520))["done_probe"], "above")
                self.assertEqual(observe(dict(unknown, y=570))["done_probe"], "body")
                self.assertEqual(observe(unknown, close)["done_probe"], "conflict")
                self.assertEqual(observe(unknown, unknown)["done_probe"], "conflict")
                infer.assert_not_called()
                infer.return_value.target_box = ()
                self.assertEqual(observe(unknown)["done_probe"], "no_box")
                infer.return_value.target_box = (100, 520, 600, 560)
                self.assertEqual(observe(unknown)["done_probe"], "crossing")
                infer.return_value.target_box = (400, 520, 600, 560)
                other = np.array([(100, 615), (195, 615), (195, 655), (100, 655)], dtype=np.int32)
                with patch.object(stp.cv, "findContours", return_value=([other], None)):
                    self.assertEqual(observe(unknown)["done_probe"], "second")
                read.assert_not_called()
                with patch.object(stp.cv, "findContours", return_value=([], None)):
                    for label, expected in (("【ＯＫ】", "ok"), ("OK1", "unclear"), ("OK確認", "unclear")):
                        read.return_value = [dict(text=label)]
                        self.assertEqual(observe(title, unknown)["done_probe"], expected)
                    self.assertEqual(read.call_count, 3)
                read.reset_mock()
            red.return_value = [(270, 650, 106, 50), (270, 704, 106, 40)]
            self.assertEqual(observe()["done_control"], "multiple")
            red.return_value = red.return_value[:1]
            self.assertEqual(observe(dict(close, text="YES"))["done_control"], "conflict")
            read.assert_not_called()
            read.return_value = [dict(text="ＯＫ")]
            self.assertEqual(observe(), dict(done_frame="unique", done_red=True, done_control="ok"))
            self.assertEqual(observe(close)["done_control"], "conflict")
            read.return_value = []
            self.assertEqual(observe()["done_control"], "unclear")
            panels.return_value = []
            self.assertEqual(observe(), dict(done_frame="missing"))

    def test_live_overflow_and_frame_spacing(self):
        self.state["before"]["maximum"] = 832
        self.path.write_text(json.dumps(self.state))
        with patch.object(stp.time, "monotonic", side_effect=[20, 32]):
            self.assertEqual(self.recover()["status"], "stale_frame")
        self.assertNotIn("after", json.loads(self.path.read_text()))
        overflow = dict(self.after, maximum=832, stp=845)
        self.balance.side_effect = [stp.Halt("stp_unclear"), overflow, overflow]
        self.assertEqual(self.recover()["after"], overflow)
        self.assertEqual(self.recover()["status"], "recovered")

    def test_timeout_requires_agreeing_readings_and_unchanged_latest_job(self):
        timeout = subprocess.TimeoutExpired("ocr", 10)
        self.balance.side_effect = [timeout, self.after, dict(self.after, stp=73)]
        self.assertEqual(self.recover()["status"], "check_balance")
        self.balance.side_effect = [timeout, self.after, self.after]
        self.phone.return_value.frame.side_effect = lambda **kw: self.status.update(recent=[]) or self.frame
        self.assertEqual(self.recover()["status"], "job_changed")
        self.assertNotIn("after", json.loads(self.path.read_text()))

    def test_unavailable_original_and_natural_growth_are_not_receipts(self):
        self.scope["sync_role"] = False
        self.assertEqual(self.recover()["status"], "original_device_unavailable")
        self.phone.assert_not_called()
        self.scope["sync_role"] = True
        self.phone.return_value.device = "other"
        self.assertEqual(self.recover()["status"], "device_changed")
        self.phone.return_value.device = "original"
        self.original["created"] = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        self.balance.side_effect = [stp.Halt("stp_unclear"), self.after, self.after]
        self.assertEqual(self.recover()["status"], "natural_recovery_possible")
        self.assertNotIn("after", json.loads(self.path.read_text()))

    def test_closing_proof_must_still_match_the_same_device(self):
        def proof(key):
            return dict(salt="a" * 32, digest=stp.device_digest("a" * 32, key))

        self.scope["device_proof"] = proof("original")
        self.balance.side_effect = [stp.Halt("stp_unclear"), self.after, self.after]
        self.phone.return_value.frame.side_effect = lambda **kw: self.scope.update(device_proof=proof("other")) or self.frame
        self.assertEqual(self.recover()["status"], "device_changed")
        self.assertNotIn("after", json.loads(self.path.read_text()))
