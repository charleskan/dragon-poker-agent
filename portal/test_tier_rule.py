from time import monotonic
from types import SimpleNamespace
from unittest.mock import patch

import cv2 as cv
import numpy as np
from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from .cloud_vision import event_key, event_quests
from .models import Job, Knowledge, MCPTestGrant, ScreenIncident, Tenant, VisualTransition
from .screen_log import ScreenLog
from .targets import binding, digest
from .tier_rule import compare_tiers, current_reference, inspect_tier_counts, propose, recheck
from .visual_memory import Memory
from .vmos_route import V08Route


class TierCountWords(SimpleTestCase):
    def test_only_tier_counts_reject_digits_across_words_in_one_ocr_pass(self):
        from drapo.linux_ocr import read

        image = np.zeros((1200, 540, 3), np.uint8)
        tsv = ["level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"]
        rows = [(325, ("STP4", "8消費")), (354, ("クリアー回数１", "0", "回")),
                (439, ("STP", "48", "消費")), (469, ("クリア", "ー回数", "10", "回"))]
        for line, (top, words) in enumerate(rows, 1):
            for index, word in enumerate(words, 1):
                tsv.append(f"5\t1\t1\t1\t{line}\t{index}\t{index*60}\t{2*(top-185)}\t60\t28\t95\t{word}")
        with (patch("drapo.linux_ocr.subprocess.run") as run,
              patch("portal.tier_rule.badge_rows", return_value=[(308, "銀★4"), (422, "銀★8")])):
            run.return_value.stdout = "\n".join(tsv).encode()
            default = read(cv.imencode(".png", image[185:1098, 252:])[1].tobytes())
            self.assertEqual([r["text"] for r in default], ["STP48消費", "クリアー回数１0回", "STP48消費", "クリアー回数10回"])
            run.assert_called_once()
            original = run.call_args
            run.reset_mock()
            self.assertEqual(inspect_tier_counts(image, (378, 300)), [
                dict(row=1, stp=None, clears=None, selected=True), dict(row=2, stp=48, clears=10, selected=False)])
            run.assert_called_once_with(*original.args, **original.kwargs)


