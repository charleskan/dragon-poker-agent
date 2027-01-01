import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import call, patch
from uuid import uuid4, uuid5

from scripts import dorapo_harness as harness


class TestRefillSummary(TestCase):
    def test_pre_departure_does_not_make_a_missing_debit_compatible(self):
        source, child = str(uuid4()), str(uuid4())
        stage = dict(id="level", level="甲", stp=138)
        scope = dict(sync_role=True, stages=[stage])
        run = dict(action="run", count=1, id="level", active=False)
        recent = [dict(run, job_id=child, result="success", done=1), dict(run, job_id=source, result="incomplete")]
        full = dict(stp=865, maximum=832, stones=220)
        state = dict(job_id=child, named_shortage=source, refill_done_from=source, nonce="retry", attaching=True,
                     header_band="departure", stage="level", level="甲", cost=138, device="original",
                     sent=["shortage", "free"], before=dict(full, stp=33), pre_departure=full, after=full,
                     entry="returned", charge="no_debit_observed")
        with TemporaryDirectory() as root, patch.object(harness, "token_path", Path(root) / "token"):
            path = Path(root) / f"stp-{source}.json"
            for changes, expected in (({}, "no_debit_observed"), (dict(charge="compatible"), "unknown"),
                                      (dict(after=dict(full, stp=729), charge="compatible"), "compatible"),
                                      (dict(entry="unknown"), "unknown")):
                path.write_text(json.dumps(dict(state, **changes)))
                item, = harness.recent_refills(scope, recent)
                self.assertTrue(item["refill_observed"])
                self.assertEqual((item["stp_pre_departure"], item["charge"]), (865, expected))
            prior = str(uuid4())
            recent.insert(1, dict(run, job_id=prior, result="incomplete"))
            path.write_text(json.dumps(dict(state, handoffs={prior: dict(job_id=child, after=full)},
                                            after=dict(full, stp=728), charge="compatible")))
            resumed, = harness.recent_refills(scope, recent)
            self.assertEqual((resumed["stp_after"], resumed["charge"]), (728, "compatible"))
            path.write_text(json.dumps(dict(state, refill_done_from=child)))
            self.assertEqual(harness.recent_refills(scope, recent), [])


class TestTrial(TestCase):
    def test_comparison_reads_the_requested_closed_jobs_in_order_and_reviews_outcomes(self):
        ids = [uuid4() for _ in range(3)]
        rows = [dict(job_id=str(key), active=False) for key in ids]
        report = {"scope": "diagnostic_only"}
        with patch.object(harness, "request", side_effect=rows) as read, \
                patch("scripts.dorapo_reuse.compare_trials", return_value=report) as compare:
            self.assertEqual(harness.dorapo_compare_trials(ids[0], ids[1], ids[0]), {"error": "duplicate_job"})
            read.assert_not_called()
            self.assertEqual(harness.dorapo_compare_trials(*ids), report)
            self.assertEqual(read.call_args_list, [call("get_job_log", job_id=str(key), inspect_frames=True,
                                                       metadata_only=True) for key in ids])
            compare.assert_called_once_with(*rows, outcome_review=harness._outcome_review)
        for row in (rows[1], dict(rows[0], active=True), dict(error="unavailable")):
            with patch.object(harness, "request", return_value=row) as read:
                self.assertEqual(harness.dorapo_compare_trials(*ids)["error"], "job_unavailable_or_active")
                read.assert_called_once()

    def test_worker_control_is_only_explicit_per_run_provenance(self):
        ids = [uuid4() for _ in range(3)]
        rows = [dict(job_id=str(key), active=False) for key in ids]
        rows[0]["worker_control"] = "vmos_session_v2"
        rows[1].update(worker_control="vmos_session_v1", recovery_inputs=0)
        diagnostic = dict(scope="diagnostic_only", assisted=[None]*3)
        with patch.object(harness, "request", side_effect=rows), \
                patch("scripts.dorapo_reuse.compare_trials", return_value=diagnostic):
            report = harness.dorapo_compare_trials(*ids)
        self.assertEqual(report, dict(scope="diagnostic_only", assisted=[None]*3,
                                      provenance=[{}, dict(worker_control="vmos_session_v1", recovery_inputs=0), {}]))

    def test_comparison_distinguishes_recovery_inputs_from_verified_retry_parent(self):
        ids = [uuid4() for _ in range(3)]
        rows = [dict(job_id=str(key), active=False) for key in ids]
        rows[0].update(recovery_inputs=False, retry_of="private")
        rows[1].update(recovery_inputs=0, retry_of=str(ids[0]))
        rows[2].update(recovery_inputs=2, retry_of=str(ids[1]), retry_unverified=True)
        with patch.object(harness, "request", side_effect=rows):
            report = harness.dorapo_compare_trials(*ids)
        self.assertEqual(report["provenance"], [{}, dict(recovery_inputs=0, retry_of=str(ids[0])),
                                                 dict(recovery_inputs=2, retry_unverified=True)])
        self.assertNotIn("private", str(report))

    def test_trial_requires_the_requested_job_and_typed_memory_and_scan_evidence(self):
        from drapo import jev, vision_agent

        key = uuid4()
        family = "f"*64
        memory = dict(available="a"*64, loaded="b"*64, jev=jev.MODEL, vision=vision_agent.MODEL,
                      game_version="12345", hints=True)
        data = dict(job_id=str(key), action="run", count=1, active=False, result="success",
                    worker_version="c"*64, memory_start=memory)
        with patch.object(harness, "request", return_value=data) as call_api:
            self.assertEqual(harness.dorapo_trial(key)["memory_start"], memory)
            call_api.assert_called_once_with("get_job_log", job_id=str(key), metadata_only=True)
            self.assertNotIn("memory_start", harness.dorapo_trial(uuid4()))
            for patch_data in (dict(count=True), dict(worker_version="mixed"),
                               dict(memory_start=dict(memory, hints=1)), dict(memory_start=dict(memory, extra="private")),
                               dict(memory_start=dict(memory, available="private"))):
                call_api.return_value = dict(data, **patch_data)
                self.assertNotIn("memory_start", harness.dorapo_trial(key))
            row = dict(ordinal=1, source="model", access="open", stage="scan-"+"a"*24, family=family)
            scan = dict(complete=True, home=True, error=False, rows=[row], filtered=False)
            call_api.return_value = dict(data, action="events", scan_observations=scan, scanPartial=False,
                                         memory_start=dict(memory, seen=[family], listed=[], scan_cache="a"*64))
            self.assertEqual(harness.dorapo_trial(key)["scan_observations"], scan)
            for invalid in (dict(row, source="private"), dict(row, ordinal=True), dict(row, ordinal=2),
                            dict(row, family="name"), dict(row, stage="private"), dict(row, access=1)):
                scan["rows"] = [invalid]
                self.assertNotIn("scan_observations", harness.dorapo_trial(key))
            scan["rows"] = [row, row]
            self.assertNotIn("memory_start", harness.dorapo_trial(key))
            scan["rows"] = [dict(row, ordinal=i+1, family=f"{i:064x}", stage=f"scan-{i:024x}") for i in range(9)]
            families = [r["family"] for r in scan["rows"]]
            call_api.return_value["memory_start"].update(seen=families, listed=families)
            first, last = harness.dorapo_trial(key), harness.dorapo_trial(key, 1)
            self.assertEqual((first["total"], first["has_more"], last["has_more"]), (9, True, False))
            self.assertEqual(first["digest"], last["digest"])
            self.assertEqual(first["memory_start"]["seen"], families[:8])
            self.assertNotIn("specific", first["memory_start"])
            self.assertNotIn("cached", first["memory_start"])
            self.assertEqual(last["memory_start"]["listed"], families[8:])
            self.assertEqual(last["scan_observations"]["rows"][0]["ordinal"], 9)
            scan["rows"][0]["access"] = "locked"
            self.assertNotEqual(harness.dorapo_trial(key, 1)["digest"], last["digest"])
            for page in (-1, True, 2):
                self.assertEqual(harness.dorapo_trial(key, page), {"error": "invalid_page"})

    def test_trial_filters_all_pre_scan_groups_by_grant_and_page(self):
        from drapo import jev, vision_agent
        from drapo.trial import trial_evidence

        key = uuid4()
        rows = [dict(source="model", access="unknown", family=f"{i:064x}", stage=f"scan-{i:024x}")
                for i in range(12)]
        families = [r["family"] for r in rows]
        groups = ("seen", "listed", "specific", "cached")
        memory = dict(available="a"*64, loaded="b"*64, jev=jev.MODEL, vision=vision_agent.MODEL,
                      game_version="12345", hints=True, scan_cache="d"*64, **dict.fromkeys(groups, families))
        data = dict(job_id=str(key), action="events", active=False, result="success", scanPartial=False,
                    worker_version="c"*64, memory_start=memory,
                    scan_observations=dict(complete=True, home=True, error=False, rows=rows))
        allowed = {r["stage"]: r["family"] for r in rows[1:]}
        report = trial_evidence("events", data, allowed=allowed, settled=True)
        self.assertTrue(report["scan_observations"]["filtered"])
        self.assertFalse(report["scan_observations"]["complete"])
        for group in groups:
            self.assertEqual(report["memory_start"][group], families[1:])
        with patch.object(harness, "request", return_value={**data, **report}):
            pages = [harness.dorapo_trial(key, i) for i in range(3)]
            self.assertEqual(len({page["digest"] for page in pages}), 1)
            self.assertEqual([page["has_more"] for page in pages], [True, True, False])
            for i, page in enumerate(pages):
                self.assertLessEqual(len(json.dumps(page).encode()), 4096)
                for group in groups:
                    self.assertEqual(page["memory_start"][group], families[1+5*i:6+5*i])
            self.assertEqual(harness.dorapo_trial(key, 3), {"error": "invalid_page"})
        for group in ("specific", "cached"):
            partial = memory.copy()
            del partial[group]
            for bad in (partial, {**memory, group: None}, {**memory, group: ["private"]},
                        {**memory, group: [families[0]] * 2}):
                self.assertEqual(trial_evidence("events", dict(data, memory_start=bad), allowed=allowed), {})


class TestSeekShortage(IsolatedAsyncioTestCase):
    async def test_seeking_requires_explicit_recovery_and_preserves_old_nonce_bindings(self):
        plain, seek = uuid4(), uuid4()
        options = dict(rounds=1, auto_recover=True, seek_shortage=True)
        with (TemporaryDirectory() as folder, patch.object(harness, "token_path", Path(folder) / "test.token"),
              patch.object(harness, "_request", return_value={"action": "run"}) as send):
            for change in (dict(rounds=None), dict(rounds=2), dict(rounds=True), dict(auto_recover=False),
                           dict(auto_recover=1), dict(video_probe=True), dict(seek_shortage=1), dict(seek_shortage="true")):
                self.assertIn("error", await harness.dorapo_start("grass", seek, **(options | change)))
            send.assert_not_called()
            await harness.dorapo_start("grass", plain, rounds=1, auto_recover=True)
            send.assert_called_once_with("start_test_run", stage_id="grass", nonce=str(plain), rounds=1)
            for _ in range(2):
                await harness.dorapo_start("grass", seek, **options)
                send.assert_called_with("start_test_run", stage_id="grass", nonce=str(seek), rounds=1, seek_shortage=True)
            for nonce, enabled in ((plain, True), (seek, False)):
                result = await harness.dorapo_start("grass", nonce, **dict(options, seek_shortage=enabled))
                self.assertEqual(result["error"], "nonce_options_changed")
            self.assertEqual(send.call_count, 3)

    async def test_seek_rechecks_the_closed_job_before_using_the_existing_single_refill(self):
        source, nonce = uuid4(), uuid4()
        closed = dict(job_id=str(source), action="run", id="grass", count=1, active=False, result="incomplete")
        confirmed = dict(closed, seek_shortage=True)
        options = dict(rounds=1, auto_recover=True, seek_shortage=True)
        with (patch.object(harness, "launch", return_value=closed) as launch, patch.object(harness, "request") as log,
              patch.object(harness, "exclusive"), patch.object(harness, "stp_tools") as tools,
              patch.object(harness.asyncio, "sleep")):
            recover = tools.return_value.recover
            recover.return_value = {"status": "stopped"}
            args = (harness._request, harness.token_path.parent, str(source), str(uuid5(nonce, "stp")), True)
            for response in (closed, dict(confirmed, job_id=str(uuid4())), dict(confirmed, id="other"),
                             dict(confirmed, active=True), dict(confirmed, seek_shortage=1), dict(confirmed, count=True),
                             dict(confirmed, action="sync"), {"error": "unavailable"}):
                log.return_value = response
                result = await harness.dorapo_start("grass", nonce, **options)
                self.assertEqual(result["error"], "shortage_mode_unconfirmed")
            recover.assert_not_called()
            log.return_value = confirmed
            for active in (False, True):
                log.reset_mock()
                recover.reset_mock()
                launch.return_value = dict(closed, active=active)
                result = await harness.dorapo_start("grass", nonce, **options)
                log.assert_called_once_with("get_job_log", job_id=str(source))
                recover.assert_called_once_with(*args, require_seek=True)
                self.assertIs(result["seek_shortage"], True)
            log.reset_mock()
            recover.reset_mock()
            launch.return_value = closed
            await harness.dorapo_start("grass", nonce, rounds=1, auto_recover=True)
            log.assert_not_called()
            recover.assert_called_once_with(*args)
            recover.reset_mock()
            harness.dorapo_recover_stp(source, nonce)
            recover.assert_called_once_with(harness._request, harness.token_path.parent, str(source), str(nonce), False)
            recover.reset_mock()
            prior = uuid4()
            harness.dorapo_recover_stp(source, nonce, resume_from=prior)
            recover.assert_called_once_with(harness._request, harness.token_path.parent, str(source), str(nonce), False,
                                            resume_from=str(prior))


