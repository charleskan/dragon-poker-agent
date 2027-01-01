from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4, uuid5

from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from drapo.vision_agent import MODEL
from . import jobs
from .models import Job, MCPTestGrant, PoolSlot, ScreenIncident
from .pool_api import new_pool
from .screen_log import ScreenLog
from .tests import FAST, STRONG, fixtures


@override_settings(CLOUD=True, LOCAL=False, PASSWORD_HASHERS=FAST)
class ResultReturn(TransactionTestCase):
    def setUp(self):
        fixtures(self)
        self.owner.set_password(STRONG)
        self.owner.save()
        self.t.device = "vmos-" + "a"*64
        self.t.signature, self.t.provider, self.t.label = b"role", "vmos", "phone"
        key, expires = uuid4(), timezone.now() + timedelta(hours=2)
        lease = dict(assigned=self.t.device, order="dp"+key.hex, template="base", batch="test", submitted=True,
                     expires=expires.isoformat(), days=1, price=100, sku=13, clone_sent=True, restored=True,
                     transfer_sent=True, transfer_confirmed=True, verified=True)
        self.t.handover = dict(pool=dict(new_pool(self.owner), saved=True, bound=True), vmos=lease)
        self.t.save()
        self.source = Job.objects.create(tenant=self.t, actor=self.owner, action="run", active=False, execution="worker",
            result="incomplete", detail=dict(id="grass", count=1, sent=3, verified=3, done=0, victories=0, phase="off",
                worker_version="b"*64, workerControl="vmos_session_v1", routes={}, usage={"1": dict(battle_ms=100, outcome=2)},
                plays=[dict(round=1, seq=i, outcome="seen_on_field") for i in (1, 2, 3)]))
        stop = dict(model=MODEL, called=True, action="stop", outcome="stopped", reason="no_action")
        self.review = ScreenIncident.objects.create(job=self.source, phase="results", attempts=2, decisions=[stop, stop])
        ScreenIncident.objects.create(job=self.source, phase="battle", decisions=[
            dict(model="local", called=False, action="stop", outcome="failed", reason="menu_unverified")])
        self.slot = PoolSlot.objects.create(pk=key, tenant=self.t, sponsor=self.owner, device=self.t.device, state="idle",
                                            expires=expires, receipt=lease, days=1, price=100, sku=13, template="base")
        self.source.save(update_fields=["updated"])
        self.grant = MCPTestGrant.objects.create(user=self.owner, tenant=self.t, digest="a"*64, sync_role=True,
            stage_ids=["grass"], rounds=1, auth_hash=self.owner.get_session_auth_hash(), pool_grant=self.t.pool["grant"],
            job_ids=[str(self.source.pk)], expires=expires)
        self.nonce = uuid5(self.source.pk, "return-results")
        self.enterContext(patch("portal.dispatch.check_heartbeat"))
        self.wake = self.enterContext(patch("portal.dispatch.wake"))

    def launch(self, **kwargs):
        return jobs.start_test_operation(self.grant, "sync", self.nonce, result_from=self.source.pk, **kwargs)

    def test_result_dispatch_never_substitutes_a_slot_or_changes_the_game(self):
        from django.db import transaction
        from . import dispatch

        job = self.launch()
        self.grant.job_ids.append(str(job.pk))
        self.grant.save()
        for obj, changes in (
            (job, dict(options={k: v for k, v in job.options.items() if k != "resultFrom"})),
            (job, dict(options={k: v for k, v in job.options.items() if k != "resources"})),
            (job, dict(detail=dict(job.detail, resultFrom=str(uuid4())))),
            (job, dict(options=dict(job.options, sameSlot=str(uuid4())))),
            (job, dict(options=dict(job.options, resultBinding="0"*64))),
            (job, dict(options=dict(job.options, resultClaimed=True))),
            (job, dict(options=dict(job.options, vmosDownload=True))),
            (job, dict(options=dict(job.options, vmosTransfer=True))),
            (job, dict(options=dict(job.options, rentVmos=True))),
            (job, dict(options=dict(job.options, restart=True))),
            (job, dict(options=dict(job.options, afterLink=True))),
            (job, dict(options=dict(job.options, upgrade=True))),
            (self.slot, dict(updated=self.source.updated + timedelta(seconds=1))),
            (self.slot, dict(receipt=dict(self.slot.receipt, verified=False))),
            (self.slot, dict(tenant=None)),
            (self.grant, dict(job_ids=[*self.grant.job_ids, str(uuid4())])),
            (self.grant, dict(sync_role=False)),
            (self.source, dict(result="success")),
        ):
            with (self.subTest(fields=changes.keys()), transaction.atomic(),
                  patch("portal.pool._idle_slot") as idle, patch("portal.pool._prepare_restore") as restore):
                type(obj).objects.filter(pk=obj.pk).update(**changes)
                self.assertEqual(dispatch._claim("worker", 1, offer={"available": True}), [])
                idle.assert_not_called()
                restore.assert_not_called()
                self.assertFalse(Job.objects.get(pk=job.pk).active)
                transaction.set_rollback(True)
        from .models import MasterImage
        MasterImage.objects.update_or_create(pk=1, defaults={"update_required": True})
        with transaction.atomic():
            self.assertEqual(dispatch._claim("worker", 1), [])
        self.assertFalse(Job.objects.get(pk=job.pk).active)

    def return_session(self, foreground):
        import time
        from contextlib import nullcontext
        from threading import Event
        from unittest.mock import Mock
        from django.db import transaction
        from drapo.device import PACKAGE
        from drapo.registration import Unrecognized
        from . import dispatch
        from .vmos_runtime import Rental, VMOS

        job = self.launch()
        self.grant.job_ids.append(str(job.pk))
        self.grant.save()
        self.enterContext(self.settings(SECRET_KEY="independent-worker-key" * 3))
        with transaction.atomic():
            claimed, = dispatch._claim("worker", 1)
        self.assertEqual(job.pk, claimed.pk)
        self.assertTrue(dispatch._timed_run(claimed.options))
        self.assertFalse(any(claimed.options[k] for k in ("vmosTransfer", "vmosDownload", "rentVmos")))
        runner = SimpleNamespace(stop=Event(), action="sync", tenant=claimed.tenant, memory=Mock(), set_device=Mock(),
                                 update=Mock(), allow_codex=False, allow_resource=False, allow_restart=False,
                                 screen_log=SimpleNamespace(job_id=job.pk, execution=claimed.execution))
        with patch("portal.dispatch.Thread"), patch("portal.jobs.Runner", return_value=runner), patch("portal.cloud_vision.prepare"):
            launched, _ = dispatch._launch(claimed, worker_until=time.monotonic()+300)
        self.assertIs(launched, runner)
        self.assertEqual(runner.result_from, str(self.source.pk))
        identity = SimpleNamespace(raw=bytes(self.t.signature))
        args = SimpleNamespace(identity=identity, inspect_account=SimpleNamespace(identity=identity), screen_log=runner.screen_log,
                               visual_route=SimpleNamespace(identity=identity, memory=runner.memory))
        client = SimpleNamespace(key=self.t.device, imports={}, resolve=Mock(return_value={"status": 1}), expires=time.time()+3600)
        phone = SimpleNamespace(foreground=Mock(return_value=foreground), act=Mock())
        vm = VMOS(claimed.tenant, runner)

        def returned(device, rental, context, stop):
            self.assertIs(device.screen_log, runner.screen_log)
            self.assertTrue(runner.return_allowed(60))
            self.assertTrue(runner.claim_return())
            self.assertFalse(runner.claim_return())
            self.assertTrue(runner.return_allowed(20))
            self.assertFalse(Rental(claimed.tenant, runner, client).return_allowed())
            runner.return_state = "returned"
            return 1

        with (patch("portal.vmos_runtime.Client.worker", return_value=client),
              patch("portal.vmos_runtime.handset", return_value=nullcontext(phone)),
              patch("portal.vmos_route.V08Identity", SimpleNamespace), patch("portal.vmos_visit.VmosVisit", SimpleNamespace),
              patch("scripts.vmos_android.V08", SimpleNamespace), patch.object(vm, "prepare_image") as upgrade,
              patch("portal.vmos_runtime.run_live") as live, patch("portal.result_return.return_results", side_effect=returned) as back):
            if foreground == PACKAGE:
                self.assertEqual(vm.run(args, runner.stop), 1)
                back.assert_called_once()
            else:
                with self.assertRaises(Unrecognized):
                    vm.run(args, runner.stop)
                back.assert_not_called()
                phone.act.assert_not_called()
            live.assert_not_called()
            upgrade.assert_not_called()
        self.assertTrue(runner.pool_closed)
        return claimed, runner

    def test_no_return_or_app_start_from_launcher(self):
        claimed, runner = self.return_session("launcher")
        self.assertNotIn("resultClaimed", Job.objects.get(pk=claimed.pk).options)

    def test_return_uses_existing_foreground_and_one_db_claim(self):
        from drapo.device import PACKAGE

        claimed, runner = self.return_session(PACKAGE)
        self.assertIs(Job.objects.get(pk=claimed.pk).options["resultClaimed"], True)
        detail = dict(phase="off", result="success", done=0)
        with patch("portal.game_memory.finish_memory") as memory:
            jobs.persist_pool(claimed, runner, "end", detail, {"state": "leased"}, {})
            memory.assert_not_called()
        claimed.refresh_from_db()
        self.slot.refresh_from_db()
        self.assertEqual(claimed.detail["returnClaim"], "claimed")
        self.assertEqual((claimed.active, claimed.result, claimed.detail["returnState"]), (False, "success", "returned"))
        self.assertEqual((self.slot.state, self.slot.tenant_id, self.slot.job_id), ("idle", self.t.pk, None))

    def test_original_slot_and_unique_request_keep_the_run_unchanged(self):
        job = self.launch()
        self.grant.job_ids.append(str(job.pk))
        self.assertEqual(self.launch(), job)
        self.assertEqual((job.action, job.options["sameSlot"]), ("sync", str(self.slot.pk)))
        self.assertTrue(jobs.matches_result_request(job, self.source.pk))
        self.assertFalse(any(job.options[k] for k in ("vmosTransfer", "vmosDownload", "rentVmos")))
        with self.assertRaises(jobs.Problem):
            jobs.start_test_operation(self.grant, "sync", self.nonce)
        self.wake.assert_called_once()
        initial = self.source.detail.copy()
        job.options["resultClaimed"] = True
        job.execution = "return"
        job.save()
        runner = SimpleNamespace(result_from=str(self.source.pk), return_state="returned")
        detail = dict(phase="off", result="success", done=0, usage={"0": dict(micro_usd=51)})
        with patch("portal.pool.finish", return_value=False), patch.object(jobs, "checked_preferences") as prefs:
            jobs.persist_pool(job, runner, "end", detail, {}, {})
            prefs.assert_not_called()
        job.refresh_from_db()
        self.source.refresh_from_db()
        self.assertEqual(self.source.detail, initial)
        self.assertTrue(jobs.matches_result_request(job, self.source.pk))
        self.assertEqual((job.detail["returnState"], job.detail["usage"], job.detail["done"]),
                         ("returned", detail["usage"], 0))
        self.assertEqual(self.launch(), job)

    def test_no_return_success_without_a_matching_claim(self):
        job = self.launch()
        job.execution = "return"
        job.save()
        runner = SimpleNamespace(result_from=str(self.source.pk), return_state="returned")
        detail = dict(phase="off", result="success", done=0)
        with patch("portal.pool.finish", return_value=False):
            jobs.persist_pool(job, runner, "end", detail, {}, {})
        job.refresh_from_db()
        self.assertEqual((job.result, job.detail["returnState"]), ("incomplete", "unverified"))
        self.assertNotIn("returnClaim", job.detail)

    def test_already_on_menu_requires_no_claim(self):
        job = self.launch()
        job.execution = "return"
        job.save()
        runner = SimpleNamespace(result_from=str(self.source.pk), return_state="already_menu", result_claimed=False)
        detail = dict(phase="off", result="success", done=0)
        with patch("portal.pool.finish", return_value=False):
            jobs.persist_pool(job, runner, "end", detail, {}, {})
        job.refresh_from_db()
        self.assertEqual((job.result, job.detail["returnState"]), ("success", "already_menu"))
        self.assertEqual(jobs.return_receipt(job)["returnClaim"], "unclaimed")
        self.grant.job_ids.append(str(job.pk))
        self.assertFalse(jobs.valid_result_chain(self.t, self.grant, self.source.pk, job.pk))
        job.detail.pop("returnClaim")
        self.assertNotIn("returnClaim", jobs.return_receipt(job))

    def test_no_fallback_for_mixed_options_changed_source_or_invalid_review(self):
        with self.assertRaises(jobs.Problem):
            jobs.start_test_operation(self.grant, "sync", uuid4(), result_from=self.source.pk)
        for change in (dict(home_only=True), dict(previous=self.source.pk), dict(resume_login=True)):
            with self.assertRaises(jobs.Problem):
                self.launch(**change)
        for change in (dict(verified=2), dict(plays_truncated=True), dict(routes=dict(agentInputs=1)),
                       dict(workerControl=None), dict(operatorReceipt={}), dict(outcome_unknown=True)):
            with patch.dict(self.source.detail, change):
                self.assertFalse(jobs.valid_result_source(self.source, self.grant))
        original = self.review.decisions
        self.review.decisions = [original[0], dict(original[1], action="tap", outcome="acknowledged")]
        self.review.save()
        with self.assertRaises(jobs.Problem):
            self.launch()
        self.review.decisions = original
        self.review.save()
        self.slot.save()
        with self.assertRaises(jobs.Problem):
            self.launch()
        self.assertEqual(self.t.jobs.count(), 1)
        self.wake.assert_not_called()

    def failed_return(self):
        job = self.launch()
        self.grant.job_ids.append(str(job.pk))
        self.grant.save()
        self.slot.save()
        job.options = {}
        job.execution = "worker"
        job.active = False
        job.result = "incomplete"
        job.detail.update(phase="off", result="incomplete", returnState="unsafe", victories=0,
                          message=jobs.RETURN_FAILURE, worker_version=jobs.LEGACY_RETURN_VERSION,
                          routes=dict(local=0, recovery=0),
                          usage=ScreenLog(job.pk, job.execution).snapshot())
        job.save()
        ScreenIncident.objects.create(job=job, phase="unknown", decisions=[
            dict(model="local", called=False, action="stop", outcome="failed", reason="menu_unverified")])
        return job

    def test_legacy_failure_requires_complete_pre_input_evidence(self):
        job = self.failed_return()
        self.assertEqual(jobs.return_receipt(job), dict(resultFrom=str(self.source.pk), returnClaim="unclaimed"))
        self.assertNotIn("returnClaim", job.detail)
        for change in (dict(worker_version="c"*64), dict(returnState="ack"), dict(returnClaim="unclaimed"),
                       dict(usage={}), dict(usage={"0": {}}), dict(routes={}), dict(reuse_truncated=True),
                       dict(routes=dict(local=0, recovery=0, vision=1)), dict(phase="paused"), dict(sent=1),
                       dict(usage={"0": dict(job.detail["usage"]["0"], calls=1)}), dict(resultClaimed=False)):
            with self.subTest(change=change), patch.dict(job.detail, change):
                self.assertNotEqual(jobs.return_receipt(job).get("returnClaim"), "unclaimed")
        ScreenIncident.objects.create(job=job, phase="unknown")
        self.assertNotIn("returnClaim", jobs.return_receipt(job))

    def test_only_new_version_may_continue_an_adjacent_unclaimed_return(self):
        job = self.failed_return()
        key = uuid5(job.pk, "return-results")

        def resume():
            return jobs.start_test_operation(self.grant, "sync", key, result_from=self.source.pk, return_after=job.pk)

        with patch("portal.worker_version.worker_version", return_value=jobs.LEGACY_RETURN_VERSION):
            with self.assertRaises(jobs.Problem):
                resume()
        with self.assertRaises(jobs.Problem):
            self.launch(return_after=job.pk)
        next_job = resume()
        self.grant.job_ids.append(str(next_job.pk))
        self.grant.save()
        self.assertTrue(jobs.result_history(self.grant, next_job))
        self.assertEqual(jobs.return_receipt(next_job), dict(resultFrom=str(self.source.pk), returnAfter=str(job.pk)))
        self.assertEqual(resume(), next_job)
        self.assertEqual(self.launch(), job)
        self.assertEqual(self.t.jobs.count(), 3)
        job.detail.update(returnClaim="claimed")
        job.save()
        self.assertFalse(jobs.result_history(self.grant, next_job))

    def test_new_receipt_requires_locked_claim_agreement(self):
        job = self.launch()
        job.execution = "worker"
        job.save()
        state = sorted(jobs.RETURN_PRE_STATES)[0]
        runner = SimpleNamespace(result_from=str(self.source.pk), return_state=state, result_claimed=False)
        detail = dict(phase="off", result="incomplete", done=0, message=jobs.RETURN_FAILURE, worker_version="d"*64,
                      routes=dict(local=0, recovery=0),
                      usage=ScreenLog(job.pk, job.execution).snapshot())
        ScreenIncident.objects.create(job=job, phase="unknown", decisions=[
            dict(model="local", called=False, action="stop", outcome="failed", reason="menu_unverified")])
        with patch("portal.pool.finish", return_value=False):
            jobs.persist_pool(job, runner, "end", detail, {}, {})
        job.refresh_from_db()
        self.assertEqual(jobs.return_receipt(job)["returnClaim"], "unclaimed")
        job.detail["returnState"] = "ack"
        self.assertNotIn("returnClaim", jobs.return_receipt(job))

    def test_billed_model_before_claim_preserves_cost_and_can_be_rechecked(self):
        job = self.failed_return()
        job.detail.update(worker_version="d"*64, returnState="locked_target", returnClaim="unclaimed")
        job.detail["routes"]["vision"] = 1
        job.detail["usage"]["0"].update(calls=1, navigation=1, micro_usd=51)
        job.save()
        ScreenIncident.objects.create(job=job, phase="results", attempts=1, decisions=[
            dict(model=MODEL, called=True, action="tap", outcome="proposed")])
        for state in ("pre_model", "locked_target"):
            with patch.dict(job.detail, returnState=state):
                self.assertEqual(jobs.return_receipt(job)["returnClaim"], "unclaimed")
        for change in (dict(returnClaim="claimed"), dict(returnClaim=None), dict(returnState="claim"),
                       dict(returnState="ack"), dict(returnState="post_target"), dict(phase="paused"),
                       dict(routes=dict(job.detail["routes"], agentInputs=1))):
            with self.subTest(change=change), patch.dict(job.detail, change):
                self.assertNotEqual(jobs.return_receipt(job).get("returnClaim"), "unclaimed")
        key = uuid5(job.pk, "return-results")
        with patch("portal.worker_version.worker_version", return_value=job.detail["worker_version"]):
            with self.assertRaises(jobs.Problem):
                jobs.start_test_operation(self.grant, "sync", key, result_from=self.source.pk, return_after=job.pk)
        child = jobs.start_test_operation(self.grant, "sync", key, result_from=self.source.pk, return_after=job.pk)
        self.assertEqual(child.detail["returnAfter"], str(job.pk))
        self.assertNotIn("usage", child.detail)
        job.refresh_from_db()
        self.assertEqual(job.detail["usage"]["0"]["micro_usd"], 51)
