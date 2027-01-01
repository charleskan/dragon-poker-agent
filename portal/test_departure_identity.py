from dataclasses import replace
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
from django.test import SimpleTestCase

from .cloud_vision import event_key, event_quests
from .jobs import Runner, departure_report
from .menu_session import Step
from .vmos_route import V08Route, departure_identity


class DepartureIdentity(SimpleTestCase):
    def setUp(self):
        events = {}
        for i, (level, cost) in enumerate((("甲・東【初級】", 15), ("甲・西【初級】", 15), ("甲・東【中級】", 36),
                                           ("祭 金★6銀★4", 60))):
            data = dict(jp="祭", level=level, row=i, cost=cost, until=None)
            events[event_key(data, vmos=True)] = data
        self.catalogue = dict(build="4", complete=True, keys=list(events), events=events)
        self.tenant = SimpleNamespace(provider="vmos", handover=dict(vmos=dict(installed_code=4)),
                                      activities=self.catalogue)
        self.quest, _, _, self.stars = event_quests(self.catalogue, vmos=True)
        self.ocr = self.enterContext(patch("portal.vmos_route.single_line"))
        self.header = np.zeros((34, 357), np.uint8)

    def test_full_title_preserves_branches_and_only_relaxes_grade_brackets(self):
        for text, expected in (("甲・東【初級】", "matched"), ("甲・東【初級)", "matched"), ("甲・東初級", "matched"),
                               ("甲・西【初級】", "mismatch"), ("甲・東「中級』", "mismatch"),
                               ("甲東【初級】", "unreadable"), ("甲・東】初級【", "unreadable"),
                               ("甲・東【【初級】", "unreadable"), ("【初級】", "unreadable"),
                               ("甲・東【初級】STP36消費", "unreadable"), ("STP15消費", "unreadable")):
            with self.subTest(text=text):
                self.ocr.return_value = text, .9
                self.assertEqual(departure_identity(self.tenant, self.quest, self.header), expected)
        self.ocr.return_value = "甲・東【初級】", .49
        self.assertEqual(departure_identity(self.tenant, self.quest, self.header), "unreadable")

    def test_each_star_group_needs_its_colour_and_count(self):
        for text in ("祭金★6銀★4", "祭", "祭★6★4", "祭金★銀★", "祭金★6", "金★6銀★4"):
            self.ocr.return_value = text, .91
            self.assertEqual(departure_identity(self.tenant, self.stars, self.header),
                             "matched" if text == "祭金★6銀★4" else "unreadable")

    def test_current_complete_catalogue_and_same_price_are_required_before_ocr(self):
        for change in (dict(complete=False), dict(build="5"), dict(keys=self.catalogue["keys"][:-1])):
            with patch.dict(self.catalogue, change):
                self.assertEqual(departure_identity(self.tenant, self.quest, self.header), "unreadable")
        self.assertEqual(departure_identity(self.tenant, replace(self.quest, stp=36), self.header), "unreadable")
        self.ocr.assert_not_called()
        other = dict(jp="別", level="甲・東 【初級】", row=0, cost=36, until=None)
        key = event_key(other, vmos=True)
        self.catalogue["keys"].append(key)
        self.catalogue["events"][key] = other
        self.ocr.return_value = "甲・東初級", .9
        self.assertEqual(departure_identity(self.tenant, self.quest, self.header), "ambiguous")

    def test_only_acknowledged_red_departure_for_this_owner_keeps_a_detached_header(self):
        route = V08Route(Mock(), Mock(), self.quest)
        route.screen_log = SimpleNamespace(seek_shortage=False)
        route.identity.owns.return_value = True
        image = np.zeros((1200, 540, 3), np.uint8)
        image[108:142, 88:445] = 89
        tap = dict(op="tap", x=320, y=2220)
        step = Step("event_run", "tap", tap_ack=(8, {"target": "出発する"}))
        self.assertIsNone(route.departure_header(image, tap, step, 8))
        image[1093:1135, 41:282, 2] = 255
        for bad in (replace(step, detour=True), replace(step, tap_ack=None), replace(step, tap_ack=(8, {})),
                    replace(step, tap_ack=(8, {"target": "戻る", "object": "battle"}))):
            self.assertIsNone(route.departure_header(image, tap, bad, 8))
        self.assertIsNone(route.departure_header(image, dict(tap, y=1900), step, 8))
        self.assertIsNone(route.departure_header(image, tap, step, 9))
        route.identity.owns.return_value = False
        self.assertIsNone(route.departure_header(image, tap, step, 8))
        route.identity.owns.return_value = True
        header = route.departure_header(image, tap, step, 8)
        image.fill(0)
        self.assertEqual(header.shape, (34, 357))
        self.assertTrue((header == 89).all())
        self.ocr.assert_not_called()

    def test_closed_single_run_reviews_once_and_only_exports_the_enum_and_sequence(self):
        log = SimpleNamespace(job_id=3, execution="one", round="1")
        route = SimpleNamespace(quest=self.quest, identity=Mock(), screen_log=log, departure=(8, self.header))
        args = SimpleNamespace(quest=self.quest.key, quest_entry=self.quest, identity=route.identity, screen_log=log,
                               visual_route=route)
        runner = SimpleNamespace(screen_log=log, tenant=self.tenant, job_id=3, execution="one",
                                 current=dict(id=self.quest.key), pool_closed=True, stop=Event(), finish=Event(),
                                 router=SimpleNamespace(counts={}))
        self.ocr.return_value = "甲・東初級", .9
        Runner._review_departure(runner, args, 1)
        Runner._review_departure(runner, args, 1)
        self.ocr.assert_called_once()
        self.assertEqual(self.ocr.call_args.args[0].shape, (68, 714))
        self.assertIsNone(route.departure)
        self.assertEqual(runner._departure, (self.quest.key, "matched", 8))
        data = dict(id=self.quest.key, workerControl="vmos_session_v1", phase="off", count=1, done=1, routes={})
        job = SimpleNamespace(active=False, action="run", result="success", command="", stop=False, detail=data,
                              pk=3, execution="one", options=dict(testRun=True))
        expected = dict(departure_identity="matched", departure_seq=8)
        self.assertEqual(departure_report(job, runner), expected)
        data.update(expected)
        self.assertEqual(departure_report(job), expected)
        for change in (dict(count=True), dict(done=0), dict(operatorReceipt={}), dict(routes=dict(agentInputs=1)),
                       dict(workerControl=""), dict(departure_seq=True), dict(departure_seq=2**53),
                       dict(departure_identity="任意字串"), dict(phase="running")):
            with patch.dict(data, change):
                self.assertIsNone(departure_report(job))
        with patch.dict(data, id=self.stars.key):
            self.assertIsNone(departure_report(job, runner))
        job.execution = "two"
        self.assertIsNone(departure_report(job, runner))