class TestReattach(TestCase):
    def setUp(self):
        self.target, self.source = uuid4(), uuid4()
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(harness, "token_path", root / "test.token"))
        self.send = self.enterContext(patch.object(harness, "_request"))
        self.path = root / f"stp-{self.source}.json"
        self.state = dict(device="vmos-" + "a" * 64, stage="grass", sent=["tier"], nonce=str(uuid4()), cost=10)
        self.path.write_text(json.dumps(self.state))
        run = dict(action="run", count=1, done=0, active=False, id="grass")
        self.target_row = dict(run, job_id=str(self.target), result="error", phase="paused", evidence_incomplete=True)
        self.source_row = dict(run, job_id=str(self.source), result="incomplete", phase="off")
        self.status = dict(recent=[self.target_row, self.source_row], blockers=["management_paused", "dispatch_consent_changed"])
        self.target_log = dict(self.target_row, seek_shortage=True, sent=0, verified=0)
        self.source_log = dict(self.source_row, sent=0, victories=0)

    def attempt(self, *, status=None, target=None, source=None, response=None):
        self.send.reset_mock()
        self.send.side_effect = [status or self.status, target or self.target_log, source or self.source_log,
                                 response or self.target_row]
        return harness.dorapo_resolve_interrupted(self.target, "reattach", self.source)

    def test_only_send_proof_of_the_original_tier_receipt_bound_to_the_interrupted_run(self):
        from portal.vmos import device_digest
        proof = device_digest(self.target.hex, self.state["device"])
        with patch.object(harness, "exclusive") as lock:
            result = self.attempt(response=dict(self.target_row, device_proof=proof, device=self.state["device"]))
        lock.assert_called_once_with()
        self.assertEqual(self.send.call_args_list, [
            call("get_test_diagnostics"), call("get_job_log", job_id=str(self.target)),
            call("get_job_log", job_id=str(self.source)),
            call("resolve_interrupted_test_run", job_id=str(self.target), step="reattach", device_proof=proof)])
        self.assertEqual(result, self.target_row)
        self.assertEqual(json.loads(self.path.read_text()), self.state)
        self.assertEqual(self.attempt(response={"error": proof}), {"error": "reattach_unconfirmed"})

    def test_reject_unmatched_history_or_unsettled_receipt_before_resolving(self):
        def reject(**changes):
            self.assertIn("error", self.attempt(**changes))
            self.assertTrue(all(c.args[0] in ("get_test_diagnostics", "get_job_log") for c in self.send.call_args_list))

        for changes in (dict(recent=[self.source_row, self.target_row]), dict(recent=[self.target_row]),
                        dict(recent=[self.target_row, dict(self.source_row, id="other")]),
                        dict(blockers=[]), dict(blockers=["management_paused", "account_busy"])):
            reject(status=self.status | changes)
        for changes in (dict(active=True), dict(count=True), dict(result="incomplete"), dict(phase="off"),
                        dict(job_id=str(uuid4())), dict(seek_shortage=False), dict(verified=1)):
            reject(target=self.target_log | changes)
        for changes in (dict(id="other"), dict(count=2), dict(action="sync"), dict(active=True), dict(sent=1)):
            reject(source=self.source_log | changes)
        for changes in (dict(stage="other"), dict(sent=[]), dict(sent=["tier", "intro"]), dict(device="vmos-raw"),
                        dict(task="pending"), dict(uncertain=True), dict(attaching=True), dict(job_id=str(uuid4())),
                        dict(cost=True), dict(nonce="bad")):
            self.path.write_text(json.dumps(self.state | changes))
            reject()
        self.path.unlink()
        reject()
        alternate = self.path.with_suffix(".bak")
        alternate.write_text(json.dumps(self.state))
        self.path.symlink_to(alternate)
        reject()

    def test_previous_job_is_required_only_for_reattach(self):
        resolve = harness.dorapo_resolve_interrupted
        for step, source in (("reattach", None), ("reattach", self.target), ("reattach", str(self.source)),
                             ("close", self.source), ("resume", self.source)):
            self.assertIn("error", resolve(self.target, step, source))
        self.send.assert_not_called()
        self.send.return_value = self.target_row
        for step in ("close", "resume"):
            resolve(self.target, step)
            self.send.assert_called_with("resolve_interrupted_test_run", job_id=str(self.target), step=step)


class TestVideoProbe(IsolatedAsyncioTestCase):
    async def test_revisit_is_explicit_single_round_and_nonce_exclusive(self):
        nonce, plain = uuid4(), uuid4()
        options = dict(rounds=1, tier_revisit=True)
        with (TemporaryDirectory() as folder, patch.object(harness, "token_path", Path(folder) / "test.token"),
              patch.object(harness, "_request", return_value={"action": "run"}) as send):
            for change in (dict(rounds=None), dict(rounds=2), dict(rounds=True), dict(auto_recover=True),
                           dict(auto_recover=0), dict(video_probe=True), dict(seek_shortage=True),
                           dict(live_video=True), dict(tier_revisit=1), dict(tier_revisit="true")):
                self.assertIn("error", await harness.dorapo_start("grass", nonce, **(options | change)))
            send.assert_not_called()
            for _ in range(2):
                await harness.dorapo_start("grass", nonce, **options)
                send.assert_called_with("start_test_run", stage_id="grass", nonce=str(nonce), **options)
            await harness.dorapo_start("grass", plain, rounds=1)
            self.assertNotIn("tier_revisit", send.call_args.kwargs)
            for key, args in ((plain, options), (nonce, dict(rounds=1))):
                result = await harness.dorapo_start("grass", key, **args)
                self.assertEqual(result["error"], "nonce_options_changed")
            self.assertEqual(send.call_count, 3)

    async def test_live_video_is_explicit_single_round_and_nonce_exclusive(self):
        live = uuid4()
        options = dict(rounds=1, live_video=True)
        with (TemporaryDirectory() as folder, patch.object(harness, "token_path", Path(folder) / "test.token"),
              patch.object(harness, "_request", return_value={"action": "run"}) as send):
            for change in (dict(rounds=None), dict(rounds=2), dict(rounds=True), dict(auto_recover=True),
                           dict(auto_recover=0), dict(video_probe=True), dict(seek_shortage=True),
                           dict(live_video=1), dict(live_video="true")):
                self.assertIn("error", await harness.dorapo_start("grass", live, **(options | change)))
            send.assert_not_called()
            for _ in range(2):
                await harness.dorapo_start("grass", live, **options)
                send.assert_called_with("start_test_run", stage_id="grass", nonce=str(live), **options)
            for mode in ({}, dict(video_probe=True), dict(auto_recover=True, seek_shortage=True)):
                other = uuid4()
                await harness.dorapo_start("grass", other, rounds=1, live_video=False, **mode)
                self.assertNotIn("live_video", send.call_args.kwargs)
                for nonce, args in ((live, dict(rounds=1, **mode)), (other, options)):
                    result = await harness.dorapo_start("grass", nonce, **args)
                    self.assertEqual(result["error"], "nonce_options_changed")
            self.assertEqual(send.call_count, 5)
            with self.assertRaises(TypeError):
                harness.dorapo_retry_run(uuid4(), "grass", uuid4(), live_video=True)

    def test_live_video_stats_are_bounded_and_only_visible_on_closed_inspected_single_runs(self):
        stats = dict(code=0, fresh=2, late=0, span_ms=1, pts_span_ms=1, gap_ms=0, lag_ms=0, first_ms=0)
        row = dict(action="run", active=False, count=1, live_video_stats=stats,
                   result="incomplete", live_video_stop="menu_changed")
        key = uuid4()
        with patch.object(harness, "request", return_value=row) as request:
            self.assertTrue({"live_video_stats", "live_video_stop"}.isdisjoint(harness.dorapo_job(key)))
            for reason in ("menu_changed", "stream_interrupted"):
                request.return_value = dict(row, live_video_stop=reason)
                self.assertEqual(harness.dorapo_job(key, inspect_frames=True)["live_video_stop"], reason)
            for change in (dict(result="success"), dict(live_video_stop="menu_changed PRIVATE"), dict(live_video_stop=[])):
                request.return_value = row | change
                result = harness.dorapo_job(key, inspect_frames=True)
                self.assertNotIn("live_video_stop", result)
                self.assertNotIn("PRIVATE", str(result))
            for valid in (stats, dict(stats, span_ms=630000, pts_span_ms=635000, lag_ms=630000),
                          dict.fromkeys(stats, 0) | dict(code=9)):
                request.return_value = dict(row, live_video_stats=valid)
                self.assertEqual(harness.dorapo_job(key, inspect_frames=True)["live_video_stats"], valid)
            for change in (dict(action="events"), dict(active=True), dict(active=0), dict(count=True), dict(count=2),
                           dict(video_stats=stats), dict(seek_shortage=True)):
                request.return_value = row | change
                self.assertTrue({"live_video_stats", "live_video_stop"}.isdisjoint(harness.dorapo_job(key, inspect_frames=True)))
            for change in (dict(code=10), dict(code=False), dict(fresh=1), dict(late=-1), dict(span_ms=0),
                           dict(pts_span_ms=0), dict(span_ms=630001), dict(pts_span_ms=635001), dict(lag_ms=630001),
                           dict(gap_ms=5001), dict(first_ms=8001), dict(raw="PRIVATE")):
                request.return_value = dict(row, live_video_stats=stats | change)
                self.assertTrue({"live_video_stats", "live_video_stop"}.isdisjoint(harness.dorapo_job(key, inspect_frames=True)))
            for missing in stats:
                request.return_value = dict(row, live_video_stats={k: v for k, v in stats.items() if k != missing})
                self.assertTrue({"live_video_stats", "live_video_stop"}.isdisjoint(harness.dorapo_job(key, inspect_frames=True)))

    async def test_video_probe_requires_one_explicit_round_and_is_bound_to_the_nonce(self):
        plain, probe = uuid4(), uuid4()
        with (TemporaryDirectory() as folder, patch.object(harness, "token_path", Path(folder) / "test.token"),
              patch.object(harness, "_request", return_value={"action": "run"}) as send):
            for change in (dict(rounds=None), dict(rounds=2), dict(rounds=True), dict(auto_recover=True),
                           dict(video_probe=1), dict(video_probe="true")):
                options = dict(rounds=1, video_probe=True) | change
                self.assertIn("error", await harness.dorapo_start("grass", probe, **options))
            send.assert_not_called()
            await harness.dorapo_start("grass", plain, rounds=1)
            send.assert_called_once_with("start_test_run", stage_id="grass", nonce=str(plain), rounds=1)
            for _ in range(2):
                await harness.dorapo_start("grass", probe, rounds=1, video_probe=True)
                send.assert_called_with("start_test_run", stage_id="grass", nonce=str(probe), rounds=1, video_probe=True)
            for nonce, enabled in ((plain, True), (probe, False)):
                result = await harness.dorapo_start("grass", nonce, rounds=1, video_probe=enabled)
                self.assertEqual(result["error"], "nonce_options_changed")
            self.assertEqual(send.call_count, 3)
            with self.assertRaises(TypeError):
                harness.dorapo_retry_run(uuid4(), "grass", uuid4(), video_probe=True)

    def test_blocked_repeat_and_extended_waits_are_counted_in_job_and_round(self):
        counts = dict(same_hand_blocked=1, entry_extended=6, entry_extended_hands=3,
                      deal_reset=3, deal_sent=2, deal_verified=1,
                      entry_extended_resumed=2, entry_extended_expiries=1)
        row = dict(action="run", usage_total=counts, usage={"1": counts})
        with patch.object(harness, "request", return_value=row):
            result = harness.dorapo_job(uuid4())
        for section in (result["usage"], result["rounds"]["1"]):
            self.assertEqual({k: section[k] for k in counts}, counts)

    def test_video_stats_only_for_inspected_closed_single_runs_and_complete_integer_summaries(self):
        stats = dict(code=0, fresh=2, late=0, span_ms=180001, pts_span_ms=180001, gap_ms=0, lag_ms=0, first_ms=0)
        row = dict(action="run", active=False, count=1, video_stats=stats)
        key = uuid4()
        with patch.object(harness, "request", return_value=row) as request:
            self.assertNotIn("video_stats", harness.dorapo_job(key))
            self.assertEqual(harness.dorapo_job(key, inspect_frames=True)["video_stats"], stats)
            for code in range(1, 10):
                stopped = dict.fromkeys(stats, 0) | dict(code=code)
                request.return_value = dict(row, result="stopped", video_stats=stopped)
                self.assertEqual(harness.dorapo_job(key, inspect_frames=True)["video_stats"], stopped)
            for change in (dict(active=True), dict(active=0), dict(action="events"), dict(count=2), dict(count=True)):
                request.return_value = row | change
                self.assertNotIn("video_stats", harness.dorapo_job(key, inspect_frames=True))
            for change in (dict(code=10), dict(code=False), dict(fresh=1), dict(fresh=True), dict(late=-1),
                           dict(span_ms=180000), dict(pts_span_ms=180000), dict(gap_ms=1.5), dict(gap_ms=5001),
                           dict(raw="PRIVATE")):
                request.return_value = dict(row, video_stats=stats | change)
                self.assertNotIn("video_stats", harness.dorapo_job(key, inspect_frames=True))
            for missing in stats:
                request.return_value = dict(row, video_stats={k: v for k, v in stats.items() if k != missing})
                self.assertNotIn("video_stats", harness.dorapo_job(key, inspect_frames=True))