class TierCounts(SimpleTestCase):
    def setUp(self):
        self.image = np.zeros((1200, 540, 3), np.uint8)
        self.stars = self.enterContext(patch("portal.tier_rule.badge_rows", return_value=[(308, "銀★4"), (422, "銀★8")]))
        self.bands = self.enterContext(patch("portal.tier_rule.count_bands", return_value=[]))
        self.read = self.enterContext(patch("drapo.linux_ocr.read"))

    def line(self, top, text):
        return dict(x=54, y=round((top-185)*1200/913), w=280, h=19, text=text)

    def counters(self, first=306, last=421):
        one = np.full((12, 6), 255, np.uint8)
        two = np.hstack((one[:, :3], np.zeros((12, 2), np.uint8), one))
        self.bands.return_value = [(first, one), (last, two)]
        return (dict(x=round(34*540/92), y=150, w=round(24*540/92), h=300, text="9"),
                dict(x=round(24*540/92), y=750, w=round(44*540/92), h=300, text="10"))

    def test_one_digit_pass_preserves_blanks_and_original_selection(self):
        nine, ten = self.counters(last=536)
        self.bands.return_value.insert(1, (422, None))
        self.read.side_effect = [[self.line(325, "STP48消費"), self.line(354, "クリアー回数9回"),
                                  self.line(439, "STP48消費"), self.line(469, "クリア回数1回")], [ten, nine]]
        self.assertEqual(inspect_tier_counts(self.image, (378, 414)), [
            dict(row=1, stp=48, clears=9, selected=False), dict(row=2, stp=48, clears=None, selected=True),
            dict(row=3, stp=None, clears=10, selected=False)])
        self.assertEqual(self.read.call_count, 2)
        self.assertEqual(self.read.call_args.kwargs, dict(digits=True, preserve_number_boundaries=True))
        sheet = cv.imdecode(np.frombuffer(self.read.call_args.args[0], np.uint8), cv.IMREAD_GRAYSCALE)
        self.assertEqual(sheet.shape, (192, 92))
        self.assertEqual(sheet[120:168, 24:68].min(), 0)
        self.assertTrue((sheet[72:120] == 255).all())
        self.assertTrue((sheet[:, :24] == 255).all())
        self.assertTrue((sheet[:, -24:] == 255).all())

    def test_unread_or_conflicting_digit_boxes_never_replace_a_row(self):
        nine, ten = self.counters()
        for bad in ([], [ten, ten], [dict(ten, text="1 0")], [dict(ten, text="1/0")], [dict(ten, text="01")],
                    [dict(ten, text="0")], [dict(ten, text="100")], [dict(ten, x=nine["x"], w=nine["w"])],
                    [dict(ten, y=600)], [dict(ten, h=100)]):
            with self.subTest(rows=bad):
                self.read.side_effect = [[], [nine, *bad]]
                rows = inspect_tier_counts(self.image, (378, 414))
                self.assertEqual([r["clears"] for r in rows], [9, None])
        self.read.side_effect = [[], [nine, ten, dict(nine, h=600)]]
        self.assertEqual([r["clears"] for r in inspect_tier_counts(self.image, None)], [None, None])
        self.read.side_effect = [[self.line(469, "クリア回数0回")], [nine, ten]]
        self.assertEqual([r["clears"] for r in inspect_tier_counts(self.image, None)], [9, None])

    def test_band_anchors_without_stars_and_unavailable_reads(self):
        self.stars.return_value = []
        nine, ten = self.counters()
        self.read.side_effect = [OSError, [nine, ten]]
        self.assertEqual(inspect_tier_counts(self.image, (378, 414)), [
            dict(row=1, stp=None, clears=9, selected=False), dict(row=2, stp=None, clears=10, selected=True)])
        self.read.side_effect = [[], OSError]
        self.assertEqual([r["clears"] for r in inspect_tier_counts(self.image, None)], [None, None])
        nine, ten = self.counters(421, 536)
        self.read.side_effect = [[self.line(278, "祭【初級】")], [nine, ten]]
        self.assertEqual(inspect_tier_counts(self.image, (378, 414)), [
            dict(row=1, stp=None, clears=None, selected=False), dict(row=2, stp=None, clears=9, selected=True),
            dict(row=3, stp=None, clears=10, selected=False)])
        self.read.reset_mock()
        self.read.side_effect = [[]]
        self.bands.return_value = [(306, None), (536, None)]
        self.assertEqual(inspect_tier_counts(self.image, (378, 530)), [])
        self.read.assert_called_once()

    def test_separate_same_cost_rows_and_counter_widths(self):
        self.image[:] = 201
        self.read.return_value = [self.line(469, "クリア回数 10 回"), self.line(325, "STP最大48消費（全3戦）"),
                                  self.line(354, "クリアー回数９回"), self.line(439, "STP48消費")]
        self.assertEqual(inspect_tier_counts(self.image, (378, 300)), [
            dict(row=1, stp=48, clears=9, selected=True), dict(row=2, stp=48, clears=10, selected=False)])
        crop = cv.imdecode(np.frombuffer(self.read.call_args.args[0], np.uint8), cv.IMREAD_COLOR)
        self.assertEqual(crop.shape, (913, 288, 3))
        self.assertFalse(crop[:308-185].any())
        self.assertFalse(crop[422+72-185:].any())
        self.assertTrue((self.image == 201).all())

    def test_named_rows_keep_unread_fields_in_place(self):
        self.stars.return_value = []
        self.read.return_value = [self.line(507, "祭【鬼級】"), self.line(278, "祭【初級】"),
                                  self.line(393, "祭【上級】"), self.line(325, "STP0消費"),
                                  self.line(582, "クリアー回数0回")]
        self.assertEqual(inspect_tier_counts(self.image, (355, 514)), [
            dict(row=1, stp=0, clears=None, selected=False), dict(row=2, stp=None, clears=None, selected=False),
            dict(row=3, stp=None, clears=0, selected=True)])
        self.read.return_value = [self.line(325, "STP48消費"), self.line(354, "クリアー回数9回")]
        self.assertEqual(inspect_tier_counts(self.image, (378, 300)), [])

    def test_no_repair_of_partial_or_conflicting_numbers(self):
        for text in ("クリアー回数1 0回", "クリア一回数10回", "クリアー回数1.0回", "クリアー回数1O回",
                     "クリアー回数①回", "クリアー回数1、0回",
                     "クリアー回数10", "クリアー回数-1回", "クリアー回数09回", "クリアー回数1000000回"):
            with self.subTest(text=text):
                self.read.return_value = [self.line(354, text), self.line(325, "STP4,8消費"),
                                          self.line(438, "STP9999消費"), self.line(469, "クリアー回数999999回")]
                self.assertEqual(inspect_tier_counts(self.image, (100, 300)), [
                    dict(row=1, stp=None, clears=None, selected=None),
                    dict(row=2, stp=9999, clears=999999, selected=None)])
        self.read.return_value = [self.line(354, "クリアー回数10回"), self.line(354, "クリアー回数11回"),
                                  self.line(325, "STP10消費"), self.line(325, "STP10消費")]
        self.assertEqual(inspect_tier_counts(self.image, (378, 300))[0],
                         dict(row=1, stp=None, clears=None, selected=True))

    def test_clipped_rows_and_invalid_selection_do_not_shift(self):
        self.stars.return_value = [(943, "銀★4"), (1058, "銀★8")]
        self.read.return_value = [self.line(1071, "STP8消費"), self.line(1096, "クリアー回数8回")]
        for point in (None, (378, True), (378, 998), (378, 1058, 0), [378, 1058]):
            with self.subTest(point=point):
                self.assertEqual(inspect_tier_counts(self.image, point), [
                    dict(row=1, stp=None, clears=None, selected=None), dict(row=2, stp=8, clears=None, selected=None)])
        self.stars.return_value = [(308, "銀★4"), (536, "銀★8")]
        self.assertEqual(inspect_tier_counts(self.image, (378, 530)), [])
        self.stars.return_value = [(308, "銀★4"), (309, "銀★8")]
        self.assertEqual(inspect_tier_counts(self.image, (378, 300)), [])
        self.read.reset_mock()
        for invalid in (None, self.image[1:], self.image.astype(float)):
            self.assertEqual(inspect_tier_counts(invalid, (378, 300)), [])
        self.read.assert_not_called()

    def test_missing_anchors_and_invalid_ocr_never_create_measurements(self):
        self.read.return_value = []
        self.assertEqual(inspect_tier_counts(self.image, (378, 414)), [
            dict(row=1, stp=None, clears=None, selected=False), dict(row=2, stp=None, clears=None, selected=True)])
        self.stars.return_value = []
        for rows in ([], None, [dict(self.line(325, "STP48消費"), y=True)],
                     [self.line(325, "STP48消費"), self.line(393, "上級"), self.line(507, "鬼級")]):
            with self.subTest(rows=rows):
                self.read.return_value = rows
                self.assertEqual(inspect_tier_counts(self.image, (378, 414)), [])
        self.read.return_value = []
        self.stars.return_value = [(220 + 80*i, "銀★4") for i in range(11)]
        self.assertEqual(inspect_tier_counts(self.image, (378, 300)), [])


