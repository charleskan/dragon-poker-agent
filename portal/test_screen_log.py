from datetime import datetime, timedelta
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

import cv2 as cv
import numpy as np
from django.db import connection, transaction
from django.db.models import Sum
from django.test import TestCase, override_settings
from django.utils import timezone

from . import dispatch, pool, screen_log
from .models import Dispatch, Job, ScreenIncident, Tenant
from .pool_api import new_pool
from .screen_log import IMAGE_TTL, MAX_IMAGE_BYTES, ScreenLog
from .tests import fixtures

MODEL = "google/gemini-4-neon"


@override_settings(CLOUD=True, LOCAL=False, COMPONENT="worker")
class ScreenLogTests(TestCase):
    def setUp(self):
        fixtures(self)
        self.t.owner, self.t.provider = self.u, "vmos"
        self.t.handover = {"pool": new_pool(self.u)}
        self.t.save()
        self.job = Job.objects.create(tenant=self.t, actor=self.u, action="run",
                                      execution="cloud", result="running")
        self.log = ScreenLog(self.job.pk, self.job.execution)
        self.ocr = self.enterContext(patch("portal.diagnostic_image.recognize", return_value=[]))
        self.public = np.full((1200, 540, 3), 180, np.uint8)
        cv.putText(self.public, "BEFORE", (50, 610), cv.FONT_HERSHEY_SIMPLEX, 1.2, (0, 0, 0), 2)

    def test_selection_flush_keeps_last_copies_in_capture_order(self):
        log = self.log
        log.start_round(1)
        log.trace_selection = True
        first = timezone.now() - timedelta(seconds=2)
        last = timezone.now()
        receipt = dict(frame=3, source="model")
        steps = [(("$difficulty",), dict(frame=1), self.public, first),
                 (("row_context",), dict(frame=2), self.public, first),
                 (("$difficulty",), receipt, self.public, last)]
        with self.assertNumQueries(0), patch("portal.screen_log._game_preview") as preview:
            log.record_selections(steps)
            log.record_selections(steps[:1])
            preview.assert_not_called()
        self.public.fill(0)
        receipt["frame"] = 4
        log.known()
        log.flush_selections()
        with self.assertNumQueries(0):
            log.flush_selections()
        a, b = self.job.screen_incidents.order_by("pk")
        self.assertEqual((a.created, b.created), (first, last))
        self.assertEqual(a.decisions, [dict(frame=2, round=1, target="row_context", count=1)])
        self.assertEqual(b.decisions, [dict(frame=3, source="model", round=1, target="$difficulty", count=2)])
        for row in (a, b):
            self.assertEqual(row.phase, "selection")
            image = cv.imdecode(np.frombuffer(row.screenshot, np.uint8), cv.IMREAD_COLOR)
            self.assertGreater(image.mean(), 170)

    def test_tier_sample_uses_the_unique_original_selection_and_does_not_survive_flush(self):
        from .tier_prefix import TierPrefix

        for case in ("ok", "missing", "duplicate", "bad_seq", "bad_point", "invalid", "opposed", "no_return"):
            log = ScreenLog(self.job.pk, self.job.execution)
            log.trace_selection = True
            log.start_round(1)
            pick = dict(frame=3, seq=4, x=True if case == "invalid" else 170, y=440)
            step = (("$difficulty", "row_context"), pick, self.public, timezone.now())
            log.record_selections([step, step] if case == "duplicate" else [step])
            if case != "missing":
                log.tier_prefix = TierPrefix(5 if case == "bad_seq" else 4, 171 if case == "bad_point" else 170, 440)
            if case == "opposed":
                log.decision(model=MODEL, action="defeat", outcome="proposed")
            returned = self.public.copy()
            if case != "no_return":
                log.remember(returned)
            with self.subTest(case=case), patch.object(log, "_authorized", return_value=False):
                sample = log.tier_sample()
                if case in ("ok", "missing"):
                    image, point, prefix, last = sample
                    self.assertIs(image, log._pending_selections[0][1])
                    self.assertEqual(point, (170, 440))
                    self.assertIs(prefix, log.tier_prefix)
                    self.assertIs(last, returned)
                else:
                    self.assertIsNone(sample)
                self.assertIsNone(log.flush_selections())
                self.assertIsNone(log.tier_prefix)
                self.assertIsNone(log.tier_sample())

    def test_selection_flush_discards_revoked_execution_and_never_retries(self):
        log = self.log
        log.start_round(1)
        log.trace_selection = True
        log.record_selections([(("row_context",), {}, self.public, timezone.now())])
        Job.objects.filter(pk=self.job.pk).update(execution="other")
        log.flush_selections()
        self.assertFalse(self.job.screen_incidents.exists())
        with self.assertNumQueries(0):
            log.flush_selections()

    def test_selection_flush_obeys_redaction_and_existing_image_limit(self):
        log = self.log
        log.start_round(1)
        log.trace_selection = True
        steps = [(("$difficulty", "row_context"), {}, self.public, timezone.now())]
        log.record_selections(steps)
        with patch("portal.diagnostic_image.sensitive", return_value=True):
            log.flush_selections()
        log.unknown("menu", self.public)
        log.record_selections(steps)
        with patch("portal.screen_log.MAX_IMAGES", 1):
            log.flush_selections()
        a, original, b = self.job.screen_incidents.order_by("pk")
        self.assertTrue(original.screenshot)
        for row in (a, b):
            self.assertIsNone(row.screenshot)
            self.assertEqual([d["target"] for d in row.decisions], ["$difficulty", "row_context"])

    def test_selection_flush_skips_disabled_empty_and_other_rounds(self):
        log = self.log
        steps = [(("$difficulty",), {}, self.public, timezone.now())]
        with self.assertNumQueries(0):
            log.start_round(1)
            log.record_selections(steps)
            log.trace_selection = True
            log.record_selections([])
            log.flush_selections()
            log.start_round(2)
            log.record_selections(steps)
            log.flush_selections()

    def test_meter_all_calls_without_an_incident_and_split_counter_deltas_by_round(self):
        log = self.log
        log.decision(model=MODEL, action="wait", outcome="waiting", elapsed_ms=23, cost=0)
        log.decision(model=MODEL, action="tap", outcome="executed", called=False)
        log.decision(model="typesafe/jev-1.16", action="tap", outcome="proposed")
        log.counts.update(memory=3)
        log.start_round(1)
        log.decision(model=MODEL, action="tap", outcome="proposed", elapsed_ms=550, cost=.000021)
        log.counts.update(memory=4, replayed=1, replay_success=1, nav_miss_target_missing=2)
        progress = log.snapshot()
        log.decision(model=MODEL, action="victory", phase="results", outcome="proposed", elapsed_ms=89)
        log.start_round(2)
        log.counts.update(local_waits=2, wait_success=1, nav_miss_target_missing=3)
        setup, first, second = log.snapshot().values()
        self.assertEqual((setup["wait"], setup["calls"], setup["unpriced"], setup["elapsed_ms"]), (1, 1, 0, 23))
        self.assertEqual((setup["jev_calls"], setup["jev_unpriced"], setup["jev_nano_usd"]), (1, 1, 0))
        self.assertEqual((first["jev_calls"], first["jev_unpriced"], first["jev_nano_usd"]), (0, 0, 0))
        self.assertEqual(progress["1"]["calls"], 1)
        self.assertEqual((first["nav_miss_target_missing"], second["nav_miss_target_missing"]), (2, 1))
        self.assertEqual((first["calls"], first["navigation"], first["outcome"], first["elapsed_ms"]), (2, 1, 1, 639))
        self.assertEqual((first["micro_usd"], first["unpriced"], first["memory"], first["replay_success"]), (21, 1, 1, 1))
        self.assertEqual((second["memory"], second["replayed"], second["local_waits"], second["wait_success"]), (0, 0, 2, 1))

    def test_jev_prices_are_separate_from_gemini_and_reuse_even_without_an_incident(self):
        log = self.log
        self.assertEqual(tuple(log.snapshot()["0"][k] for k in screen_log.JEV_KEYS), (0, 0, 0))
        wait = dict(model="typesafe/jev-1.16", action="wait", outcome="waiting", reason="not_ready")
        for price in (90405, 90363, 90489, 90531, 90363, 90510, 90510, 90510):
            log.decision(**wait, cost=price / 1_000_000_000)
        log.decision(**wait, called=False, cost=.1)
        log.decision(**wait, called=1, cost=.1)
        setup = log.snapshot()["0"]
        self.assertEqual(tuple(setup[k] for k in screen_log.JEV_KEYS), (8, 0, 723681))
        self.assertFalse(any(setup.get(k) for k in ("calls", "wait", "micro_usd", "unpriced", "replayed")))
        log.start_round(1)
        log.decision(**wait, cost=0)
        log.decision(**wait, cost=3)
        for price in (None, -1, float("nan"), float("inf"), 1e308, 1e-12):
            log.decision(**wait, cost=price)
        first = log.snapshot()["1"]
        self.assertEqual(tuple(first[k] for k in screen_log.JEV_KEYS), (8, 6, 3_000_000_000))
        self.assertEqual(log.snapshot()["0"], setup)
        log.start_round(2)
        log.decision(**wait, cost=9_000_000)
        log.decision(**wait, cost=10_000)
        second = log.snapshot()["2"]
        self.assertEqual(tuple(second[k] for k in screen_log.JEV_KEYS), (2, 1, 9_000_000_000_000_000))

    def test_billed_navigation_wait_and_outcome_split_and_motion_evidence(self):
        from .screen_log import recent_decisions

        log = self.log
        log.unknown("results", self.public)
        log.decision(model=MODEL, action="tap", phase="event_run", outcome="proposed", cost=.001)
        log.review_motion = True
        log.decision(model=MODEL, action="tap", phase="event_run", outcome="proposed", cost=.001)
        log.decision(model=MODEL, action="wait", phase="results", outcome="waiting", cost=.002)
        log.review_motion = False
        log.decision(model=MODEL, action="victory", phase="results", outcome="proposed", cost=.004)
        log.decision(model=MODEL, action="finish", phase="loss_return", outcome="proposed", cost=.001)
        row = log.snapshot()["0"]
        self.assertEqual([row[k + "_micro_usd"] for k in ("navigation", "wait", "outcome")], [2000, 2000, 5000])
        self.assertEqual(row["micro_usd"], 9000)
        actions = recent_decisions(self.job.screen_incidents.get().decisions)
        self.assertEqual([d.get("review_motion") for d in actions], [None, True, True, False, False])

    def test_prediction_counts_are_per_round_and_snapshots_are_idempotent(self):
        log = self.log
        log.start_round(1)
        log.counts.update(graph_predictions=3, graph_hits=2, adaptive_hits=1, result_replays=1)
        first = log.snapshot()["1"]
        log.start_round(2)
        log.counts.update(graph_predictions=4, graph_hits=3, adaptive_hits=2, result_replays=3)
        rows = log.snapshot()
        self.assertEqual(rows["1"], first)
        self.assertEqual([rows["2"][k] for k in ("graph_predictions", "graph_hits", "adaptive_hits", "result_replays")],
                         [1, 1, 1, 2])

    def test_battle_intervals_exclude_reconnects_and_round_boundaries(self):
        log = self.log
        log.start_round(1)
        log.battle_tick(10)
        log.battle_tick(11.25)
        log.battle_tick(12, local=False)
        log.battle_tick(None)
        log.battle_tick(20)
        log.battle_tick(21)
        log.counts.update(nav_replays=2)
        log.start_round(2)
        log.battle_tick(55)
        log.battle_tick(56, local=False)
        first, second = (log.snapshot()[key] for key in ("1", "2"))
        self.assertEqual((first["battle_ms"], first["local_observe_ms"], first["nav_replays"]), (3000, 2250, 2))
        self.assertEqual((second["battle_ms"], second["local_observe_ms"], second["nav_replays"]), (1000, 0, 0))

    def test_caption_stats_reset_only_diagnostics_on_each_verified_window(self):
        log = self.log
        log.review_outcome = True
        log.start_round(1)
        log.observe_clear(1, played=True)
        self.assertIsNone(log.start_caption_stats())
        log.trace_selection = True
        log.observe_clear(2, played=True)
        row = log.start_caption_stats()
        row.update(caption_close_board_changed=1, caption_board_checked=1, caption_board_ready=1, clear_samples=4)
        self.assertEqual(log.snapshot()["1"]["caption_close_board_changed"], 1)
        log.observe_clear(3)
        self.assertEqual(log.caption_at_review(1), ("no_play", None))
        log.observe_clear(4, played=True)
        self.assertIs(log.start_caption_stats(), row)
        self.assertFalse(row.keys() & set(screen_log.CAPTION_CLOSE_KEYS))
        self.assertEqual(row["clear_samples"], 4)
        self.assertEqual(log.caption_at_review(1), ("no_candidate", None))
        log.start_round(2)
        self.assertIsNone(log.start_caption_stats())

    def test_late_sampling_only_on_existing_closed_caption_ticks(self):
        log = self.log
        log.trace_selection = log.review_outcome = True
        log.start_round(1)
        fields = dict(seq=5, connection=0, epoch=1, frame_number=1)
        with (patch("portal.vmos_panels.seen", return_value=False),
              patch("portal.vmos_panels.caption_candidate", return_value=[]) as candidate):
            log.observe_clear(1, played=True, **fields)
            fields["frame_number"] = 2
            self.assertFalse(log.observe_clear(1.1, self.public, **fields))
            log.observe_clear(1.2)
            self.assertFalse(log.observe_clear(1.4, self.public, **fields))
            self.assertIs(log.observe_clear(1.7, self.public, **fields), True)
            log.observe_clear(None)
            fields.update(epoch=2, connection=1)
            self.assertIs(log.observe_clear(2, self.public, **fields), True)
            review = log.caption_at_review(2)
            self.assertEqual(review, ("no_play", None))
            self.assertIs(log.seal_caption(review, False, seq=6, connection=1), False)
            self.assertFalse(log.observe_clear(3, self.public, **fields))
            candidate.assert_called_once()
        self.ocr.assert_not_called()
        self.assertIsNone(log.late_caption)

    def sampled_result(self):
        self.enterContext(patch("portal.vmos_panels.seen", return_value=False))
        self.enterContext(patch("portal.vmos_panels.reward_panel", return_value=False))
        self.enterContext(patch("portal.vmos_panels.caption_views", side_effect=AssertionError("live OCR")))
        self.candidates = self.enterContext(patch("portal.vmos_panels.caption_candidate"))
        self.hud = Mock()
        self.paired = self.enterContext(patch("portal.vmos_panels.paired_caption", return_value="clear"))
        self.result_fields = dict(seq=5, connection=0, epoch=2, hud=self.hud)
        self.log.trace_selection = self.log.review_outcome = True
        self.log.start_round(1)
        self.log.observe_clear(0., played=True, frame_number=1, **self.result_fields)

    def result_tick(self, n, score=1., *, strong=True, shape=(50, 444), image=None, at=None, **fields):
        self.hud.return_value = dict(sp_label=.91, cpu_seats=2 if strong else 0)
        self.candidates.return_value = [(score, np.full(shape, n, np.uint8))] if shape else []
        return self.log.observe_clear(n / 2 if at is None else at, self.public.copy() if image is None else image,
                                      frame_number=n, **(self.result_fields | fields))

    def test_result_pair_survives_late_probe_consumption_and_uses_best_weaker_score_then_latest(self):
        from drapo.stream import _LateCaption

        self.sampled_result()
        log = self.log
        log.observe_clear(.25, frame_number=1, **self.result_fields)
        probe = _LateCaption(5, 0)
        for n, score in enumerate((9, 8, 1, 4, 3, 3, 2, 7), 2):
            self.assertTrue(self.result_tick(n, score, strong=n > 3))
            item = SimpleNamespace(number=n, at=n / 2, sequence=5, epoch=2, cue="unknown")
            probe.sample(item, self.public, self.hud, shared=log.result_sample)
            probe.take(0)
        self.assertEqual(self.hud.call_count, 8)
        self.assertEqual(self.candidates.call_count, 8)
        self.assertEqual(log.caption_at_review(2), ("no_play", None))
        log.seal_reward(6, 0, 2, SimpleNamespace(seq=10, at=5.))
        self.assertEqual(log.reward_window, (6, None))
        self.paired.assert_not_called()
        self.assertEqual(log.take_result_pair(6), "clear")
        self.assertIsNone(log.take_result_pair(6))
        self.paired.assert_called_once()
        first, a, second, b = self.paired.call_args.args
        self.assertIsNot(first, second)
        self.assertEqual((a[0, 0], b[0, 0]), (6, 7))
        self.assertFalse(self.job.screen_incidents.exists())

    def test_completed_result_pair_survives_later_sampling_gap_but_not_connection_change(self):
        self.sampled_result()
        log = self.log
        for connection in (0, 1):
            with self.subTest(connection=connection):
                log.observe_clear(0., played=True, frame_number=1, **self.result_fields)
                self.result_tick(2)
                self.result_tick(3)
                self.result_tick(9, score=9, epoch=3, connection=connection)
                log.seal_reward(6, connection, 4, SimpleNamespace(seq=12, at=6.))
                self.assertEqual(log.take_result_pair(6), "none" if connection else "clear")
        self.paired.assert_called_once()
        self.assertEqual([int(b[0, 0]) for b in self.paired.call_args.args[1::2]], [2, 3])

    def test_result_pair_rejects_discontinuities_and_same_source(self):
        self.sampled_result()
        log = self.log
        for case in ("frame", "source", "time", "epoch", "connection", "sequence", "direction",
                     "empty", "pending", "disconnect", "new_play", "review", "ack", "forgotten"):
            with self.subTest(case=case):
                log.observe_clear(0., played=True, frame_number=1, **self.result_fields)
                self.result_tick(2, image=self.public)
                if case == "empty":
                    self.result_tick(3, shape=None)
                self.result_tick(2 if case == "frame" else 4, at=2.1 if case == "time" else 2.,
                                 image=self.public if case == "source" else None,
                                 shape=(88, 472) if case == "direction" else (50, 444),
                                 epoch=3 if case == "epoch" else 2, connection=int(case == "connection"),
                                 seq=7 if case == "sequence" else 5)
                if case in ("pending", "disconnect", "new_play"):
                    log.observe_clear(None if case == "disconnect" else 2.1, played=case == "new_play",
                                      frame_number=5, **self.result_fields)
                log.seal_reward(6, 0, 2, SimpleNamespace(seq=3 if case == "review" else 6, at=3.))
                if case == "forgotten":
                    log.remember(None)
                self.assertIn(log.take_result_pair(7 if case == "ack" else 6), ("none", None))
        self.paired.assert_not_called()

    def test_result_pair_is_diagnostic_and_vetoes_opposed_verdicts(self):
        self.sampled_result()
        log = self.log
        for result, expected in (("blocked", "blocked"), ("clear", "conflict"), ("defeat", "conflict")):
            with self.subTest(result=result):
                self.paired.return_value = result
                log.observe_clear(0., played=True, frame_number=1, **self.result_fields)
                self.result_tick(2)
                self.result_tick(3)
                log.seal_reward(6, 0, 2, SimpleNamespace(seq=4, at=2.))
                log.decision(model=MODEL, action="defeat", outcome="proposed")
                log._saw_clear = True
                self.assertEqual(log.take_result_pair(6), expected)
                self.assertIsNone(log.pair_decision)

    def test_late_pair_requires_an_earlier_hud_and_two_adjacent_samples_in_one_segment(self):
        from drapo.stream import _LateCaption

        probe = _LateCaption(5, 0)
        candidate = self.enterContext(patch("portal.vmos_panels.caption_candidate"))
        def sample(n, *, hud=True, epoch=1, shape=(50, 444), seq=5, at=None):
            candidate.return_value = [(1, SimpleNamespace(shape=shape))] if shape else []
            item = SimpleNamespace(number=n, at=n / 2 if at is None else at, sequence=seq, epoch=epoch, cue="unknown")
            probe.sample(item, self.public, lambda _: dict(sp_label=.91, cpu_seats=2 if hud else 0))

        sample(1, hud=False)
        self.assertEqual(probe.take(0), (1, 0))
        sample(1)
        candidate.assert_not_called()
        sample(2, shape=None)
        self.assertEqual(probe.take(0), (1, 1))
        for options in (dict(epoch=2), dict(shape=(88, 472)), dict(at=2.01), dict(at=1)):
            sample(1)
            sample(2)
            sample(3, **options)
            self.assertEqual(probe.take(0), (1, 2))
        sample(1)
        sample(2)
        sample(3, shape=None)
        sample(4)
        self.assertEqual(probe.take(0), (1, 2))
        for first, second, expected in ((False, False, 3), (False, True, 3), (True, True, 4)):
            sample(1)
            sample(2, hud=first)
            sample(3, hud=second, at=2)
            self.assertEqual(probe.take(0), (1, expected))
            self.assertIsNone(probe.take(0))
        sample(1)
        sample(2)
        probe.reset()
        sample(3, hud=False)
        self.assertEqual(probe.take(1), (2, 0))
        sample(1)
        sample(2)
        sample(3, seq=6)
        self.assertIsNone(probe.take(1))
        self.ocr.assert_not_called()

    def test_clear_probe_is_passive_and_isolates_confirmed_plays_and_gaps(self):
        log = self.log
        log.start_round(1)
        with patch("portal.vmos_panels.seen", side_effect=[True, True, True, True, False, ValueError(), False]) as seen:
            log.observe_clear(1, played=True)
            log.observe_clear(2, self.public)
            log.trace_selection = True
            log.observe_clear(None)
            log.observe_clear(3, self.public)
            seen.assert_not_called()
            log.observe_clear(4, played=True)
            log.observe_clear(4.1, self.public)
            log.observe_clear(4.2, self.public)
            log.observe_clear(4.7, self.public)
            log.observe_clear(5, played=True)
            log.observe_clear(6, self.public)
            log.observe_clear(None)
            log.observe_clear(7, self.public)
            log.observe_clear(7.1, self.public)
            log.observe_clear(7.5, self.public)
            log.observe_clear(8, played=True)
            log.observe_clear(9, self.public)
            log.observe_clear(10, self.public)
            log.start_round(2)
            log.observe_clear(11, self.public)
            self.assertEqual(seen.call_count, 7)
        row = log.snapshot()["1"]
        self.assertEqual({k: v for k, v in row.items() if k.startswith("clear_")},
                         dict(clear_samples=4, clear_hits=3, clear_segments_hit=2, clear_before_play=1,
                              clear_before_gap=1, clear_gaps=1, clear_gap_samples=2, clear_gap_hits=1, clear_errors=1))
        self.assertFalse(ScreenIncident.objects.filter(job=self.job).exists())

    def test_caption_is_one_band_from_only_the_last_confirmed_segment(self):
        log = self.log
        self.job.options = {"testRun": True}
        self.job.save()
        log.trace_selection = True
        log.start_round(1)
        image = np.zeros_like(self.public)
        for x in range(60, 480, 16):
            image[431:463, x:x+10] = 245
        with self.assertNumQueries(0), patch("portal.diagnostic_image.recognize") as ocr:
            log.observe_clear(1, played=True)
            log.observe_clear(2, image)
            self.assertIsNotNone(log._caption)
            log.observe_clear(3)
            log.observe_clear(4, image)
            self.assertIsNone(log._caption)
            log.observe_clear(5, played=True)
            log.observe_clear(6, image)
            log.observe_clear(None)
            self.assertIsNone(log._caption)
            log.observe_clear(7, image)
            ocr.assert_not_called()
        with patch("portal.diagnostic_image.recognize", return_value=[{"text": "CPU"}]):
            log.flush_selections()
            log.flush_selections()
        row = self.job.screen_incidents.get()
        self.assertEqual((row.phase, row.decisions), ("caption", [{"gap": True}]))
        self.assertEqual(cv.imdecode(np.frombuffer(row.screenshot, np.uint8), cv.IMREAD_UNCHANGED).shape, (50, 444))

    def test_neutral_caption_seals_once_and_reads_only_at_exit(self):
        band = np.zeros((50, 444), np.uint8)
        for review, ack, views, status in (
                (1, 1, ("DUNGEONCLEAR", "DUNGEONCLEAR"), "clear"),
                (1, 1, ("clear", "defeat"), "unknown"),
                (2, 2, None, "gap_before_review"),
                (1, 2, ("defeat", "defeat"), "defeat")):
            log = ScreenLog(self.job.pk, self.job.execution)
            log.trace_selection = True
            log.start_round(1)
            with (self.subTest(status=status), self.assertNumQueries(0),
                  patch("portal.diagnostic_image.image_safety", return_value="blocked"),
                  patch("portal.vmos_panels.caption_candidate", side_effect=[[(1., band)], [(2., band.copy())]]),
                  patch("portal.vmos_panels.caption_views", return_value=views) as read):
                log.observe_clear(1, played=True, epoch=1)
                log.observe_clear(2, self.public, epoch=1)
                snapshot = log.caption_at_review(review)
                log.observe_clear(3, self.public, epoch=ack)
                log.seal_caption(snapshot, ack != review)
                log.observe_clear(None)
                log.remember(None)
                log.failed = True
                log.seal_caption(log.caption_at_review(ack), False)
                read.assert_not_called()
                log.flush_selections()
                log.flush_selections()
                self.assertEqual(read.call_count, int(views is not None))
                if views is not None:
                    self.assertIs(read.call_args.args[0], band)
                self.assertEqual(log.snapshot()["1"]["neutral_review_gap"], int(ack != review))
                self.assertEqual(log.snapshot()["1"]["neutral_play_gap"], int(review != 1))
                self.assertEqual(log.snapshot()["1"]["neutral_caption_" + status], 1)

    def test_neutral_caption_retains_only_the_band_reviewed_before_ack(self):
        self.job.options = {"testRun": True}
        self.job.save()
        log = self.log
        log.trace_selection = True
        log.start_round(1)
        band = np.full((50, 444), 72, np.uint8)
        later = np.full_like(band, 198)
        with (patch("portal.vmos_panels.caption_candidate", side_effect=[[(1., band)], [(2., later)]]),
              patch("portal.vmos_panels.caption_views", return_value=("defeat", "defeat")) as read,
              patch("portal.diagnostic_image.image_safety", return_value="safe") as sensitive):
            log.observe_clear(1, played=True, epoch=1)
            log.observe_clear(2, self.public, epoch=1)
            snapshot = log.caption_at_review(1)
            captured = log._caption[3]
            log.observe_clear(3, np.zeros_like(self.public), epoch=2)
            log.seal_caption(snapshot, True)
            log.remember(None)
            log.flush_selections()
            log.flush_selections()
        read.assert_called_once_with(band, exact=True)
        np.testing.assert_array_equal(sensitive.call_args.args[0], self.public)
        row = self.job.screen_incidents.get()
        self.assertEqual((row.phase, row.created, row.decisions), ("caption", captured, [{"gap": False}]))
        np.testing.assert_array_equal(cv.imdecode(np.frombuffer(row.screenshot, np.uint8), cv.IMREAD_UNCHANGED), band)

    def paired_log(self, connection=1, image=None, *, selected=False):
        log = ScreenLog(self.job.pk, self.job.execution)
        log.trace_selection = log.review_outcome = True
        log.start_round(1)
        if selected:
            log.record_selections([(("$difficulty",), dict(seq=2), self.public, timezone.now())])
        if image is not None:
            log.remember(image, "battle")
        log.observe_clear(1., played=True, epoch=1, frame_number=10, seq=4, connection=connection)
        return log

    def test_pre_gap_pair_observes_only_the_original_hand_without_reading_or_reusing_it(self):
        band = np.zeros((50, 444), np.uint8)
        for case, pair, issued in (("empty", 0, 1), ("single", 1, 0), ("stale", 2, 1), ("fresh", 3, 1),
                                   ("no_ticket", 3, 0), ("pending", 3, 0), ("epoch", 4, 1), ("seq", 4, 0),
                                   ("frame", 4, 0), ("invalidated", 4, 0), ("no_selection", 4, 1)):
            log = self.paired_log(0, selected=case != "no_selection")
            with (self.subTest(case=case), self.assertNumQueries(0), patch.object(log, "_flush_selections"),
                  patch("portal.vmos_panels.seen", return_value=False),
                  patch("portal.vmos_panels.caption_candidate", return_value=[] if case == "empty" else [(1, band)]),
                  patch("portal.vmos_panels.caption_views") as read,
                  patch("portal.vmos_panels.paired_caption") as paired,
                  patch("portal.diagnostic_image.image_safety") as safety):
                log.observe_clear(1.5, self.public, epoch=1, frame_number=11, seq=4, connection=0)
                if case != "single":
                    log.observe_clear(2.6 if case == "stale" else 2.5, self.public, epoch=1,
                                      frame_number=12, seq=4, connection=0)
                if case == "invalidated":
                    log.invalidate_pair()
                if case == "pending":
                    self.assertIs(log.caption_at_review(1)[0], log._caption)
                    self.assertIsNotNone(log._pair_review)
                    self.assertIsNone(log.gap_ticket(4, 0))
                ticket = log.gap_ticket(4, 0) if issued else None
                log.observe_clear(None, epoch=2 if case == "epoch" else 1, frame_number=11 if case == "frame" else 12,
                                  seq=5 if case == "seq" else 4, connection=0)
                self.assertIsNone(log._caption)
                self.assertIsNone(log._pair_peer)
                self.assertIsNone(log._pair_review)
                log.remember(None)
                if issued:
                    log.resume_gap(ticket, 1)
                    self.assertEqual(log._pair_play, (4, 1, 0, 0.))
                snapshot = log.caption_at_review(3)
                self.assertEqual(snapshot, ("no_candidate" if case == "empty" else "gap_before_review", True))
                self.assertIs(log.seal_caption(snapshot, True, seq=5, connection=1), False)
                log.note_pair_return(5, 1)
                self.assertIsNone(log.flush_selections())
                row = log.snapshot()["1"]
                self.assertEqual(tuple(row.get(k) for k in screen_log.PRE_GAP_KEYS), (pair, issued))
                self.assertFalse(row.keys() & set(screen_log.GAP_OBSERVATION_KEYS))
                self.assertIsNone(log.pair_decision)
                self.assertIsNone(log.gap_pair)
                read.assert_not_called()
                paired.assert_not_called()
                safety.assert_not_called()

    def test_pre_gap_diagnostics_expire_on_another_hand_or_disconnect(self):
        for case in ("played", "board", "discarded", "second", "sealed", "other_connection", "disabled"):
            connection = int(case == "other_connection")
            log = self.paired_log(connection, selected=True)
            with self.subTest(case=case):
                if case == "sealed":
                    log.seal_caption(log.caption_at_review(1), False, seq=5, connection=0)
                    self.assertIsNotNone(log._neutral_caption)
                if case == "disabled":
                    log.trace_selection = False
                log.observe_clear(None, epoch=1, frame_number=10, seq=4, connection=connection)
                if case in ("played", "board", "discarded", "second"):
                    self.assertEqual(log.snapshot()["1"]["pre_gap_ticket"], 0)
                    if case == "discarded":
                        log.discard_gap()
                    elif case == "second":
                        log.observe_clear(None, epoch=2, frame_number=1, seq=4, connection=1)
                    else:
                        log.observe_clear(2., played=case == "played", epoch=2, frame_number=1, seq=5, connection=1)
                self.assertFalse(log.snapshot()["1"].keys() & set(screen_log.PRE_GAP_KEYS))

    def test_gap_observation_only_counts_the_pair_present_at_the_matching_review(self):
        band = np.zeros((50, 444), np.uint8)
        for case, expected in (
                ("fresh", (1, 1, 1)), ("stale", (1, 1, 0)), ("single", (1, 0, 0)), ("split", (1, 0, 0)),
                ("no_selection", (1, 0, 0)), ("invalidated", (1, 0, 0)), ("backward", (0, 0, 0)),
                ("ack", None), ("connection", None), ("snapshot", None), ("disconnect", None)):
            log = self.paired_log(0, selected=case != "no_selection")
            with (self.subTest(case=case), self.assertNumQueries(0),
                  patch.object(log, "_flush_selections"), patch.object(log, "_store_caption") as store,
                  patch("portal.vmos_panels.seen", return_value=False),
                  patch("portal.vmos_panels.caption_candidate", return_value=[(1, band)]),
                  patch("portal.vmos_panels.caption_views") as read,
                  patch("portal.vmos_panels.paired_caption") as paired):
                log.observe_clear(1.5, self.public, epoch=1, frame_number=11, seq=4, connection=0)
                if case != "single":
                    log.observe_clear(2.6 if case == "stale" else 2., self.public, epoch=2 if case == "split" else 1,
                                      frame_number=12, seq=4, connection=0)
                snapshot = log.caption_at_review(0 if case == "backward" else 3)
                self.assertEqual(snapshot, ("gap_before_review", True))
                self.assertFalse(log.snapshot()["1"].keys() & set(screen_log.GAP_OBSERVATION_KEYS))
                log.observe_clear(3., self.public, epoch=3, frame_number=13, seq=4, connection=0)
                if case == "single":
                    log.observe_clear(3.5, self.public, epoch=3, frame_number=14, seq=4, connection=0)
                if case == "invalidated":
                    log.invalidate_pair()
                if case == "disconnect":
                    log.observe_clear(None)
                if case == "snapshot":
                    snapshot = (snapshot[0], snapshot[1])
                self.assertIs(log.seal_caption(snapshot, True, seq=6 if case == "ack" else 5,
                                               connection=int(case == "connection")), False)
                log.note_pair_return(5, 0)
                self.assertIsNone(log.flush_selections())
                self.assertIsNone(log.pair_decision)
                self.assertEqual(log.paired_caption, "unpaired" if expected else None)
                row = log.snapshot()["1"]
                self.assertEqual(row["neutral_caption_gap_before_review"], 1)
                self.assertEqual(tuple(row.get(k) for k in screen_log.GAP_OBSERVATION_KEYS), expected or (None,) * 3)
                read.assert_not_called()
                paired.assert_not_called()
                store.assert_not_called()

    def test_pair_decision_requires_a_verified_selection_and_an_unbroken_final_hand(self):
        from drapo.registration import Unrecognized
        from .menu_session import MenuSession, Step
        from .vmos_panels import caption_bands

        for case in ("clear", "defeat", "reverified", "window_reset", "save_error", "no_battle", "no_selection", "duplicate",
                     "late_selection", "wrong_return", "new_hand", "sealed_hand", "return_gap", "resume",
                     "stale", "backward_frame", "backward_time", "loss_proposal", "win_proposal", "win_box", "no_win_box",
                     "peer_clear", "blocked_conflict", "loss_hard", "loss_split", "hud", "hud_loss", "hud_veto", "hud_opposed",
                     "hud_mixed", "hud_shift", "hud_clean", "hud_anchor", "hud_stale", "hud_resume",
                     "hud_token", "hud_token_anchor", "hud_token_prior_gap", "hud_token_bad_selection",
                     "clear_seen", "blocked", "sensitive_peer", "missing", "ocr_error", "weak_hud"):
            loss = case in ("defeat", "win_proposal", "win_box", "no_win_box", "clear_seen", "peer_clear",
                            "blocked_conflict", "loss_hard", "loss_split", "hud_loss")
            word = "GAME OVER" if loss else "DUNGEON CLEAR"
            log = ScreenLog(self.job.pk, self.job.execution)
            log.trace_selection = log.review_outcome = True
            log.start_round(1)
            session = MenuSession(clock=lambda: 1.)
            session.log, session.phase, session.memory = log, "event_run", None
            session.pending = Step("event_run", "tap", b"tier")
            session.note_selection(SimpleNamespace(target="" if case == "no_selection" else "$difficulty"),
                                   SimpleNamespace(image=self.public, number=2, captured=.5),
                                   dict(x=540, y=720), 4 if case == "late_selection" else 2)
            if case == "duplicate":
                session.completed.append((session.pending, None))
            if case != "no_battle":
                self.assertTrue(session.observed("battle"))
            if case in ("win_proposal", "loss_proposal", "win_box", "no_win_box", "hud_opposed"):
                action = {"win_proposal": "victory", "loss_proposal": "defeat", "hud_opposed": "defeat"}.get(case, "tap")
                log.decision(model=MODEL, phase="results", action=action, outcome="proposed",
                             win_box_supplied=case == "win_box")

            def candidate(frame, **kwargs):
                bands = tuple(caption_bands(cv.cvtColor(frame, cv.COLOR_BGR2GRAY)))
                return [(int(frame[0, 0, 0]) if case == "window_reset" else 1, bands[int(loss)])]

            def read(view, **kwargs):
                return (word, .99) if view.shape[0] == (88 if loss else 50) else None

            safe = [dict(text="CPU")]
            first = [dict(text="CPU"), dict(text="@12345678", x=12, y=1044, w=114, h=16)] if case == "blocked" else safe
            second = {"peer_clear": [dict(text="QUEST CLEAR")],
                      "blocked_conflict": [dict(text="QUEST CLEAR"), dict(text="購入")],
                      "loss_hard": [dict(text="購入")],
                      "sensitive_peer": [dict(text="購入")], "missing": Unrecognized("unavailable"),
                      "ocr_error": OSError()}.get(case, first)
            frame, peer = self.public, self.public + 1
            if case.startswith("hud") or case == "loss_split":
                frame = self.resource_frame()
                log.remember(frame, "battle")
                peer = frame.copy()
                peer[1042:1065, 29:130] = 210
                peer[1062:1085, 205:386] = 220
                peer[1042:1065, 446:533] = 225
                icon = dict(text="@12345678", x=10, y=1044, w=114, h=16, single_word=not case.startswith("hud_token"),
                            words_complete=True, coin_mark_box=(10, 1044, 16, 16))
                digits = dict(text="12345678", x=30, y=1044, w=96, h=16, single_word=True, words_complete=True)
                first = [*safe, icon]
                second = [*safe, dict(icon, text="@87654321")]
                if case == "hud_veto":
                    second.append(dict(text="購入"))
                if case == "hud_mixed":
                    second = [*safe, dict(digits, x=449, w=80)]
                if case == "hud_shift":
                    exp = dict(digits, text="123456", x=215, y=1065, w=72)
                    first.extend([*safe, exp])
                    second.extend([*safe, dict(exp, x=305)])
                if case == "hud_clean":
                    second = safe
                if case in ("hud_anchor", "hud_token_anchor"):
                    peer[1042:1065, 409:445] = 0
                if case == "hud_token_bad_selection":
                    log._pending_selections[0][0][0]["frame"] = 0
                if case == "loss_split":
                    coin = dict(icon, text="12345678", x=30, w=96)
                    first = [*safe, coin]
                    second = [dict(text="CPU購"), dict(coin, text="87654321"), dict(text="入")]
            self.ocr.side_effect = [first, second]
            error = OSError() if case == "save_error" else None
            with (self.subTest(case=case), self.assertNumQueries(0),
                  patch.object(log, "_flush_selections", side_effect=error),
                  patch.object(log, "_store_caption", side_effect=error) as store,
                  patch("portal.vmos_panels.seen", return_value=case == "clear_seen"),
                  patch("portal.vmos_panels.caption_candidate", side_effect=candidate),
                  patch("portal.vmos_panels._strong_caption_hud", side_effect=[True, case != "weak_hud"]),
                  patch("drapo.linux_ocr.single_line", side_effect=read)):
                log.observe_clear(1., played=True, epoch=1, frame_number=10, seq=4, connection=0)
                connection = int(case in ("resume", "hud_resume", "reverified", "hud_token_prior_gap"))
                if connection:
                    ticket = log.gap_ticket(4, 0)
                    log.observe_clear(None)
                    log.remember(None)
                    if case in ("resume", "hud_resume"):
                        log.resume_gap(ticket, 1)
                    else:
                        log.remember(frame, "battle")
                        log.observe_clear(2., played=True, epoch=2, frame_number=1, seq=4, connection=1)
                source = dict(epoch=2 if connection or case == "window_reset" else 1, seq=4, connection=connection)
                log.observe_clear(3., frame, frame_number=15, **source)
                if case in ("backward_frame", "backward_time"):
                    log.observe_clear(2.9 if case == "backward_time" else 3.1, self.public,
                                      frame_number=14 if case == "backward_frame" else 16, **source)
                log.observe_clear(4.1 if case in ("stale", "hud_stale") else 4., peer, frame_number=21, **source)
                if case == "new_hand":
                    log.invalidate_pair()
                log.seal_caption(log.caption_at_review(source["epoch"]), True, seq=5, connection=connection)
                if case == "sealed_hand":
                    log.invalidate_pair()
                if case == "return_gap":
                    log.note_return_reconnect()
                    log.observe_clear(None)
                log.note_pair_return(6 if case == "wrong_return" else 5, connection)
                self.assertIsNone(log.pair_decision)
                self.assertIs(log.independent_clear, False)
                verdict = log.flush_selections()
                expected = {"clear": "clear", "defeat": "defeat", "no_win_box": "defeat", "reverified": "clear",
                            "window_reset": "clear", "save_error": "clear", "hud": "clear", "hud_loss": "defeat"}
                self.assertEqual(log.pair_decision, expected.get(case))
                self.assertIs(log.independent_clear, case in ("hud_mixed", "hud_shift", "hud_clean", "hud_token", "hud_token_prior_gap"))
                if case.startswith("hud_token"):
                    self.assertEqual((log.paired_block, log.paired_resource), ("resource_mixed", "token"))
                self.assertFalse(any("independent" in key for key in log.usage["1"]))
                self.assertEqual(log.pair_source, ("paired_hud" if case.startswith("hud") else "paired_caption")
                                 if case in expected else None)
                if case.startswith("hud"):
                    store.assert_not_called()
                    self.assertIsNone(verdict)
                    self.assertEqual(log.gap_pair if case == "hud_resume" else log.paired_caption, "blocked")
                    if case in expected:
                        self.assertEqual((log.paired_block, log.paired_resource), ("resource_mixed", "aligned"))
                if case in ("defeat", "no_win_box"):
                    self.assertEqual(verdict, "defeat")
                if case in ("loss_hard", "loss_split"):
                    self.assertIsNone(verdict)
                    self.assertTrue(log.tier_veto)
                    self.assertEqual(log.paired_caption, "blocked")
                    self.assertEqual(log.paired_block, "hard" if case == "loss_hard" else "resource_numbers")
                if case in ("win_proposal", "win_box", "peer_clear", "blocked_conflict"):
                    self.assertIsNone(verdict)
                    self.assertTrue(log.tier_veto)
                    self.assertEqual(log.usage["1"]["neutral_reject_conflict"], 1)
                if case in ("stale", "new_hand", "sealed_hand", "backward_frame", "backward_time", "no_battle"):
                    self.assertEqual(log.paired_caption, "clear")
                if case == "blocked":
                    self.assertEqual((log.paired_caption, log.paired_block), ("blocked", "resource_mixed"))
                if case == "resume":
                    self.assertEqual(log.gap_pair, "clear")
                if case in ("clear", "hud", "hud_mixed"):
                    log.decision(model=MODEL, phase="results", action="defeat", outcome="proposed")
                    self.assertIsNone(log.pair_decision)
                    self.assertIsNone(log.pair_source)
                    self.assertIs(log.independent_clear, False)
                if case == "hud_shift":
                    self.assertIsNone(log.flush_selections())
                    self.assertIs(log.independent_clear, False)
                log.invalidate_pair()
                self.assertIs(log.independent_clear, False)
                self.assertIsNone(log.pair_decision)
                self.assertIsNone(log.pair_source)

    def resource_frame(self):
        frame = self.public.copy()
        frame[1040:1086] = 25
        cv.ellipse(frame, (20, 1053), (6, 9), 30, 0, 360, (10, 190, 236), -1)
        frame[1050:1053, 150:386] = 180
        cv.rectangle(frame, (157, 1066), (193, 1080), (90, 238, 35), 2)
        cv.rectangle(frame, (412, 1045), (442, 1060), (115, 42, 245), 2)
        return frame

    def test_resource_check_is_local_to_an_already_blocked_pair_and_its_play(self):
        frame = self.resource_frame()
        band = np.zeros((50, 444), np.uint8)
        for case, expected in (("same", "aligned"), ("opposite", "aligned"), ("no_pick", "aligned"),
                               ("missing", "anchor"), ("coin", "anchor"),
                               ("first", "anchor"), ("exp", "anchor"), ("second", "anchor"), ("token", "token"),
                               ("position", "position"), ("invalid", None), ("hard", None), ("gap", None)):
            log = self.paired_log(0, None if case == "missing" else frame, selected=case != "no_pick")
            first, second = frame.copy(), frame.copy()
            if case == "coin":
                first[1042:1065, 9:31] = (180, 180, 180)
            if case == "first":
                first[1049:1062, 150:386] = 0
            if case == "exp":
                second[1062:1085, 150:201] = 0
            if case == "second":
                second[1042:1065, 409:445] = 0
            block = "hard" if case == "hard" else "resource_mixed"

            def blocked(*args, rejection, **kwargs):
                check = case if case in ("token", "position", "invalid") else "matched"
                rejection.update(block=block, resource_check=check)
                if case != "same":
                    rejection["hud_status"] = "defeat" if case == "opposite" else "clear"
                return "blocked"

            def sensitive(*args, rejection, **kwargs):
                rejection.update(reason="sensitive", local_reason="private")
                return "blocked"

            with (self.subTest(case=case), self.assertNumQueries(0), patch.object(log, "_store_caption") as store,
                  patch.object(log, "_flush_selections"), patch("portal.screen_log._strong_hud", return_value=True),
                  patch("portal.vmos_panels.seen", return_value=False),
                  patch("portal.vmos_panels.caption_candidate", return_value=[(1, band)]),
                  patch("portal.vmos_panels.caption_views", return_value=("DUNGEONCLEAR", "DUNGEONCLEAR")),
                  patch("portal.diagnostic_image.image_safety", side_effect=sensitive),
                  patch("portal.vmos_panels.paired_caption", side_effect=blocked) as read):
                connection = int(case == "gap")
                if connection:
                    ticket = log.gap_ticket(4, 0)
                    log.observe_clear(None)
                    log.remember(None)
                    log.resume_gap(ticket, connection)
                    self.assertIsNone(log._pair_anchor)
                for n, image in enumerate((first, second), 11):
                    log.observe_clear(n, image, epoch=1+connection, frame_number=n, seq=4, connection=connection)
                log.seal_caption(log.caption_at_review(1+connection), False, seq=5, connection=connection)
                log.note_pair_return(5, connection)
                self.assertIsNone(log.flush_selections())
                read.assert_called_once()
                store.assert_not_called()
                self.assertIsNone(log._pair_anchor)
                self.assertEqual(log.paired_resource, expected)
                self.assertIsNone(log.pair_decision)
                self.assertIsNone(log.pair_source)
                self.assertEqual((log.gap_pair, log.gap_block) if connection else (log.paired_caption, log.paired_block),
                                 ("blocked", block))
                self.assertFalse(any("resource" in k for k in log.usage["1"]))
                log.start_round(2)
                self.assertIsNone(log.paired_resource)

    def test_gap_pair_uses_only_the_reopened_segment_and_keeps_the_original_gap(self):
        band = np.zeros((50, 444), np.uint8)
        for word, label, block in (("CPU", "clear", None), ("購入", "blocked", "hard"), ("全滅", "conflict", None)):
            log = self.paired_log(0)
            self.ocr.side_effect = [[dict(text="DUNGEONCLEAR")], [dict(text=word)]]
            with (self.subTest(word=word), self.assertNumQueries(0), patch.object(log, "_store_caption") as store,
                  patch("portal.vmos_panels.seen", return_value=False),
                  patch("portal.vmos_panels.caption_candidate", return_value=[(1, band)]),
                  patch("portal.vmos_panels.caption_views", return_value=("DUNGEONCLEAR", "DUNGEONCLEAR")),
                  patch("portal.vmos_panels.unopposed_caption", return_value=True),
                  patch("portal.vmos_panels._strong_caption_hud", return_value=True) as hud):
                log.observe_clear(1.5, self.public, epoch=1, frame_number=11, seq=4, connection=0)
                ticket = log.gap_ticket(4, 0)
                self.assertEqual(ticket, 4)
                log.observe_clear(None)
                log.remember(None)
                log.resume_gap(ticket, 1)
                for n in (1, 2):
                    log.observe_clear(2. + n, self.public + n, epoch=2, frame_number=n, seq=4, connection=1)
                self.assertIs(log.seal_caption(log.caption_at_review(2), True, seq=5, connection=1), False)
                log.note_pair_return(5, 1)
                hud.assert_not_called()
                self.assertIsNone(log.flush_selections())
                self.assertIsNone(log.flush_selections())
                self.assertEqual([int(c.args[0][0, 0, 0]) for c in hud.call_args_list], [181, 182])
                self.assertEqual((log.gap_pair, log.gap_block), (label, block))
                self.assertIsNone(log.paired_caption)
                self.assertIsNone(log.paired_block)
                self.assertIs(log.review_outcome, True)
                store.assert_not_called()
                row = log.snapshot()["1"]
                for key in ("clear_gaps", "neutral_play_gap", "neutral_review_gap", "neutral_reject_gap"):
                    self.assertEqual(row[key], 1)
                self.assertFalse(any(k.startswith(("neutral_pair_", "neutral_block_", "neutral_clear_")) for k in row))
                log.start_round(2)
                self.assertIsNone(log.gap_pair)
                self.assertIsNone(log.gap_block)

    def test_gap_pair_fails_closed_without_a_fresh_pair_and_matching_receipts(self):
        band = np.zeros((50, 444), np.uint8)
        for case in ("ticket", "seq", "connection", "single", "epoch", "hand", "rejected_hand", "sealed_hand",
                     "again", "ack", "return", "missing"):
            log = self.paired_log(0)
            self.ocr.return_value = [dict(text="DUNGEONCLEAR")]
            with (self.subTest(case=case), self.assertNumQueries(0),
                  patch("portal.vmos_panels.seen", return_value=False),
                  patch("portal.vmos_panels.caption_candidate", return_value=[(1, band)]),
                  patch("portal.vmos_panels.caption_views", return_value=("DUNGEONCLEAR", "DUNGEONCLEAR")),
                  patch("portal.vmos_panels.paired_caption") as paired):
                self.assertIsNone(log.gap_ticket(5, 0))
                self.assertIsNone(log.gap_ticket(4, 1))
                ticket = log.gap_ticket(4, 0)
                log.observe_clear(None)
                log.remember(None)
                log.resume_gap(5 if case == "ticket" else ticket, 2 if case == "connection" else 1)
                log.observe_clear(2., self.public, epoch=2, frame_number=1, seq=4, connection=1)
                if case == "hand":
                    log.observe_clear(2.5)
                if case == "rejected_hand":
                    log.discard_gap()
                if case != "single":
                    log.observe_clear(3., self.public, epoch=3 if case == "epoch" else 2, frame_number=2,
                                      seq=5 if case == "seq" else 4, connection=1)
                log.seal_caption(log.caption_at_review(3 if case == "epoch" else 2), False,
                                 seq=6 if case == "ack" else 5, connection=1)
                if case == "again":
                    log.observe_clear(None)
                if case == "sealed_hand":
                    log.discard_gap()
                if case != "missing":
                    log.note_pair_return(6 if case == "return" else 5, 1)
                self.assertIsNone(log.flush_selections())
                paired.assert_not_called()
                self.assertEqual(log.gap_pair, "unpaired" if case in ("single", "epoch") else None)
                self.assertIsNone(log.paired_caption)
                if case in ("rejected_hand", "sealed_hand"):
                    self.assertEqual(log.snapshot()["1"]["neutral_reject_gap"], 1)

    def test_pair_keeps_only_the_reviewed_neighbor_and_does_not_change_the_verdict(self):
        flat = np.full((50, 444), 17, np.uint8)
        peer = np.full_like(flat, 29)
        later = np.full_like(flat, 80)
        for first, result in ((True, "clear"), (False, "defeat"), (True, ValueError), (False, "invalid")):
            log = self.paired_log()
            bands = [[(3 if first else 1, flat)], [(2, peer)], [(5, later)]]
            with (self.subTest(first=first, result=result), self.assertNumQueries(0),
                  patch("portal.vmos_panels.seen", return_value=False),
                  patch("portal.vmos_panels.caption_candidate", side_effect=bands),
                  patch("portal.vmos_panels.caption_views", return_value=("unknown", "unknown")),
                  patch("portal.diagnostic_image.image_safety", return_value="hud_unreadable"),
                  patch("portal.vmos_panels.paired_caption", side_effect=[result]) as paired):
                log.observe_clear(1.5, self.public, frame_number=18, seq=4, connection=1, epoch=2)
                log.observe_clear(2., self.public+1, frame_number=26, seq=4, connection=1, epoch=2)
                snapshot = log.caption_at_review(2)
                log.observe_clear(2.5, self.public+2, frame_number=33, seq=4, connection=1, epoch=3)
                log.seal_caption(snapshot, True, seq=5, connection=1)
                log.discard_gap()
                log.note_pair_return(5, 1)
                paired.assert_not_called()
                self.assertIsNone(log.flush_selections())
                self.assertIsNone(log.flush_selections())
                paired.assert_called_once()
                a, band, b, other = paired.call_args.args
                self.assertIs(band, flat if first else peer)
                self.assertIs(other, peer if first else flat)
                self.assertEqual((a[0, 0, 0], b[0, 0, 0]), (180, 181) if first else (181, 180))
                self.assertEqual(log.paired_caption, result if result in ("clear", "defeat") else "unknown")
                self.assertIsNone(log.paired_block)
                self.assertEqual(log.snapshot()["1"]["neutral_caption_unknown"], 1)
                self.assertFalse(any(k.startswith("neutral_pair_") for k in log.snapshot()["1"]))

    def test_pair_block_is_local_to_one_sealed_pair_and_does_not_store_the_caption(self):
        log = self.paired_log()
        band = np.zeros((50, 444), np.uint8)
        self.ocr.side_effect = [[dict(text="CPU"), dict(text="チャット")], [dict(text="購入")]]
        with (self.assertNumQueries(0), patch.object(log, "_store_caption") as store,
              patch("portal.vmos_panels.seen", return_value=False),
              patch("portal.vmos_panels.caption_candidate", return_value=[(1, band)]),
              patch("portal.vmos_panels.caption_views", return_value=("DUNGEONCLEAR", "DUNGEONCLEAR")),
              patch("portal.vmos_panels.unopposed_caption", return_value=True),
              patch("portal.vmos_panels._strong_caption_hud", return_value=True),
              patch("portal.screen_log._strong_hud", return_value=True)):
            for n in (11, 12):
                log.observe_clear(n, self.public, epoch=1, frame_number=n, seq=4, connection=1)
            log.seal_caption(log.caption_at_review(1), False, seq=5, connection=1)
            log.note_pair_return(5, 1)
            self.assertIsNone(log.paired_block)
            self.assertIsNone(log.flush_selections())
            self.assertEqual((log.paired_caption, log.paired_block), ("blocked", "hard"))
            self.assertEqual(self.ocr.call_count, 2)
            store.assert_not_called()
            row = log.snapshot()["1"]
            self.assertEqual(row["neutral_reject_sensitive"], 1)
            self.assertFalse(any(k.startswith(("neutral_pair_", "neutral_block_")) for k in row))
            log.start_round(2)
            self.assertIsNone(log.paired_block)

    def test_pair_never_bridges_missing_samples_or_crosses_plays_connections_or_acks(self):
        flat = np.zeros((50, 444), np.uint8)
        angled = np.zeros((88, 472), np.uint8)
        unpaired = ("single", "same_number", "same_time", "intervening", "direction", "epoch", "late_peer")
        for case in (*unpaired, "seq", "connection", "ack", "return", "hand", "reconnect", "after", "unreturned",
                     "new_play", "snapshot", "round"):
            log = self.paired_log()
            source = dict(seq=4, connection=1, epoch=1)
            with (self.subTest(case=case), self.assertNumQueries(0),
                  patch("portal.vmos_panels.seen", return_value=False),
                  patch("portal.vmos_panels.caption_candidate", return_value=[(2, flat)]) as candidate,
                  patch("portal.vmos_panels.caption_views", return_value=("unknown", "unknown")),
                  patch("portal.diagnostic_image.image_safety", return_value="blocked"),
                  patch("portal.vmos_panels.paired_caption") as paired):
                log.observe_clear(1.5, self.public, frame_number=16, **source)
                if case == "late_peer":
                    snapshot = log.caption_at_review(1)
                if case == "intervening":
                    candidate.return_value = []
                    log.observe_clear(2., self.public, frame_number=18, **source)
                if case in source:
                    source[case] += 1
                candidate.return_value = [(1, angled if case == "direction" else flat)]
                if case != "single":
                    log.observe_clear(1.5 if case == "same_time" else 2.5, self.public,
                                      frame_number=16 if case == "same_number" else 21, **source)
                if case != "late_peer":
                    snapshot = log.caption_at_review(source["epoch"])
                if case in ("hand", "new_play"):
                    log.observe_clear(3., played=case == "new_play", frame_number=22, **source)
                if case == "reconnect":
                    log.observe_clear(None)
                if case == "snapshot":
                    snapshot = tuple(list(snapshot))
                log.seal_caption(snapshot, False, seq=6 if case == "ack" else 5, connection=1)
                if case == "after":
                    log.note_return_reconnect()
                    log.observe_clear(None)
                if case == "round":
                    log.start_round(2)
                if case != "unreturned":
                    log.note_pair_return(6 if case == "return" else 5, 1)
                log.flush_selections()
                paired.assert_not_called()
                self.assertEqual(log.paired_caption, "unpaired" if case in unpaired else None)
                self.assertIsNone(log.paired_block)

    def test_pair_carries_original_safety_and_clear_conflict_without_replacing_old_defeat(self):
        band = np.zeros((88, 472), np.uint8)
        for case in ("clear_hit", "blocked", "reader_error", "clear", "direction", "conflict", "words"):
            log = self.paired_log()
            result = case if case in ("clear", "direction", "conflict", "words") else OSError()
            with (self.subTest(case=case), self.assertNumQueries(0), patch.object(log, "_store_caption"),
                  patch("portal.vmos_panels.seen", return_value=case == "clear_hit"),
                  patch("portal.vmos_panels.caption_candidate", return_value=[(1, band)]),
                  patch("portal.vmos_panels.caption_views", return_value=("defeat", "defeat")),
                  patch("portal.vmos_panels.unopposed_caption", return_value=True),
                  patch("portal.diagnostic_image.image_safety", return_value="blocked" if case == "blocked" else "safe"),
                  patch("portal.vmos_panels.paired_caption", side_effect=[result]) as paired):
                for n in (11, 12):
                    log.observe_clear(n, self.public, frame_number=n, seq=4, connection=1, epoch=1)
                log.seal_caption(log.caption_at_review(1), False, seq=5, connection=1)
                log.note_pair_return(5, 1)
                self.assertEqual(log.flush_selections(), "defeat" if case in ("reader_error", "words") else None)
                risk = paired.call_args.kwargs["first_risk"]
                self.assertEqual(risk.get("blocked", False), case == "blocked")
                self.assertEqual(risk["saw_clear"], case == "clear_hit")
                self.assertIs(risk["saw_defeat"], True)
                self.assertEqual(log.paired_caption, result if isinstance(result, str) else "unknown")

    def failed_caption(self, *, sealed=True, sensitive=False, stopped=False):
        self.job.options = {"testRun": True}
        self.job.save()
        log = self.log
        log.trace_selection = True
        log.start_round(1)
        band = np.full((50, 444), 72, np.uint8)
        with patch("portal.vmos_panels.caption_candidate", return_value=[(1., band)]):
            log.observe_clear(1, played=True, epoch=1)
            log.observe_clear(2, self.public, epoch=1)
        if sealed:
            log.seal_caption(log.caption_at_review(1), True)
        log.remember(np.zeros_like(self.public))
        log.failure("results", "menu_unverified")
        if stopped:
            self.job.stop = "stop"
            self.job.save(update_fields=["stop"])
        with (patch("portal.diagnostic_image.image_safety", return_value="blocked" if sensitive else "safe") as check,
              patch("portal.vmos_panels.caption_views", return_value=("defeat", "defeat"))):
            log.flush_selections()
            log.flush_selections()
        self.assertEqual(check.call_count, int(sealed))
        if sealed:
            self.assertTrue(check.call_args.kwargs["caption"])
            np.testing.assert_array_equal(check.call_args.args[0], self.public)
        self.assertTrue(log.failed)
        last = self.job.screen_incidents.get(phase="results")
        self.assertEqual(last.decisions[-1]["reason"], "menu_unverified")
        self.assertFalse(cv.imdecode(np.frombuffer(last.screenshot, np.uint8), cv.IMREAD_COLOR).any())
        return self.job.screen_incidents.filter(phase="caption")

    def test_failed_return_retains_sealed_band_beside_final_frame(self):
        row = self.failed_caption().get()
        self.assertEqual(row.decisions, [{"gap": False}])
        self.assertEqual(cv.imdecode(np.frombuffer(row.screenshot, np.uint8), cv.IMREAD_UNCHANGED).shape, (50, 444))

    def test_failed_return_keeps_sensitive_band_private(self):
        self.assertFalse(self.failed_caption(sensitive=True).exists())
        self.assertEqual(self.log.snapshot()["1"]["neutral_caption_sensitive"], 1)

    def test_failed_return_respects_revocation(self):
        self.assertFalse(self.failed_caption(stopped=True).exists())

    def test_failed_return_skips_unsealed_caption(self):
        self.assertFalse(self.failed_caption(sealed=False).exists())

    def test_neutral_caption_absent_or_sensitive_never_uses_another_frame(self):
        band = np.zeros((50, 444), np.uint8)
        for missing in (True, False):
            log = ScreenLog(self.job.pk, self.job.execution)
            log.trace_selection = True
            log.start_round(1)
            with (self.subTest(missing=missing), self.assertNumQueries(0),
                  patch("portal.vmos_panels.caption_candidate", return_value=[(1., band)]),
                  patch("portal.vmos_panels.caption_views", return_value=("QUESTCLEAR", "QUESTCLEAR")) as read,
                  patch("portal.diagnostic_image.image_safety", return_value="blocked") as sensitive):
                log.observe_clear(1, played=True)
                if not missing:
                    log.observe_clear(2, self.public, epoch=1)
                snapshot = log.caption_at_review(1)
                log.observe_clear(3, self.public, epoch=2)
                log.seal_caption(snapshot, True)
                log.flush_selections()
                usage = log.snapshot()["1"]
                self.assertNotIn("neutral_play_gap", usage)
                self.assertEqual(sensitive.call_count, int(not missing))
                self.assertEqual(read.call_count, int(not missing))
                self.assertEqual(usage.get("neutral_safety_blocked"), None if missing else 1)
                self.assertEqual(usage["neutral_caption_no_candidate" if missing else "neutral_caption_sensitive"], 1)
        self.assertFalse(self.job.screen_incidents.exists())

    def test_defeat_review_is_single_use_and_independent_of_retention(self):
        from .vmos_panels import caption_bands

        flat, angled = caption_bands(cv.cvtColor(self.public, cv.COLOR_BGR2GRAY))
        protected = {"sensitive": ("ログイン",), "unreadable": ("?!",), "symbol_only": ("CPU!", "@", "!")}
        for case in ("ordinary", "missing_hud", "blocked", *protected, "clear", "mixed", "flat", "conflict",
                     "hand", "after_ack", "before_review", "reconnect", "unsealed", "unverified", "failed",
                     "new_play", "seen_clear", "earlier_error"):
            log = ScreenLog(self.job.pk, self.job.execution)
            log.review_outcome = True
            log.trace_selection = case == "missing_hud" or case in protected
            log.start_round(1)
            self.ocr.reset_mock()
            texts = {"missing_hud": ("GAME OVER",), "blocked": ("ログイン",), **protected}.get(case, ("CPU",))
            self.ocr.return_value = [dict(text=text) for text in texts]
            views = {"clear": ("QUESTCLEAR", "QUESTCLEAR"), "mixed": ("defeat", "unknown")}.get(case, ("defeat", "defeat"))
            other = ("unknown", "clear" if case == "conflict" else "unknown")
            with (self.subTest(case=case), self.assertNumQueries(0),
                  patch("portal.vmos_panels.seen", return_value=case == "seen_clear") as seen,
                  patch("portal.vmos_panels.caption_candidate", return_value=[(1., flat if case == "flat" else angled)]),
                  patch("portal.vmos_panels.caption_views", side_effect=[views, other])):
                if case != "unverified":
                    log.observe_clear(1, played=True, epoch=1)
                if case == "earlier_error":
                    seen.side_effect = [ValueError(), False]
                    log.observe_clear(1.5, self.public, epoch=1)
                if case in ("reconnect", "new_play", "earlier_error"):
                    log.observe_clear(None)
                if case in ("new_play", "earlier_error"):
                    log.observe_clear(1.8, played=True, epoch=2)
                epoch = 2 if case in ("before_review", "new_play", "earlier_error") else 1
                log.observe_clear(2, self.public, epoch=epoch)
                if case != "unsealed":
                    log.seal_caption(log.caption_at_review(epoch), True)
                if case == "after_ack":
                    log.observe_clear(None)
                if case == "hand":
                    log.observe_clear(3)
                log.failed = case == "failed"
                self.assertEqual(log.flush_selections(), "defeat" if case in ("ordinary", "missing_hud", "new_play") else None)
                self.assertIsNone(log.flush_selections())
                usage = log.snapshot()["1"]
                label = "hud_unreadable" if case == "missing_hud" else case
                self.assertEqual({k: v for k, v in usage.items() if k.startswith("neutral_safety_")},
                                 {"neutral_safety_" + label: 1} if log.trace_selection else {})
                self.assertNotIn("neutral_clear_qualified", usage)
                if log.trace_selection:
                    self.assertEqual(log.snapshot()["1"]["neutral_caption_sensitive"], 1)
                    self.ocr.assert_called_once()
                if case in protected:
                    self.assertEqual(log.snapshot()["1"]["neutral_reject_" + case], 1)
                elif case == "blocked":
                    self.assertFalse(any(k.startswith("neutral_reject_") for k in log.snapshot()["1"]))
        self.assertFalse(self.job.screen_incidents.exists())

    def test_shadow_clear_needs_exact_horizontal_words_and_no_opposite(self):
        from .vmos_panels import caption_bands

        flat, angled = caption_bands(cv.cvtColor(self.public, cv.COLOR_BGR2GRAY))
        rejected = dict(mixed="words", conflict="direction", angled="direction", after_ack="observation", blocked="blocked")
        for case in ("DUNGEONCLEAR", "QUESTCLEAR", "weak", "hud_error", *rejected):
            log = ScreenLog(self.job.pk, self.job.execution)
            log.trace_selection = log.review_outcome = True
            log.start_round(1)
            word = "QUESTCLEAR" if case == "QUESTCLEAR" else "DUNGEONCLEAR"
            views = (word, "QUESTCLEAR" if case == "mixed" else word)
            other = ("unknown", "defeat" if case == "conflict" else "unknown")
            safety = "blocked" if case in ("mixed", "blocked") else "hud_unreadable"
            if case == "DUNGEONCLEAR":
                safety = "safe"
            with (self.subTest(case=case), self.assertNumQueries(0),
                  patch.object(log, "_store_caption"),
                  patch("drapo.skills.SkillReader") as reader,
                  patch("portal.diagnostic_image.image_safety", return_value=safety),
                  patch("portal.vmos_panels.seen", return_value=True),
                  patch("portal.vmos_panels.caption_candidate", return_value=[(1., angled if case == "angled" else flat)]),
                  patch("portal.vmos_panels.caption_views", side_effect=[views, other])):
                hud = reader.return_value.battle_indicators
                hud.return_value = dict(sp_label=.99, cpu_seats=2 if case == "QUESTCLEAR" else 1)
                if case == "hud_error":
                    hud.side_effect = ValueError()
                log.observe_clear(1, played=True, epoch=1)
                log.observe_clear(2, self.public, epoch=1)
                log.seal_caption(log.caption_at_review(1), True)
                if case == "after_ack":
                    log.observe_clear(None)
                self.assertEqual(log.flush_selections(), None if case in rejected else "clear")
                usage = log.snapshot()["1"]
                self.assertEqual(usage["neutral_safety_" + safety], 1)
                self.assertEqual(usage.get("neutral_clear_qualified"), 1 if case == word else None)
                self.assertEqual(hud.call_count, int(case in ("QUESTCLEAR", "weak", "hud_error")))
                self.assertEqual(usage["neutral_caption_clear"], 1)
                self.assertEqual({k: v for k, v in usage.items() if k.startswith("neutral_reject_")},
                                 {"neutral_reject_" + rejected[case]: 1} if case in rejected else {})

    def test_local_clear_keeps_only_the_sealed_band_through_a_noted_return_reconnect(self):
        from .vmos_panels import caption_bands

        flat, angled = caption_bands(cv.cvtColor(self.public, cv.COLOR_BGR2GRAY))
        expected = dict(plain=None, reconnect=None, twice=None, unmarked="observation", pending="observation",
                        later_gap="observation", hand="observation", extra_frame="observation", failed="observation",
                        early_gap=None, unverified="observation", private="private", private_gap="private", weak="hud",
                        wrong_band="direction", opposed="direction", mixed="words", hud_error="error")
        for case, issue in expected.items():
            log = ScreenLog(self.job.pk, self.job.execution)
            log.trace_selection = log.review_outcome = True
            log.start_round(1)
            labels = ("CPU", "DUNGEON CLEAR", "ログイン" if case in ("private", "private_gap") else "チャット")
            self.ocr.reset_mock()
            self.ocr.return_value = [dict(text=text) for text in labels]
            band = angled if case == "wrong_band" else flat
            views = ("DUNGEONCLEAR", "QUESTCLEAR" if case == "mixed" else "DUNGEONCLEAR")
            other = ("unknown", "defeat" if case == "opposed" else "unknown")
            with (self.subTest(case=case), self.assertNumQueries(0),
                  patch("drapo.skills.SkillReader") as reader,
                  patch("portal.vmos_panels.seen", return_value=False),
                  patch("portal.vmos_panels.caption_candidate", return_value=[(1., band)]),
                  patch("portal.vmos_panels.caption_views", side_effect=[views, other]) as read):
                hud = reader.return_value.battle_indicators
                hud.return_value = dict(sp_label=.99, cpu_seats=1 if case == "weak" else 3)
                if case == "hud_error":
                    hud.side_effect = ValueError()
                if case == "early_gap":
                    log.observe_clear(0, played=True, epoch=0)
                    log.observe_clear(None)
                log.observe_clear(1, played=True, epoch=1)
                log.observe_clear(2, self.public, epoch=1)
                if case == "unverified":
                    log.review_outcome = False
                ready = log.seal_caption(log.caption_at_review(1), True)
                self.assertIs(ready, case != "unverified")
                if case != "plain":
                    for _ in range(2 if case in ("twice", "later_gap") else 1):
                        if case not in ("unmarked", "private_gap") and not (case == "later_gap" and log._clear_gap):
                            log.note_return_reconnect()
                        if case != "pending":
                            log.observe_clear(None)
                            log.remember(None)
                if case == "hand":
                    log.observe_clear(3, played=True, epoch=2)
                if case == "extra_frame":
                    log.observe_clear(3, self.public, epoch=2)
                log.failed = case == "failed"
                read.assert_not_called()
                self.assertIsNone(log.flush_selections())
                self.assertIsNone(log.flush_selections())
                usage = log.snapshot()["1"]
                self.assertEqual(usage.get("neutral_clear_local"), 1 if issue is None else None)
                self.assertEqual([k for k in usage if k.startswith("neutral_local_reject_")],
                                 ["neutral_local_reject_" + issue] if issue else [])
                self.assertEqual(usage["neutral_safety_sensitive"], 1)
                self.assertEqual(usage["neutral_caption_sensitive"], 1)
                self.assertNotIn("neutral_clear_qualified", usage)
                self.ocr.assert_called_once()
                if case == "private_gap":
                    self.assertEqual(usage["neutral_reject_observation"], 1)
                    read.assert_called_once()
                    hud.assert_called_once()
                    self.assertEqual(usage["neutral_private_other"], 1)
                    self.assertEqual(usage["neutral_private_hud"], 1)
                if not issue:
                    self.assertEqual(usage.get("neutral_return_reconnect"), None if case == "plain" else 1)
                    self.assertEqual(usage["neutral_reject_sensitive" if case == "plain" else "neutral_reject_observation"], 1)
                    self.assertIs(read.call_args_list[0].args[0], flat)
                    self.assertEqual(read.call_args_list[0].kwargs, dict(strict=True, exact=True))
                    hud.assert_called_once()
                    np.testing.assert_array_equal(hud.call_args.args[0], self.public)
        self.assertFalse(self.job.screen_incidents.exists())

    def test_private_caption_diagnostics_use_exact_sealed_words_and_the_original_hud_once(self):
        from .vmos_panels import caption_bands

        flat, angled = caption_bands(cv.cvtColor(self.public, cv.COLOR_BGR2GRAY))
        for case in ("digits", "shared_hud", "symbol", "defeat", "error", "unknown", "mixed", "untraced", "unsealed"):
            log = ScreenLog(self.job.pk, self.job.execution)
            log.trace_selection = case != "untraced"
            log.review_outcome = True
            log.start_round(1)
            labels = {"digits": ("CPU", "123456"), "shared_hud": ("QUEST CLEAR", "123456"),
                      "symbol": ("CPU!", "@", "!")}.get(case, ("ログイン",))
            self.ocr.reset_mock()
            self.ocr.return_value = [dict(text=text) for text in labels]
            band, words = (angled, ("defeat", "defeat")) if case == "defeat" else (flat, ("QUESTCLEAR", "QUESTCLEAR"))
            if case == "mixed":
                words = ("QUESTCLEAR", "DUNGEONCLEAR")
            strong = {"symbol": False, "unknown": None}.get(case, True)
            with (self.subTest(case=case), self.assertNumQueries(0), patch.object(log, "_store_caption") as store,
                  patch("portal.vmos_panels.seen", return_value=False),
                  patch("portal.vmos_panels.caption_candidate", return_value=[(1., band)]),
                  patch("portal.vmos_panels.caption_views", side_effect=[words, ("unknown", "unknown")]) as read,
                  patch("drapo.skills.SkillReader"), patch("drapo.stream_menu.ScreenObserver.strong_hud", return_value=strong) as hud):
                if case == "error":
                    hud.side_effect = ValueError()
                log.observe_clear(1, played=True, epoch=1)
                log.observe_clear(2, self.public, epoch=1)
                if case != "unsealed":
                    log.seal_caption(log.caption_at_review(1), False)
                allowed = case in ("digits", "shared_hud")
                self.assertEqual(log.flush_selections(), "clear" if allowed else None)
                self.assertIsNone(log.flush_selections())
                row = log.snapshot()["1"]
                self.assertEqual(store.call_count, int(case == "digits"))
                self.assertEqual(read.call_count, 2 if allowed else int(case not in ("untraced", "unsealed")))
                self.ocr.assert_called_once()
                self.assertNotIn("neutral_clear_local", row)
                values = {k: v for k, v in row.items() if k.startswith("neutral_private_")}
                if case in ("mixed", "untraced", "unsealed"):
                    self.assertEqual(values, {})
                    hud.assert_not_called()
                    continue
                hud.assert_called_once()
                np.testing.assert_array_equal(hud.call_args.args[1], self.public)
                expected = {"neutral_private_" + ("digits" if allowed else "symbol" if case == "symbol" else "other"): 1}
                if case not in ("error", "unknown"):
                    expected["neutral_private_hud"] = int(strong)
                self.assertEqual(values, expected)
                self.assertTrue(all(type(value) is int for value in values.values()))

    def test_local_clear_requires_fresh_verified_play_after_battle_reconnect(self):
        from .vmos_panels import caption_bands

        flat, _ = caption_bands(cv.cvtColor(self.public, cv.COLOR_BGR2GRAY))
        self.ocr.return_value = [dict(text="CPU")]
        for case in ("reverified", "no_play_after_gap", "missing_epoch", "another_hand"):
            log = ScreenLog(self.job.pk, self.job.execution)
            log.trace_selection = log.review_outcome = True
            log.start_round(1)
            with (self.subTest(case=case), self.assertNumQueries(0), patch.object(log, "_store_caption"),
                  patch("drapo.skills.SkillReader") as reader,
                  patch("portal.vmos_panels.seen", return_value=False),
                  patch("portal.vmos_panels.caption_candidate", return_value=[(1., flat)]),
                  patch("portal.vmos_panels.caption_views",
                        side_effect=[("QUESTCLEAR", "QUESTCLEAR"), ("unknown", "unknown")])):
                reader.return_value.battle_indicators.return_value = dict(sp_label=.99, cpu_seats=3)
                log.observe_clear(1, played=True, epoch=1)
                log.observe_clear(None)
                if case != "no_play_after_gap":
                    log.observe_clear(2, played=True, epoch=None if case == "missing_epoch" else 2)
                if case == "another_hand":
                    log.observe_clear(3)
                log.observe_clear(4, self.public, epoch=3)
                self.assertIs(log.seal_caption(log.caption_at_review(3), True), case == "reverified")
                self.assertEqual(log.flush_selections(), "clear" if case == "reverified" else None)
                row = log.snapshot()["1"]
                self.assertNotIn("neutral_clear_qualified", row)
                self.assertEqual(row.get("neutral_clear_local"), 1 if case == "reverified" else None)
                self.assertEqual(row.get("neutral_play_gap"), 1 if case in ("reverified", "no_play_after_gap") else None)
                self.assertEqual(row["neutral_review_gap"], 1)
                self.assertEqual(reader.call_count, int(case == "reverified"))

    def test_local_clear_requires_strong_hud_without_changing_existing_retention_or_verdict(self):
        from .vmos_panels import caption_bands

        flat, _ = caption_bands(cv.cvtColor(self.public, cv.COLOR_BGR2GRAY))
        for case in ("safe", "hud_unreadable", "weak", "read_error", "payment", "window", "weak_window", "error_window"):
            log = ScreenLog(self.job.pk, self.job.execution)
            log.trace_selection = log.review_outcome = True
            log.start_round(1)
            window = case.endswith("window")
            lines = ("QUEST CLEAR",) if window or case == "hud_unreadable" else ("CPU", "QUEST CLEAR")
            if case == "payment":
                lines += ("購入",)
            self.ocr.return_value = [dict(text=text) for text in lines]
            views = [("QUESTCLEAR", "QUESTCLEAR"), ("unknown", "unknown")]
            with (self.subTest(case=case), self.assertNumQueries(0),
                  patch.object(log, "_store_caption") as store,
                  patch("drapo.skills.SkillReader") as reader,
                  patch("portal.vmos_panels.seen", return_value=False),
                  patch("portal.vmos_panels.caption_candidate", return_value=[(1., flat)]),
                  patch("portal.vmos_panels.caption_views", side_effect=OSError if case == "read_error" else views)):
                hud = reader.return_value.battle_indicators
                hud.return_value = dict(sp_label=.99, cpu_seats=1 if case in ("weak", "weak_window") else 2)
                if case == "error_window":
                    hud.side_effect = ValueError()
                log.observe_clear(1, played=True, epoch=1)
                epoch = 2 if window else 1
                log.observe_clear(2, self.public, epoch=epoch)
                self.assertIs(log.seal_caption(log.caption_at_review(epoch), False), True)
                self.assertEqual(log.flush_selections(), None if case in ("read_error", "payment") else "clear")
                row = log.snapshot()["1"]
                self.assertEqual(store.call_count, int(not window and case not in ("hud_unreadable", "payment")))
                self.assertEqual(hud.call_count, int(case not in ("read_error", "payment")))
                self.assertEqual(row.get("neutral_clear_qualified"), None if window or case in ("read_error", "payment") else 1)
                self.assertEqual(row.get("neutral_clear_local"), 1 if case in ("safe", "hud_unreadable", "window") else None)
                if case in ("weak_window", "error_window"):
                    self.assertEqual(row["neutral_local_reject_hud" if case == "weak_window" else "neutral_local_reject_error"], 1)
                if case == "payment":
                    self.assertEqual(row["neutral_local_reject_transaction"], 1)

    def test_only_shadow_clear_can_cross_a_window_before_the_candidate(self):
        from .vmos_panels import caption_bands

        flat, angled = caption_bands(cv.cvtColor(self.public, cv.COLOR_BGR2GRAY))
        for case in ("window", "defeat", "late_review", "missing_epoch", "reconnect"):
            log = ScreenLog(self.job.pk, self.job.execution)
            log.trace_selection = log.review_outcome = True
            log.start_round(1)
            band, word = (angled, "defeat") if case == "defeat" else (flat, "DUNGEONCLEAR")
            with (self.subTest(case=case), self.assertNumQueries(0),
                  patch("portal.diagnostic_image.image_safety", return_value="hud_unreadable"),
                  patch("drapo.skills.SkillReader") as reader,
                  patch("portal.vmos_panels.seen", return_value=False),
                  patch("portal.vmos_panels.caption_candidate", return_value=[(1., band)]),
                  patch("portal.vmos_panels.caption_views", side_effect=[(word, word), ("unknown", "unknown")])):
                log.observe_clear(1, played=True, epoch=None if case == "missing_epoch" else 1)
                if case == "reconnect":
                    log.observe_clear(None)
                log.observe_clear(2, self.public, epoch=2)
                log.seal_caption(log.caption_at_review(3 if case == "late_review" else 2), True)
                self.assertEqual(log.flush_selections(), "clear" if case == "window" else None)
                self.assertNotIn("neutral_clear_qualified", log.snapshot()["1"])
                reader.assert_not_called()
                self.assertEqual(log.snapshot()["1"].get("neutral_play_gap"), None if case == "missing_epoch" else 1)
                self.assertEqual(log.snapshot()["1"].get("neutral_reject_gap"),
                                 1 if case in ("defeat", "missing_epoch", "reconnect") else None)

    def test_neutral_caption_tracks_the_latest_window_after_a_gap(self):
        old, new = np.zeros((50, 444), np.uint8), np.ones((50, 444), np.uint8)
        for before, reset, after, status in (
                ([], "disconnect", [], "no_candidate"),
                ([(2., old)], "disconnect", [], "gap_before_review"),
                ([], "disconnect", [(1., new)], "clear"),
                ([(2., old)], "epoch", [(1., new)], "clear"),
                ([(2., old)], "hand", [(1., new)], "no_play"),
                ([(2., old)], "played", [], "no_candidate")):
            log = ScreenLog(self.job.pk, self.job.execution)
            log.trace_selection = True
            log.start_round(1)
            with (self.subTest(reset=reset, status=status), self.assertNumQueries(0),
                  patch("portal.diagnostic_image.image_safety", return_value="blocked"),
                  patch("portal.vmos_panels.caption_candidate", side_effect=[before, after]),
                  patch("portal.vmos_panels.caption_views", return_value=("QUESTCLEAR", "QUESTCLEAR")) as read):
                log.observe_clear(1, played=True, epoch=1)
                log.observe_clear(2, self.public, epoch=1)
                if reset == "disconnect":
                    log.observe_clear(None)
                    log.remember(None)
                elif reset in ("hand", "played"):
                    log.observe_clear(3, played=reset == "played", epoch=2)
                log.observe_clear(4, self.public, epoch=2)
                log.seal_caption(log.caption_at_review(2), False)
                read.assert_not_called()
                log.failed = True
                log.flush_selections()
                if status == "clear":
                    read.assert_called_once()
                    self.assertIs(read.call_args.args[0], new)
                else:
                    read.assert_not_called()
                usage = log.snapshot()["1"]
                self.assertEqual(usage["neutral_caption_" + status], 1)
                if reset == "disconnect":
                    self.assertEqual((usage["clear_gaps"], usage["clear_gap_samples"]), (1, 1))

    def test_meter_counts_resent_frames_across_rounds_but_not_omitted_frames(self):
        log = self.log
        log.decision(model=MODEL, action="wait", outcome="waiting", input_tokens=800,
                     frame_ids=[3, 5], frame_ages_ms=[150, 0], duplicates=1)
        log.counts.update(public_hits=2, new_tiers=1)
        log.start_round(1)
        log.decision(model=MODEL, action="tap", outcome="proposed", input_tokens=900,
                     frame_ids=[5, 6], frame_ages_ms=[100, 0])
        log.decision(model=MODEL, action="tap", outcome="executed", called=False, input_tokens=900)
        log.decision(model=MODEL, action="stop", outcome="failed", input_tokens=0)
        setup, first = log.snapshot().values()
        self.assertEqual((setup["input_tokens"], setup["images_sent"], setup["images_repeated"]), (800, 2, 0))
        self.assertEqual((first["input_tokens"], first["images_sent"], first["images_repeated"]), (900, 3, 1))
        self.assertEqual((setup["public_hits"], setup["new_tiers"], first["public_hits"], first["new_tiers"]),
                         (2, 1, 0, 0))

    def test_pool_meter_merges_once_and_only_for_admin(self):
        from .jobs import job_info, persist_pool

        earlier = dict(calls=1, micro_usd=9, input_tokens=100, images_sent=1, public_hits=1, new_tiers=1)
        latest = dict(calls=1, micro_usd=7, input_tokens=200, images_sent=2, public_hits=2, new_tiers=2)
        self.job.detail = dict(started="now", count=3, done=1, routes=dict(vision=2),
                               usage={"1": dict(calls=1), "2": earlier})
        self.job.save()
        new = dict(routes=dict(vision=1), usage={"2": latest})
        for _ in range(2):
            persist_pool(self.job, None, "progress", new, {}, None)
        self.job.refresh_from_db()
        self.assertNotIn("usage", job_info(self.job, False))
        admin = job_info(self.job, True)
        self.assertEqual(admin["routes"]["vision"], 3)
        merged = dict(calls=2, micro_usd=16, input_tokens=300, images_sent=3, public_hits=3, new_tiers=3)
        self.assertEqual(admin["usage"], {"1": dict(calls=1), "2": merged})

    def test_pool_progress_projects_only_checkpoint_fields_and_defaults_missing_done_to_zero(self):
        from .jobs import persist_pool

        projections = []

        def capture(execute, sql, params, many, context):
            result = execute(sql, params, many, context)
            if sql.startswith("SELECT"):
                projections.append({col[0] for col in context["cursor"].description})
            return result

        self.job.detail = dict(started="now", count=2)
        self.job.save()
        with connection.execute_wrapper(capture):
            persist_pool(self.job, None, "progress", {}, {}, None)
        tenant, job = projections
        self.assertEqual(tenant, {"id"})
        if connection.vendor == "postgresql":
            self.assertEqual(job.intersection(f.column for f in Job._meta.concrete_fields), {"id"})
        self.job.refresh_from_db()
        self.assertEqual(self.job.detail["done"], 0)

    def test_pool_progress_rejects_invalid_or_stale_checkpoint_without_overwrite(self):
        from .jobs import persist_pool

        self.job.detail = dict(started="now", count=3)
        row = Job.objects.filter(pk=self.job.pk)
        for checkpoint in ({"done": None}, {"done": "1"}, {"done": True}, [], {"done": 2}):
            with self.subTest(checkpoint=checkpoint):
                row.update(detail=checkpoint)
                with self.assertRaisesRegex(RuntimeError, "Invalid checkpoint"):
                    persist_pool(self.job, None, "progress", {"done": 1}, {}, None)
                self.assertEqual(row.get().detail, checkpoint)
        row.update(detail={"done": 0}, execution="replacement")
        persist_pool(self.job, None, "progress", {"done": 1}, {}, None)
        self.assertEqual(row.get().detail, {"done": 0})

    def test_partial_scan_saves_current_frame_without_rechecking_phone(self):
        from .vmos_visit import VmosVisit

        self.job.action = "events"
        self.job.save(update_fields=["action"])
        visit = VmosVisit(Mock(), Mock(), events_only=True)
        visit.runner = Mock(screen_log=self.log)
        visit.phone = Mock()
        visit.scan_stage = "event_list"
        self.log.remember(self.public)
        visit._scan_failure("menu_changed")
        row = self.job.screen_incidents.get()
        self.assertEqual((row.phase, row.attempts, row.decisions[0]["reason"]), ("event_list", 0, "menu_changed"))
        image = cv.imdecode(np.frombuffer(row.screenshot, np.uint8), cv.IMREAD_COLOR)
        self.assertGreater(image[:110].min(), 170)
        self.assertGreater(image[-110:].min(), 170)
        self.assertGreater(image[560:620].std(), 20)
        self.assertFalse(visit.phone.mock_calls)

    def test_end_of_job_catches_unhandled_errors_and_releases_frame(self):
        from .jobs import Runner

        runner = Runner(self.t, "sync")
        runner.screen_log = self.log
        self.log.remember(self.public, "login")
        runner.enqueue(dict(type="end", summary=dict(result="error", phase="off")))
        row = self.job.screen_incidents.get()
        self.assertEqual((row.phase, row.decisions[0]["reason"]), ("login", "worker_error"))
        self.assertIsNotNone(row.screenshot)
        self.assertIsNone(self.log._latest)

    def test_capture_failure_keeps_the_error_record_without_an_image(self):
        self.log.remember(self.public)
        with patch("portal.screen_log._jpeg", side_effect=ValueError("encoder")):
            self.log.failure("login", "stale")
        row = self.job.screen_incidents.get()
        self.assertIsNone(row.screenshot)
        self.assertEqual(row.decisions[0]["reason"], "stale")

    def test_failure_keeps_latest_frame_even_if_similar_to_first_observation(self):
        self.log.unknown("menu", self.public)
        self.log.decision(model=MODEL, action="wait", outcome="waiting")
        changed = self.public.copy()
        changed[300:320, 200:260] = 20
        self.log.remember(changed)
        self.log.failure("menu", "stale")
        row = self.job.screen_incidents.get()
        image = cv.imdecode(np.frombuffer(row.screenshot, np.uint8), cv.IMREAD_COLOR)
        self.assertLess(image[310, 210].mean(), 40)
        self.assertEqual((row.attempts, len(row.decisions)), (1, 2))

    def test_failure_uses_latest_frame_regardless_of_phase_or_recognition(self):
        for phase in ("login", "transfer", "download", "unknown", "unmapped"):
            with self.subTest(phase=phase):
                self.ocr.reset_mock()
                with self.assertNumQueries(0):
                    self.log.remember(np.zeros_like(self.public), phase)
                    self.log.remember(self.public)
                    self.log.known()
                self.ocr.assert_not_called()
                self.log.failure("off", "unknown_screen")
                row = self.job.screen_incidents.first()
                self.assertEqual(row.phase, phase if phase != "unmapped" else "unknown")
                self.assertEqual(row.decisions[0]["reason"], "unknown_screen")
                self.assertEqual(row.attempts, 0)
                saved = cv.imdecode(np.frombuffer(row.screenshot, np.uint8), cv.IMREAD_COLOR)
                self.assertGreater(saved[:30].min(), 170)

    def test_credential_frame_replaces_old_image_and_cannot_be_stored_even_if_explicit(self):
        self.log.remember(self.public, "menu")
        self.log.failure("menu", "unknown_screen")
        self.ocr.return_value = [dict(text="引き継ぎコード")]
        self.log.remember(np.zeros_like(self.public))
        self.log.failure("menu", "protected")
        current, prior = self.job.screen_incidents.all()
        self.assertIsNone(current.screenshot)
        self.assertIsNotNone(prior.screenshot)
        self.assertEqual(current.decisions[0]["reason"], "protected")
        self.log.unknown("login", self.public)
        self.assertIsNone(self.job.screen_incidents.first().screenshot)

    def test_clearing_frame_or_starting_a_new_log_cannot_reuse_previous_image(self):
        self.log.remember(self.public)
        ScreenLog(self.job.pk, self.job.execution).failure("unknown", "worker_error")
        self.log.remember(None)
        self.log.failure("login", "worker_error")
        self.assertEqual(self.job.screen_incidents.count(), 2)
        self.assertFalse(self.job.screen_incidents.exclude(screenshot=None).exists())

    def test_benign_prompt_has_pixels_and_diagnostic_errors_do_not_escape(self):
        self.log.failure("home", "protected", self.public)
        self.assertIsNotNone(self.job.screen_incidents.get().screenshot)
        with patch.object(self.log, "unknown", side_effect=RuntimeError("sensitive")):
            self.log.failure("battle", "stream_error")
        self.assertEqual(self.job.screen_incidents.count(), 1)
        self.assertTrue(self.log.failed)

    def test_model_stop_keeps_the_locally_checked_frame_for_review(self):
        self.log.unknown("menu", self.public)
        self.log.decision(model=MODEL, action="stop", outcome="stopped", reason="risk")
        row = self.job.screen_incidents.get()
        self.assertIsNotNone(row.screenshot)
        self.assertEqual(row.decisions[0]["reason"], "risk")

    def test_menu_history_explains_a_timeout_without_writing_on_success(self):
        with self.assertNumQueries(0):
            for seq in range(1, 11):
                self.log.decision(model="typesafe/jev-1.16", action="wait", outcome="waiting",
                                  reason="not_ready", frame_ids=[seq], frame_ages_ms=[0])
            self.log.known()
            self.log.decision(model="typesafe/jev-1.16", action="special", outcome="rejected",
                              reason="low_validity", frame_ids=[10, 13], frame_ages_ms=[1700, 0],
                              duplicates=2, span_ms=2400, input_tokens=910, cost=.00021)
        self.assertFalse(self.job.screen_incidents.exists())
        self.log.unknown("home", self.public)
        self.log.decision(model=MODEL, action="unknown", outcome="failed", reason="model_timeout",
                          elapsed_ms=6067, frame_ids=[10, 13, 14], frame_ages_ms=[2300, 600, 0])
        self.log.failure("home", "no_progress", self.public)
        row = self.job.screen_incidents.get()
        self.assertEqual((row.attempts, len(row.decisions)), (9, 10))
        self.assertEqual(row.decisions[0]["frame_ids"], [4])
        jev, gemini, local = row.decisions[-3:]
        self.assertEqual((jev["action"], jev["reason"], jev["frame_ids"]), ("special", "low_validity", [10, 13]))
        self.assertEqual((jev["frame_ages_ms"], jev["duplicates"], jev["span_ms"]), ([1700, 0], 2, 2400))
        self.assertEqual((jev["input_tokens"], jev["cost"]), (910, .00021))
        self.assertEqual((gemini["reason"], gemini["elapsed_ms"]), ("model_timeout", 6067))
        self.assertNotIn("cost", gemini)
        self.assertEqual((local["called"], local["reason"]), (False, "no_progress"))
        self.log.known()
        self.log.unknown("stage")
        self.assertEqual(self.job.screen_incidents.first().decisions, [])

    @patch.dict("os.environ", DRAPO_COMPONENT="worker", OPENROUTER_API_KEY="offline")
    @patch("requests.Session.post")
    def test_special_replay_deduplicates_jev_and_preserves_gemini_timeout(self, post):
        from requests import Timeout
        from drapo.jev import MODEL as JEV
        from .menu_session import MenuSession, NavigationIncomplete

        rejected = Mock(status_code=200)
        rejected.json.return_value = dict(model=JEV, usage={"input_tokens": 300}, answers={
            "choice": dict(type="choice", choice="special", confidence=.95,
                           probabilities=dict(special=.94, wait=.04, stop=.01, unknown=.01)),
            "valid_special": dict(type="noul", noul=.55),
            "target_special": dict(type="box", confidence=.96, box=dict(left=.4, right=.6, top=.77, bottom=.81)),
        })
        post.side_effect = [rejected, Timeout("private response")]
        session = MenuSession(clock=lambda: 5.)
        for seq, expected in ((1, "wait"), (2, "unknown")):
            result = session.read(self.public, goal="Open Special", phase="home",
                                  options={"special": ("Home", "Enabled Special button")},
                                  seq=seq, at=float(seq), memory=None, rows=[], screen_log=self.log)
            self.assertEqual(result.choice, expected)
        with self.assertRaises(NavigationIncomplete):
            session.review()
        row = self.job.screen_incidents.get()
        self.assertEqual((row.attempts, post.call_count), (2, 2))
        self.assertEqual([(d["model"], d["reason"], d["frame_ids"]) for d in row.decisions],
                         [(JEV, "low_validity", [1]), (MODEL, "model_timeout", [2])])
        self.assertEqual(row.decisions[-1]["duplicates"], 1)
        self.assertNotIn("private", str(row.decisions))

    @patch.dict("os.environ", DRAPO_COMPONENT="worker", OPENROUTER_API_KEY="offline")
    @patch("requests.Session.post")
    def test_login_stops_on_permanent_errors_and_retries_transient_failures(self, post):
        from requests import ConnectionError
        from .menu_session import MenuSession, NavigationIncomplete

        self.log.unknown("login")
        for i, (status, code, retry) in enumerate([
            (401, 401, False), (402, "402", False), (403, "permission_denied", False),
            (200, 402, False), (429, 429, True), (503, "unavailable", True), (None, None, True)
        ], 1):
            response = Mock(status_code=status)
            response.json.return_value = {"error": {"code": code, "message": "PRIVATE requires more credits",
                                                     "metadata": {"raw": "PRIVATE"}}}
            post.side_effect = [response if status else ConnectionError("PRIVATE")]
            session = MenuSession(clock=lambda: 5.)
            session.read(self.public, goal="Login", phase="login", options={}, seq=i, at=4.,
                         memory=None, rows=[], screen_log=self.log, reader=None)
            if retry:
                self.assertEqual(session.review().choice, "wait")
            else:
                with self.assertRaises(NavigationIncomplete):
                    session.review()
            self.assertEqual(post.call_count, i)
            entry = self.job.screen_incidents.get().decisions[-1]
            self.assertEqual(entry.get("http_status"), status)
            self.assertEqual(entry.get("provider_code"), 402 if code == "402" else code)
            self.assertEqual(entry["provider_message"], "本次請求所需額度不足" if status else "無法連線至供應商")
            self.assertNotIn("PRIVATE", str(entry))

    def test_agent_tool_errors_and_handoff_are_distinct_without_raw_response(self):
        self.log.unknown("login")
        for reason in ("tool_count", "tool_args", "tool_forbidden"):
            self.log.decision(model=MODEL, action="unknown", outcome="failed", reason=reason)
        self.log.decision(model=MODEL, action="resume", outcome="waiting")
        row = self.job.screen_incidents.get()
        self.assertEqual([d["reason"] for d in row.decisions], ["tool_count", "tool_args", "tool_forbidden", ""])
        self.assertEqual(row.decisions[-1]["action"], "resume")
        self.assertTrue(all(d["confidence"] is None for d in row.decisions))

    def test_preincident_history_cannot_cross_reconnection_or_execution(self):
        for log in (self.log, ScreenLog(self.job.pk, "stale-worker")):
            log.decision(model=MODEL, action="category", outcome="proposed",
                         frame_ids=[101], frame_ages_ms=[0])
            if log is self.log:
                log.remember(None)
            log.unknown("category", self.public)
        self.assertEqual(self.job.screen_incidents.get().decisions, [])

    def test_preflight_rejection_is_not_a_model_call_or_sent_frame(self):
        self.log.decision(model="local", action="stop", outcome="rejected", reason="protected", called=False)
        self.log.unknown("menu")
        row = self.job.screen_incidents.get()
        entry, = row.decisions
        self.assertEqual((entry["reason"], row.attempts), ("protected", 0))
        self.assertNotIn("frame_ids", entry)

    def test_bad_history_metrics_cannot_save_text_pixels_or_invalid_numbers(self):
        self.log.unknown("home")
        self.log.decision(model=MODEL, action="entrance", outcome="proposed", frame_ids=["private"],
                          frame_ages_ms=[1], duplicates=True, span_ms=-1, input_tokens="private", cost=float("nan"))
        self.log.decision(model="local", action="entrance", outcome="acknowledged", called=False,
                          frame_ids=[1, 2], frame_ages_ms=[0])
        self.log.decision(model="local", action="entrance", outcome="verified", called=False,
                          frame_ids=self.public, frame_ages_ms=[])
        row = self.job.screen_incidents.get()
        self.assertEqual(row.attempts, 1)
        self.assertEqual([d["outcome"] for d in row.decisions], ["proposed", "acknowledged", "verified"])
        for entry in row.decisions:
            self.assertFalse(entry.keys() & {"frame_ids", "frame_ages_ms", "span_ms", "duplicates", "cost", "input_tokens"})

    @patch("portal.screen_log.MAX_DECISIONS", 2)
    def test_active_history_keeps_total_attempt_count_after_trimming(self):
        self.log.unknown("menu")
        for seq in range(3):
            self.log.decision(model=MODEL, action="wait", outcome="waiting", frame_ids=[seq], frame_ages_ms=[0])
        row = self.job.screen_incidents.get()
        self.assertEqual(row.attempts, 3)
        self.assertEqual([d["frame_ids"] for d in row.decisions], [[1], [2]])

    def _battle_session(self):
        from .menu_session import MenuSession, Step

        session = MenuSession()
        session.log, session.phase, session.memory = self.log, "event_run", Mock()
        session.frames.observe(self.public, 11, 1)
        session.frames.observe(self.public, 12, 1.25)
        session.completed = [(Step("event_run", action, b"view"), None) for action in ("tap", "swipe", "back")]
        return session

    @patch("portal.screen_log.MAX_DECISIONS", 2)
    def test_verified_battle_steps_share_one_authorized_write(self):
        self.log.unknown("event_run")
        self.log.decision(model=MODEL, action="tap", outcome="proposed")
        session = self._battle_session()
        start = timezone.now()
        times = [start + timedelta(seconds=i) for i in range(4)]
        with (patch.object(self.log, "_authorized", wraps=self.log._authorized) as authorized,
              patch("portal.screen_log.timezone.now", side_effect=times)):
            session.observed("battle")
        authorized.assert_called_once_with()
        row = self.job.screen_incidents.get()
        self.assertEqual(row.attempts, 1)
        self.assertEqual([d["action"] for d in row.decisions], ["swipe", "back"])
        self.assertEqual([d["timestamp"] for d in row.decisions], [t.isoformat() for t in times[1:3]])
        for d in row.decisions:
            self.assertEqual((d["model"], d["outcome"], d["called"]), ("local", "verified", False))
            self.assertEqual((d["frame_ids"], d["frame_ages_ms"], d["duplicates"], d["span_ms"]), ([12], [0], 1, 250))

    def test_verified_steps_check_execution_after_learning(self):
        self.log.unknown("event_run")
        session = self._battle_session()

        def revoke(*args, **kwargs):
            if session.memory.learn.call_count == 2:
                Job.objects.filter(pk=self.job.pk).update(execution="next")

        session.memory.learn.side_effect = revoke
        session.observed("battle")
        self.assertEqual(session.memory.learn.call_count, 3)
        self.assertEqual(self.job.screen_incidents.get().decisions, [])

    def test_verified_steps_without_incident_keep_frame_history(self):
        with self.assertNumQueries(0):
            self._battle_session().observed("battle")
        self.log.unknown("battle")
        row = self.job.screen_incidents.get()
        self.assertEqual([d["action"] for d in row.decisions], ["tap", "swipe", "back"])
        self.assertEqual(row.attempts, 0)

    def test_verified_batch_cannot_follow_an_incident_change(self):
        self.log.unknown("event_run")
        write, flush = self.log.verified_batch()
        write(model="local", action="tap", outcome="verified", called=False)
        self.log.unknown("battle")
        flush()
        self.assertEqual(list(self.job.screen_incidents.values_list("decisions", flat=True)), [[], []])

    def test_scan_handoffs_track_page_changes_during_model_navigation(self):
        from .menu_session import MenuSession

        session = MenuSession()
        session.log, session.phase, session.review_source = self.log, "events", "model"
        session._handoff(self.public)
        session._handoff(self.public.copy())
        self.assertEqual(self.job.screen_incidents.count(), 1)
        changed = self.public.copy()
        changed[400:900] = 60
        session._handoff(changed)
        self.assertEqual(self.job.screen_incidents.count(), 2)
        with patch("portal.diagnostic_image.sensitive", return_value=True):
            session._handoff(changed)
        self.assertIsNone(self.job.screen_incidents.latest("pk").screenshot)

    def test_first_frame_survives_similar_observations_and_execution_confirmation(self):
        self.log.unknown("home", self.public)
        initial = self.job.screen_incidents.get()
        self.assertIsNotNone(initial.screenshot)
        self.assertEqual((initial.attempts, initial.decisions), (0, []))
        self.log.decision(model=MODEL, action="notice", outcome="proposed", confidence=.975, elapsed_ms=205)
        variant = self.public.copy()
        variant[300:320, 200:260] = 20
        self.log.unknown("home", variant)
        self.log.decision(model=MODEL, action="notice", outcome="executed", called=False)
        row = self.job.screen_incidents.get()
        self.assertEqual((row.pk, row.screenshot), (initial.pk, initial.screenshot))
        self.assertEqual((row.attempts, len(row.decisions)), (1, 2))
        first, second = row.decisions
        self.assertEqual((first["model"], first["action"], first["outcome"]), (MODEL, "notice", "proposed"))
        self.assertEqual((first["confidence"], first["elapsed_ms"], first["called"]), (.975, 205, True))
        self.assertIsNotNone(datetime.fromisoformat(first["timestamp"]).tzinfo)
        self.assertFalse(second["called"])

    def test_changed_screen_changed_phase_and_known_boundary_open_new_episodes(self):
        self.log.unknown("battle", self.public)
        self.log.unknown("battle", self.public)
        dark = np.zeros_like(self.public)
        self.log.unknown("battle", dark)
        self.log.unknown("results", dark)
        self.log.known()
        self.log.decision(model=MODEL, action="wait", outcome="waiting")
        self.log.unknown("results", dark)
        self.assertEqual(list(self.job.screen_incidents.order_by("id").values_list("phase", flat=True)),
                         ["battle", "battle", "results", "results"])
        self.assertEqual(self.job.screen_incidents.aggregate(n=Sum("attempts"))["n"], 0)

    def test_valid_viewports_yield_readable_full_jpeg_without_modifying_source(self):
        for size in ((540, 1200), (720, 1600), (1080, 2400)):
            with self.subTest(size=size):
                original = cv.resize(self.public, size)
                self.log.known()
                self.log.unknown("battle", original)
                data = self.job.screen_incidents.first().screenshot
                self.assertLessEqual(len(data), MAX_IMAGE_BYTES)
                self.assertEqual(bytes(data[:3]), b"\xff\xd8\xff")
                restored = cv.imdecode(np.frombuffer(data, np.uint8), cv.IMREAD_COLOR)
                self.assertEqual(restored.shape, (1200, 540, 3))
                self.assertEqual(original[0, 0].tolist(), [180, 180, 180])
                self.assertGreater(restored[:30].min(), 170)
                self.assertGreater(restored[:64, :124].min(), 170)
                self.assertGreater(restored[-16:].min(), 170)
                self.assertGreater(restored[560:620].std(), 20)

    def test_withheld_or_invalid_image_never_copies_pixels_or_private_text(self):
        self.log.unknown("menu")
        self.log.unknown("menu", np.zeros((1200, 540, 4), np.uint8))
        self.log.unknown("menu", self.public.astype(float))
        self.log.unknown("menu", b"private")
        self.log.decision(model="private", action={"private": True}, outcome=["private"],
                          confidence=float("nan"), elapsed_ms=-1, reason="private", called=False)
        row = self.job.screen_incidents.get()
        self.assertIsNone(row.screenshot)
        self.assertNotIn("private", str(row.decisions))
        self.assertEqual(row.attempts, 0)
        entry, = row.decisions
        self.assertEqual((entry["action"], entry["outcome"], entry["confidence"], entry["elapsed_ms"]),
                         ("unknown", "failed", None, 0))
        self.log.unknown("private", self.public)
        invalid = self.job.screen_incidents.first()
        self.assertEqual(invalid.phase, "unknown")
        self.assertIsNotNone(invalid.screenshot)

    def test_execution_and_tenant_checks_fence_late_workers(self):
        for execution in ("", None, "other"):
            ScreenLog(self.job.pk, execution).unknown("home", self.public)
        with override_settings(CLOUD=False):
            self.log.unknown("home", self.public)
        for changes in (dict(provider="clousd"), dict(enabled=False), dict(handover={"removing": True})):
            Tenant.objects.filter(pk=self.t.pk).update(**changes)
            self.log.unknown("home", self.public)
            self.t.save()
        self.assertFalse(ScreenIncident.objects.exists())
        self.log.unknown("home", self.public)
        Job.objects.filter(pk=self.job.pk).update(execution="next")
        self.log.decision(model=MODEL, action="stop", outcome="stopped")
        self.log.unknown("battle", self.public)
        self.assertFalse(self.job.screen_incidents.get().decisions)
        Job.objects.filter(pk=self.job.pk).update(execution="cloud", active=False)
        self.log.unknown("menu", self.public)
        self.assertEqual(self.job.screen_incidents.count(), 1)

    @patch("portal.screen_log.MAX_IMAGES", 2)
    def test_image_cap_does_not_clip_episode_or_decision_counts(self):
        for _ in range(4):
            self.log.known()
            self.log.unknown("menu", self.public)
            for _ in range(3):
                self.log.decision(model=MODEL, action="wait", outcome="waiting")
        rows = self.job.screen_incidents.all()
        self.assertEqual(rows.count(), 4)
        self.assertEqual(rows.aggregate(n=Sum("attempts"))["n"], 12)
        self.assertEqual([bool(s) for s in rows.values_list("screenshot", flat=True)], [True, True, False, False])
        self.job.delete()
        self.assertFalse(ScreenIncident.objects.exists())

    def test_worker_purge_expires_only_old_images_and_preserves_decisions(self):
        self.log.unknown("home", self.public)
        self.log.decision(model=MODEL, action="rescan", outcome="waiting")
        self.job.screen_incidents.update(created=timezone.now()-IMAGE_TTL-timedelta(minutes=1))
        self.log.unknown("sync", self.public)
        Dispatch.objects.create(pk=1, execution="starting")
        with patch("portal.dispatch.close_old_connections"), patch("django.db.connections.close_all"):
            dispatch.serve("worker", Event(), pause=0)
        fresh, old = self.job.screen_incidents.all()
        self.assertIsNotNone(fresh.screenshot)
        self.assertIsNone(old.screenshot)
        self.assertEqual((old.attempts, len(old.decisions)), (1, 1))
        self.assertEqual(screen_log.purge_expired(), 0)

    def test_account_removal_erases_image_and_blocks_late_observations(self):
        self.log.unknown("events", self.public)
        with transaction.atomic():
            dispatch.lock()
            pool.remove(Tenant.objects.select_for_update().get(pk=self.t.pk))
        self.log.unknown("sync", self.public)
        self.log.decision(model="local", action="stop", outcome="rejected", called=False)
        row = self.job.screen_incidents.get()
        self.assertIsNone(row.screenshot)
        self.assertFalse(row.decisions)