class TestTransfer(TestCase):
    def test_transfer_diagnostics_are_opt_in_and_enumerated(self):
        row = dict(action="sync", active=False, result="incomplete", transfer_probe="ocr_error",
                   transfer_check_reason="ocr_unavailable", transfer_ack="not_attempted")
        with patch.object(harness, "request", return_value=row):
            key = uuid4()
            self.assertNotIn("transfer_ack", harness.dorapo_job(key))
            result = harness.dorapo_job(key, inspect_frames=True)
            self.assertEqual((result["transfer_check_reason"], result["transfer_ack"]), ("ocr_unavailable", "not_attempted"))
            self.assertEqual(result["transfer_probe"], "ocr_error")
            row["operator_checked"] = True
            self.assertNotIn("operator_checked", harness.dorapo_job(key))
            self.assertIs(harness.dorapo_job(key, inspect_frames=True)["operator_checked"], True)
            row["operator_checked"] = 1
            self.assertNotIn("operator_checked", harness.dorapo_job(key, inspect_frames=True))
            checks = [dict(center=False, crop1=True, wing_far=False, band_ok=True, frame_japanese=False,
                           band_inside=True, button_ok=False, crop_conflict=True, wing_detached=False, glyph_pair=True,
                           frame_numeric_or_jp=False, crop_marks=True, crop_danger=False, frame_rim=True,
                           frame_pair=True, frame_print=True, frame_control=False, frame_opposed=False,
                           frame_ordered_ok=True, frame_other_letter=False, frame_other_text=False,
                           frame_other_symbol=False, frame_layout=True, frame_single_word=True,
                           frame_affix_p=False, frame_affix_s=True, frame_affix_other=False,
                           heading_body_exact=True, heading_body_confident=False,
                           heading_body_position=True, heading_extra_inside=False,
                           tail_single=True, tail_rim=False, tail_below=True, tail_blank=False),
                      dict(panel_match=True, tail_control=False, tail_submit=False, tail_digit=True,
                           tail_symbol=False, tail_digit_outside=True, tail_clear=True, frame_center_conflict=False, reference_match=True,
                           background_border=True, background_risk=False, background_join=False)]
            row["transfer_checks"] = checks
            self.assertEqual(harness.dorapo_job(key, inspect_frames=True)["transfer_checks"], checks)
            for invalid in ([], [{}], [dict(fresh=0)], checks + [dict(text="private")], checks * 3, [dict(private=False)],
                            [dict(frame_single_word=1)], [dict(frame_affix_other="private")],
                            [dict(heading_body_confident=1)], [dict(heading_body_position="private")],
                            [dict(tail_single=1)], [dict(tail_blank="private")], [dict(panel_match=1)],
                            [dict(tail_clear="private")], [dict(panel_proof=True)]):
                row["transfer_checks"] = invalid
                self.assertNotIn("transfer_checks", harness.dorapo_job(key, inspect_frames=True))
            for probe in ("row_conflict", "row_external", "row_multiple", "row_strong", "row_digit", "row_control",
                          "row_text", "crop_disagree", "panel_missing", "panel_crossing", "panel_control", "panel_text",
                          "panel_wing", "button_conflict", "button_text", "background_conflict", "panel_mismatch",
                          "band_conflict", "button_read"):
                row["transfer_probe"] = probe
                self.assertEqual(harness.dorapo_job(key, inspect_frames=True)["transfer_probe"], probe)
            for probe in ("private", ["ocr_error"]):
                row["transfer_probe"] = probe
                self.assertNotIn("transfer_probe", harness.dorapo_job(key, inspect_frames=True))
            row["transfer_ack"] = "private"
            self.assertEqual(harness.dorapo_job(key, inspect_frames=True)["transfer_ack"], "unknown")
            row["transfer_check_reason"] = "private"
            self.assertNotIn("transfer_check_reason", harness.dorapo_job(key, inspect_frames=True))

    def test_retry_transfer_is_exclusive_and_keeps_the_original_job_and_nonce(self):
        source, nonce = uuid4(), uuid4()
        with patch.object(harness, "exclusive") as lock, patch.object(harness, "_request", return_value={"action": "sync"}) as send:
            result = harness.dorapo_retry_transfer(source, nonce)
            lock.assert_called_once_with()
            send.assert_called_once_with("retry_test_transfer", job_id=str(source), nonce=str(nonce))
            self.assertEqual(result, dict(action="sync", nonce=str(nonce)))

    def test_return_results_is_exclusive_and_never_falls_back_to_sync(self):
        source, target = uuid4(), uuid4()
        reply = dict(job_id=str(target), action="sync", active=False, phase="off", result="success",
                     resultFrom=str(source), returnState="already_menu")
        with patch.object(harness, "exclusive") as lock, patch.object(harness, "_request") as send:
            send.return_value = dict(reply, private="private")
            self.assertEqual(harness.dorapo_return_results(source), reply)
            lock.assert_called_once_with()
            send.assert_called_once_with("return_test_results", job_id=str(source))
            send.return_value = dict(reply, returnState="private")
            self.assertNotIn("returnState", harness.dorapo_job(target))
            for change in (dict(action="run"), dict(resultFrom=None), dict(resultFrom=str(uuid4())),
                           dict(job_id=str(source)), dict(home_only=True), dict(resume_login=True)):
                send.return_value = dict(reply, **change)
                self.assertEqual(harness.dorapo_return_results(source), {"error": "invalid_result"})
            send.reset_mock()
            send.return_value = {"error": "request_rejected"}
            self.assertEqual(harness.dorapo_return_results(source), send.return_value)
            send.assert_called_once_with("return_test_results", job_id=str(source))

    def test_return_results_uses_only_the_immediate_parent(self):
        source, after, target = uuid4(), uuid4(), uuid4()
        reply = dict(job_id=str(target), action="sync", active=False, phase="off", result="incomplete",
                     resultFrom=str(source), returnAfter=str(after), returnClaim="unclaimed", returnState="pre_panel")
        with patch.object(harness, "exclusive"), patch.object(harness, "_request", return_value=reply) as send:
            self.assertEqual(harness.dorapo_return_results(after), reply)
            send.assert_called_once_with("return_test_results", job_id=str(after))
            self.assertEqual(harness.dorapo_return_results(source), {"error": "invalid_result"})
            for value in (str(target), str(source), str(uuid4()), "invalid", None):
                send.return_value = dict(reply, returnAfter=value)
                self.assertEqual(harness.dorapo_return_results(after), {"error": "invalid_result"})
            send.return_value = dict(reply, returnClaim="claimed", returnState="post_unchanged")
            self.assertEqual(harness.dorapo_job(target)["returnClaim"], "claimed")
            for change in (dict(returnClaim=False), dict(returnClaim="private"), dict(active=True), dict(phase="check")):
                send.return_value = dict(reply, **change)
                self.assertNotIn("returnClaim", harness.dorapo_return_results(after))

    def test_verify_home_only_starts_a_separate_exclusive_verification_job(self):
        source, nonce, check = uuid4(), uuid4(), uuid4()
        reply = dict(action="sync", job_id=str(check), active=True, home_only=True)
        with patch.object(harness, "exclusive") as lock, patch.object(harness, "_request", return_value=reply) as send:
            result = harness.dorapo_verify_home(source, nonce)
            lock.assert_called_once_with()
            send.assert_called_once_with("verify_test_home", job_id=str(source), nonce=str(nonce))
            self.assertEqual(result, dict(reply, nonce=str(nonce)))

    def test_resume_login_is_exclusive_and_exposes_only_recognized_status(self):
        source, nonce = uuid4(), uuid4()
        reply = dict(action="sync", job_id=str(uuid4()), active=True, resume_login=True)
        with patch.object(harness, "exclusive") as lock, patch.object(harness, "_request", return_value=reply) as send:
            result = harness.dorapo_resume_login(source, nonce)
            lock.assert_called_once_with()
            send.assert_called_once_with("resume_test_login", job_id=str(source), nonce=str(nonce))
            self.assertEqual(result, dict(reply, nonce=str(nonce)))
        reply.update(active=False, login_probe="notice", transfer_check_reason="blocked", transfer_ack="unknown")
        with patch.object(harness, "request", return_value=reply):
            key = uuid4()
            result = harness.dorapo_job(key, inspect_frames=True)
            self.assertEqual(result["login_probe"], "notice")
            self.assertTrue({"transfer_check_reason", "transfer_ack", "home_only"}.isdisjoint(result))
            checks = dict(at_single=True, at_hud=False, tap_exact=False, crop_login=True, crop_day=True,
                          crop_bonus=False, crop_gift=True, crop_match=False, crop_risk=False, at_word=False,
                          at_day=False, at_gift=False, at_tap=False, at_template=True, at_other=False, at_flat=True)
            reply.update(login_probe="at_mark", login_checks=checks)
            self.assertEqual(harness.dorapo_job(key)["login_checks"], checks)
            for invalid in ({}, [], dict(at_hud=0), dict(checks, private=True), dict(tap_exact="private"),
                            dict(checks, crop_risk=0), dict(checks, at_word="private")):
                reply["login_checks"] = invalid
                self.assertNotIn("login_checks", harness.dorapo_job(key))
            reply["login_checks"] = checks
            for invalid in ("private", ["home"]):
                reply["login_probe"] = invalid
                self.assertTrue({"login_probe", "login_checks"}.isdisjoint(harness.dorapo_job(key)))
            reply.update(home_only=True, login_probe="bonus")
            self.assertTrue({"resume_login", "home_only", "login_probe", "login_checks"}.isdisjoint(harness.dorapo_job(key)))

    def test_login_status_is_exclusive_and_never_posts_a_login_action(self):
        source = uuid4()
        with patch.object(harness, "exclusive") as lock, patch.object(harness, "stp_tools") as reader, \
                patch("scripts.dorapo_calendar.login_status", return_value={"read_only": True}) as observe, \
                patch.object(harness, "_request") as send:
            self.assertEqual(harness.dorapo_login_status(source), {"read_only": True})
            observe.assert_called_once_with(source, call=send, tools=reader.return_value, directory=harness.token_path.parent)
            lock.side_effect = BlockingIOError
            self.assertEqual(harness.dorapo_login_status(source), {"error": "operator_busy"})
            send.assert_not_called()
            self.assertEqual(observe.call_count, 1)

    def test_calendar_confirmation_uses_the_exclusive_operator_and_scoped_request(self):
        source, nonce = uuid4(), uuid4()
        reply = dict(job_id=str(uuid4()), action="sync", active=True, resume_login=True)
        with patch.object(harness, "exclusive") as lock, patch.object(harness, "stp_tools") as reader, \
                patch("scripts.dorapo_calendar.confirm_calendar", return_value=reply) as confirm:
            self.assertEqual(harness.dorapo_confirm_calendar(source, nonce), reply)
            lock.assert_called_once_with()
            confirm.assert_called_once_with(source, nonce, call=harness._request, tools=reader.return_value,
                                            directory=harness.token_path.parent)
            lock.side_effect = BlockingIOError
            self.assertEqual(harness.dorapo_confirm_calendar(source, nonce), {"error": "operator_busy"})
            self.assertEqual(confirm.call_count, 1)

    def test_calendar_check_requires_a_pair_and_never_echoes_the_proof(self):
        source, nonce, proof, at = uuid4(), uuid4(), "ab"*32, 1800000000
        checks = dict(calendar_match=False, role_match=True, at_icon=False, at_name=True,
                      at_fixed=False, at_complete=True, at_contact=False, at_row_contact=True,
                      at_region_mark=False, at_region_contact=False, at_region_complete=True, tap_seen=True, tap_pair=False,
                      gauge_match=True, gauge_stp=False)
        reply = dict(action="sync", resume_login=True, calendar_checked=True, calendar_proof=proof, observed_at=at,
                     login_probe="calendar_mismatch", login_checks=checks)
        with patch.object(harness, "request", return_value=reply) as send:
            for value, when in ((proof, None), (None, at), (proof.upper(), at), (proof, True), (proof, 0)):
                self.assertEqual(harness.dorapo_resume_login(source, nonce, value, when),
                                 {"error": "invalid_calendar_check"})
            send.assert_not_called()
            result = harness.dorapo_resume_login(source, nonce, proof, at)
            send.assert_called_once_with("resume_test_login", job_id=str(source), nonce=str(nonce),
                                         calendar_proof=proof, observed_at=at)
            self.assertIs(result["calendar_checked"], True)
            self.assertEqual(result["login_checks"], checks)
            self.assertFalse({"calendar_proof", "observed_at"}.intersection(result))
            reply["calendar_checked"] = 1
            self.assertNotIn("calendar_checked", harness.dorapo_job(source))
            for invalid in (dict(checks, at_contact="private"), dict(checks, at_region_mark="private"),
                            dict(checks, at_region_complete=None), dict(checks, tap_pair=1)):
                reply["login_checks"] = invalid
                self.assertNotIn("login_checks", harness.dorapo_job(source))

    def test_home_only_sync_does_not_report_transfer_diagnostics(self):
        row = dict(action="sync", active=False, result="incomplete", home_only=True, transfer_check_reason="blocked",
                   transfer_ack="not_attempted", transfer_probe="danger", operator_checked=True, transfer_checks=[dict(red=True)])
        with patch.object(harness, "request", return_value=row):
            key = uuid4()
            self.assertIs(harness.dorapo_job(key)["home_only"], True)
            result = harness.dorapo_job(key, inspect_frames=True)
            self.assertTrue({"transfer_check_reason", "transfer_ack", "transfer_probe", "operator_checked",
                             "transfer_checks"}.isdisjoint(result))
            row["home_only"] = 1
            self.assertNotIn("home_only", harness.dorapo_job(key))
            row.update(home_only=True, action="run")
            self.assertNotIn("home_only", harness.dorapo_job(key))

    def test_operator_check_requires_both_fields_and_forwards_only_the_pair(self):
        source, nonce, checked = uuid4(), uuid4(), uuid4()
        with patch.object(harness, "request", return_value={"action": "sync"}) as send:
            for previous, at in ((checked, None), (None, 1800000000), (checked, True)):
                self.assertEqual(harness.dorapo_retry_transfer(source, nonce, previous, at),
                                 {"error": "invalid_operator_check"})
            send.assert_not_called()
            result = harness.dorapo_retry_transfer(source, nonce, checked, 1800000000)
            send.assert_called_once_with("retry_test_transfer", job_id=str(source), nonce=str(nonce),
                                         checked_job=str(checked), observed_at=1800000000)
            self.assertEqual(result, dict(action="sync", nonce=str(nonce)))

    def test_operator_panel_proof_requires_a_complete_check_and_is_not_returned(self):
        source, nonce, checked = uuid4(), uuid4(), uuid4()
        proof = "ab"*32
        with patch.object(harness, "request", return_value={"action": "sync", "panel_proof": proof}) as send:
            self.assertEqual(harness.dorapo_retry_transfer(source, nonce, panel_proof=proof),
                             {"error": "invalid_operator_check"})
            for invalid in (True, proof.upper(), proof[:-1], proof+"0", "z"*64):
                self.assertEqual(harness.dorapo_retry_transfer(source, nonce, checked, 1800000000, invalid),
                                 {"error": "invalid_operator_check"})
            send.assert_not_called()
            result = harness.dorapo_retry_transfer(source, nonce, checked, 1800000000, proof)
            send.assert_called_once_with("retry_test_transfer", job_id=str(source), nonce=str(nonce),
                                         checked_job=str(checked), observed_at=1800000000, panel_proof=proof)
            self.assertEqual(result, dict(action="sync", nonce=str(nonce)))