class TierRule(TestCase):
    def setUp(self):
        self.rows = [(320, "銀★4"), (470, "金★5")]
        data = [dict(jp="Event", level="Level " + rank, cost=i+8, row=i, until=None)
                for i, (_, rank) in enumerate(self.rows)]
        events = {event_key(d, vmos=True): d for d in data}
        catalogue = dict(events=events, keys=list(events), build="42")
        source, target = event_quests(catalogue, vmos=True)
        tenant = Tenant.objects.create(name="A", signature=b"A", provider="vmos", activities=catalogue,
                                       handover={"vmos": {"installed_code": 42}})
        user = User.objects.create(username="operator", is_superuser=True, password="usable")
        memory = self.memory = Memory(tenant, {}, target)
        scope = memory._scopes(V08Route.shared_key, quest=source)[0]
        key = scope, "cue", "tap", "battle"
        self.edge = VisualTransition.objects.create(tenant=tenant, scope=scope, cue="cue", action="tap",
                                                    successor="battle", vector=b"", game_version="42")
        Knowledge.objects.create(transition=self.edge, target="$difficulty", example=digest(source.jp),
                                 bound=binding("$difficulty", source))
        memory.confirmed[key] = b""
        image = self.image = np.zeros((1200, 540, 3), np.uint8)
        for y, _ in self.rows:
            image[y-35:y+12, 273:531:3] = 190
        options = dict(tenant=tenant, actor=user, action="run")
        ids = []
        self.refs = []
        for kind in ("model", "replay", "replay"):
            trace = ScreenLog(None, "")
            trace.round = "1"
            trace.record_reuse(memory, key, kind+"_verified", "tap")
            self.token = trace.reuse_trace[0]["key"]
            job = Job.objects.create(**options, result="success", active=False, detail=dict(
                id=source.key, count=1, done=1, reuse_trace=list(trace.reuse_trace)))
            ids.append(str(job.pk))
            tap = dict(round=1, count=1, x=378, y=300, frame=2, seq=3, target="$difficulty", source=kind)
            self.refs.append(ScreenIncident.objects.create(job=job, created=job.created, phase="selection",
                decisions=[tap], screenshot=cv.imencode(".jpg", image, [cv.IMWRITE_JPEG_QUALITY, 98])[1].tobytes()))
        job = Job.objects.create(**options, result="running", execution="worker", options={"testRun": True},
                                 detail=dict(id=target.key, count=1))
        self.grant = MCPTestGrant.objects.create(user=user, tenant=tenant, all_stages=True, sync_role=True,
            scan_events=True, auth_hash=user.get_session_auth_hash(), stage_ids=[], rounds=5, job_ids=ids+[str(job.pk)])
        self.session = SimpleNamespace(memory=memory, tier_attempted=False, log=ScreenLog(job.pk, job.execution),
                                       until=monotonic()+30, frames=[SimpleNamespace(at=monotonic())])
        self.identity = self.enterContext(patch("portal.vmos_route.V08Identity")).return_value
        self.identity.owns.return_value = True
        self.enterContext(patch("portal.tier_rule.badge_rows", return_value=self.rows))
        self.ocr = self.enterContext(patch("drapo.linux_ocr.read", return_value=[
            dict(y=(y+20-185)*1200/913, text=f"STP{i+8}消費") for i, (y, _) in enumerate(self.rows)]))

    @override_settings(SECRET_KEY="worker-secret")
    def test_model_receipt_precedes_replay_and_same_frame_guard(self):
        rule = propose(self.session, self.image)
        self.assertEqual((rule["ref"], rule["key"], rule["points"]), (self.refs[0].pk, self.token, (700, 375)))
        self.assertIsNone(propose(self.session, self.image))
        self.ocr.reset_mock()
        self.assertTrue(recheck(rule, self.image, self.memory))
        blocked = self.image.copy()
        blocked[485:500, 300:370] = 255
        self.assertFalse(recheck(rule, blocked, self.memory))
        self.assertEqual(rule["rejection"], "focus")
        self.assertNotIn("stable_list", rule)
        self.identity.owns.return_value = False
        self.assertFalse(recheck(rule, self.image, self.memory))
        self.assertEqual(rule["rejection"], "role")
        self.identity.owns.return_value = True
        self.grant.delete()
        self.assertFalse(recheck(rule, self.image, self.memory))
        self.assertEqual(rule["rejection"], "auth")
        self.ocr.assert_not_called()

    def test_preview_rejects_large_changes_even_with_a_stable_table(self):
        rule = propose(self.session, self.image)
        changed = self.image.copy()
        changed[500:580, 20:100] = 255
        self.assertFalse(recheck(rule, changed, self.memory))
        self.assertEqual(rule["rejection"], "body")
        self.assertIs(rule["stable_list"], True)
        self.assertIs(rule["stable_table"], True)
        self.assertIs(rule["stable_preview"], False)
        with patch("portal.tier_rule.menu_pixels", side_effect=ValueError):
            self.assertFalse(recheck(rule, changed, self.memory))
            self.assertEqual(rule["rejection"], "error")
        with patch("portal.tier_rule.badge_rows", return_value=[]):
            self.assertFalse(recheck(rule, changed, self.memory))
            self.assertEqual(rule["rejection"], "badges")
        self.assertNotIn("stable_preview", rule)
        rule["deadline"] = 0
        self.assertFalse(recheck(rule, self.image, self.memory))
        self.assertEqual(rule["rejection"], "deadline")

    def test_only_small_motion_outside_table_can_use_fallback(self):
        rule = propose(self.session, self.image)
        motion = self.image.copy()
        motion[500:510, 20:30] = 255
        motion[200:210, 360:370] = 255
        self.assertTrue(recheck(rule, motion, self.memory))
        self.assertIs(rule["table_match"], True)
        self.assertIs(rule["stable_list"], False)
        self.assertTrue(recheck(rule, self.image, self.memory))
        self.assertNotIn("table_match", rule)
        for y, x, reason in ((390, 300, "body"), (521, 300, "body"), (485, 300, "focus"), (440, 450, "focus")):
            with self.subTest(y=y):
                changed = self.image.copy()
                changed[y:y+10, x:x+10] = 255
                self.assertFalse(recheck(rule, changed, self.memory))
                self.assertEqual(rule["rejection"], reason)
                self.assertNotIn("table_match", rule)
                if reason == "body":
                    self.assertIs(rule["stable_preview"], True)
                    self.assertIs(rule["stable_table"], False)
        with patch("portal.tier_rule.badge_rows", return_value=[(321, "銀★4"), self.rows[-1]]):
            self.assertFalse(recheck(rule, motion, self.memory))
            self.assertEqual(rule["rejection"], "badges")
        with patch("portal.tier_rule.monotonic", side_effect=[rule["deadline"]-1, rule["deadline"]]):
            self.assertFalse(recheck(rule, motion, self.memory))
            self.assertEqual(rule["rejection"], "deadline")
            self.assertNotIn("table_match", rule)
        self.grant.delete()
        self.assertFalse(recheck(rule, motion, self.memory))
        self.assertEqual(rule["rejection"], "auth")
        self.assertNotIn("table_match", rule)

    def test_table_must_be_fully_visible_for_fallback(self):
        rule = propose(self.session, self.image)
        motion = self.image.copy()
        motion[500:510, 20:30] = 255
        for first, last in ((183, 470), (320, 1038)):
            rows = [(first, "銀★4"), (last, "金★5")]
            with patch("portal.tier_rule.badge_rows", return_value=rows):
                rule.update(rows=rows, focus=(first, last))
                self.assertFalse(recheck(rule, motion, self.memory))
                self.assertIs(rule["stable_table"], False)
                self.assertNotIn("table_match", rule)

    def test_stability_compares_current_and_followup_not_teacher(self):
        ref = self.refs[-1]
        frame = self.image.copy()
        frame[500:580, 20:100] = 255
        raw = cv.imencode(".jpg", frame, [cv.IMWRITE_JPEG_QUALITY, 98])[1].tobytes()

        def compare(followup, rule=None):
            return compare_tiers(self.grant.tenant, self.memory.quest, raw, timezone.now(), reference=ref,
                                 sample=ref.screenshot, tap=ref.decisions[0], followup=followup, rule=rule)["comparison"]

        self.assertEqual(compare(raw)["stability"], dict(role=True, badges=True, focus=True, body=True,
                                                         stable_list=True, stable_preview=True, stable_table=True))
        for later in (None, b"", b"invalid"):
            result = compare(later)
            self.assertEqual(result["candidates"], 1)
            self.assertNotIn("stability", result)
        self.assertNotIn("stability", compare(raw, rule={}))

    def named_rows(self):
        first = dict(x=60, y=140, w=250, h=24, text="A【上級】")
        other = dict(first, y=290, text="A【鬼級】")
        return [first, dict(first, y=200, text="STP最大8消費"), other, dict(other, y=350, text="STP9消費")]

    def test_named_geometry_is_retrospective_and_requires_a_unique_pair(self):
        data = [dict(jp="Event", level=f"A【{name}】", cost=i+8, row=i, until=None)
                for i, name in enumerate(("上級", "鬼級"))]
        events = {event_key(d, vmos=True): d for d in data}
        tenant = self.grant.tenant
        tenant.activities = dict(events=events, keys=list(events), build="42")
        source, target = event_quests(tenant.activities, vmos=True)
        ref = self.refs[0]
        ref.job.detail["id"] = source.key
        def compare(raw=ref.screenshot):
            return compare_tiers(tenant, target, raw, ref.created, reference=ref,
                                 sample=ref.screenshot, tap=ref.decisions[0])["comparison"]

        rows = self.named_rows()
        first, _, other, _ = rows
        self.ocr.return_value = rows
        result = compare()
        self.assertTrue(result["geometry_only"] and result["source_inside"] and result["target_inside"])
        self.assertTrue(result["old_point_on_source"] and result["gesture_on_target"])
        self.assertTrue(result["page_same"] and result["page_similar"])
        self.assertEqual((result["candidates"], result["paired"], self.ocr.call_count), (1, 2, 2))
        for index, box in ((0, dict(first, w=160)), (2, dict(other, y=294, h=12))):
            shifted = rows.copy()
            shifted[index] = box
            self.ocr.side_effect = [shifted, rows]
            result = compare()
            self.assertEqual(result["candidates"], 1)
            self.assertIs(result["old_point_on_source"], index != 0)
            self.assertIs(result["gesture_on_target"], index != 2)
        self.ocr.side_effect = None
        self.ocr.reset_mock()
        self.ocr.return_value = rows[:2]
        missing = compare(cv.imencode(".jpg", np.full_like(self.image, 255))[1].tobytes())
        self.assertEqual((missing["unknown"], missing["candidates"], self.ocr.call_count), ("row_mismatch", 0, 1))
        self.assertFalse(missing["page_same"] or missing["page_similar"])
        self.assertNotIn("gesture_on_target", missing)
        for bad in (rows + [other], rows[:-1], rows + [dict(first, y=480, text="STP9消費")],
                    [*rows[:2], dict(other, text="B【鬼級】"), rows[3]]):
            self.ocr.return_value = bad
            self.assertEqual(compare()["candidates"], 0)
        data[1]["cost"] = 8
        self.assertEqual(compare()["unknown"], "catalogue")

    def test_model_alone_can_transfer_after_a_prior_target_failure(self):
        ref = self.refs[0]
        self.grant.job_ids = [str(ref.job_id), str(self.session.log.job_id)]
        self.grant.save()
        job = ref.job
        job.detail["reuse_trace"].append(dict(round=1, action="tap", kind="model_verified", key="0"*32))
        Job.objects.filter(pk=job.pk).update(detail=job.detail)
        Job.objects.create(tenant=job.tenant, actor=job.actor, action="run", result="incomplete", active=False,
                           created=job.created, detail=dict(id=self.memory.quest.key, count=1, done=0))
        rule = propose(self.session, self.image)
        self.assertEqual((rule["ref"], rule["key"]), (ref.pk, self.token))

    def named_catalogue(self, prefix="A"):
        tenant = self.grant.tenant
        data = [dict(jp="Event", level=name, cost=i+8, row=i, until=None)
                for i, name in enumerate(("A【上級】", prefix + "【鬼級】"))]
        events = {event_key(d, vmos=True): d for d in data}
        tenant.activities = dict(events=events, keys=list(events), build="42")
        return tuple(event_quests(tenant.activities, vmos=True))

    def named_session(self):
        source, target = self.named_catalogue()
        self.grant.tenant.save(update_fields=["activities"])
        self.memory.quest = target
        scope = self.memory._scopes(V08Route.shared_key, quest=source)[0]
        VisualTransition.objects.filter(pk=self.edge.pk).update(scope=scope)
        Knowledge.objects.filter(transition=self.edge).update(bound=binding("$difficulty", source))
        key = scope, self.edge.cue, self.edge.action, self.edge.successor
        self.memory.confirmed[key] = b""
        trace = ScreenLog(None, "")
        trace.round = "1"
        trace.record_reuse(self.memory, key, "model_verified", "tap")
        for ref in self.refs:
            ref.job.detail["id"] = source.key
            ref.job.detail["reuse_trace"][0]["key"] = trace.reuse_trace[0]["key"]
            Job.objects.filter(pk=ref.job_id).update(detail=ref.job.detail)
        Job.objects.filter(pk=self.session.log.job_id).update(detail=dict(id=target.key, count=1, done=0))
        self.session.phase = "event_run"
        self.session.log.start_round(1)
        self.session.log.trace_selection = True
        self.ocr.return_value = self.named_rows()
        self.image = cv.imdecode(np.frombuffer(self.refs[0].screenshot, np.uint8), cv.IMREAD_COLOR)
        return trace.reuse_trace[0]["key"]

    def test_named_reference_is_model_only_from_another_job_and_not_live_without_trace(self):
        self.named_session()
        self.session.log.trace_selection = False
        target = self.memory.quest
        teacher, sample = self.refs[0], self.refs[-1]
        self.assertEqual(current_reference(self.grant, target, job_id=sample.job_id), teacher.pk)
        self.assertIsNone(current_reference(self.grant, target, job_id=teacher.job_id))
        self.assertIsNone(current_reference(self.grant, target))
        self.assertIsNone(propose(self.session, self.image))
        self.assertFalse(self.session.tier_attempted)
        for prefix in ("B", ""):
            _, other = self.named_catalogue(prefix)
            self.assertIsNone(current_reference(self.grant, other, job_id=sample.job_id))
        self.named_catalogue()
        ScreenIncident.objects.filter(pk=teacher.pk).update(screenshot=None)
        self.assertIsNone(current_reference(self.grant, target, job_id=sample.job_id))
        self.ocr.assert_not_called()

    @override_settings(SECRET_KEY="worker-secret")
    def test_mixed_names_pair_each_price_by_row_only_in_retrospective_comparisons(self):
        self.named_session()
        tenant, target, ref = self.grant.tenant, self.memory.quest, self.refs[0]
        extra = dict(jp=target.jp, level="B【鬼級】", cost=target.stp, row=2, until=None)
        key = event_key(extra, vmos=True)
        tenant.activities["events"][key] = extra
        tenant.activities["keys"].append(key)
        tenant.save(update_fields=["activities"])
        rows = self.named_rows()
        first, price, other, cost = rows
        rows.extend((dict(other, text=extra["level"], y=440), dict(cost, y=500)))
        self.ocr.return_value = rows

        def compare(**options):
            return compare_tiers(tenant, target, ref.screenshot, ref.created, reference=ref,
                                 sample=ref.screenshot, tap=ref.decisions[0], **options)["comparison"]

        self.assertEqual(compare(rule={})["unknown"], "catalogue")
        self.assertIsNone(current_reference(self.grant, target, job_id=self.session.log.job_id))
        self.assertIsNone(propose(self.session, self.image))
        self.ocr.assert_not_called()
        result = compare()
        self.assertEqual((result["candidates"], result["paired"], result["reference_paired"]), (1, 3, 3))
        self.assertTrue(result["geometry_only"] and result["old_point_on_source"] and result["gesture_on_target"])
        self.assertEqual([c.kwargs for c in self.ocr.call_args_list], [{"preserve_number_boundaries": True}]*2)
        self.ocr.return_value = rows + [dict(first, text="難易度", y=168, h=24),
                                        dict(other, text="★★★", y=318, h=24),
                                        dict(other, text="B【初", y=1180, h=20)]
        self.assertEqual(compare()["candidates"], 1)
        self.ocr.return_value = rows
        source = ref.job.detail["id"]
        ref.job.detail["id"] = key
        self.assertEqual(compare()["unknown"], "stage")
        ref.job.detail["id"] = source
        ref.decisions[0]["source"] = "replay"
        self.assertEqual(compare()["unknown"], "stage")
        ref.decisions[0]["source"] = "model"
        for text in ("進入不可", "別の項目", "STP読取不可", "難易度★", "★使用不可"):
            for y in (168, 318):
                blocked = rows + [dict(other, text=text, y=y, h=24)]
                for pair in ((blocked, rows), (rows, blocked)):
                    self.ocr.side_effect = pair
                    self.assertEqual(compare()["candidates"], 0)
        for bad in (rows[2:], rows[:2] + rows[4:], rows[:3] + rows[4:], rows + [other], rows + [cost],
                    rows + [dict(first, y=660)], rows + [dict(other, y=660)],
                    rows + [dict(first, text="難易度", y=160)], rows + [dict(other, text="★", y=330)],
                    rows + [dict(first, text="ロック")], rows + [dict(other, text="別の項目")],
                    rows + [dict(price, text="読取不可")], rows + [dict(other, text="未解放", y=318)],
                    rows + [dict(other, text="B【上級】")], [dict(first, x=0), *rows[1:]],
                    [first, dict(price, text=cost["text"]), *rows[2:]],
                    [first, dict(price, text="STP0 8消費"), *rows[2:]],
                    [*rows[:3], dict(cost, text="STP０ ９消費"), *rows[4:]],
                    [*rows[:4], dict(other, text=extra["level"], y=295), dict(cost, y=355)]):
            for pair in ((bad, rows), (rows, bad)):
                self.ocr.side_effect = pair
                self.assertEqual(compare()["candidates"], 0)
        for index, box in ((0, dict(first, w=160)), (2, dict(other, y=294, h=12))):
            shifted = rows.copy()
            shifted[index] = box
            self.ocr.side_effect = (shifted, rows)
            self.assertEqual(compare()["unknown"], "target_point")
        self.ocr.side_effect = None
        for name in (first["text"], other["text"]):
            tenant.activities["observations"] = [dict(title=target.jp, levels=[dict(name=name, access="locked")])]
            self.assertEqual(compare()["unknown"], "row_mismatch")
        extra["row"] = 1
        self.assertEqual(compare()["unknown"], "catalogue")

    def test_named_teacher_waits_for_page_then_reads_once_and_rechecks_live(self):
        key = self.named_session()
        other = np.full_like(self.image, 255)
        self.assertIsNone(propose(self.session, other))
        with self.assertNumQueries(0):
            self.assertIsNone(propose(self.session, other))
        self.assertFalse(self.session.tier_attempted)
        self.ocr.assert_not_called()
        rule = propose(self.session, self.image)
        self.assertEqual((rule["ref"], rule["key"], rule["points"]), (self.refs[0].pk, key, (700, 345)))
        self.assertIsNone(propose(self.session, self.image))
        self.assertTrue(recheck(rule, self.image, self.memory))
        for y in (300, 410, 455):
            changed = self.image.copy()
            changed[y:y+10, 340:380] = 255
            self.assertFalse(recheck(rule, changed, self.memory))
            self.assertEqual(rule["rejection"], "focus")
        moved = self.image.copy()
        moved[600:700, 20:120] = 255
        self.assertFalse(recheck(rule, moved, self.memory))
        self.assertEqual(rule["rejection"], "body")
        self.identity.owns.return_value = False
        self.assertFalse(recheck(rule, self.image, self.memory))
        self.assertEqual(rule["rejection"], "role")
        self.identity.owns.return_value = True
        self.assertFalse(recheck(dict(rule, deadline=0), self.image, self.memory))
        self.grant.job_ids.remove(str(self.refs[0].job_id))
        self.grant.save()
        self.assertFalse(recheck(rule, self.image, self.memory))
        self.assertEqual(rule["rejection"], "auth")
        self.assertEqual(self.ocr.call_count, 2)

    def test_named_ambiguous_or_moved_rows_do_not_issue_a_rule(self):
        self.named_session()
        rows = self.named_rows()
        first, price, other, cost = rows
        for bad in (rows + [other], rows + [dict(cost, y=500)], rows + [dict(other, text="B【鬼級】")],
                    rows + [dict(other, y=248, h=80, text="B【初級】")], rows + [dict(other, y=315, text="ロック")],
                    rows + [dict(other, y=289, text="ロック")],
                    [dict(first, w=160), price, other, cost], [first, price, dict(other, y=294, h=12), cost],
                    [dict(first, y=290), dict(price, y=350), dict(other, y=140), dict(cost, y=200)]):
            with self.subTest(rows=bad):
                session = SimpleNamespace(**vars(self.session))
                self.ocr.reset_mock()
                self.ocr.side_effect = [bad, rows]
                self.assertIsNone(propose(session, self.image))
                self.assertTrue(session.tier_attempted)
                reads = self.ocr.call_count
                self.assertIn(reads, (1, 2))
                self.assertIsNone(propose(session, self.image))
                self.assertEqual(self.ocr.call_count, reads)

    def test_named_locked_target_does_not_consume_ocr(self):
        self.named_session()
        tenant = self.grant.tenant
        tenant.activities["observations"] = [dict(title="Event", levels=[dict(name="A【鬼級】", access="locked")])]
        tenant.save(update_fields=["activities"])
        self.assertIsNone(propose(self.session, self.image))
        self.ocr.assert_not_called()

    def test_latest_model_can_have_a_different_key_and_position(self):
        ref = self.refs[-1]
        key = self.edge.scope, "other", "tap", "battle"
        edge = VisualTransition.objects.create(tenant=self.grant.tenant, scope=key[0], cue=key[1], action="tap",
                                               successor="battle", vector=b"", game_version="42")
        old = self.edge.knowledge
        Knowledge.objects.create(transition=edge, target=old.target, example=old.example, bound=old.bound)
        VisualTransition.objects.filter(pk=edge.pk).update(verified=ref.created)
        self.memory.confirmed[key] = b""
        trace = ScreenLog(None, "")
        trace.round = "1"
        trace.record_reuse(self.memory, key, "model_verified", "tap")
        ref.job.detail["reuse_trace"] = list(trace.reuse_trace)
        Job.objects.filter(pk=ref.job_id).update(detail=ref.job.detail)
        ref.decisions[0].update(x=381, source="model")
        ref.save()
        rule = propose(self.session, self.image)
        self.assertEqual((rule["ref"], rule["key"], rule["points"]),
                         (ref.pk, trace.reuse_trace[0]["key"], (706, 375)))

    def test_ambiguous_difficulty_proof_does_not_fall_back(self):
        ref = self.refs[0]
        ref.job.detail["reuse_trace"] *= 2
        Job.objects.filter(pk=ref.job_id).update(detail=ref.job.detail)
        self.assertIsNone(propose(self.session, self.image))
        self.ocr.assert_not_called()

    def test_duplicate_selection_does_not_fall_back(self):
        ref = self.refs[0]
        ScreenIncident.objects.create(job=ref.job, created=ref.created, phase="selection", decisions=ref.decisions)
        self.assertIsNone(propose(self.session, self.image))
        self.ocr.assert_not_called()

    def test_bad_latest_model_sequence_cannot_use_an_older_replay(self):
        ref = self.refs[-1]
        ref.job.detail["reuse_trace"][0]["kind"] = "model_verified"
        Job.objects.filter(pk=ref.job_id).update(detail=ref.job.detail)
        ref.decisions[0].update(source="model", seq=0)
        ref.save()
        self.assertIsNone(propose(self.session, self.image))
        self.ocr.assert_not_called()

    def test_truncated_teacher_cannot_authorize_replays(self):
        job = self.refs[0].job
        job.detail["reuse_truncated"] = True
        Job.objects.filter(pk=job.pk).update(detail=job.detail)
        self.assertIsNone(propose(self.session, self.image))
        self.ocr.assert_not_called()

    def test_different_subtitle_same_badges_and_cost(self):
        self.image[435:457, 419:531] = 0
        self.assertIsNone(propose(self.session, self.image))
        self.assertEqual(self.memory.counts["tier_mismatch"], 1)

    def test_missing_teacher(self):
        self.grant.job_ids = self.grant.job_ids[1:]
        self.grant.save()
        self.assertIsNone(propose(self.session, self.image))
        self.ocr.assert_not_called()

    def test_unresolved_failure(self):
        VisualTransition.objects.filter(pk=self.edge.pk).update(failure_count=1, consecutive_failures=1)
        self.assertIsNone(propose(self.session, self.image))
        self.ocr.assert_not_called()

    def test_preflight_and_worker_ignore_recovered_failures_and_obsolete_keys(self):
        VisualTransition.objects.filter(pk=self.edge.pk).update(failure_count=1)
        ScreenIncident.objects.filter(pk=self.refs[0].pk).update(screenshot=None)
        old = self.refs[1].job
        old.detail["reuse_trace"][0]["key"] = "0" * 32
        Job.objects.filter(pk=old.pk).update(detail=old.detail)
        self.assertEqual(propose(self.session, self.image)["ref"], self.refs[-1].pk)
        self.ocr.reset_mock()
        self.assertEqual(current_reference(self.grant, self.memory.quest), self.refs[-1].pk)
        self.ocr.assert_not_called()

    def test_expired_grant(self):
        self.grant.expires = timezone.now()
        self.grant.save()
        self.assertIsNone(propose(self.session, self.image))
        self.ocr.assert_not_called()
