from dataclasses import replace
from threading import Event
from time import time
from types import SimpleNamespace
from unittest.mock import Mock, call, patch
from uuid import uuid4

from django.test import SimpleTestCase

from drapo.device import PACKAGE
from drapo.quests import CATALOGUE
from drapo.registration import Unrecognized
from scripts.farm import options
from .jobs import Runner
from .models import Tenant
from .provision import SetupError
from .tests import synthetic_identity
from .vmos_route import V08Identity, V08Route, V08Snapshot
from .vmos_runtime import VMOS


class SharedV08Controller(SimpleTestCase):
    def setUp(self):
        self.tenant = Tenant(provider="vmos", signature=synthetic_identity().raw)
        self.runner = SimpleNamespace(action="run", leg_count=1, stop=Event(), set_device=Mock(), update=Mock())
        self.vm = VMOS(self.tenant, self.runner)
        self.args = options(1, "off")
        self.args.quest = "grass"
        self.args.quest_entry = CATALOGUE["grass"]
        self.args.identity = V08Identity(self.tenant.signature)
        self.args.finish_round = Event()
        self.args.report = Mock()
        self.args.calibrated = Mock()
        self.args.snapshot = Mock()
        self.enterContext(patch("requests.Session.request", side_effect=AssertionError("unexpected HTTP")))
        self.worker = self.enterContext(patch("portal.vmos_runtime.Client.worker"))
        self.worker.return_value.expires = time() + 3600
        self.enterContext(patch("portal.vmos_runtime.Rental"))
        self.enterContext(patch.object(VMOS, "prepare_image", return_value=None))
        self.handset = self.enterContext(patch("portal.vmos_runtime.handset"))
        self.phone = self.handset.return_value.__enter__.return_value
        self.phone.foreground.return_value = PACKAGE
        self.warm = self.enterContext(patch("portal.vmos_runtime.warm_policy"))
        self.stream = self.enterContext(patch("portal.vmos_runtime.run_live", return_value=1))

    def execute(self):
        return self.vm.run(self.args, self.runner.stop)

    def test_worker_connects_visual_route_and_shared_snapshot_for_single_round(self):
        self.tenant.device, self.tenant.label = "phone-a", "offline"
        flush = self.enterContext(patch("portal.screen_log.ScreenLog.flush_selections"))
        with self.settings(TESTING=False, CLOUD=True, LOCAL=False), patch("portal.jobs.keep_awake"), \
                patch("portal.jobs.reader_available", return_value=True), patch("portal.cloud_vision.Memory"):
            runner = Runner(self.tenant, "run")
            runner.job_id, runner.execution = uuid4(), "worker"
            runner.update, runner.set_device = Mock(), Mock()
            self.assertEqual(runner.live("grass", 1, "off", uuid4().hex)[0], "success")
        flush.assert_called_once_with()
        _, args, stop = self.stream.await_args.args
        self.assertIs(stop, runner.stop)
        self.assertIs(args.finish_round, runner.finish)
        self.assertIs(args.router, runner.router)
        self.assertIsInstance(args.calibrated, V08Route)
        self.assertIs(args.calibrated, args.visual_route)
        self.assertIs(args.calibrated.identity, args.identity)
        self.assertIs(args.calibrated.screen_log, runner.screen_log)
        self.assertIs(runner.screen_log.counts, runner.router.counts)
        self.assertIsInstance(args.snapshot, V08Snapshot)
        self.phone.observe.assert_not_called()

    def test_worker_selection_flush_failure_preserves_provider_error(self):
        self.tenant.device, self.tenant.label = "phone-a", "offline"
        with self.settings(TESTING=False, CLOUD=True, LOCAL=False), patch("portal.jobs.keep_awake"), \
                patch("portal.jobs.reader_available", return_value=True), patch("portal.cloud_vision.Memory"), \
                patch.object(VMOS, "run", side_effect=RuntimeError("provider failed")), \
                patch("portal.screen_log.ScreenLog.flush_selections", side_effect=ValueError) as flush:
            runner = Runner(self.tenant, "run")
            runner.job_id, runner.execution = uuid4(), "worker"
            runner.update, runner.set_device, runner._failure = Mock(), Mock(), Mock()
            with self.assertRaisesRegex(RuntimeError, "provider failed"):
                runner.live("grass", 1, "off", uuid4().hex)
        flush.assert_called_once_with()

    def test_only_original_single_neutral_return_can_confirm_defeat(self):
        self.tenant.device, self.tenant.label = "phone-a", "offline"
        for case in ("confirmed", "mock", "error", "not_returned", "offset", "batch", "won", "stopped", "no_play",
                     "shadow", "ordinary_clear", "unreturned_clear", "traced_defeat"):
            with (self.subTest(case=case), self.settings(TESTING=False, CLOUD=True, LOCAL=False),
                  patch("portal.jobs.keep_awake"), patch("portal.jobs.reader_available", return_value=True),
                  patch("portal.cloud_vision.Memory"), patch.object(VMOS, "run") as run,
                  patch("portal.screen_log.ScreenLog.flush_selections", return_value="defeat") as flush):
                runner = Runner(self.tenant, "run")
                runner.trace_selection = case in ("traced_defeat", "shadow", "unreturned_clear")
                runner.job_id, runner.execution = uuid4(), "worker"
                runner.update, runner.set_device = Mock(), Mock()
                runner.round_offset = int(case == "offset")
                count = 2 if case == "batch" else 1
                runner.current = dict(count=count, done=1, outcome_unknown=True, verified=int(case != "no_play"),
                                      victories=int(case == "won"))
                runner.reason = "unknown"

                def complete(args, stop):
                    runner.neutral_returned = case not in ("not_returned", "unreturned_clear")
                    if case == "stopped":
                        stop.set()
                    return 1

                run.side_effect = complete
                if case in ("shadow", "ordinary_clear", "unreturned_clear"):
                    flush.return_value = "clear"
                if case == "mock":
                    flush.return_value = Mock()
                if case == "error":
                    flush.side_effect = ValueError
                result, message = runner.live("grass", count, "off", uuid4().hex)
                self.assertIs(runner.screen_log.review_outcome, case not in ("batch", "offset"))
                self.assertEqual(runner.screen_log.snapshot().get("1", {}).get("neutral_clear_shadow"), 1 if case == "shadow" else None)
                self.assertEqual(runner.screen_log.snapshot().get("1", {}).get("neutral_reject_runner"),
                                 1 if case == "unreturned_clear" else None)
                confirmed = case in ("confirmed", "traced_defeat")
                self.assertIs(runner.loss_returned, confirmed)
                self.assertEqual(runner.current["victories"], int(case == "won"))
                if confirmed:
                    self.assertEqual(result, "success")
                    self.assertIn("戰敗", message)
                    self.assertNotIn("outcome_unknown", runner.current)
                else:
                    self.assertIs(runner.current["outcome_unknown"], True)

    def test_only_a_fresh_pair_decision_can_set_the_returned_round_outcome(self):
        self.tenant.device, self.tenant.label = "phone-a", "offline"
        for case in ("clear", "defeat", "agree", "shadow", "resource", "gap", "legacy_loss", "opposed",
                     "opposite_caption", "opposite_pair", "private", "error", "wrong_job", "wrong_execution",
                     "untraced", "missing_review", "unverified", "manual", "no_return", "conflict", "stopped",
                     "finishing", "incomplete", "bool", "reconnect", "failed", "missing_pair", "missing_source",
                     "invalid_source", "hud_clear", "hud_defeat", "hud_numbers", "hud_hard", "hud_missing_block",
                     "hud_gap", "hud_shadow", "hud_wrong_pair", "hud_opposed", "hud_unverified", "hud_misaligned",
                     "hud_missing_resource"):
            with (self.subTest(case=case), self.settings(TESTING=False, CLOUD=True, LOCAL=False),
                  patch("portal.jobs.keep_awake"), patch("portal.jobs.reader_available", return_value=True),
                  patch("portal.cloud_vision.Memory"), patch.object(VMOS, "run") as run,
                  patch("portal.screen_log.ScreenLog.flush_selections") as flush):
                runner = Runner(self.tenant, "run")
                runner.job_id, runner.execution = uuid4(), "worker"
                runner.trace_selection = case != "untraced"
                runner.update, runner.set_device, runner._failure = Mock(), Mock(), Mock()
                runner.current = dict(count=1, done=0, sent=2, verified=1 if case in ("unverified", "hud_unverified") else 2,
                                      phase="battle", victories=0)
                runner.reason = ""

                def complete(args, stop):
                    runner.report(round_start=1)
                    runner.report(page="depart", started=1)
                    if case == "manual":
                        runner.router.counts["agentInputs"] = 1
                    if case == "conflict":
                        runner.report(play="unverified")
                    runner.report(returned="other" if case == "no_return" else "menu", results=1, outcome_unknown=True)
                    if case == "stopped":
                        stop.set()
                    if case == "finishing":
                        runner.finish.set()
                    return int(case != "incomplete")

                def review():
                    log = runner.screen_log
                    log.pair_decision = {"shadow": None, "private": "PRIVATE", "bool": True}.get(
                        case, "defeat" if case in ("defeat", "opposed", "hud_defeat") else "clear")
                    log.paired_caption = None if case == "missing_pair" else log.pair_decision
                    log.pair_source = {"missing_source": None, "invalid_source": "PRIVATE"}.get(case, "paired_caption")
                    row = log.usage.setdefault("1", {})
                    if case.startswith("hud_"):
                        log.pair_source = "paired_hud"
                        log.paired_caption = "clear" if case == "hud_wrong_pair" else "blocked"
                        log.paired_resource = {"hud_misaligned": "anchor", "hud_missing_resource": None}.get(case, "aligned")
                        log.paired_block = {"hud_defeat": "resource_symbol", "hud_numbers": "resource_numbers",
                                            "hud_hard": "hard", "hud_missing_block": None}.get(case, "resource_mixed")
                        if case == "hud_gap":
                            log.gap_pair = "blocked"
                        elif case == "hud_shadow":
                            log.pair_decision = None
                        elif case == "hud_opposed":
                            row["neutral_caption_defeat"] = 1
                    elif case == "shadow":
                        log.paired_caption = "clear"
                        row.update(neutral_clear_local=1, neutral_caption_clear=1)
                    elif case == "resource":
                        log.paired_caption, log.paired_block, log.paired_resource = "blocked", "resource_mixed", "aligned"
                    elif case == "gap":
                        log.gap_pair = "clear"
                        row.update(clear_gaps=1, neutral_play_gap=1)
                    elif case == "legacy_loss":
                        log.pair_source = log.pair_decision = log.paired_caption = None
                        return "defeat"
                    elif case in ("agree", "opposed"):
                        return "clear"
                    elif case == "opposite_caption":
                        row["neutral_caption_defeat"] = 1
                    elif case == "opposite_pair":
                        log.paired_caption = "defeat"
                    elif case == "error":
                        raise RuntimeError
                    elif case == "wrong_job":
                        log.job_id = uuid4()
                    elif case == "wrong_execution":
                        log.execution = "other"
                    elif case == "missing_review":
                        log.review_outcome = False
                    elif case == "reconnect":
                        row["neutral_return_reconnect"] = 1
                    elif case == "failed":
                        log.failed = True

                run.side_effect, flush.side_effect = complete, review
                result, message = runner.live("grass", 1, "off", uuid4().hex)
                flush.assert_called_once_with()
                confirmed = case in ("clear", "defeat", "agree", "hud_clear", "hud_defeat", "hud_numbers")
                source = "paired_hud" if case.startswith("hud_") else "paired_caption"
                self.assertEqual(runner.current.get("outcome_source"), source if confirmed else None)
                self.assertEqual(runner.current["victories"], int(case in ("clear", "agree", "hud_clear", "hud_numbers")))
                self.assertIs(runner.loss_returned, case in ("defeat", "hud_defeat", "legacy_loss"))
                self.assertIs(runner.current.get("outcome_unknown"), None if confirmed or case == "legacy_loss" else True)
                if confirmed:
                    self.assertEqual(result, "success")
                    self.assertIn("戰敗" if case in ("defeat", "hud_defeat") else "通關", message)
                    row = runner.screen_log.snapshot()["1"]
                    self.assertFalse(any(k.startswith(("neutral_pair_", "gap_pair_", "neutral_clear_shadow",
                                                       "neutral_local_shadow", "neutral_reject_runner")) for k in row))

    def test_local_clear_shadow_requires_one_complete_unassisted_neutral_return(self):
        self.tenant.device, self.tenant.label = "phone-a", "offline"
        for case in ("local", "reconnect", "clear", "defeat", "untraced", "other_job", "other_execution",
                     "other_round", "missing", "bool", "opposed", "error", "failed", "manual", "operator",
                     "unverified", "no_play", "mismatch", "stopped", "finishing", "conflict", "not_returned",
                     "partial", "batch", "offset", "victory"):
            with (self.subTest(case=case), self.settings(TESTING=False, CLOUD=True, LOCAL=False),
                  patch("portal.jobs.keep_awake"), patch("portal.jobs.reader_available", return_value=True),
                  patch("portal.cloud_vision.Memory"), patch.object(VMOS, "run") as run,
                  patch("portal.screen_log.ScreenLog.flush_selections") as flush):
                runner = Runner(self.tenant, "run")
                runner.job_id, runner.execution = uuid4(), "worker"
                runner.trace_selection = case != "untraced"
                runner.update, runner.set_device, runner._failure = Mock(), Mock(), Mock()
                runner.round_offset = int(case == "offset")
                count = 2 if case == "batch" else 1
                runner.current = dict(count=count, done=0, sent=int(case != "no_play") + int(case == "mismatch"),
                                      verified=int(case != "no_play"), victories=int(case == "victory"))
                runner.reason = ""

                def complete(args, stop):
                    runner.report(round_start=2 if case == "other_round" else 1)
                    if case == "manual":
                        runner.router.counts["agentInputs"] = 1
                    if case == "operator":
                        runner.operator_receipt = {}
                    if case == "unverified":
                        runner.report(play="unverified")
                    if case == "conflict":
                        runner.report(stopped="unknown_screen")
                    if case == "stopped":
                        stop.set()
                    if case == "finishing":
                        runner.finish.set()
                    runner.report(returned="other" if case == "not_returned" else "menu", results=1, outcome_unknown=True)
                    return int(case != "partial")

                def review():
                    log = runner.screen_log
                    log.paired_caption = "clear"
                    row = log.usage.setdefault("1", {})
                    row["neutral_caption_clear"] = 1
                    if case != "missing":
                        row["neutral_clear_local"] = True if case == "bool" else 1
                    if case == "reconnect":
                        row["neutral_return_reconnect"] = 1
                    if case == "opposed":
                        row["neutral_caption_defeat"] = 1
                    if case == "other_job":
                        log.job_id = uuid4()
                    if case == "other_execution":
                        log.execution = "other"
                    if case == "failed":
                        log.failed = True
                    if case == "error":
                        raise ValueError
                    return case if case in ("clear", "defeat") else None

                run.side_effect, flush.side_effect = complete, review
                runner.live("grass", count, "off", uuid4().hex)
                row = runner.screen_log.snapshot()["1"]
                self.assertEqual(row.get("neutral_local_shadow"), 1 if case in ("local", "reconnect", "clear") else None)
                self.assertEqual(row.get("neutral_clear_shadow"), 1 if case == "clear" else None)
                self.assertEqual(row.get("neutral_return_reconnect"), 1 if case == "reconnect" else None)
                self.assertEqual({k: v for k, v in row.items() if k.startswith("neutral_pair_")},
                                 {"neutral_pair_clear": 1} if case in ("local", "clear", "missing", "bool") else {})
                self.assertIs(runner.loss_returned, case == "defeat")
                self.assertIs(runner.current.get("outcome_unknown"), None if case == "defeat" else True)
                self.assertEqual(runner.current["victories"], int(case == "victory"))

    def test_paired_caption_reports_one_diagnostic_without_deciding_the_outcome(self):
        self.tenant.device, self.tenant.label = "phone-a", "offline"
        labels = ("clear", "defeat", "unknown", "conflict", "blocked", "hud", "words", "direction", "unpaired")
        cases = [(label, "unknown", label) for label in labels]
        cases.extend([("defeat", "clear", "conflict"), ("clear", "defeat", "conflict"),
                      (None, "clear", None), (True, "unknown", None), ("PRIVATE", "unknown", None)])
        cases = [(pair, caption, expected, "masked") for pair, caption, expected in cases]
        cases.extend(("blocked", "clear", "blocked", block) for block in ("numbers", "resource_mixed", "hard", "injected",
                                                                         "truncated", "unclosed"))
        for pair, caption, expected, block in cases:
            with (self.subTest(pair=pair, caption=caption, block=block), self.settings(TESTING=False, CLOUD=True, LOCAL=False),
                  patch("portal.jobs.keep_awake"), patch("portal.jobs.reader_available", return_value=True),
                  patch("portal.cloud_vision.Memory"), patch.object(VMOS, "run") as run,
                  patch("portal.screen_log.ScreenLog.flush_selections") as flush):
                runner = Runner(self.tenant, "run")
                runner.job_id, runner.execution, runner.trace_selection = uuid4(), "worker", True
                runner.update, runner.set_device = Mock(), Mock()
                runner.current = dict(count=1, done=0, sent=2, verified=2, victories=0, plays_truncated=block == "truncated",
                                      plays=[dict(round=1, seq=i, outcome="seen_on_field") for i in (1, 2)])

                def complete(args, stop):
                    runner.pool_closed = block != "unclosed"
                    runner.report(round_start=1)
                    runner.report(returned="menu", results=1, outcome_unknown=True)
                    return 1

                def review():
                    log = runner.screen_log
                    log.paired_caption = pair
                    log.paired_block = "numbers" if block in ("injected", "truncated", "unclosed") else block
                    log.independent_clear = True
                    if block == "resource_mixed":
                        log.paired_resource = "position"
                    if block == "injected":
                        log.usage.setdefault("1", {})["neutral_independent_clear"] = 1
                    log.usage.setdefault("1", {})["neutral_caption_" + caption] = 1
                    return "clear" if caption == "clear" else None

                run.side_effect, flush.side_effect = complete, review
                result, reason = runner.live("grass", 1, "off", uuid4().hex)
                row = runner.screen_log.snapshot()["1"]
                self.assertEqual({k: v for k, v in row.items() if k.startswith("neutral_pair_")},
                                 {"neutral_pair_" + expected: 1} if expected else {})
                self.assertEqual({k: v for k, v in row.items() if k.startswith("neutral_block_")},
                                 {"neutral_block_" + runner.screen_log.paired_block: 1} if expected == "blocked" else {})
                self.assertEqual(row.get("neutral_independent_clear"), 1 if block in ("numbers", "resource_mixed") else None)
                self.assertEqual(row.get("neutral_clear_shadow"), 1 if caption == "clear" else None)
                self.assertEqual(row["neutral_caption_" + caption], 1)
                self.assertEqual(result, "success")
                self.assertIn("勝負未確認", reason)
                self.assertIs(runner.current.get("outcome_unknown"), True)
                self.assertIs(runner.loss_returned, False)
                self.assertEqual(runner.current["victories"], 0)

    def test_resource_diagnostic_requires_one_original_blocked_pair(self):
        runner = Runner(self.tenant, "run")
        runner.job_id, runner.execution = uuid4(), "worker"
        runner.neutral_returned = True
        runner.neutral_conflict = runner.loss_returned = False
        runner.current = dict(count=1, done=1, sent=2, verified=2, victories=0, outcome_unknown=True)
        row = {}
        log = runner.screen_log = SimpleNamespace(job_id=runner.job_id, execution=runner.execution,
            trace_selection=True, review_outcome=True, failed=False, round="1", usage={"1": row},
            paired_caption="blocked", paired_block="resource_mixed")
        for block in ("resource_mixed", "resource_numbers", "resource_symbol", "masked"):
            for tag in ("token", "position", "anchor", "aligned", None, True, "PRIVATE"):
                with self.subTest(block=block, tag=tag):
                    log.paired_block, log.paired_resource = block, tag
                    expected = {"neutral_pair_blocked": 1, "neutral_block_" + block: 1}
                    if block != "masked" and tag in ("token", "position", "anchor", "aligned"):
                        expected["neutral_resource_" + tag] = 1
                    self.assertEqual(runner._neutral_shadows(log, None), (None, expected))
        log.paired_block, log.paired_resource = "resource_numbers", "aligned"
        original = dict(neutral_pair_blocked=1, neutral_block_resource_numbers=1)
        for key in ("neutral_resource_anchor", "neutral_resource_PRIVATE", "gap_pair_unknown", "neutral_pair_clear"):
            row[key] = 0
            self.assertEqual(runner._neutral_shadows(log, None), (None, original))
            self.assertEqual(row.pop(key), 0)
        log.gap_pair = "blocked"
        self.assertEqual(runner._neutral_shadows(log, None), (None, original))
        log.gap_pair = None
        runner.current["verified"] = 1
        self.assertEqual(runner._neutral_shadows(log, None), (None, None))

    def test_gap_pair_requires_a_verified_return_and_never_replaces_an_existing_diagnostic(self):
        self.tenant.device, self.tenant.label = "phone-a", "offline"
        expected = {
            "clear": {"gap_pair_clear": 1}, "defeat": {"gap_pair_defeat": 1},
            "blocked": {"gap_pair_blocked": 1, "gap_block_masked": 1},
            "resource": {"gap_pair_blocked": 1, "gap_block_resource_mixed": 1},
            "unpaired": {"gap_pair_unpaired": 1}, "opposed": {"gap_pair_conflict": 1},
            "invalid_block": {"gap_pair_blocked": 1},
            "original": {"neutral_pair_blocked": 1, "neutral_block_hard": 1},
            "old_row": {"neutral_pair_unknown": 1}, "stale_pair": {"gap_pair_clear": 0},
            "stale_block": {"gap_block_other": 1},
        }
        for case in (*expected, "missing", "multiple", "bool", "reconnect", "unverified", "manual", "not_returned",
                     "other_job", "other_execution", "other_round", "pending", "stopped", "invalid", "mixed",
                     "confirmed_clear", "confirmed_defeat"):
            with (self.subTest(case=case), self.settings(TESTING=False, CLOUD=True, LOCAL=False),
                  patch("portal.jobs.keep_awake"), patch("portal.jobs.reader_available", return_value=True),
                  patch("portal.cloud_vision.Memory"), patch.object(VMOS, "run") as run,
                  patch("portal.screen_log.ScreenLog.flush_selections") as flush):
                runner = Runner(self.tenant, "run")
                runner.job_id, runner.execution, runner.trace_selection = uuid4(), "worker", True
                runner.update, runner.set_device, runner._failure = Mock(), Mock(), Mock()
                runner.reason = ""
                runner.current = dict(count=1, done=0, sent=2, verified=1 if case == "unverified" else 2, victories=0)

                def complete(args, stop):
                    runner.report(round_start=2 if case == "other_round" else 1)
                    if case == "manual":
                        runner.router.counts["agentInputs"] = 1
                    runner.report(returned="other" if case == "not_returned" else "menu", results=1, outcome_unknown=True)
                    if case == "stopped":
                        stop.set()
                    return int(case != "pending")

                def review():
                    log = runner.screen_log
                    log.gap_pair = {"invalid": "PRIVATE", "invalid_block": "blocked"}.get(
                        case, case if case in ("defeat", "blocked", "unpaired") else "clear")
                    log.gap_block = "PRIVATE" if case == "invalid_block" else "masked" if case == "blocked" else None
                    row = log.usage.setdefault("1", {})
                    row.update(clear_gaps=2 if case == "multiple" else 1,
                               neutral_play_gap=True if case == "bool" else int(case != "missing"))
                    if case == "original":
                        log.paired_caption, log.paired_block = "blocked", "hard"
                    elif case == "resource":
                        log.gap_pair, log.gap_block, log.paired_resource = "blocked", "resource_mixed", "aligned"
                    elif case in ("old_row", "stale_pair", "stale_block"):
                        row.update(expected[case])
                    elif case == "reconnect":
                        row["neutral_return_reconnect"] = 1
                    elif case == "other_job":
                        log.job_id = uuid4()
                    elif case == "other_execution":
                        log.execution = "other"
                    elif case == "opposed":
                        row["neutral_caption_defeat"] = 1
                    elif case == "mixed":
                        row.update(neutral_caption_clear=1, neutral_caption_defeat=1)
                    elif case.startswith("confirmed_"):
                        return case.removeprefix("confirmed_")

                run.side_effect, flush.side_effect = complete, review
                runner.live("grass", 1, "off", uuid4().hex)
                row = runner.screen_log.snapshot()["1"]
                keys = ("neutral_pair_", "neutral_block_", "gap_pair_", "gap_block_", "neutral_resource_")
                self.assertEqual({k: v for k, v in row.items() if k.startswith(keys)}, expected.get(case, {}))
                self.assertEqual(runner.current["victories"], 0)
                self.assertEqual(row.get("neutral_clear_shadow"), 1 if case == "confirmed_clear" else None)
                self.assertIs(runner.loss_returned, case == "confirmed_defeat")
                self.assertIs(runner.current.get("outcome_unknown"), None if case == "confirmed_defeat" else True)

    def test_one_round_sp_off_warms_policy_without_a_second_navigation_loop(self):
        self.tenant.signature = memoryview(self.tenant.signature)
        self.assertEqual(self.execute(), 1)
        self.assertEqual(self.warm.call_args_list, [call(self.args.team), call("cpu")])
        self.args.calibrated.prepare.assert_not_called()
        self.assertFalse(self.args.launch)
        self.assertEqual((self.args.runs, self.args.sp), (1, "off"))
        self.stream.assert_awaited_once_with(self.phone, self.args, self.runner.stop)
        self.phone.act.assert_not_called()
        self.phone.observe.assert_not_called()
        self.assertTrue(self.runner.pool_closed)

    def test_cold_start_opens_dp_only_once_and_honors_stop(self):
        self.phone.foreground.return_value = "launcher"
        self.runner.stop.wait = Mock(return_value=True)
        self.assertEqual(self.execute(), 0)
        self.phone.act.assert_called_once_with(dict(op="open_app", package=PACKAGE))
        self.args.calibrated.prepare.assert_not_called()
        self.stream.assert_not_called()

    def test_mismatched_identity_or_stage_stops_before_rental(self):
        for obj, name, value in ((self.tenant, "signature", b"other"),
                                 (self.args, "identity", None),
                                 (self.args, "quest_entry", CATALOGUE["red"]),
                                 (self.args, "quest_entry", replace(CATALOGUE["grass"], row=2))):
            with self.subTest(name=name), patch.object(obj, name, value), self.assertRaises(SetupError):
                self.execute()
        self.worker.assert_not_called()

    def test_insufficient_lease_rejects_before_opening_adb(self):
        self.worker.return_value.expires = time() + 250
        with self.assertRaisesRegex(SetupError, "租期"):
            self.execute()
        self.handset.assert_not_called()

    def test_unknown_stream_outcome_never_restarts_navigation_or_stream(self):
        self.stream.side_effect = Unrecognized("stop")
        with self.assertRaises(Unrecognized):
            self.execute()
        self.args.calibrated.prepare.assert_not_called()
        self.stream.assert_awaited_once()
        self.assertTrue(self.runner.pool_closed)