class TestSelectionCandidate(TestCase):
    def setUp(self):
        self.job = uuid4()
        self.stages = [dict(id="easy"), dict(id="hard")]
        self.tap = dict(target="$difficulty", source="model", round=1, x=400, y=538, frame=875, seq=5, count=1)
        self.row = dict(incident_id=14, phase="selection", has_image=True, created="time", selections=[self.tap])
        self.data = dict(job_id=str(self.job), action="run", active=False, count=1, id="hard",
                         moreIncidents=False, incidents=[self.row])
        self.hits = [(dict(id="easy", y=422, stp=40), dict(text="private", y=508)),
                     (dict(id="hard", y=537, stp=40), dict(text="private", y=506))]
        self.reader = self.enterContext(patch.object(harness, "stp_tools")).return_value
        self.selection = [("easy", 422, "badge"), ("hard", 537, "badge")]

        def collect(frame, stages, rows, *, selection):
            selection.extend(self.selection)
            return self.hits

        self.reader.tier_hits.side_effect = collect
        self.reader.visible_tiers.return_value = [item for item, _ in self.hits]
        self.request = self.enterContext(patch.object(harness, "request"))

    def evidence(self):
        self.request.side_effect = [dict(sync_role=True, stages=self.stages), self.data, dict(jpeg=b"data")]
        return harness.dorapo_tier_evidence(self.job, 14)

    def test_badge_anchor_uses_the_single_retained_tap_even_when_costs_match(self):
        self.row["selections"].append(dict(self.tap, target="row_context"))
        expected = dict(stage_id="hard", method="badge", anchor=537, target_match=True)
        self.assertEqual(self.evidence(), dict(incident_id=14, observed_at="time", retrospective_only=True,
                                               tiers=[v for v, _ in self.hits], selection_candidate=expected))
        self.reader.decode.assert_called_once_with(b"data")
        self.reader.read.assert_called_once_with(self.reader.decode.return_value)
        self.reader.tier_hits.assert_called_once_with(self.reader.decode.return_value, self.stages,
                                                      self.reader.read.return_value, selection=self.selection)
        self.reader.visible_tiers.assert_not_called()
        self.request.assert_called_with("get_job_screenshot", job_id=str(self.job), incident_id=14)

    def test_named_row_reports_a_different_target_and_never_uses_ordinal_or_cost(self):
        self.selection[:] = [("hard", 422, "label"), ("easy", 538, "label")]
        self.assertEqual(self.evidence()["selection_candidate"],
                         dict(stage_id="easy", method="label", anchor=538, target_match=False))
        self.stages.pop(0)
        self.assertIsNone(self.evidence()["selection_candidate"])

    def test_uniqueness_precedes_the_ten_row_display_limit(self):
        self.hits[:] = [(dict(id=str(i), y=220+i*20), {}) for i in range(10)]
        self.selection[:] = [(str(i), 220+i*20, "badge") for i in range(10)] + self.selection[1:]
        evidence = self.evidence()
        self.assertEqual(len(evidence["tiers"]), 10)
        self.assertEqual(evidence["selection_candidate"]["stage_id"], "hard")
        for extra in (("easy", 537, "badge"), ("easy", 540, "label"), ("hard", 700, "label")):
            self.selection.append(extra)
            self.assertIsNone(self.evidence()["selection_candidate"])
            self.selection.pop()

    def test_incomplete_or_conflicting_receipts_never_choose_a_stage(self):
        original = self.data
        for change in (dict(job_id=str(uuid4())), dict(moreIncidents=True), dict(moreIncidents=None),
                       dict(count=True), dict(count=2), dict(action="sync"), dict(active=True),
                       dict(incidents=[self.row, dict(self.row, incident_id=15)])):
            self.data = dict(original, **change)
            self.assertIsNone(self.evidence()["selection_candidate"])
        self.data = original
        for change in (dict(count=2), dict(frame=0), dict(seq=0), dict(x=272), dict(x=531),
                       dict(target="row_context")):
            self.row["selections"] = [dict(self.tap, **change)]
            self.assertIsNone(self.evidence()["selection_candidate"])
        for change in (dict(source="replay"), dict(frame=32), dict(seq=3), dict(x=402), dict(y=537)):
            self.row["selections"] = [self.tap, dict(self.tap, target="row_context", **change)]
            self.assertIsNone(self.evidence()["selection_candidate"])
        for extra in (self.tap, {}, dict(self.tap, seq=True)):
            self.row["selections"] = [self.tap, extra]
            self.assertIsNone(self.evidence()["selection_candidate"])

        self.reader.tier_hits.assert_not_called()

    def test_matching_a_complete_receipt_uses_inclusive_anchor_bounds(self):
        match = dict(stage_id="hard", method="badge", anchor=537, target_match=True)
        for y, expected in ((501, None), (502, match), (548, match), (549, None)):
            with self.subTest(y=y):
                self.row["selections"] = [dict(self.tap, y=y)]
                self.assertEqual(self.evidence()["selection_candidate"], expected)
        self.assertEqual(self.reader.tier_hits.call_count, 4)

    def test_non_selection_keeps_existing_tier_readout(self):
        self.row["phase"] = "event_run"
        self.reader.visible_tiers.return_value = [self.hits[0][0]]
        self.assertEqual(self.evidence(), dict(incident_id=14, observed_at="time", tiers=[self.hits[0][0]]))
        self.reader.tier_hits.assert_not_called()


