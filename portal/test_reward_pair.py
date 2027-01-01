from dataclasses import replace
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
from django.test import SimpleTestCase

from drapo.stream import _reward_ack
from .jobs import Runner, _reward_pair, reward_report
from .menu_session import MENU_MAX_AGE, RESULTS_GOAL, Observation, Step
from .screen_log import ScreenLog


class RewardPair(SimpleTestCase):
    def setUp(self):
        self.key = "scan-" + "a" * 24
        self.data = dict(id=self.key, workerControl="vmos_session_v1", phase="off", routes={},
                         count=1, done=1, verified=1, sent=1, victories=0, outcome_unknown=True,
                         plays=[dict(round=1, seq=1, outcome="seen_on_field")])

    def window(self):
        log = ScreenLog("test", "one")
        log.trace_selection = log.review_outcome = True
        log.start_round(1)
        fields = dict(seq=7, connection=2, epoch=3)
        log.observe_clear(1., played=True, frame_number=1, **fields)
        return log, fields

    def test_window_uses_existing_ticks_and_first_panel_including_between_ticks(self):
        frame = np.zeros((1200, 540, 3), np.uint8)
        review = Observation(np.full_like(frame, 99), 10, 5.1, 5.1)
        with (patch("portal.vmos_panels.seen", return_value=False),
              patch("portal.vmos_panels.caption_candidate", return_value=[]) as candidate,
              patch("portal.vmos_panels.reward_panel", side_effect=lambda image: image[0, 0, 0] == 99),
              patch("portal.vmos_panels.caption_views") as read):
            log, fields = self.window()
            for n in range(2, 10):
                frame.fill(n)
                log.observe_clear((n + 1) / 2, frame, frame_number=n, **fields)
                self.assertIs(candidate.call_args.kwargs["bands"], log.reward_bands)
            log.review_reward(7, 2, 3, review)
            log.observe_clear(5.5, review.image, frame_number=11, **fields)
            log.seal_reward(8, 2, 3, review)
            seq, samples = log.reward_window
            self.assertEqual(seq, 8)
            self.assertEqual([[int(b[10, 200]) for b in pair] for pair in samples], [[n, n] for n in range(5, 10)])
            self.assertTrue(all(b.ndim == 2 and not np.shares_memory(b, frame) for pair in samples for b in pair))
            self.assertFalse(log._reward_tail)
            read.assert_not_called()
            log.start_round(2)
            self.assertIsNone(log.reward_window)

    def test_window_never_crosses_reset_or_replaces_unstable_anchor(self):
        frame = np.zeros((1200, 540, 3), np.uint8)
        review = Observation(frame, 10, 4., 4.)
        with (patch("portal.vmos_panels.seen", return_value=False),
              patch("portal.vmos_panels.caption_candidate", return_value=[]),
              patch("portal.vmos_panels.reward_panel") as panel):
            for case in ("epoch", "link", "hand", "played", "number", "gap", "delay", "input", "unstable", "review", "ack"):
                with self.subTest(case=case):
                    log, fields = self.window()
                    panel.return_value = False
                    log.observe_clear(1.5, frame, frame_number=2, **fields)
                    if case == "gap":
                        log.observe_clear(None)
                        fields.update(connection=3, epoch=4)
                    if case in ("hand", "played"):
                        log.observe_clear(1.7, played=case == "played", frame_number=3, **fields)
                    if case in ("unstable", "review"):
                        panel.return_value = True
                        log.observe_clear(2., frame, frame_number=3, **fields)
                        panel.return_value = False
                        if case == "review":
                            log.review_reward(7, 2, 3, Observation(frame, 4, 2.1, 2.1))
                            panel.return_value = True
                    fields.update({"link": dict(connection=3), "epoch": dict(epoch=4), "input": dict(seq=8)}.get(case, {}))
                    at = 3. if case == "delay" else 2.5
                    log.observe_clear(at, frame, frame_number=2 if case == "number" else 5, **fields)
                    panel.return_value = True
                    log.observe_clear(at + .5, frame, frame_number=6, **fields)
                    log.seal_reward(9 if case == "ack" else 8, fields["connection"], fields["epoch"], review)
                    if case in ("input", "unstable", "review", "ack"):
                        self.assertIsNone(log.reward_window[1])
                    else:
                        self.assertEqual(len(log.reward_window[1]), 1)

    def test_reward_caption_only_reads_verified_unknown_after_close_once(self):
        runner = SimpleNamespace(_reward=(self.key, "unchanged", 8), pool_closed=True, stop=Event(), finish=Event())
        data = dict(self.data, result="success")
        samples = ((1, 2), (3, 4))
        with patch("portal.vmos_panels.caption_views", return_value=("unknown", "unknown")) as read:
            for change in (dict(victories=1), dict(outcome_source="paired_caption"), dict(outcome_unknown=False),
                           dict(verified=0), dict(result="incomplete"), dict(phase="running")):
                log = SimpleNamespace(reward_window=(8, samples))
                Runner._finish_reward(runner, log, data | change)
                self.assertIsNone(log.reward_window)
            for state, closed, seq in (("no_panel", True, 8), ("single_panel", True, 8),
                                       ("changed", False, 8), ("increased", True, 9)):
                with patch.dict(vars(runner), pool_closed=closed, _reward=(self.key, state, seq)):
                    Runner._finish_reward(runner, SimpleNamespace(reward_window=(8, samples)), data)
            read.assert_not_called()
            log = SimpleNamespace(reward_window=(8, samples))
            Runner._finish_reward(runner, log, data)
            Runner._finish_reward(runner, log, data)
            self.assertEqual(runner._reward_caption, (runner._reward, "none", 2))
            self.assertEqual(read.call_count, 4)
            self.assertTrue(all(c.kwargs == dict(strict=True, exact=True) for c in read.call_args_list))
            self.assertEqual(data, dict(self.data, result="success"))

    def test_reward_caption_requires_consecutive_matching_direction_word_and_views(self):
        runner = SimpleNamespace(_reward=(self.key, "increased", 8), pool_closed=True, stop=Event(), finish=Event())
        clear, other, defeat, empty = ((word, word) for word in ("DUNGEONCLEAR", "QUESTCLEAR", "defeat", "unknown"))
        for reads, status in (((clear, empty, clear, empty), "clear_pair"), ((empty, defeat) * 2, "defeat_pair"),
                              ((clear, empty, empty, empty, clear, empty), "single"), ((empty, clear) * 2, "single"),
                              ((clear, empty, (clear[0], "unknown"), empty), "single"),
                              ((clear, empty, other, empty), "conflict"), ((clear, empty) * 2 + (empty, defeat), "conflict"),
                              ((OSError(), empty, empty, empty), "error")):
            size = len(reads) // 2
            with self.subTest(status=status), patch("portal.vmos_panels.caption_views", side_effect=reads):
                log = SimpleNamespace(reward_window=(8, ((1, 2),) * size))
                Runner._finish_reward(runner, log, dict(self.data, result="success"))
                self.assertEqual(runner._reward_caption, (runner._reward, status, size))

    def test_missing_short_or_out_of_time_windows_are_not_negative_reads(self):
        runner = SimpleNamespace(_reward=(self.key, "unreadable", 8), pool_closed=True, stop=Event(), finish=Event(),
                                 worker_until=0)
        with patch("portal.vmos_panels.caption_views") as read:
            for samples, state, size in ((None, "no_anchor", 0), ((), "short", 0), (((1, 2),), "short", 1),
                                         (((1, 2), (3, 4)), "error", 2)):
                log = SimpleNamespace(reward_window=(8, samples))
                Runner._finish_reward(runner, log, dict(self.data, result="success"))
                self.assertEqual(runner._reward_caption, (runner._reward, state, size))
            read.assert_not_called()

    def test_sampled_pair_uses_the_verified_neutral_ack_once_even_without_a_reward_panel(self):
        runner = SimpleNamespace(_reward=(self.key, "no_panel", 8), pool_closed=True, stop=Event(), finish=Event(),
                                 job_id=3, execution="one")
        log = SimpleNamespace(reward_window=None, take_result_pair=Mock(return_value="clear"))
        data = dict(self.data, result="success")
        for change in (dict(phase="running"), dict(result="incomplete"), dict(verified=0), dict(victories=1),
                       dict(outcome_unknown=False), dict(outcome_source="paired_caption"), dict(id="other")):
            Runner._finish_reward(runner, log, data | change)
        for change in (dict(pool_closed=False), dict(worker_until=0), dict(_reward=None)):
            with patch.dict(vars(runner), change):
                Runner._finish_reward(runner, log, data)
        log.take_result_pair.assert_not_called()
        Runner._finish_reward(runner, log, data)
        Runner._finish_reward(runner, log, data)
        log.take_result_pair.assert_called_once_with(8)
        self.assertEqual(data, dict(self.data, result="success"))
        job = SimpleNamespace(active=False, action="run", result="success", command="", stop=False,
                              detail=data, pk=3, execution="one", options=dict(testRun=True))
        base = dict(reward_pair="no_panel", reward_seq=8)
        self.assertEqual(reward_report(job, runner), dict(base, sampled_pair="clear"))
        runner._sampled_pair = (self.key, "no_panel", 9), "clear"
        self.assertEqual(reward_report(job, runner), base)
        with patch.dict(data, **base, sampled_pair="none", reward_caption="clear_pair", reward_samples=4):
            self.assertEqual(reward_report(job), dict(base, sampled_pair="none"))
            data["reward_pair"] = "unchanged"
            both = dict(reward_pair="unchanged", reward_seq=8, sampled_pair="none", reward_caption="clear_pair", reward_samples=4)
            self.assertEqual(reward_report(job), both)
            data["sampled_pair"] = "invalid"
            both.pop("sampled_pair")
            self.assertEqual(reward_report(job), both)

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
        runner._reward_caption = runner._reward, "clear_pair", 3
        self.assertEqual(reward_report(job, runner), dict(expected, reward_caption="clear_pair", reward_samples=3))
        runner._reward_caption = (self.key, "increased", 9), "clear_pair", 3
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
