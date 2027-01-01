from dataclasses import replace
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
from django.test import SimpleTestCase

from drapo.stream import _reward_ack
from .jobs import Runner, _reward_pair, reward_report
from .menu_session import MENU_MAX_AGE, RESULTS_GOAL, Observation, Step


class RewardPair(SimpleTestCase):
    def setUp(self):
        self.key = "scan-" + "a" * 24
        self.data = dict(id=self.key, workerControl="vmos_session_v1", phase="off", routes={},
                         count=1, done=1, verified=1, sent=1, victories=0, outcome_unknown=True,
                         plays=[dict(round=1, seq=1, outcome="seen_on_field")])

    def test_ack_uses_two_distinct_pre_input_frames_without_ocr(self):
        prior = Observation(np.zeros((1200, 540, 3), np.uint8), 10, 1., 1.)
        step = SimpleNamespace(reward_review=prior, seq=7, connection=2)
        session = SimpleNamespace(before=prior, single_battle=True, neutral_return=True,
                                  pending=Step(RESULTS_GOAL, "tap"))
        frame = SimpleNamespace(seq=7, captured=3., number=18, image=np.full_like(prior.image, 37))
        with patch("portal.vmos_panels.reward_evidence") as read:
            seq, connection, pending, before, current = _reward_ack(session, step, frame, 8, 8, 2)
            self.assertEqual((seq, connection, pending), (8, 2, session.pending))
            prior.image.fill(200)
            frame.image.fill(201)
            self.assertEqual((before[561, 342, 0], current[561, 342, 0]), (0, 37))
            self.assertFalse(current[:35].any())
            for ack, actual, link in ((9, 9, 2), (8, 9, 2), (8, 8, 3)):
                self.assertIsNone(_reward_ack(session, step, frame, ack, actual, link))
            for obj, change in ((frame, dict(number=10)), (frame, dict(captured=1.)),
                                (frame, dict(captured=2. + MENU_MAX_AGE)), (frame, dict(seq=8)),
                                (step, dict(seq=6)), (step, dict(reward_review=None)),
                                (session, dict(before=replace(prior))), (session, dict(neutral_return=False)),
                                (session, dict(pending=Step("loss_return", "tap")))):
                with patch.dict(vars(obj), change):
                    self.assertIsNone(_reward_ack(session, step, frame, 8, 8, 2))
            read.assert_not_called()

    def test_distinct_panels_require_exact_agreement(self):
        def evidence(xp, gold):
            return dict(panel=True, complete=True, xp_delta=xp, gold_delta=gold)

        gain, zero, missing = evidence(1, 2), evidence(0, 0), dict(panel=True, complete=False)
        with patch("portal.vmos_panels.reward_panel", return_value=True) as panel, \
                patch("portal.vmos_panels.reward_evidence") as read:
            for pair, state in (((False, False), "no_panel"), ((True, False), "single_panel"),
                                ((False, True), "single_panel")):
                panel.side_effect = pair
                self.assertEqual(_reward_pair(1, 2), state)
            read.assert_not_called()
            panel.side_effect = None
            for first, second, state in ((gain, gain, "increased"), (zero, zero, "unchanged"),
                                         (gain, evidence(1, 3), "changed"), (gain, zero, "changed"),
                                         (evidence(-1, -1), evidence(-1, -1), "conflict"),
                                         (evidence(0, 2), evidence(0, 2), "conflict"),
                                         (gain, evidence(True, 2), "unreadable"), (gain, missing, "unreadable"),
                                         (missing, gain, "unreadable")):
                read.reset_mock()
                read.side_effect = first, second
                self.assertEqual(_reward_pair(1, 2), state)
                self.assertEqual(read.call_count, 1 if first is missing else 2)

    def test_take_once_after_verified_return_before_decision_without_ocr(self):
        log = SimpleNamespace(job_id=3, execution="one", round="1", failed=False, usage={},
                              review_outcome=True, trace_selection=True)
        route = SimpleNamespace(quest=SimpleNamespace(key=self.key), identity=object(), screen_log=log)
        args = SimpleNamespace(visual_route=route, screen_log=log, identity=route.identity,
                               quest=self.key, quest_entry=route.quest)
        runner = SimpleNamespace(current=self.data, job_id=3, execution="one", screen_log=log, pool_closed=True,
                                 stop=Event(), finish=Event(), router=SimpleNamespace(counts={}),
                                 neutral_returned=True, neutral_conflict=False, loss_returned=False)
        runner._verified_return = Runner._verified_return.__get__(runner)
        sample = 8, object(), object()
        with patch("portal.vmos_panels.reward_evidence") as read:
            for obj, change in ((runner, dict(pool_closed=False)), (runner, dict(neutral_returned=False)),
                                (runner, dict(operator_receipt={})), (runner, dict(execution="other")),
                                (route, dict(identity=object())), (log, dict(failed=True))):
                with patch.dict(vars(obj), change):
                    route.reward_frames = sample
                    self.assertIsNone(Runner._reward_frames(runner, args, 1))
                    self.assertIsNone(route.reward_frames)
            route.reward_frames = sample
            self.assertIs(Runner._reward_frames(runner, args, 1), sample)
            self.assertIsNone(Runner._reward_frames(runner, args, 1))
            read.assert_not_called()

    def test_report_only_exports_bound_enum_and_first_ack(self):
        job = SimpleNamespace(active=False, action="run", result="success", command="", stop=False,
                              detail=self.data, pk=3, execution="one", options=dict(testRun=True))
        runner = SimpleNamespace(job_id=3, execution="one", _reward=(self.key, "increased", 8))
        expected = dict(reward_pair="increased", reward_seq=8)
        self.assertEqual(reward_report(job, runner), expected)
        self.data.update(expected)
        self.assertEqual(reward_report(job), expected)
        with patch.dict(self.data, usage={"1": {"neutral_next_seq": 9}}, victories=1, outcome_unknown=False):
            self.assertEqual(reward_report(job), expected)
        for change in (dict(phase="running"), dict(count=True), dict(verified=0), dict(operatorReceipt={}),
                       dict(routes=dict(agentInputs=1)), dict(reward_pair="other"), dict(reward_seq=True),
                       dict(reward_seq=2**53), dict(usage={"1": {"neutral_return_reconnect": 1}}),
                       dict(usage={"1": {"neutral_next_seq": 10}})):
            with patch.dict(self.data, change):
                self.assertIsNone(reward_report(job))
        job.execution = "other"
        self.assertIsNone(reward_report(job, runner))