class TestReplay(TestCase):
    def test_play_pages_can_shrink_without_losing_evidence(self):
        key = uuid4()
        rows = [dict(seq=i) for i in range(1, 65)]
        with patch.object(harness, "request", return_value=dict(plays=rows)) as request:
            for page, size in ((12, 6), (65, 1), (0, 1), (True, 1), (1, False), (1, 0), (1, 7)):
                self.assertEqual(harness.dorapo_plays(key, page, size), {"error": "invalid_page"})
            request.assert_not_called()
            self.assertEqual(harness.dorapo_plays(key, 11)["plays"], rows[60:])
            self.assertEqual(harness.dorapo_plays(key, 64, 1)["plays"], rows[-1:])
            heavy = dict(round=1, slot=2, rank="2", hand=["A", "2", "3", "4"], field=["5"], enabled=[1, 2, 3, 4],
                         strategy="tactics", reason="rank", outcome="unverified", confirmation_reason="no_confirmation",
                         confirmation_attempts=24, after_ack_ms=10000, max_observation_gap_ms=1200,
                         confirmation_stage="field_incomplete", confirmation_stages=[0, 0, 24, 0],
                         same_board_frames=8, changed_board_frames=2, deadline_no_board=True, confirmation_reconnected=False,
                         team="mixed", skills=["unknown"]*4, cpu_only=False, protected=[], fusion_target=False,
                         cue_ticks=6, commit_ticks=5, input_start_ms=50, input_ack_ms=220,
                         tick_samples=8, tick_min=0, tick_drop_ms=600)
            rows[:6] = [row | heavy for row in rows[:6]]
            self.assertEqual(harness.dorapo_plays(key), dict(error="summary_too_large", suggested_page_size=3,
                                                            restart_page=1))
            self.assertEqual([r for page in (1, 2) for r in harness.dorapo_plays(key, page, 3)["plays"]], rows[:6])
            request.assert_called_with("get_job_log", job_id=str(key), inspect_frames=True, metadata_only=True)

    def test_template_replay_only_sends_two_distinct_incidents_and_the_job(self):
        key = uuid4()
        args = dict(incident_id=5, reference_incident_id=3, inspect_template=True)
        with patch.object(harness, "request") as request:
            for change in (dict(inspect_template=1), dict(inspect_tiers=True), dict(inspect_outcome=True),
                           dict(compare_stage_id="stage"), dict(reference_incident_id=5)):
                self.assertIn("error", harness.dorapo_replay(key, **(args | change)))
            for field in ("incident_id", "reference_incident_id"):
                for value in (None, True, "4", 0, -1, 2**63):
                    self.assertIn("error", harness.dorapo_replay(key, **(args | {field: value})))
            request.assert_not_called()
            original = dict(match="same_point", recommendation="same_point")
            proposal = dict(match="other_point", recommendation="other_edge")
            sent = dict(match="ambiguous", recommendation="miss")
            template = dict(route="unique", original=original, proposal=proposal, sent=sent)
            request.return_value = dict(retrospective_only=True, template=template)
            self.assertEqual(harness.dorapo_replay(key, **args), request.return_value)
            request.assert_called_once_with("replay_test_frame", job_id=str(key), **args)
            template["teacher_in_context"] = True
            template["sent"] = dict(match="target_missing", recommendation="other_point")
            self.assertEqual(harness.dorapo_replay(key, **args), request.return_value)
            template["route"] = "route_unavailable"
            template["teacher_in_context"] = False
            self.assertEqual(harness.dorapo_replay(key, **args), request.return_value)
            for name in ("original", "proposal", "sent"):
                template[name]["recommendation"] = "route_unavailable"
            self.assertEqual(harness.dorapo_replay(key, **args), request.return_value)
            request.return_value = {"error": "request_rejected"}
            harness.dorapo_replay(key, 5, compare_stage_id="stage", reference_incident_id=3)
            request.assert_called_with("replay_test_frame", job_id=str(key), incident_id=5,
                                       compare_stage_id="stage", reference_incident_id=3)

    def test_template_replay_rejects_unknown_data_and_conflicting_routes(self):
        row = dict(match="same_point", recommendation="same_point")
        template = dict(route="unique", original=row, proposal=row, sent=row)
        reply = dict(retrospective_only=True, template=template)
        invalid = [None, {"error": "PRIVATE"}, dict(reply, retrospective_only=1), dict(reply, jpeg="PRIVATE")]
        missing = dict(row, recommendation="route_unavailable")
        for change in (dict(route="PRIVATE"), dict(route="route_unavailable", sent=missing), dict(original=None),
                       dict(teacher_in_context=0), dict(teacher_in_context=None),
                       dict(route="route_unavailable", original=missing, proposal=missing),
                       dict(original=missing, proposal=missing, sent=missing),
                       dict(text="PRIVATE"), dict(proposal=dict(row, match=["other_point"])),
                       dict(sent=dict(row, recommendation="route_unavailable")), dict(original=dict(row, x=42)),
                       dict(sent=dict(match="same_point")), dict(proposal=dict(row, recommendation="PRIVATE"))):
            invalid.append(dict(reply, template=template | change))
        with patch.object(harness, "request") as request:
            for response in invalid:
                request.return_value = response
                self.assertEqual(harness.dorapo_replay(uuid4(), 5, reference_incident_id=3, inspect_template=True),
                                 {"error": "template_unavailable"})

    def test_tier_replay_is_exclusive_and_preserves_rows_and_unknowns(self):
        key = uuid4()
        rows = [dict(row=1, stp=0, clears=None, selected=False), dict(row=2, stp=9999, clears=999999, selected=True)]
        with patch.object(harness, "request") as request:
            for options in (dict(inspect_outcome=True), dict(compare_stage_id="stage"), dict(reference_incident_id=5),
                            dict(reference_incident_id=True), dict(reference_incident_id=0)):
                self.assertIn("error", harness.dorapo_replay(key, 5, inspect_tiers=True, **options))
            self.assertIn("error", harness.dorapo_replay(key, 5, inspect_tiers=1))
            request.assert_not_called()
            request.return_value = {"error": "request_rejected"}
            harness.dorapo_replay(key, 5)
            request.assert_called_once_with("replay_test_frame", job_id=str(key), incident_id=5)
            for tiers in ([], rows, [dict(row=1, stp=None, clears=0, selected=None)]):
                expected = dict(retrospective_only=True, tiers=tiers)
                request.return_value = dict(expected, jpeg="private")
                self.assertEqual(harness.dorapo_replay(key, 5, inspect_tiers=True), expected)
                request.assert_called_with("replay_test_frame", job_id=str(key), incident_id=5, inspect_tiers=True)

    def test_tier_identity_accepts_only_the_requested_retrospective_label(self):
        key = uuid4()
        args = dict(incident_id=5, inspect_tiers=True, inspect_tier_identity=True)
        with patch.object(harness, "request") as request:
            for change in (dict(inspect_tier_identity=1), dict(inspect_tiers=False), dict(incident_id=True),
                           dict(inspect_outcome=True), dict(inspect_template=True),
                           dict(compare_stage_id="stage"), dict(reference_incident_id=3)):
                self.assertIn("error", harness.dorapo_replay(key, **(args | change)))
            request.assert_not_called()
            for state in ("matched", "mismatch", "ambiguous", "unreadable"):
                reply = dict(retrospective_only=True, tier_identity=state)
                request.return_value = reply
                self.assertEqual(harness.dorapo_replay(key, **args), reply)
                request.assert_called_with("replay_test_frame", job_id=str(key), **args)
                for reason in harness.TIER_IDENTITY_REASONS_BY_STATE.get(state, ()):
                    request.return_value = dict(reply, tier_identity_reason=reason)
                    self.assertEqual(harness.dorapo_replay(key, **args), request.return_value)
            for invalid in (dict(reply, jpeg="private"), dict(reply, retrospective_only=1),
                            dict(reply, tier_identity_reason="private"), dict(reply, tier_identity_reason=[]),
                            dict(reply, tier_identity_reason="price"), dict(reply, tier_identity="matched", tier_identity_reason="role"),
                            dict(reply, tier_identity="private"), dict(reply, tier_identity=[])):
                request.return_value = invalid
                self.assertEqual(harness.dorapo_replay(key, **args), {"error": "tiers_unavailable"})

    def test_tier_reference_returns_only_retrospective_change(self):
        key = uuid4()
        args = dict(incident_id=5, inspect_tiers=True, reference_incident_id=3)
        with patch.object(harness, "request") as request:
            for state in ("advanced", "unchanged", "conflict", "unreadable"):
                reply = dict(retrospective_only=True, tier_change=state)
                request.return_value = reply
                self.assertEqual(harness.dorapo_replay(key, **args), reply)
                request.assert_called_with("replay_test_frame", job_id=str(key), **args)
            issues = ["count_bounds", "count_digits", "count_duplicate", "count_ocr", "price_bounds", "price_duplicate",
                      "title_badge_neighbor_center", "title_badge_target_edge"]
            profile = dict(reply, issues=issues, unaligned="conflict", unaligned_issues=sorted(harness.TIER_ISSUES))
            request.return_value = profile
            self.assertEqual(harness.dorapo_replay(key, **args), profile)
            for invalid in (None, dict(reply, jpeg="private"), dict(reply, retrospective_only=1),
                            dict(reply, tier_change="private"), dict(reply, tier_change=[]), dict(reply, issues=[]),
                            dict(profile, issues=[4]), dict(profile, unaligned_issues=["private"]),
                            dict(profile, issues=["price_value", "geometry"]), dict(profile, unaligned="private"),
                            dict(profile, issues=["count_ocr", "count_ocr"]), dict(profile, jpeg="private")):
                request.return_value = invalid
                self.assertEqual(harness.dorapo_replay(key, **args), {"error": "tiers_unavailable"})

    def test_tier_replay_rejects_the_entire_invalid_table(self):
        row = dict(row=1, stp=40, clears=1, selected=True)
        with patch.object(harness, "request") as request:
            request.return_value = dict(retrospective_only=1, tiers=[row])
            self.assertIn("error", harness.dorapo_replay(uuid4(), 5, inspect_tiers=True))
            invalid = [[row | change] for change in (
                dict(row=True), dict(row=2), dict(stp=False), dict(stp=10000), dict(clears=-1),
                dict(clears=1000000), dict(selected=False), dict(selected=1), dict(text="private"))]
            invalid.extend(([row, dict(row, row=2)], [row, dict(row, row=2, selected=None)],
                            [dict(row, row=i, selected=None) for i in range(1, 12)]))
            for tiers in invalid:
                request.return_value = dict(retrospective_only=True, tiers=tiers)
                self.assertEqual(harness.dorapo_replay(uuid4(), 5, inspect_tiers=True), {"error": "tiers_unavailable"})

    def test_tier_checks_are_a_single_whitelisted_pair_on_inspected_unknown_runs(self):
        pair = dict(tier_return_matched=1, tier_counter_readable=1)
        data = dict(action="run", active=False, count=1, done=1, result="success", sent=2, verified=2,
                    victories=0, outcome_unknown=True, neutral_return_reconnect=True, usage={"1": pair})
        key = uuid4()
        with patch.object(harness, "request", return_value=data) as request:
            self.assertTrue(pair.keys().isdisjoint(harness.dorapo_job(key)["rounds"]["1"]))
            result = harness.dorapo_job(key, inspect_frames=True)
            self.assertEqual(result["rounds"]["1"], pair | {"micro_usd": 0})
            self.assertTrue(pair.keys().isdisjoint(result["usage"]))
            switched = dict(tier_return_matched_switch=1, tier_counter_readable=1)
            request.return_value = data | dict(usage={"1": switched})
            self.assertEqual(harness.dorapo_job(key, inspect_frames=True)["rounds"]["1"], switched | {"micro_usd": 0})
            invalid = (dict(tier_counter_readable=1), dict(pair, tier_return_matched=True),
                       dict(pair, tier_return_matched_switch=1),
                       dict(pair, tier_counter_readable=1.0), dict(pair, tier_counter_conflict=1),
                       dict(tier_return_PRIVATE=1, tier_counter_readable=1))
            for change in (dict(active=True), dict(verified=1), dict(count=2), dict(outcome_unknown=False),
                           *(dict(usage={"1": row}) for row in invalid)):
                request.return_value = data | change
                self.assertEqual(harness.dorapo_job(key, inspect_frames=True)["rounds"]["1"], {"micro_usd": 0})

    def test_inspected_single_run_keeps_counter_and_caption_diagnostics_separate_from_result(self):
        key = uuid4()
        row = dict(tier_return_matched=1, tier_counter_readable=1,
                   caption_close_board_same=1, caption_board_checked=1)
        data = dict(action="run", active=False, count=1, done=1, result="success", sent=1, verified=1,
                    victories=0, outcome_unknown=True, usage={"1": row}, tier_revisit="advanced", tier_revisit_steps=2)
        with patch.object(harness, "request", return_value=data) as request:
            self.assertNotIn("tier_revisit", harness.dorapo_job(key))
            reply = harness.dorapo_job(key, inspect_frames=True)
            self.assertEqual((reply["tier_revisit"], reply["tier_revisit_steps"]), ("advanced", 2))
            self.assertEqual(reply["rounds"]["1"], row | {"micro_usd": 0})
            self.assertNotIn("outcome_source", reply)
            for change in (dict(active=True), dict(count=2), dict(tier_revisit_steps=True), dict(tier_revisit_steps=3),
                           dict(tier_revisit="private"), dict(verified=0), dict(outcome_unknown=False),
                           dict(usage={"1": dict(row, tier_counter_conflict=1)})):
                request.return_value = data | change
                self.assertNotIn("tier_revisit", harness.dorapo_job(key, inspect_frames=True))
            request.return_value = data | dict(result="incomplete", tier_revisit="uncertain", tier_revisit_steps=1)
            self.assertEqual(harness.dorapo_job(key, inspect_frames=True)["tier_revisit_steps"], 1)
            for stage in ("match", "private", None):
                request.return_value["tier_revisit_stage"] = stage
                self.assertEqual(harness.dorapo_job(key, inspect_frames=True).get("tier_revisit_stage"),
                                 "match" if stage == "match" else None)
        for invalid in (dict(caption_close_assist=True), dict(caption_close_assist=1, caption_close_pending=1),
                        dict(caption_close_board_unknown=1, caption_board_ready=1), dict(caption_close_private=1)):
            self.assertEqual(harness._caption_counts(invalid), {})

    def test_caption_hand_counts_are_independent_of_close_cause(self):
        hand = dict(caption_hand_changed=8, caption_hand_ready=2, caption_hand_locked=1,
                    caption_hand_late=1, caption_hand_blocked=3)
        data = dict(action="run", count=1, active=False, result="incomplete", usage={"1": hand})
        with patch.object(harness, "request", return_value=data):
            key = uuid4()
            self.assertTrue(hand.keys().isdisjoint(harness.dorapo_job(key)["rounds"]["1"]))
            self.assertEqual(harness.dorapo_job(key, inspect_frames=True)["rounds"]["1"], dict(hand, micro_usd=0))
            for row in (dict(caption_hand_ready=1), dict(hand, caption_hand_locked=True), dict(hand, caption_hand_late=0),
                        dict(hand, caption_hand_changed=1025), dict(hand, caption_hand_ready=4), dict(hand, caption_hand_x=1)):
                data["usage"]["1"] = dict(row, caption_close_assist=1)
                self.assertEqual(harness.dorapo_job(key, inspect_frames=True)["rounds"]["1"],
                                 dict(caption_close_assist=1, micro_usd=0))

    def test_refill_stop_only_projects_a_known_reason_from_the_requested_closed_worker_run(self):
        key = uuid4()
        data = dict(job_id=str(key), id="level", action="run", active=False, result="incomplete", phase="off",
                    count=1, done=0, worker_version="a"*64)
        with patch.object(harness, "request") as request:
            for reason in ("source", "identity", "panel", "changed", "first_review", "interrupted",
                           "empty", "multiple", "rectangles", "geometry", "controls",
                           "dismiss_frame", "dismiss_session", "dismiss_semantics", "dismiss_panel", "dismiss_identity",
                           "dismiss_title", "dismiss_region", "dismiss_bounds", "dismiss_target", "dismiss_control",
                           "dismiss_control_changed", "dismiss_header", "dismiss_control_message", "dismiss_control_point",
                           "activity", "dismissal", "pre_input", "not_closed", "other"):
                request.reset_mock()
                request.return_value = dict(data, refill_stop=reason)
                self.assertEqual(harness.dorapo_job(key, inspect_frames=True)["refill_stop"], reason)
                request.assert_called_once_with("get_job_log", job_id=str(key), inspect_frames=True)
                self.assertNotIn("refill_stop", harness.dorapo_job(key))
            for change in (dict(job_id=str(uuid4())), dict(active=True), dict(action="events"), dict(count=True),
                           dict(phase="paused"), dict(result="success"), dict(id=None),
                           dict(operatorReceipt={}), dict(worker_version="mixed"), dict(evidence_incomplete=True),
                           dict(refill_stop="private"), dict(refill_stop=[])):
                request.return_value = dict(data, refill_stop="source") | change
                self.assertNotIn("refill_stop", harness.dorapo_job(key, inspect_frames=True))
            request.return_value = data
            self.assertNotIn("refill_stop", harness.dorapo_job(key, inspect_frames=True))

    def test_departure_identity_requires_a_closed_inspected_single_run_and_exact_pair(self):
        key = uuid4()
        data = dict(action="run", active=False, result="success", count=1, done=1, worker_version="a"*64,
                    outcome_unknown=True, victories=0, sent=1, verified=1)
        with patch.object(harness, "request") as request:
            for state in ("matched", "mismatch", "ambiguous", "unreadable"):
                pair = dict(departure_identity=state, departure_seq=2**53-1)
                request.return_value = data | pair
                result = harness.dorapo_job(key, inspect_frames=True)
                self.assertEqual({k: result[k] for k in pair}, pair)
                self.assertTrue(result["outcome_unknown"])
                self.assertTrue(pair.keys().isdisjoint(harness.dorapo_job(key)))
            for change in (dict(active=True), dict(count=2), dict(result="incomplete"), dict(done=True),
                           dict(departure_seq=True), dict(departure_seq=0), dict(departure_seq=2**53),
                           dict(departure_identity="private"), dict(departure_identity=[]), dict(worker_version="mixed")):
                request.return_value = data | pair | change
                self.assertTrue(pair.keys().isdisjoint(harness.dorapo_job(key, inspect_frames=True)))
            for name in pair:
                request.return_value = data | {name: pair[name]}
                self.assertTrue(pair.keys().isdisjoint(harness.dorapo_job(key, inspect_frames=True)))

    def test_reward_pair_is_a_closed_worker_diagnostic_independent_of_departure_and_outcome(self):
        key = uuid4()
        data = dict(action="run", active=False, result="success", phase="off", count=1, done=1, worker_version="a"*64,
                    outcome_unknown=True, victories=0, sent=1, verified=1)
        departure = dict(departure_identity="matched", departure_seq=2)
        with patch.object(harness, "request") as request:
            for state in ("increased", "unchanged", "conflict", "changed", "unreadable", "single_panel", "no_panel"):
                pair = dict(reward_pair=state, reward_seq=2**53-1)
                request.return_value = data | pair
                result = harness.dorapo_job(key, inspect_frames=True)
                self.assertEqual({k: result[k] for k in pair}, pair)
                self.assertTrue(departure.keys().isdisjoint(result))
                self.assertTrue(result["outcome_unknown"])
                self.assertEqual(result["victories"], 0)
                self.assertNotIn("outcome_source", result)
                self.assertTrue(pair.keys().isdisjoint(harness.dorapo_job(key)))
            request.return_value = data | pair | dict(victories=1, outcome_source="paired_caption")
            del request.return_value["outcome_unknown"]
            result = harness.dorapo_job(key, inspect_frames=True)
            self.assertEqual({k: result[k] for k in pair}, pair)
            self.assertEqual((result["victories"], result["outcome_source"]), (1, "paired_caption"))
            for change in (dict(active=True), dict(count=2), dict(result="incomplete"), dict(done=True), dict(verified=0),
                           dict(reward_seq=True), dict(reward_seq=0), dict(reward_seq=2**53), dict(operatorReceipt={}),
                           dict(reward_pair="private"), dict(reward_pair=[]), dict(worker_version="mixed"),
                           dict(phase="paused"), dict(plays_truncated=True), dict(neutral_return_reconnect=True)):
                request.return_value = data | pair | change
                self.assertTrue(pair.keys().isdisjoint(harness.dorapo_job(key, inspect_frames=True)))
            for name in pair:
                request.return_value = data | departure | {name: pair[name]}
                result = harness.dorapo_job(key, inspect_frames=True)
                self.assertTrue(pair.keys().isdisjoint(result))
                self.assertEqual({k: result[k] for k in departure}, departure)
            step = dict(from_x=270, from_y=1129, to_x=396, to_y=1129, ack_seq=13, returned=True)
            for ack in (12, 13):
                request.return_value = data | departure | dict(pair, reward_seq=ack, neutral_next_receipt=step)
                result = harness.dorapo_job(key, inspect_frames=True)
                self.assertEqual("reward_pair" in result, ack == 12)
                self.assertEqual({k: result[k] for k in departure}, departure)

    def test_reward_shadow_is_bounded_and_requires_an_unknown_verified_pair(self):
        key = uuid4()
        data = dict(action="run", active=False, result="success", phase="off", count=1, done=1, worker_version="a"*64,
                    outcome_unknown=True, victories=0, sent=1, verified=1, reward_pair="unreadable", reward_seq=12)
        with patch.object(harness, "request") as request:
            for state, n in (("no_anchor", 0), ("short", 0), ("short", 1), ("none", 2), ("single", 5),
                             ("clear_pair", 3), ("defeat_pair", 4), ("conflict", 2), ("error", 5)):
                shadow = dict(reward_caption=state, reward_samples=n)
                request.return_value = data | shadow
                result = harness.dorapo_job(key, inspect_frames=True)
                self.assertEqual({k: result[k] for k in shadow}, shadow)
                self.assertTrue(result["outcome_unknown"])
            for state, n in (("no_anchor", 1), ("short", -1), ("short", 2), ("short", True), ("none", 1),
                             ("single", 6), ("clear_pair", 2.0), ("error", None), ("private", 2), ([], 2)):
                request.return_value = data | dict(reward_caption=state, reward_samples=n)
                result = harness.dorapo_job(key, inspect_frames=True)
                self.assertEqual(result["reward_seq"], 12)
                self.assertTrue(shadow.keys().isdisjoint(result))
            shadow = dict(reward_caption="clear_pair", reward_samples=2)
            for change in (dict(reward_pair="single_panel"), dict(reward_pair="no_panel"), dict(reward_seq=True),
                           dict(outcome_unknown=False), dict(victories=True), dict(victories=1), dict(outcome_source="paired_hud")):
                request.return_value = data | shadow | change
                self.assertTrue(shadow.keys().isdisjoint(harness.dorapo_job(key, inspect_frames=True)))

    def test_sampled_pair_is_independent_of_reward_panel_and_never_confirms_an_outcome(self):
        key = uuid4()
        data = dict(action="run", active=False, result="success", phase="off", count=1, done=1, worker_version="a"*64,
                    outcome_unknown=True, victories=0, sent=1, verified=1, reward_pair="no_panel", reward_seq=12)
        with patch.object(harness, "request") as request:
            for state in ("none", "clear", "defeat", "unknown", "words", "conflict", "direction", "hud", "blocked", "error"):
                request.return_value = dict(data, sampled_pair=state)
                result = harness.dorapo_job(key, inspect_frames=True)
                self.assertEqual(result["sampled_pair"], state)
                self.assertTrue(result["outcome_unknown"])
                self.assertEqual(result["victories"], 0)
                self.assertNotIn("outcome_source", result)
            self.assertNotIn("sampled_pair", harness.dorapo_job(key))
            for returned in (False, True):
                step = dict(from_x=270, from_y=1129, to_x=396, to_y=1129, ack_seq=13, returned=returned)
                request.return_value = dict(data, sampled_pair="none", neutral_next_receipt=step)
                self.assertEqual("sampled_pair" in harness.dorapo_job(key, inspect_frames=True), returned)
            for change in (dict(sampled_pair=[]), dict(sampled_pair="private"), dict(reward_seq=True),
                           dict(verified=0), dict(plays_truncated=True), dict(outcome_source="paired_caption"),
                           dict(victories=1), dict(outcome_unknown=False), dict(neutral_return_reconnect=True),
                           dict(operatorReceipt={}), dict(worker_version="mixed")):
                request.return_value = dict(data, sampled_pair="clear") | change
                self.assertNotIn("sampled_pair", harness.dorapo_job(key, inspect_frames=True))

    def test_late_caption_preserves_zero_without_inferring_either_field(self):
        key = uuid4()
        data = dict(action="run", active=False, count=1, done=1, result="success", sent=1, verified=1,
                    worker_version="b"*64, phase="off", victories=0, outcome_unknown=True,
                    neutral_caption="no_play", usage={"1": dict(clear_gaps=1)})
        with patch.object(harness, "request") as request:
            for source, state in ((1, 0), (2, 4)):
                flags = dict(late_caption_source=source, late_caption_state=state)
                request.return_value = data | flags
                log = harness.dorapo_job(key, inspect_frames=True)
                self.assertEqual({k: log[k] for k in flags}, flags)
                self.assertTrue(flags.keys().isdisjoint(harness.dorapo_job(key)))
            for change in (dict(late_caption_source=True), dict(late_caption_source=3), dict(late_caption_state=False),
                           dict(late_caption_state=-1), dict(late_caption_state=5), dict(verified=0), dict(count=2),
                           dict(neutral_caption="unknown"), dict(neutral_return_reconnect=True), dict(outcome_source="paired_hud"),
                           dict(usage={"1": dict(clear_gaps=0)})):
                request.return_value = data | flags | change
                self.assertTrue(flags.keys().isdisjoint(harness.dorapo_job(key, inspect_frames=True)))
            for name in flags:
                request.return_value = data | {name: flags[name]}
                self.assertTrue(flags.keys().isdisjoint(harness.dorapo_job(key, inspect_frames=True)))

    def test_pre_gap_counts_keep_zero_and_do_not_require_a_review_candidate(self):
        key, flags = uuid4(), dict(pre_gap_pair=0, pre_gap_ticket=0)
        row = dict(flags, clear_gaps=1)
        data = dict(action="run", active=False, result="success", count=1, done=1, sent=1, verified=1, victories=0,
                    neutral_caption="no_candidate", outcome_unknown=True, usage={"1": row})
        with patch.object(harness, "request", return_value=data) as request:
            self.assertEqual(harness.dorapo_job(key, inspect_frames=True)["rounds"]["1"], dict(flags, micro_usd=0))
            self.assertNotIn("pre_gap_", str(harness.dorapo_job(key)))
            for change in (dict(active=True), dict(count=2), dict(verified=0), dict(neutral_return_reconnect=True)):
                request.return_value = data | change
                self.assertNotIn("pre_gap_", str(harness.dorapo_job(key, inspect_frames=True)))
            for bad in (dict(clear_gaps=1, pre_gap_ticket=1), dict(row, pre_gap_pair=-1), dict(row, pre_gap_ticket=True),
                        dict(row, pre_gap_ticket=2), dict(row, pre_gap_pair=5), dict(row, pre_gap_extra=1)):
                request.return_value = dict(data, usage={"1": bad})
                self.assertNotIn("pre_gap_", str(harness.dorapo_job(key, inspect_frames=True)))

    def test_gap_counts_preserve_zero_and_omit_incomplete_observations(self):
        flags = dict(gap_had_candidate=1, gap_same_pair=0, gap_fresh_peer=0)
        for row in (flags, dict(gap_had_candidate=1), dict(flags, gap_fresh_peer=1), dict(flags, gap_had_candidate=True)):
            data = dict(action="run", active=False, result="success", count=1, done=1, sent=1, verified=1, victories=0,
                        neutral_caption="gap_before_review", outcome_unknown=True, usage={"1": row})
            with patch.object(harness, "request", return_value=data):
                log = harness.dorapo_job(uuid4(), inspect_frames=True)
                expected = flags if row is flags else {}
                self.assertEqual(log["rounds"]["1"], expected | dict(micro_usd=0))

    def test_independent_clear_only_reaches_the_inspected_unknown_round(self):
        key, job = "neutral_independent_clear", uuid4()
        data = dict(action="run", active=False, count=1, done=1, result="success", sent=2, verified=2,
                    victories=0, outcome_unknown=True, neutral_caption="clear", neutral_pair="blocked",
                    neutral_block="resource_mixed", neutral_resource="token", usage={"1": {key: 1}})
        with patch.object(harness, "request", return_value=data) as request:
            self.assertNotIn(key, str(harness.dorapo_job(job)))
            result = harness.dorapo_job(job, inspect_frames=True)
            self.assertEqual(result["rounds"]["1"][key], 1)
            self.assertNotIn(key, result["usage"])
            for change in (dict(usage={"1": {key: True}}), dict(neutral_block="hard"),
                           dict(neutral_resource="aligned"), dict(neutral_resource="anchor"), dict(neutral_return_reconnect=True)):
                request.return_value = data | change
                self.assertNotIn(key, str(harness.dorapo_job(job, inspect_frames=True)))

    def test_paired_source_requires_explicit_committed_result(self):
        data = dict(action="run", active=False, count=1, done=1, result="success", sent=2, verified=2, victories=0)
        key = uuid4()
        with patch.object(harness, "request", return_value=data) as request:
            self.assertNotIn("outcome_source", harness.dorapo_job(key, inspect_frames=True))
            for source, wins in (("paired_caption", 0), ("paired_caption", 1), ("paired_hud", 0), ("paired_hud", 1)):
                request.return_value = dict(data, victories=wins, outcome_source=source)
                result = harness.dorapo_job(key, inspect_frames=True)
                self.assertEqual((result["outcome_source"], result["victories"]), (source, wins))
            request.return_value = dict(data, outcome_source="paired_caption", retryOf=str(uuid4()))
            self.assertEqual(harness.dorapo_job(key, inspect_frames=True)["outcome_source"], "paired_caption")
            self.assertNotIn("outcome_source", harness.dorapo_job(key))
            for change in (dict(active=True), dict(result="incomplete"), dict(verified=1), dict(victories=True),
                           dict(outcome_unknown=True), dict(neutral_pair="clear"), dict(outcome_source="PRIVATE"),
                           dict(neutral_caption="clear"), dict(victories=1, neutral_caption="defeat"), dict(gap_block="hard")):
                request.return_value = dict(data, outcome_source="paired_caption") | change
                self.assertNotIn("outcome_source", harness.dorapo_job(key, inspect_frames=True))

    def test_gap_pair_never_becomes_a_neutral_pair_or_an_outcome(self):
        data = dict(action="run", active=False, count=1, done=1, result="success", victories=0, outcome_unknown=True,
                    sent=2, verified=2, neutral_play_gap=True, usage={"1": {"clear_gaps": 1}}, gap_pair="clear")
        key = uuid4()
        flags = {"gap_pair", "gap_block", "neutral_pair", "neutral_block"}
        with patch.object(harness, "request", return_value=data) as request:
            self.assertTrue(flags.isdisjoint(harness.dorapo_job(key)))
            result = harness.dorapo_job(key, inspect_frames=True)
            self.assertEqual((result["gap_pair"], result["outcome_unknown"], result["victories"]), ("clear", True, 0))
            request.return_value = dict(data, gap_pair="blocked", gap_block="resource_mixed", neutral_resource="token")
            result = harness.dorapo_job(key, inspect_frames=True)
            self.assertNotIn("neutral_resource", result)
            self.assertEqual((result["gap_pair"], result["gap_block"]), ("blocked", "resource_mixed"))
            self.assertTrue({"neutral_pair", "neutral_block"}.isdisjoint(result))
            for change in (dict(verified=1), dict(active=True), dict(count=2), dict(neutral_return_reconnect=True),
                           dict(neutral_play_gap=1), dict(usage={"1": {"clear_gaps": True}}), dict(usage={}),
                           dict(neutral_pair="defeat"), dict(neutral_caption="defeat"), dict(neutral_clear_shadow=True),
                           dict(gap_pair="PRIVATE"), dict(gap_block="hard"),
                           dict(gap_pair="blocked", gap_block="PRIVATE")):
                request.return_value = data | change
                self.assertTrue(flags.isdisjoint(harness.dorapo_job(key, inspect_frames=True)))

    def test_neutral_pair_only_for_inspected_verified_unknown_rounds_without_reconnect(self):
        row = dict(action="run", active=False, count=1, done=1, result="success", victories=0, outcome_unknown=True,
                   sent=1, verified=1, neutral_pair="clear")
        key = uuid4()
        with patch.object(harness, "request", return_value=row) as request:
            self.assertNotIn("neutral_pair", harness.dorapo_job(key))
            for label in ("clear", "defeat", "unknown", "conflict", "blocked", "hud", "words", "direction", "unpaired"):
                request.return_value = row | dict(neutral_pair=label, neutral_block="hard")
                result = harness.dorapo_job(key, inspect_frames=True)
                self.assertEqual(result["neutral_pair"], label)
                self.assertEqual(result.get("neutral_block"), "hard" if label == "blocked" else None)
                self.assertEqual((result["victories"], result["outcome_unknown"]), (0, True))
            for reason in ("conflict", "hard", "masked", "other", "missing", "numbers", "joined", "symbol", "mixed",
                           "resource_numbers", "resource_symbol", "resource_mixed"):
                request.return_value = row | dict(neutral_pair="blocked", neutral_block=reason, neutral_resource="aligned")
                result = harness.dorapo_job(key, inspect_frames=True)
                self.assertEqual(result["neutral_block"], reason)
                self.assertEqual(result.get("neutral_resource"), "aligned" if reason.startswith("resource_") else None)
            self.assertNotIn("neutral_block", harness.dorapo_job(key))
            request.return_value = dict(row, neutral_pair="blocked", neutral_block="resource_mixed", neutral_resource="PRIVATE")
            self.assertNotIn("neutral_resource", harness.dorapo_job(key, inspect_frames=True))
            request.return_value = row | dict(neutral_block="resource_mixed")
            self.assertNotIn("neutral_block", harness.dorapo_job(key, inspect_frames=True))
            request.return_value = row | dict(neutral_pair="blocked", neutral_block="PRIVATE")
            self.assertNotIn("neutral_block", harness.dorapo_job(key, inspect_frames=True))
            for change in (dict(action="sync"), dict(active=True), dict(count=True), dict(count=2), dict(done=0),
                           dict(result="incomplete"), dict(verified=True), dict(sent=2), dict(sent=0, verified=0),
                           dict(victories=False), dict(victories=1), dict(outcome_unknown=False),
                           dict(neutral_return_reconnect=True), dict(neutral_pair="raw"), dict(neutral_pair=["clear"])):
                request.return_value = row | change
                self.assertNotIn("neutral_pair", harness.dorapo_job(key, inspect_frames=True))

    def test_private_diagnostic_only_for_verified_unknown_rounds_without_shadow(self):
        row = dict(action="run", active=False, count=1, done=1, result="success", victories=0, outcome_unknown=True,
                   sent=1, verified=1, neutral_caption="defeat", neutral_private_kind="digits", neutral_private_hud=False)
        key = uuid4()
        flags = {"neutral_private_kind", "neutral_private_hud"}
        with patch.object(harness, "request") as request:
            request.return_value = row
            self.assertTrue(flags.isdisjoint(harness.dorapo_job(key)))
            result = harness.dorapo_job(key, inspect_frames=True)
            self.assertEqual(result["neutral_private_kind"], "digits")
            self.assertIs(result["neutral_private_hud"], False)
            request.return_value = row | dict(neutral_caption="clear", neutral_private_kind="symbol", neutral_private_hud=1)
            result = harness.dorapo_job(key, inspect_frames=True)
            self.assertEqual(result["neutral_private_kind"], "symbol")
            self.assertNotIn("neutral_private_hud", result)
            for change in (dict(neutral_private_kind="raw"), dict(neutral_local_shadow=True), dict(neutral_clear_shadow=True),
                           dict(verified=True), dict(sent=2), dict(done=0), dict(victories=False), dict(outcome_unknown=False),
                           dict(active=True), dict(count=2), dict(neutral_caption="unknown"), dict(result="incomplete")):
                request.return_value = row | change
                self.assertTrue(flags.isdisjoint(harness.dorapo_job(key, inspect_frames=True)))

    def test_local_rejection_is_independent_of_original_rejection_and_excludes_shadow(self):
        row = dict(action="run", active=False, count=1, done=1, result="success", victories=0, outcome_unknown=True,
                   sent=1, verified=1, neutral_caption="clear", neutral_rejection="blocked", neutral_local_rejection="hud")
        key = uuid4()
        with patch.object(harness, "request") as request:
            request.return_value = row
            self.assertNotIn("neutral_local_rejection", harness.dorapo_job(key))
            result = harness.dorapo_job(key, inspect_frames=True)
            self.assertEqual((result["neutral_rejection"], result["neutral_local_rejection"]), ("blocked", "hud"))
            for change in (dict(neutral_local_rejection="raw"), dict(neutral_local_shadow=True),
                           dict(neutral_caption="defeat"), dict(outcome_unknown=False), dict(victories=False),
                           dict(count=2), dict(active=True), dict(action="sync")):
                request.return_value = row | change
                result = harness.dorapo_job(key, inspect_frames=True)
                self.assertTrue({"neutral_local_rejection", "neutral_local_shadow"}.isdisjoint(result))

    def test_local_shadow_and_return_reconnect_are_separate_inspection_flags(self):
        row = dict(action="run", active=False, count=1, done=1, result="success", victories=0, outcome_unknown=True,
                   sent=1, verified=1, neutral_caption="clear", neutral_local_shadow=True, neutral_return_reconnect=True)
        key = uuid4()
        flags = {"neutral_local_shadow", "neutral_return_reconnect"}
        with patch.object(harness, "request") as request:
            request.return_value = row
            self.assertTrue(flags.isdisjoint(harness.dorapo_job(key)))
            result = harness.dorapo_job(key, inspect_frames=True)
            self.assertTrue(all(result[k] is True for k in flags))
            self.assertEqual((result["victories"], result["outcome_unknown"]), (0, True))
            for change in (dict(verified=True), dict(sent=2), dict(sent=0, verified=0), dict(neutral_caption=None),
                           dict(outcome_unknown=False), dict(victories=False), dict(done=0), dict(neutral_local_shadow=1)):
                request.return_value = row | change
                result = harness.dorapo_job(key, inspect_frames=True)
                self.assertNotIn("neutral_local_shadow", result)
                self.assertIs(result["neutral_return_reconnect"], True)
            for change in (dict(count=True), dict(active=True), dict(action="sync"),
                           dict(neutral_local_shadow=1, neutral_return_reconnect=1)):
                request.return_value = row | change
                self.assertTrue(flags.isdisjoint(harness.dorapo_job(key, inspect_frames=True)))

    def test_inspected_clear_qualification_needs_continuous_verified_play(self):
        row = dict(action="run", active=False, count=1, done=1, result="success", victories=0, outcome_unknown=True,
                   sent=1, verified=1, neutral_caption="clear", neutral_clear_shadow=True, neutral_play_gap=False,
                   neutral_safety="hud_unreadable", neutral_clear_qualified=True)
        with patch.object(harness, "request") as request:
            request.return_value = row
            key = uuid4()
            self.assertNotIn("neutral_safety", harness.dorapo_job(key))
            result = harness.dorapo_job(key, inspect_frames=True)
            self.assertEqual(result["neutral_safety"], "hud_unreadable")
            self.assertIs(result["neutral_clear_qualified"], True)
            for change in (dict(verified=True), dict(sent=2), dict(neutral_play_gap=0), dict(neutral_safety="blocked"),
                           dict(neutral_clear_shadow=False), dict(neutral_clear_qualified=1), dict(neutral_caption="defeat")):
                request.return_value = row | change
                self.assertNotIn("neutral_clear_qualified", harness.dorapo_job(key, inspect_frames=True))

    def test_split_review_only_projects_known_symbol_categories(self):
        row = dict.fromkeys("gray contrast angled_gray angled_contrast verdict".split(), "unknown")
        row.update(elapsed_ms=1, next_after_results_position="shifted", split_current_only="matched")
        review = dict(split_mark="merged", split_region="controls", split_isolation="contact",
                      split_slot="icon", split_extra="retry_conflict")
        with patch.object(harness, "request") as call:
            for guard in ("pre_symbol", "pre_symbol_joined"):
                expected = dict(row, split_guard_current_only=guard, **review)
                call.return_value = {"outcome": dict(expected, split_text="private", split_xy=[1, 2])}
                self.assertEqual(harness.dorapo_replay(uuid4(), 1, inspect_outcome=True)["outcome"], expected)

    def test_split_review_rejects_unrelated_or_invalid_fields(self):
        row = dict.fromkeys("gray contrast angled_gray angled_contrast verdict".split(), "unknown")
        row.update(elapsed_ms=1, next_after_results_position="shifted", split_current_only="matched",
                   split_guard_current_only="pre_symbol", split_mark="prefix", split_region=["body"], split_extra="private")
        with patch.object(harness, "request") as call:
            for change in (dict(next_after_results_position="central"), dict(split_current_only="missing"),
                           dict(split_guard_current_only="pre_panel"), dict(split_mark="unknown")):
                call.return_value = {"outcome": row | change}
                result = harness.dorapo_replay(uuid4(), 1, inspect_outcome=True)["outcome"]
                self.assertFalse({"split_mark", "split_region", "split_extra"}.intersection(result))

    def test_caption_qualification_only_passes_explicit_booleans(self):
        row = dict.fromkeys("gray contrast angled_gray angled_contrast verdict".split(), "unknown")
        row["elapsed_ms"] = 1
        with patch.object(harness, "request", return_value={"outcome": row}):
            for value in (True, False, None, 1, "false"):
                row["caption_qualified"] = row["resource_anchor"] = value
                outcome = harness.dorapo_replay(uuid4(), 1, inspect_outcome=True)["outcome"]
                if type(value) is bool:
                    self.assertIs(outcome["caption_qualified"], value)
                    self.assertIs(outcome["resource_anchor"], value)
                else:
                    self.assertNotIn("caption_qualified", outcome)
                    self.assertNotIn("resource_anchor", outcome)


