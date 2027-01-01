from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from django.db import transaction
from django.test import TransactionTestCase, override_settings

from . import dispatch, jobs, test_mcp_runs
from .http import Problem
from .models import Job
from .screen_log import ScreenLog
from .tests import FAST, send


def _detail():
    return dict(id="grass", count=1, done=1, sent=1, verified=1, phase="off", outcome_unknown=True, victories=0,
                tierRevisitCheck=True,
                workerControl="vmos_session_v1", worker_version="b"*64,
                plays=[dict(round=1, seq=1, outcome="seen_on_field", hand=["A", "2", "3", "4"], field=[],
                            enabled=[1, 2, 3, 4], slot=1, rank="A", strategy="policy", reason="rank")],
                usage={"1": dict(tier_counter_readable=1, tier_return_matched=1)})


@override_settings(CLOUD=True, LOCAL=False, ORIGIN=test_mcp_runs.ORIGIN, ORIGIN_HOST="testserver", PASSWORD_HASHERS=FAST)
class TierRevisitProjection(TransactionTestCase):
    setUp = test_mcp_runs.TestRunTransport.setUp
    rpc = test_mcp_runs.TestRunTransport.rpc
    call = test_mcp_runs.TestRunTransport.call
    paused_navigation = test_mcp_runs.TestRunTransport.paused_navigation

    def test_opt_in_is_pinned_and_revalidated_before_each_step(self):
        test_mcp_runs.TestRunTransport.verified_test_phone(self)
        nonce = uuid4()
        for conflict in (dict(previous=uuid4()), dict(video_probe=True), dict(seek_shortage=True), dict(live_video=True)):
            with self.assertRaises(Problem):
                jobs.start_test_run(self.owner, self.t.pk, "grass", 1, nonce, self.grant, tier_revisit=True, **conflict)
        task = jobs.start_test_run(self.owner, self.t.pk, "grass", 1, nonce, self.grant, tier_revisit=True)
        self.grant.job_ids.append(str(task.pk))
        self.grant.save()
        with self.assertRaises(Problem):
            jobs.start_test_run(self.owner, self.t.pk, "grass", 1, nonce, self.grant)
        with transaction.atomic(), patch("portal.cloud_vision.prepare"), patch("portal.pool._can_transfer", return_value=True):
            dispatch.lock()
            job, = dispatch._claim("worker", 1)
        self.assertEqual((job.pk, job.options["slot"]), (task.pk, task.options["sameSlot"]))
        until = monotonic()+600
        with patch("portal.dispatch.Thread"):
            runner, _ = dispatch._launch(job, worker_until=until)
        self.assertEqual(runner.worker_until, until)
        runner.updates = Mock()
        runner.updates.get.return_value = ("end", {}, {}, {})
        with patch("portal.jobs.Thread"), patch("portal.jobs.persist"), patch("django.db.connections.close_all"):
            jobs.execute(job, runner, job.detail)
        self.assertIs(runner.tier_revisit_enabled, True)
        self.assertIs(runner.tier_revisit_allowed(20), True)
        self.assertIs(runner.tier_revisit_allowed(7200), False)
        for row, change in ((job, dict(detail=dict(job.detail, retryOf=str(uuid4())))),
                            (job, dict(detail=dict(job.detail, liveVideo=True))),
                            (job, dict(detail=dict(job.detail, tierRevisitCheck=False))),
                            (job, dict(options=dict(job.options, sameSlot=str(uuid4())))),
                            (self.t, dict(signature=b"changed")), (self.grant, dict(job_ids=[]))):
            with transaction.atomic():
                type(row).objects.filter(pk=row.pk).update(**change)
                self.assertIs(runner.tier_revisit_allowed(0), False)
                transaction.set_rollback(True)
        self.assertIs(runner.tier_revisit_allowed(0), True)

    def test_advanced_needs_both_identities_a_closed_worker_and_an_unopposed_review(self):
        for case in ("ok", "switch", "other_role", "other_visit", "no_flush", "pending", "opposed", "judged",
                     "unverified", "veto", "stop", "no_control", "unclosed", "wrong_steps", "other_job", "disabled",
                     "no_opt_in"):
            runner = jobs.Runner(self.t, "run")
            runner.current = data = _detail()
            runner.job_id, runner.execution = uuid4(), "worker"
            runner.tier_preflight = case != "disabled"
            runner.tier_revisit_enabled = case != "no_opt_in"
            runner.pool_closed = case != "unclosed"
            runner.neutral_returned = True
            runner.neutral_conflict = runner.loss_returned = False
            runner._worker_session = runner.job_id, runner.execution, "order", "device"
            runner._tier_revisit_verified = None if case == "other_visit" else runner._worker_session
            steps = 3 if case in ("switch", "wrong_steps") else 2
            runner.tier_revisit = dict(status="advanced", steps=steps)
            runner.screen_log = log = ScreenLog(runner.job_id, runner.execution)
            log.trace_selection = True
            log.start_round(1)
            log.remember(object())
            log._neutral_caption = ("no_play", None, False)
            if case != "no_flush":
                log.flush_selections()
            log.tier_veto = case == "veto"
            log._return_pending = case == "pending"
            if case == "opposed":
                log._opposed.add("clear")
            if case == "judged":
                log.pair_decision = "clear"
            if case == "stop":
                runner.stop.set()
            if case == "unverified":
                data["plays"][0]["outcome"] = "unknown"
            if case == "no_control":
                data.pop("workerControl")
            job = Job(pk=runner.job_id, action="run", execution=runner.execution, active=False, result="success",
                      options=dict(testRun=True, tierRevisitCheck=True, pool="pool", sameSlot="slot"), detail=data)
            entry = "matched_switch" if case == "switch" else "matched"
            with (self.subTest(case=case), patch("portal.tier_rule.read_selected_counter", return_value="readable"),
                  patch("portal.tier_prefix.match_return", return_value=entry)):
                runner._tier_precheck(log, (None, (100, 320), None, log._latest),
                                      SimpleNamespace(owns=Mock(return_value=case != "other_role")))
                if case == "other_job":
                    runner.execution = "other"
                data["usage"] = log.usage
                report = jobs.tier_revisit_report(job, runner)
                if case in ("other_job", "disabled", "no_opt_in"):
                    self.assertIsNone(report)
                else:
                    status = "advanced" if case in ("ok", "switch") else "uncertain"
                    expected = dict(status=status, steps=steps)
                    if status == "uncertain":
                        expected["stage"] = "finish"
                    self.assertEqual(report, expected)
                self.assertIs(data["outcome_unknown"], True)
                self.assertEqual(data["victories"], 0)
                self.assertNotIn("outcome_source", data)

    def test_projection_is_scoped_and_preserves_the_unknown_result_and_ack_count(self):
        self.t.provider = "vmos"
        self.t.save()
        detail = dict(_detail(), tierRevisit=dict(status="advanced", steps=2))
        job = Job.objects.create(tenant=self.t, actor=self.owner, action="run", active=False,
                                 result="success", detail=detail)
        self.grant.job_ids = [str(job.pk)]
        self.grant.save()
        args = dict(job_id=str(job.pk), inspect_frames=True)
        for metadata in (True, False):
            log = self.call("get_job_log", **args, metadata_only=metadata)
            self.assertEqual((log["tier_revisit"], log["tier_revisit_steps"]), ("advanced", 2))
            self.assertEqual((log["outcome_unknown"], log["victories"]), (True, 0))
            self.assertEqual(log["usage"]["1"], detail["usage"]["1"])
            self.assertNotIn("outcome_source", log)
        self.assertNotIn("tier_revisit", self.call("get_job_log", job_id=str(job.pk)))
        read = send(self.admin, "/api/mcp/token", {"action": "issue"}).json()["token"]
        self.assertNotIn("tier_revisit", self.rpc("/mcp", read, "get_job_log", **args).text)
        for change in (dict(tierRevisitCheck=False), dict(workerControl=None), dict(plays_truncated=True), dict(outcome_unknown=False),
                       dict(worker_version="mixed"), dict(operatorReceipt={}), dict(id="evt-" + "a"*24),
                       dict(usage={"1": dict(detail["usage"]["1"], neutral_caption_defeat=1)}),
                       dict(usage={"1": dict(detail["usage"]["1"], gap_pair_conflict=1)}),
                       *(dict(tierRevisit=value) for value in (dict(status="private", steps=0),
                           dict(status="advanced", steps=3), dict(status="skipped", steps=False),
                           dict(status="uncertain", steps=4), dict(status="unchanged", steps=2, raw="private")))):
            Job.objects.filter(pk=job.pk).update(detail=detail | change)
            log = self.call("get_job_log", **args)
            self.assertTrue({"tier_revisit", "tier_revisit_steps"}.isdisjoint(log), change)
        for name, n in (("unchanged", 2), ("conflict", 3), ("unreadable", 0), ("skipped", 0), ("uncertain", 1)):
            data = dict(detail, tierRevisit=dict(status=name, steps=n))
            if name == "uncertain":
                data.pop("workerControl")
                job.result = "incomplete"
            Job.objects.filter(pk=job.pk).update(detail=data, result=job.result)
            log = self.call("get_job_log", **args)
            self.assertEqual((log["tier_revisit"], log["tier_revisit_steps"]), (name, n))
        for stage in ("match", "private", None, True):
            Job.objects.filter(pk=job.pk).update(detail=dict(detail, tierRevisit=dict(status="uncertain", steps=1, stage=stage)))
            log = self.call("get_job_log", **args)
            self.assertEqual(log.get("tier_revisit_stage"), "match" if stage == "match" else None)

    def test_checkpoint_cannot_inject_a_revisit(self):
        job = Job.objects.create(tenant=self.t, actor=self.owner, action="run", execution="worker", active=True,
                                 result="running", options={"testRun": True}, detail=dict(started="now", count=1))
        jobs.persist_pool(job, None, "progress", dict(tierRevisit=dict(status="advanced", steps=2),
                          tier_revisit="advanced", tier_revisit_steps=2), {}, None)
        job.refresh_from_db()
        self.assertTrue({"tierRevisit", "tier_revisit", "tier_revisit_steps"}.isdisjoint(job.detail))