class TestCostBound(TestCase):
    def setUp(self):
        self.logs = {}
        self.enterContext(patch.object(harness, "request", side_effect=lambda name, job_id: self.logs[job_id]))

    def job(self, cost, **fields):
        key = uuid4()
        at = len(self.logs) * 2
        usage = dict(micro_usd=cost, calls=int(cost > 0), unpriced=0)
        row = dict(job_id=str(key), active=False, worker_version="one",
                   created=f"2026-01-01T00:00:{at:02d}Z", updated=f"2026-01-01T00:00:{at+1:02d}Z",
                   action="run", id="stage", count=1, done=1, victories=1, result="success",
                   usage={"1": usage}, usage_total=usage)
        self.logs[str(key)] = dict(row, **fields)
        return key

    def test_scan_action_subsets_never_reduce_or_duplicate_the_charged_cost(self):
        from drapo.trial import SCAN_COST_KEYS

        bill = dict(calls=4, micro_usd=100, unpriced=0)
        costs = dict.fromkeys(SCAN_COST_KEYS, 0)
        costs.update(scan_new_calls=1, scan_new_micro_usd=20, scan_action_calls=2, scan_action_micro_usd=60, scan_candidates=2,
                     scan_same_calls=1, scan_same_micro_usd=25, scan_changed_calls=1, scan_changed_micro_usd=35)
        setup = bill | costs
        record = dict(action="events", usage={"0": setup}, usage_total=bill)
        scan = self.job(100, **record)
        result = harness.dorapo_job(scan)
        self.assertEqual(result["scan_costs"], costs)
        self.assertEqual(result["usage"], bill)
        trials = [[self.job(50)], [self.job(10)], [self.job(5)]]
        self.assertEqual(harness.dorapo_cost_bound(trials, [scan])["total_micro_usd"], 165)
        for change in (dict(action="run"), dict(evidence_incomplete=True), dict(usage={"0": bill}),
                       dict(usage={"0": dict(setup, scan_candidates=1)}),
                       dict(usage={"0": {k: v for k, v in setup.items() if k != "scan_candidates"}}),
                       dict(usage={"0": dict(setup, scan_same_calls=True)}),
                       dict(usage={"0": dict(setup, scan_changed_micro_usd=36)})):
            key = self.job(100, **(record | change))
            self.assertNotIn("scan_costs", harness.dorapo_job(key))

    def test_jev_meter_is_separate_from_gemini_and_missing_prices(self):
        meter = dict(jev_calls=2, jev_unpriced=1, jev_nano_usd=2**32)
        paid = dict(meter, calls=1, micro_usd=23, unpriced=0)
        incident = dict(incident_id=4, phase="event_run", black_playfield=False, decisions=[
            dict(model="typesafe/jev-1.16", called=True, action="tap"),
            dict(model="google/gemini-4-neon", called=True, action="wait")])
        key = self.job(23, usage_total=paid, usage={"1": paid}, incidents=[incident])
        with patch.object(harness, "request", return_value=self.logs[str(key)]):
            result = harness.dorapo_job(key, inspect_frames=True)
        self.assertEqual(result["retained_calls"], {"wait": [4]})
        for row in (result["usage"], result["rounds"]["1"]):
            self.assertEqual({k: row[k] for k in meter}, meter)
            self.assertEqual((row["calls"], row["micro_usd"]), (1, 23))
        self.logs[str(key)]["evidence_incomplete"] = True
        lost = harness.dorapo_job(key)
        self.assertTrue(meter.keys().isdisjoint(lost["usage"]) and meter.keys().isdisjoint(lost["rounds"]["1"]))

    def test_jev_evidence_preserves_measured_zero_but_omits_unknown_or_invalid_groups(self):
        zero = dict(jev_calls=0, jev_unpriced=0, jev_nano_usd=0)
        partial = dict(jev_calls=2, jev_unpriced=1, jev_nano_usd=14)
        report = dict(special=dict(partial, first=zero, later=partial), scans=zero, ordinary={}, unclassified={})
        with patch.object(harness, "request", return_value=dict(evidence=report)):
            self.assertEqual(harness.dorapo_evidence(), report)
            for invalid in (dict(jev_calls=1), dict(zero, jev_calls=True), dict(zero, jev_nano_usd=1),
                            dict(partial, jev_nano_usd=2**53), dict(partial, jev_calls=2**31)):
                report["scans"] = invalid
                self.assertEqual(harness.dorapo_evidence()["scans"], {})

    def test_failed_last_revisit_scores_zero_but_includes_retry_costs(self):
        failed = dict(result="incomplete", done=0, victories=0)
        trials = [[self.job(100)], [self.job(20, victories=0)], [self.job(7, **failed), self.job(3, **failed)]]
        data = harness.dorapo_cost_bound(trials, [])
        self.assertEqual(data["total_micro_usd"], 130)
        self.assertEqual(data["per_revisit_upper_bounds"], [40, 0])
        self.assertEqual(data["score_upper_bound"], 20)
        self.assertAlmostEqual(data["savings_fraction"], .85)

    def test_conflict_keeps_other_revisit_and_all_charges(self):
        defeat = dict(action="defeat", outcome="proposed", model="model", called=True)
        win = dict(action="victory", outcome="proposed", model="local", called=False, reason="memory_hit")
        incident = dict(incident_id=1, phase="results", decisions=[defeat, win])
        trials = [[self.job(100)], [self.job(20, incidents=[incident])], [self.job(30)]]
        data = harness.dorapo_cost_bound(trials, [])
        self.assertEqual(data["outcome_review"][str(trials[1][0])]["reason"], "conflicting_proposals")
        self.assertEqual(data["per_revisit_upper_bounds"], [None, 35])
        self.assertEqual(data["total_micro_usd"], 150)
        self.assertNotIn("score_upper_bound", data)

    def test_zero_baseline_has_only_conditional_bounds(self):
        data = harness.dorapo_cost_bound([[self.job(0)], [self.job(0)], [self.job(1)]], [])
        self.assertEqual(data["per_revisit_upper_bounds"], [50, 0])
        self.assertEqual(data["score_upper_bound"], 25)
        self.assertNotIn("savings_fraction", data)

    def test_unknown_first_result_cannot_establish_reuse(self):
        trials = [[self.job(20, outcome_unknown=True, victories=0)], [self.job(0)], [self.job(0)]]
        data = harness.dorapo_cost_bound(trials, [])
        self.assertEqual(data["unavailable"], "incomplete_trial")
        self.assertNotIn("per_revisit_upper_bounds", data)
        self.assertNotIn("score_upper_bound", data)
        self.assertNotIn("savings_fraction", data)

    def test_invalid_prices_are_not_savings(self):
        for cost in (-1, .5, 0.0, True):
            with self.subTest(cost=cost):
                trials = [[self.job(30)], [self.job(cost)], [self.job(0)]]
                self.assertEqual(harness.dorapo_cost_bound(trials, [])["error"], "unknown_cost")

    def test_interrupted_scan_or_handoff_has_no_cost_bound_even_without_version(self):
        for action in ("events", "run"):
            with self.subTest(action=action):
                lost = self.job(0, action=action, evidence_incomplete=True, worker_version=None,
                                done=0, result="error", victories=0)
                trials = [[self.job(10)], [self.job(0)], [self.job(0)]]
                if action == "run":
                    trials[0].insert(0, lost)
                self.assertEqual(harness.dorapo_cost_bound(trials, [lost] if action == "events" else []),
                                 dict(error="unknown_cost", job_id=str(lost)))

    def test_interrupted_prices_are_only_lower_bounds(self):
        paid = dict(micro_usd=20, navigation_micro_usd=15, wait_micro_usd=3, outcome_micro_usd=2, calls=3, unpriced=0)
        key = self.job(20, result="error", evidence_incomplete=True, micro_usd=20, usd_per_win=.02,
                       first_round=paid, usage_total=paid, usage={"0": {"calls": 0}, "1": paid})
        log = self.logs[str(key)]
        data = harness.dorapo_job(key)
        with patch.object(harness, "request", side_effect=[dict(recent=[log]), {}]):
            recent = harness.dorapo_progress()["jobs"][0]
        self.assertTrue(data["evidence_incomplete"] and recent["evidence_incomplete"])
        for row in (data, recent, recent["first_round"], data["usage"], data["rounds"]["1"]):
            self.assertEqual(row["known_micro_usd"], 20)
            self.assertTrue({"micro_usd", "usd_per_win", "navigation_micro_usd", "wait_micro_usd",
                             "outcome_micro_usd"}.isdisjoint(row))
        self.assertNotIn("micro_usd", data["rounds"]["setup"])
        self.assertNotIn("known_micro_usd", data["rounds"]["setup"])
        self.assertEqual(harness.dorapo_job(self.job(0))["rounds"]["1"]["micro_usd"], 0)
        self.assertEqual(paid["micro_usd"], 20)

    def test_shared_setup_is_counted_once_and_negative_savings_are_not_clamped(self):
        scan = self.job(30, action="events")
        data = harness.dorapo_cost_bound([[self.job(30)], [self.job(0)], [self.job(90)]], [scan])
        self.assertEqual(data["total_micro_usd"], 150)
        self.assertEqual(data["per_revisit_upper_bounds"], [37.5, 0])
        self.assertEqual(data["savings_fraction"], -.375)


class TestBatchCost(TestCase):
    def job(self, cost, **fields):
        fields.setdefault("worker_version", "a"*64)
        return TestCostBound.job(self, cost, **fields)

    def setUp(self):
        self.logs = {}
        def read(name, *, job_id, metadata_only):
            self.assertEqual((name, metadata_only), ("get_job_log", True))
            return self.logs[job_id]
        self.read = self.enterContext(patch.object(harness, "request", side_effect=read))

    def test_weighted_beneficiaries_preserve_fractional_microdollars(self):
        scan = self.job(10, action="events")
        more = self.job(7, action="events", result="incomplete")
        group = [[self.job(30)], [self.job(3)], [self.job(7)]]
        data = harness.dorapo_batch_cost([group], [(scan, [0, 1, 2]), (more, [1, 2])])
        self.assertEqual(self.read.call_count, len(self.logs))
        self.assertEqual(data["known_micro_usd"], 57)
        self.assertEqual(data["groups"][0]["known_micro_usd"], ["100/3", "59/6", "83/6"])
        self.assertEqual(data["paired_baseline_micro_usd"], "200/3")
        self.assertEqual(data["paired_revisit_micro_usd"], "71/3")
        self.assertEqual(data["score_upper_bound"], 32.25)
        self.assertAlmostEqual(data["savings_fraction"], .645)
        self.assertEqual(data["scope"], "conditional_supplied_jobs")

    def test_shared_scan_and_retries_include_failed_first_group_without_scoring_it(self):
        scan = self.job(10, action="events")
        failed = dict(result="incomplete", done=0, victories=0)
        a = [[self.job(11, **failed)], [self.job(7)], [self.job(5)]]
        b = [[self.job(5, id="new", **failed), self.job(15, id="new")],
             [self.job(2, id="new")], [self.job(3, id="new")]]
        data = harness.dorapo_batch_cost([a, b], [(scan, list(range(6)))])
        first, second = data["groups"]
        self.assertEqual((self.read.call_count, data["known_micro_usd"], data["pairs"]), (8, 58, 2))
        self.assertEqual(first["outcomes"], [False, True, True])
        self.assertNotIn("upper_bounds", first)
        self.assertEqual(second["run_known_micro_usd"], [20, 2, 3])
        self.assertEqual(data["paired_baseline_micro_usd"], "130/3")
        self.assertAlmostEqual(data["savings_fraction"], 21/26)

    def test_missing_prices_and_jev_have_independent_lower_bounds(self):
        paid = dict(micro_usd=9, calls=2, unpriced=1, jev_calls=2, jev_nano_usd=23, jev_unpriced=1)
        group = [[self.job(20)], [self.job(9, usage={"1": paid}, usage_total=paid)],
                 [self.job(3, evidence_incomplete=True)]]
        data = harness.dorapo_batch_cost([group], [])
        self.assertEqual((data["known_micro_usd"], data["unknown_jobs"]), (32, 2))
        self.assertEqual(data["groups"][0]["priced"], [True, False, False])
        self.assertEqual(data["jev"], dict(known_nano_usd=23, unpriced_calls=1, missing_jobs=2))
        self.assertNotIn("score_upper_bound", data)
        self.assertNotIn("savings_fraction", data)

    def test_zero_baseline_and_ten_group_costs(self):
        group = [[self.job(0)], [self.job(0)], [self.job(1)]]
        data = harness.dorapo_batch_cost([group], [])
        self.assertEqual(data["groups"][0]["upper_bounds"], [50, 0])
        self.assertNotIn("savings_fraction", data)
        self.logs.clear()
        groups = [[[self.job(n, id=str(i))] for n in (100, 10, 10)] for i in range(10)]
        full = harness.dorapo_batch_cost(groups, [])
        self.assertEqual((full["pairs"], full["known_micro_usd"], full["score_upper_bound"]), (20, 1200, 45))

    def test_failed_revisit_has_zero_ceiling_even_if_price_and_outcome_are_unknown(self):
        paid = dict(micro_usd=4, calls=2, unpriced=1)
        for status in ("incomplete", "stopped", "error"):
            failed = dict(result=status, done=0, victories=0, outcome_unknown=True)
            group = [[self.job(100)], [self.job(4, usage={"1": paid}, usage_total=paid, **failed)], [self.job(20)]]
            data = harness.dorapo_batch_cost([group], [])
            self.assertEqual(data["groups"][0]["outcomes"], [True, False, True])
            self.assertEqual(data["groups"][0]["upper_bounds"], [0, 40])
            self.assertEqual((data["score_upper_bound"], data["known_micro_usd"]), (20, 124))
            self.assertNotIn("savings_fraction", data)

    def test_unknown_success_cannot_certify_a_revisit_or_first_success(self):
        unknown = dict(result="success", done=1, outcome_unknown=True, victories=0)
        for position in (0, 1):
            group = [[self.job(n, **(unknown if i == position else {}))] for i, n in enumerate((100, 10, 20))]
            data = harness.dorapo_batch_cost([group], [])
            detail = data["groups"][0]
            self.assertIsNone(detail["outcomes"][position])
            self.assertEqual(data["pairs"], 2 if position else 0)
            if position:
                self.assertEqual(detail["upper_bounds"], [None, 40])
            self.assertNotIn("score_upper_bound", data)
            self.assertNotIn("savings_fraction", data)

    def test_missing_unknown_and_mixed_worker_keep_costs_without_comparison(self):
        group = [[self.job(100)], [self.job(10)], [self.job(20)]]
        for version in ("b"*64, "mixed", "unknown", None):
            self.logs[str(group[-1][0])]["worker_version"] = version
            data = harness.dorapo_batch_cost([group], [])
            self.assertEqual(data["known_micro_usd"], 130)
            self.assertIsNone(data["worker_version"])
            self.assertEqual(data["groups"][0]["upper_bounds"], [None, None])
            self.assertNotIn("score_upper_bound", data)
            self.assertNotIn("savings_fraction", data)

    def test_invalid_share_and_repeated_ids_are_rejected_before_reads(self):
        scan = self.job(10, action="events")
        group = [[self.job(1)] for _ in range(3)]
        for targets in ([], [0, 0], [False], [-1], [3]):
            self.assertEqual(harness.dorapo_batch_cost([group], [(scan, targets)])["error"], "invalid_beneficiaries")
        self.assertEqual(harness.dorapo_batch_cost([group, group], [])["error"], "duplicate_job")
        self.assertEqual(harness.dorapo_batch_cost([group], [(scan, [0]), (scan, [1])])["error"], "duplicate_job")
        self.read.assert_not_called()

    def test_late_scan_cannot_reprice_a_completed_trial(self):
        first = self.job(30)
        late = self.job(10, action="events")
        group = [[first], [self.job(0)], [self.job(0)]]
        self.assertEqual(harness.dorapo_batch_cost([group], [(late, [0, 1, 2])])["error"], "late_scan")
        data = harness.dorapo_batch_cost([group], [(late, [1, 2])])
        self.assertEqual(data["groups"][0]["known_micro_usd"], [30, 5, 5])
        self.logs[str(first)]["created"] = "invalid"
        self.assertEqual(harness.dorapo_batch_cost([group], [])["error"], "unknown_or_overlapping_times")
